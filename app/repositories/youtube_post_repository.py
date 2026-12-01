"""Repository for YouTube Shorts post tracking."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.youtube_post_model import YouTubePostModel


class YouTubePostRepository:
    """Data access layer untuk tabel youtube_posts."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def create(self, post: YouTubePostModel) -> YouTubePostModel:
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)
        return post

    def save(self, post: YouTubePostModel) -> YouTubePostModel:
        self.db.add(post)
        self.db.commit()
        self.db.refresh(post)
        return post

    def get(self, post_id: int) -> YouTubePostModel | None:
        return self.db.get(YouTubePostModel, post_id)

    def get_latest_published(self, clip_id: int) -> YouTubePostModel | None:
        stmt = (
            select(YouTubePostModel)
            .where(
                YouTubePostModel.clip_id == clip_id,
                YouTubePostModel.status == "published",
            )
            .order_by(YouTubePostModel.id.desc())
            .limit(1)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def list_by_clip(self, clip_id: int) -> list[YouTubePostModel]:
        stmt = (
            select(YouTubePostModel)
            .where(YouTubePostModel.clip_id == clip_id)
            .order_by(YouTubePostModel.id.desc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def mark_stale_failed(self) -> int:
        """Tandai post yang masih queued/uploading saat server restart sebagai failed."""
        stmt = select(YouTubePostModel).where(
            YouTubePostModel.status.in_(["queued", "uploading"])
        )
        stale = list(self.db.execute(stmt).scalars().all())
        for post in stale:
            post.status = "failed"
            post.error_message = "Upload terhenti karena server restart."
        if stale:
            self.db.commit()
        return len(stale)
