"""Unit tests untuk YouTubeTokenProvider, YouTubeAuthService, YouTubeUploadService, dan router."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from app.core.config.settings import settings
from app.core.exceptions.base import ValidationException
from app.core.security.token_crypto import decrypt_token, encrypt_token
from app.db.session import get_db
from app.main import app
from app.models.clip_model import ClipModel
from app.models.oauth_token_model import OAuthTokenModel
from app.models.video_model import VideoModel
from app.services.token_manager.base import TokenInvalidError, TokenTransientError
from app.services.token_manager.youtube_provider import YouTubeTokenProvider
from app.services.youtube_auth_service import YouTubeAuthService, _pending_states
from app.services.youtube_upload_service import YouTubeUploadService


@pytest.fixture(autouse=True)
def setup_youtube_test_env(db_session: Session):
    """Setup encryption key, dummy YouTube credentials, dan bersihkan oauth_tokens."""
    test_key = Fernet.generate_key().decode()
    db_session.query(OAuthTokenModel).delete()
    _pending_states.clear()
    with (
        patch.object(settings, "TOKEN_ENCRYPTION_KEY", test_key),
        patch.object(settings, "YOUTUBE_CLIENT_ID", "test-yt-client-id"),
        patch.object(settings, "YOUTUBE_CLIENT_SECRET", "test-yt-client-secret"),
        patch.object(settings, "YOUTUBE_REDIRECT_URI", "http://localhost:8000/youtube/oauth/callback"),
    ):
        yield


def _make_token_record(expires_delta: timedelta) -> OAuthTokenModel:
    now = datetime.now(UTC)
    return OAuthTokenModel(
        platform="youtube",
        account_id="My Channel (UC123)",
        access_token_encrypted=encrypt_token("old-access"),
        refresh_token_encrypted=encrypt_token("old-refresh"),
        issued_at=now,
        expires_at=now + expires_delta,
        status="active",
    )


def test_youtube_provider_needs_refresh():
    provider = YouTubeTokenProvider()
    now = datetime.now(UTC)
    assert provider.needs_refresh(_make_token_record(timedelta(minutes=3)), now) is True
    assert provider.needs_refresh(_make_token_record(timedelta(minutes=30)), now) is False


def test_youtube_provider_refresh_success():
    provider = YouTubeTokenProvider()
    record = _make_token_record(timedelta(minutes=2))
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"access_token": "new-access", "expires_in": 3600}

    with patch("app.services.token_manager.youtube_provider.httpx.post", return_value=mock_resp):
        res = provider.refresh(record, "old-access", "old-refresh")

    assert res.access_token == "new-access"
    assert res.expires_at > datetime.now(UTC) + timedelta(minutes=50)


def test_youtube_provider_refresh_invalid_grant_raises():
    provider = YouTubeTokenProvider()
    record = _make_token_record(timedelta(minutes=2))
    mock_resp = MagicMock(status_code=400, text='{"error": "invalid_grant"}')
    mock_resp.json.return_value = {"error": "invalid_grant", "error_description": "Token revoked"}

    with patch("app.services.token_manager.youtube_provider.httpx.post", return_value=mock_resp):
        with pytest.raises(TokenInvalidError):
            provider.refresh(record, "old-access", "bad-refresh")


def test_youtube_provider_refresh_5xx_raises_transient():
    provider = YouTubeTokenProvider()
    record = _make_token_record(timedelta(minutes=2))
    mock_resp = MagicMock(status_code=503, text="Service Unavailable")
    mock_resp.json.side_effect = ValueError("not json")

    with patch("app.services.token_manager.youtube_provider.httpx.post", return_value=mock_resp):
        with pytest.raises(TokenTransientError):
            provider.refresh(record, "old-access", "old-refresh")


def test_youtube_auth_build_url_and_callback(db_session: Session):
    service = YouTubeAuthService(db_session)
    url = service.build_authorize_url()
    assert "accounts.google.com/o/oauth2/v2/auth" in url
    assert "access_type=offline" in url
    assert "prompt=consent" in url
    assert len(_pending_states) == 1
    state = next(iter(_pending_states))

    token_resp = MagicMock(status_code=200)
    token_resp.json.return_value = {
        "access_token": "yt-access-123",
        "refresh_token": "yt-refresh-456",
        "expires_in": 3600,
    }
    chan_resp = MagicMock(status_code=200)
    chan_resp.json.return_value = {
        "items": [{"id": "UC999", "snippet": {"title": "Daboji Shorts"}}]
    }

    with (
        patch("app.services.youtube_auth_service.httpx.post", return_value=token_resp),
        patch("app.services.youtube_auth_service.httpx.get", return_value=chan_resp),
    ):
        saved = service.handle_callback(code="auth-code", state=state)

    assert saved.account_id == "Daboji Shorts (UC999)"
    assert decrypt_token(saved.access_token_encrypted) == "yt-access-123"
    assert decrypt_token(saved.refresh_token_encrypted) == "yt-refresh-456"
    assert service.get_status()["connected"] is True

    # Auto-refresh ketika token hampir kadaluwarsa
    saved.expires_at = datetime.now(UTC) + timedelta(minutes=1)
    db_session.commit()
    refresh_resp = MagicMock(status_code=200)
    refresh_resp.json.return_value = {"access_token": "yt-access-refreshed", "expires_in": 3600}
    with patch("app.services.token_manager.youtube_provider.httpx.post", return_value=refresh_resp):
        valid = service.get_valid_access_token()
    assert valid == "yt-access-refreshed"


def test_youtube_auth_invalid_state_rejected(db_session: Session):
    service = YouTubeAuthService(db_session)
    with pytest.raises(ValidationException):
        service.handle_callback(code="abc", state="invalid-state")


def test_youtube_upload_normalize_title_and_duration_limit(db_session: Session, tmp_path: Path):
    video_file = tmp_path / "short.mp4"
    video_file.write_bytes(b"fake-mp4-bytes" * 100)

    video = VideoModel(
        original_filename="src.mp4",
        file_path=str(video_file),
        source_type="upload",
        status="ready",
    )
    db_session.add(video)
    db_session.flush()

    clip = ClipModel(
        video_id=video.id,
        file_path=str(video_file),
        start_time=0.0,
        end_time=210.0,  # > 180s
        status="done",
    )
    db_session.add(clip)
    db_session.commit()

    db_session.add(_make_token_record(timedelta(minutes=30)))
    db_session.commit()

    svc = YouTubeUploadService(db_session)
    assert svc._normalize_title("Momen Lucu", 1) == "Momen Lucu #Shorts"
    assert len(svc._normalize_title("A" * 120, 1)) == 100

    with patch.object(svc.ffmpeg, "extract_metadata", return_value={"duration_seconds": 210.0}):
        with pytest.raises(ValidationException, match="180s"):
            svc.start_publish(clip.id, title="Terlalu Panjang")


def test_youtube_upload_chunks_resumable(db_session: Session, tmp_path: Path):
    video_file = tmp_path / "short.mp4"
    video_file.write_bytes(b"0123456789" * 50)

    svc = YouTubeUploadService(db_session)
    init_resp = MagicMock(status_code=200, headers={"Location": "https://upload.youtube.test/session123"})
    put_resp = MagicMock(status_code=200)
    put_resp.json.return_value = {"id": "ytVideoId777"}

    with (
        patch("app.services.youtube_upload_service.httpx.post", return_value=init_resp),
        patch("app.services.youtube_upload_service.httpx.put", return_value=put_resp),
    ):
        url = svc._init_resumable_session(
            access_token="tok",
            video_size=video_file.stat().st_size,
            title="Test #Shorts",
            description="Desc",
            tags=["Shorts"],
            privacy_status="private",
            category_id="22",
        )
        assert url == "https://upload.youtube.test/session123"
        from app.services.youtube_upload_service import _YOUTUBE_PUBLISHES

        _YOUTUBE_PUBLISHES["test-local"] = {"progress": 15}
        vid = svc._upload_chunks("test-local", url, video_file)
        assert vid == "ytVideoId777"


def test_youtube_router_status_and_disconnect(db_session: Session):
    db_session.add(_make_token_record(timedelta(minutes=30)))
    db_session.commit()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        res = client.get("/youtube/status")
        assert res.status_code == 200
        body = res.json()
        assert body["connected"] is True
        assert body["channel"] == "My Channel (UC123)"

        disc = client.post("/youtube/disconnect")
        assert disc.status_code == 200
        assert disc.json()["status"] == "disconnected"

        res2 = client.get("/youtube/status")
        assert res2.json()["connected"] is False
    finally:
        app.dependency_overrides.clear()
