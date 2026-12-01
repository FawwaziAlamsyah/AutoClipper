"""OAuth 2.0 & publish endpoints untuk integrasi YouTube Shorts."""

from typing import Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app.core.di.dependencies import get_youtube_auth_service, get_youtube_upload_service
from app.core.exceptions.base import ValidationException
from app.services.youtube_auth_service import YouTubeAuthService
from app.services.youtube_upload_service import YouTubeUploadService

router = APIRouter(prefix="/youtube", tags=["youtube"])


class YouTubePublishRequest(BaseModel):
    title: str | None = None
    description: str = ""
    tags: list[str] | None = None
    privacy_status: Literal["public", "unlisted", "private"] | None = None
    category_id: str | None = None
    fit_mode: Literal["pad", "blur", "off"] | None = None


@router.get("/oauth/login")
def youtube_oauth_login(
    service: YouTubeAuthService = Depends(get_youtube_auth_service),
):
    """Redirect user ke halaman consent Google OAuth 2.0 untuk YouTube."""
    return RedirectResponse(service.build_authorize_url())


@router.get("/oauth/callback")
def youtube_oauth_callback(
    code: str | None = Query(None),
    state: str | None = Query(None),
    error: str | None = Query(None),
    service: YouTubeAuthService = Depends(get_youtube_auth_service),
):
    """Callback dari Google OAuth setelah user menyetujui atau membatalkan izin."""
    if error:
        return RedirectResponse(f"/settings?youtube_error={error}")
    if not code or not state:
        raise ValidationException("Parameter code/state OAuth YouTube tidak lengkap.")
    service.handle_callback(code, state)
    return RedirectResponse("/settings?youtube_connected=1")


@router.get("/status")
def youtube_connection_status(
    service: YouTubeAuthService = Depends(get_youtube_auth_service),
) -> dict:
    """Ringkasan status koneksi akun YouTube."""
    return service.get_status()


@router.post("/disconnect")
def youtube_disconnect(
    service: YouTubeAuthService = Depends(get_youtube_auth_service),
) -> dict:
    """Putus koneksi akun YouTube (hapus token dari database)."""
    service.disconnect()
    return {"status": "disconnected"}


@router.post("/publish/{clip_id}")
def publish_clip_to_youtube(
    clip_id: int,
    payload: YouTubePublishRequest | None = None,
    service: YouTubeUploadService = Depends(get_youtube_upload_service),
) -> dict:
    """Mulai proses upload clip ke YouTube Shorts di background thread."""
    req = payload or YouTubePublishRequest()
    local_id = service.start_publish(
        clip_id=clip_id,
        title=req.title,
        description=req.description,
        tags=req.tags,
        privacy_status=req.privacy_status,
        category_id=req.category_id,
        fit_mode=req.fit_mode,
    )
    return {"local_id": local_id, "status": "uploading"}


@router.get("/publish/{local_id}/status")
def get_youtube_publish_status(
    local_id: str,
    service: YouTubeUploadService = Depends(get_youtube_upload_service),
) -> dict:
    """Polling status upload YouTube Shorts dari frontend."""
    return service.get_publish_progress(local_id)
