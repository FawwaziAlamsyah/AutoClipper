"""Provider token Google OAuth 2.0 untuk YouTube Data API v3."""

from datetime import datetime, timedelta, timezone
import logging

import httpx

from app.core.config.settings import settings
from app.models.oauth_token_model import OAuthTokenModel
from app.services.token_manager.base import (
    RefreshResult,
    TokenInvalidError,
    TokenProvider,
    TokenTransientError,
    ValidationResult,
)

logger = logging.getLogger(__name__)

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"


class YouTubeTokenProvider(TokenProvider):
    """Token provider untuk YouTube Data API v3 (OAuth 2.0 + Refresh Token)."""

    platform: str = "youtube"

    def needs_refresh(self, record: OAuthTokenModel, now: datetime) -> bool:
        """Refresh jika access_token kadaluwarsa dalam <= 5 menit."""
        expires = record.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return expires <= now + timedelta(minutes=5)

    def refresh(
        self, record: OAuthTokenModel, access_token: str, refresh_token: str | None
    ) -> RefreshResult:
        """Tukar refresh_token dengan access_token baru via Google OAuth2 endpoint."""
        if not refresh_token:
            raise TokenInvalidError("Refresh token YouTube tidak tersedia — silakan connect ulang.")
        if not settings.YOUTUBE_CLIENT_ID or not settings.YOUTUBE_CLIENT_SECRET:
            raise TokenTransientError("YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET belum dikonfigurasi.")

        try:
            resp = httpx.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": settings.YOUTUBE_CLIENT_ID,
                    "client_secret": settings.YOUTUBE_CLIENT_SECRET,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
                timeout=15.0,
            )
        except httpx.TimeoutException as e:
            raise TokenTransientError(f"Timeout saat refresh token YouTube: {e}") from e
        except httpx.RequestError as e:
            raise TokenTransientError(f"Koneksi gagal saat refresh token YouTube: {e}") from e

        try:
            data = resp.json()
        except Exception:
            data = {}

        if resp.status_code >= 500:
            raise TokenTransientError(f"Google OAuth server error ({resp.status_code}): {resp.text}")

        if resp.status_code != 200:
            err = data.get("error", "")
            desc = data.get("error_description", resp.text)
            if err in ("invalid_grant", "unauthorized_client", "invalid_client"):
                raise TokenInvalidError(f"Token YouTube tidak valid ({err}): {desc}")
            raise TokenTransientError(f"Gagal refresh token YouTube ({resp.status_code}): {desc}")

        new_access = data.get("access_token")
        if not new_access:
            raise TokenInvalidError("Response refresh Google tidak mengandung access_token.")

        expires_in = int(data.get("expires_in", 3600))
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
        new_refresh = data.get("refresh_token")  # Google umumnya tidak rotate, tetap simpan jika ada
        return RefreshResult(
            access_token=new_access,
            expires_at=expires_at,
            refresh_token=new_refresh,
        )

    def validate(self, record: OAuthTokenModel, access_token: str) -> ValidationResult:
        """Validasi access_token dengan mengambil info channel YouTube milik user."""
        try:
            resp = httpx.get(
                YOUTUBE_CHANNELS_URL,
                params={"part": "snippet", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=15.0,
            )
        except httpx.TimeoutException as e:
            raise TokenTransientError(f"Timeout validasi YouTube API: {e}") from e
        except httpx.RequestError as e:
            raise TokenTransientError(f"Koneksi gagal validasi YouTube API: {e}") from e

        if resp.status_code == 401:
            raise TokenInvalidError("Access token YouTube ditolak (401 Unauthorized).")
        if resp.status_code >= 500:
            raise TokenTransientError(f"YouTube API server error ({resp.status_code}).")
        if resp.status_code != 200:
            return ValidationResult(ok=False, detail=f"HTTP {resp.status_code}: {resp.text[:200]}")

        items = resp.json().get("items") or []
        label = items[0]["snippet"]["title"] if items and "snippet" in items[0] else record.account_id
        return ValidationResult(ok=True, account_label=label)
