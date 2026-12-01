"""OAuth 2.0 flow untuk menghubungkan channel YouTube (YouTube Data API v3)."""

from datetime import UTC, datetime, timedelta
import logging
import secrets
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session

from app.core.config.settings import settings
from app.core.exceptions.base import ValidationException
from app.core.security.token_crypto import decrypt_token, encrypt_token
from app.models.oauth_token_model import OAuthTokenModel
from app.repositories.oauth_token_repository import OAuthTokenRepository
from app.services.token_manager.base import TokenInvalidError, TokenTransientError
from app.services.token_manager.youtube_provider import (
    GOOGLE_TOKEN_URL,
    YOUTUBE_CHANNELS_URL,
    YouTubeTokenProvider,
)

logger = logging.getLogger(__name__)

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
YOUTUBE_SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload "
    "https://www.googleapis.com/auth/youtube.readonly"
)

# CSRF state protection untuk flow OAuth lokal
_pending_states: set[str] = set()


class YouTubeAuthService:
    """Mengelola OAuth 2.0 login, callback, auto-refresh, dan status koneksi YouTube."""

    platform = "youtube"

    def __init__(self, db: Session) -> None:
        self.db = db
        self.repo = OAuthTokenRepository(db)
        self.provider = YouTubeTokenProvider()

    @staticmethod
    def is_configured() -> bool:
        return bool(settings.YOUTUBE_CLIENT_ID and settings.YOUTUBE_CLIENT_SECRET)

    def build_authorize_url(self) -> str:
        """Buat URL OAuth Google agar user mengizinkan akses upload ke channel YouTube."""
        if not self.is_configured():
            raise ValidationException(
                "YOUTUBE_CLIENT_ID dan YOUTUBE_CLIENT_SECRET belum diisi di file .env."
            )
        state = secrets.token_urlsafe(24)
        _pending_states.add(state)
        params = {
            "client_id": settings.YOUTUBE_CLIENT_ID,
            "redirect_uri": settings.YOUTUBE_REDIRECT_URI,
            "response_type": "code",
            "scope": YOUTUBE_SCOPES,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
        }
        return f"{GOOGLE_AUTHORIZE_URL}?{urlencode(params)}"

    def handle_callback(self, code: str, state: str) -> OAuthTokenModel:
        """Tukar authorization code dengan access & refresh token lalu simpan terenkripsi."""
        if state not in _pending_states:
            raise ValidationException("State OAuth YouTube tidak valid atau sudah kedaluwarsa.")
        _pending_states.discard(state)

        if not self.is_configured():
            raise ValidationException("YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET belum diisi di .env.")

        resp = httpx.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.YOUTUBE_CLIENT_ID,
                "client_secret": settings.YOUTUBE_CLIENT_SECRET,
                "redirect_uri": settings.YOUTUBE_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
            timeout=15.0,
        )
        if resp.status_code != 200:
            logger.error("YouTube token exchange gagal: %s", resp.text)
            raise ValidationException(f"Gagal menukar kode OAuth dengan Google: {resp.text}")

        data = resp.json()
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        expires_in = int(data.get("expires_in", 3600))
        if not access_token:
            raise ValidationException("Response Google OAuth tidak menyertakan access_token.")

        channel_id, channel_title = self._fetch_channel_info(access_token)
        account_label = f"{channel_title} ({channel_id})" if channel_title else channel_id

        # Jika user reconnect dan Google tidak mengirim refresh_token baru, pertahankan yang lama
        existing = self.repo.get_by_platform(self.platform)
        if not refresh_token and existing and existing[0].refresh_token_encrypted:
            refresh_token_encrypted = existing[0].refresh_token_encrypted
        else:
            refresh_token_encrypted = encrypt_token(refresh_token) if refresh_token else None

        # Single-account mode: bersihkan record lama jika channel berganti
        for old in existing:
            if old.account_id != account_label:
                self.repo.delete(old)

        now = datetime.now(UTC)
        record = OAuthTokenModel(
            platform=self.platform,
            account_id=account_label,
            access_token_encrypted=encrypt_token(access_token),
            refresh_token_encrypted=refresh_token_encrypted,
            issued_at=now,
            expires_at=now + timedelta(seconds=expires_in),
            expiry_estimated=False,
            status="active",
            last_error=None,
        )
        saved = self.repo.upsert(record)
        logger.info("Akun YouTube berhasil terhubung: %s", saved.account_id)
        return saved

    def _fetch_channel_info(self, access_token: str) -> tuple[str, str]:
        """Ambil channel ID & title dari YouTube Data API v3."""
        try:
            resp = httpx.get(
                YOUTUBE_CHANNELS_URL,
                params={"part": "snippet", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=15.0,
            )
            if resp.status_code == 200:
                items = resp.json().get("items") or []
                if items:
                    cid = items[0].get("id", "default")
                    title = items[0].get("snippet", {}).get("title", "")
                    return cid, title
        except Exception as e:
            logger.warning("Gagal mengambil info channel YouTube: %s", e)
        return "default", "YouTube Channel"

    def get_active_record(self) -> OAuthTokenModel | None:
        records = self.repo.get_by_platform(self.platform)
        return records[0] if records else None

    def get_valid_access_token(self) -> str:
        """Ambil access_token YouTube yang valid, auto-refresh jika hampir habis."""
        record = self.get_active_record()
        if record is None:
            raise ValidationException(
                "Belum ada akun YouTube yang terhubung. Hubungkan dulu lewat menu Settings."
            )
        if record.status == "needs_reconnect":
            raise ValidationException(
                "Koneksi YouTube perlu login ulang (needs_reconnect). Buka Settings lalu klik Reconnect."
            )

        now = datetime.now(UTC)
        if self.provider.needs_refresh(record, now):
            access_token = decrypt_token(record.access_token_encrypted)
            refresh_token = (
                decrypt_token(record.refresh_token_encrypted)
                if record.refresh_token_encrypted
                else None
            )
            try:
                res = self.provider.refresh(record, access_token, refresh_token)
            except TokenInvalidError as e:
                record.status = "needs_reconnect"
                record.last_error = str(e)
                self.repo.save(record)
                raise ValidationException(str(e)) from e
            except TokenTransientError as e:
                raise ValidationException(f"Gagal refresh token YouTube sementara: {e}") from e

            record.access_token_encrypted = encrypt_token(res.access_token)
            if res.refresh_token:
                record.refresh_token_encrypted = encrypt_token(res.refresh_token)
            record.expires_at = res.expires_at
            record.last_refreshed_at = now
            record.status = "active"
            record.last_error = None
            self.repo.save(record)
            return res.access_token

        return decrypt_token(record.access_token_encrypted)

    def get_status(self) -> dict:
        """Ringkasan status koneksi YouTube untuk frontend."""
        configured = self.is_configured()
        record = self.get_active_record()
        if record is None:
            return {
                "configured": configured,
                "connected": False,
                "status": "not_configured" if not configured else "disconnected",
                "channel": None,
                "expires_at": None,
                "last_error": None,
            }
        return {
            "configured": configured,
            "connected": record.status == "active",
            "status": record.status,
            "channel": record.account_id,
            "expires_at": record.expires_at.strftime("%Y-%m-%d %H:%M UTC") if record.expires_at else None,
            "last_error": record.last_error,
        }

    def disconnect(self) -> int:
        """Putus koneksi YouTube dengan menghapus token dari DB."""
        records = self.repo.get_by_platform(self.platform)
        count = len(records)
        for rec in records:
            self.repo.delete(rec)
        return count
