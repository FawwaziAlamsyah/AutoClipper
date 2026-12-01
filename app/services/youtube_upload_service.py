"""Service untuk upload & publish klip ke YouTube Shorts via YouTube Data API v3 (Resumable Upload)."""

from datetime import UTC, datetime
import logging
import threading
import uuid
from pathlib import Path
from typing import Literal

import httpx
from sqlalchemy.orm import Session

from app.core.config.settings import settings
from app.core.exceptions.base import ValidationException
from app.db.session import SessionLocal
from app.models.youtube_post_model import YouTubePostModel
from app.repositories.clip_repository import ClipRepository
from app.repositories.youtube_post_repository import YouTubePostRepository
from app.services.ffmpeg_service import FFmpegService
from app.services.instagram_video_prep_service import InstagramVideoPrepService
from app.services.youtube_auth_service import YouTubeAuthService

logger = logging.getLogger(__name__)

YOUTUBE_RESUMABLE_UPLOAD_URL = (
    "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
)
_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB (kelipatan 256 KB sesuai syarat Google Resumable Upload)
_VALID_PRIVACY = ("public", "unlisted", "private")

# Progress upload aktif — in-memory untuk polling frontend
_YOUTUBE_PUBLISHES: dict[str, dict] = {}


class YouTubeUploadService:
    """Mengelola validasi YouTube Shorts, resumable upload, dan tracking status publish."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.clip_repo = ClipRepository(db)
        self.post_repo = YouTubePostRepository(db)
        self.auth_service = YouTubeAuthService(db)
        self.ffmpeg = FFmpegService()
        self.video_prep = InstagramVideoPrepService(self.ffmpeg)

    def start_publish(
        self,
        clip_id: int,
        title: str | None = None,
        description: str = "",
        tags: list[str] | None = None,
        privacy_status: Literal["public", "unlisted", "private"] | None = None,
        category_id: str | None = None,
        fit_mode: Literal["pad", "blur", "off"] | None = None,
    ) -> str:
        """Validasi awal & mulai upload YouTube Shorts di background thread. Return local_id."""
        clip = self.clip_repo.get(clip_id)
        if clip is None:
            raise ValidationException(f"Clip {clip_id} tidak ditemukan.")

        video_path = Path(clip.edited_file_path or clip.file_path)
        if not video_path.exists():
            raise ValidationException(f"File clip tidak ditemukan di disk: {video_path}")

        # Pastikan akun YouTube terhubung dan token valid sebelum launch background thread
        self.auth_service.get_valid_access_token()

        # Validasi durasi Shorts (<= 180 detik)
        duration = self._probe_duration(video_path, fallback=max(0.0, clip.end_time - clip.start_time))
        if duration > settings.YOUTUBE_MAX_SHORT_SECONDS:
            raise ValidationException(
                f"Durasi video {duration:.1f}s melebihi batas YouTube Shorts ({int(settings.YOUTUBE_MAX_SHORT_SECONDS)}s / 3 menit)."
            )

        clean_privacy = (privacy_status or settings.YOUTUBE_DEFAULT_PRIVACY or "private").lower()
        if clean_privacy not in _VALID_PRIVACY:
            clean_privacy = "private"

        clean_title = self._normalize_title(title, clip_id)
        clean_desc = self._normalize_description(description, clean_title)
        clean_tags = [t.strip() for t in (tags or ["Shorts"]) if t and t.strip()][:30]
        clean_category = (category_id or settings.YOUTUBE_DEFAULT_CATEGORY_ID or "22").strip()

        post = self.post_repo.create(
            YouTubePostModel(
                clip_id=clip_id,
                title=clean_title,
                description=clean_desc,
                privacy_status=clean_privacy,
                status="queued",
            )
        )

        local_id = str(uuid.uuid4())
        _YOUTUBE_PUBLISHES[local_id] = {
            "status": "uploading",
            "progress": 5,
            "post_id": post.id,
            "video_id": None,
            "youtube_url": None,
            "error": None,
        }

        thread = threading.Thread(
            target=self._run_publish_job,
            args=(
                local_id,
                post.id,
                clip_id,
                clean_title,
                clean_desc,
                clean_tags,
                clean_privacy,
                clean_category,
                fit_mode or "off",
            ),
            daemon=True,
        )
        thread.start()
        return local_id

    def _run_publish_job(
        self,
        local_id: str,
        post_id: int,
        clip_id: int,
        title: str,
        description: str,
        tags: list[str],
        privacy_status: str,
        category_id: str,
        fit_mode: str,
    ) -> None:
        db = SessionLocal()
        prepared = None
        try:
            clip_repo = ClipRepository(db)
            post_repo = YouTubePostRepository(db)
            auth_service = YouTubeAuthService(db)

            clip = clip_repo.get(clip_id)
            post = post_repo.get(post_id)
            if clip is None or post is None:
                raise ValidationException("Clip atau record YouTube post tidak ditemukan.")

            post.status = "uploading"
            post_repo.save(post)

            src_path = Path(clip.edited_file_path or clip.file_path)
            upload_path = src_path
            if fit_mode in ("pad", "blur"):
                _YOUTUBE_PUBLISHES[local_id]["progress"] = 10
                prepared = self.video_prep.prepare(src_path, fit_mode=fit_mode)
                upload_path = prepared.path

            access_token = auth_service.get_valid_access_token()
            _YOUTUBE_PUBLISHES[local_id]["progress"] = 15

            upload_url = self._init_resumable_session(
                access_token=access_token,
                video_size=upload_path.stat().st_size,
                title=title,
                description=description,
                tags=tags,
                privacy_status=privacy_status,
                category_id=category_id,
            )

            video_id = self._upload_chunks(local_id, upload_url, upload_path)
            youtube_url = f"https://youtube.com/shorts/{video_id}"

            post.status = "published"
            post.video_id = video_id
            post.youtube_url = youtube_url
            post.published_at = datetime.now(UTC)
            post.error_message = None
            post_repo.save(post)

            clip.youtube_published = True
            clip_repo.save(clip)

            _YOUTUBE_PUBLISHES[local_id].update(
                {
                    "status": "published",
                    "progress": 100,
                    "video_id": video_id,
                    "youtube_url": youtube_url,
                }
            )
            logger.info("YouTube Shorts publish sukses: clip=%d video_id=%s", clip_id, video_id)
        except Exception as e:
            logger.exception("YouTube Shorts publish gagal untuk clip %d: %s", clip_id, e)
            try:
                post = YouTubePostRepository(db).get(post_id)
                if post:
                    post.status = "failed"
                    post.error_message = str(e)
                    YouTubePostRepository(db).save(post)
            except Exception:
                pass
            _YOUTUBE_PUBLISHES[local_id].update({"status": "failed", "error": str(e)})
        finally:
            self.video_prep.cleanup(prepared)
            db.close()

    def _init_resumable_session(
        self,
        access_token: str,
        video_size: int,
        title: str,
        description: str,
        tags: list[str],
        privacy_status: str,
        category_id: str,
    ) -> str:
        """Inisiasi sesi Resumable Upload ke YouTube Data API v3 dan ambil URL upload."""
        payload = {
            "snippet": {
                "title": title,
                "description": description,
                "tags": tags,
                "categoryId": category_id,
            },
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": False,
            },
        }
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(video_size),
            "X-Upload-Content-Type": "video/mp4",
        }
        resp = httpx.post(
            YOUTUBE_RESUMABLE_UPLOAD_URL,
            json=payload,
            headers=headers,
            timeout=30.0,
        )
        if resp.status_code not in (200, 201):
            raise ValidationException(
                f"Gagal inisiasi upload YouTube ({resp.status_code}): {resp.text}"
            )
        location = resp.headers.get("Location") or resp.headers.get("location")
        if not location:
            raise ValidationException("YouTube tidak mengembalikan header Location untuk resumable upload.")
        return location

    def _upload_chunks(self, local_id: str, upload_url: str, video_path: Path) -> str:
        """Kirim file video per chunk ke session URI resumable upload YouTube."""
        total_size = video_path.stat().st_size
        if total_size == 0:
            raise ValidationException("File video kosong (0 bytes).")

        offset = 0
        with open(video_path, "rb") as f:
            while offset < total_size:
                chunk = f.read(_CHUNK_SIZE)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                headers = {
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{total_size}",
                    "Content-Type": "video/mp4",
                }
                resp = httpx.put(
                    upload_url,
                    content=chunk,
                    headers=headers,
                    timeout=300.0,
                )
                offset += len(chunk)
                pct = 15 + int((offset / total_size) * 80)
                _YOUTUBE_PUBLISHES[local_id]["progress"] = min(95, pct)

                if resp.status_code in (200, 201):
                    data = resp.json()
                    video_id = data.get("id")
                    if not video_id:
                        raise ValidationException(f"Response selesai YouTube tanpa video id: {resp.text}")
                    return video_id
                if resp.status_code == 308:
                    continue
                raise ValidationException(
                    f"Gagal upload chunk YouTube ({resp.status_code}): {resp.text}"
                )

        raise ValidationException("Upload selesai namun tidak menerima video ID dari YouTube.")

    def _probe_duration(self, video_path: Path, fallback: float = 0.0) -> float:
        try:
            meta = self.ffmpeg.extract_metadata(str(video_path))
            dur = meta.get("duration_seconds") or meta.get("duration")
            if dur:
                return float(dur)
        except Exception:
            pass
        return fallback

    @staticmethod
    def _normalize_title(title: str | None, clip_id: int) -> str:
        raw = (title or f"Clip #{clip_id} #Shorts").strip()
        if "#shorts" not in raw.lower() and len(raw) <= 92:
            raw = f"{raw} #Shorts"
        return raw[:100]

    @staticmethod
    def _normalize_description(description: str | None, title: str) -> str:
        desc = (description or "").strip()
        if "#shorts" not in desc.lower() and "#shorts" not in title.lower():
            desc = f"{desc}\n\n#Shorts".strip()
        return desc[:5000]

    @staticmethod
    def get_publish_progress(local_id: str) -> dict:
        entry = _YOUTUBE_PUBLISHES.get(local_id)
        if entry is None:
            return {"status": "unknown", "progress": 0, "error": "Upload ID tidak ditemukan."}
        return entry

    def mark_stale_failed(self) -> int:
        return self.post_repo.mark_stale_failed()
