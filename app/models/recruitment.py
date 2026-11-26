from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, TimestampMixin
from app.models.event import Event
from app.models.user import User


class RecruitmentPost(Base, TimestampMixin):
    """행사별 동행 모집글. 매칭·참여자 확정 기능은 없다 (기획서 6.6)."""

    __tablename__ = "recruitment_posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(100), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    image: Mapped[str | None] = mapped_column(String(500))

    author: Mapped[User] = relationship(lazy="joined")
    event: Mapped[Event] = relationship(lazy="joined")
    comments: Mapped[list["Comment"]] = relationship(
        back_populates="recruitment", cascade="all, delete-orphan", passive_deletes=True
    )


class Comment(Base, CreatedAtMixin):
    __tablename__ = "comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    recruitment_id: Mapped[int] = mapped_column(
        ForeignKey("recruitment_posts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    content: Mapped[str] = mapped_column(String(500), nullable=False)

    author: Mapped[User] = relationship(lazy="joined")
    recruitment: Mapped[RecruitmentPost] = relationship(back_populates="comments")
