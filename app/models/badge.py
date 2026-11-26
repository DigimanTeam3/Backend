from datetime import date, datetime

from sqlalchemy import Date, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.enums import BadgeType
from app.db.base import Base, CreatedAtMixin, str_enum, tz_datetime
from app.models.event import Event


class Badge(Base):
    __tablename__ = "badges"
    # 같은 행사에 참여 뱃지·완료 뱃지가 각각 1개씩 (기획서 7.8)
    __table_args__ = (UniqueConstraint("user_id", "event_id", "badge_type"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    badge_type: Mapped[BadgeType] = mapped_column(str_enum(BadgeType), nullable=False)
    badge_image: Mapped[str] = mapped_column(String(500), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(tz_datetime(), server_default=func.now(), nullable=False)

    event: Mapped[Event] = relationship(lazy="joined")


class ExperienceCard(Base, CreatedAtMixin):
    """참여 인증 + 필수 미션 완료 시 서버가 자동 생성 (기획서 7.9)."""

    __tablename__ = "experience_cards"
    __table_args__ = (UniqueConstraint("user_id", "event_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    participation_badge_id: Mapped[int] = mapped_column(ForeignKey("badges.id"), nullable=False)
    complete_badge_id: Mapped[int] = mapped_column(ForeignKey("badges.id"), nullable=False)
    event_image: Mapped[str | None] = mapped_column(String(500))
    user_image: Mapped[str | None] = mapped_column(String(500))
    event_date: Mapped[date] = mapped_column(Date, nullable=False)  # 실제 참여(인증)한 날짜, KST
    venue: Mapped[str] = mapped_column(String(200), nullable=False)
    memo: Mapped[str | None] = mapped_column(Text)

    event: Mapped[Event] = relationship(lazy="joined")
    participation_badge: Mapped[Badge] = relationship(foreign_keys=[participation_badge_id], lazy="joined")
    complete_badge: Mapped[Badge] = relationship(foreign_keys=[complete_badge_id], lazy="joined")
