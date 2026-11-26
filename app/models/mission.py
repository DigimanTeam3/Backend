from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, UniqueConstraint, func, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.enums import MissionDifficulty, MissionVerificationMethod, SubmissionStatus
from app.db.base import Base, CreatedAtMixin, str_enum, tz_datetime


class Mission(Base, CreatedAtMixin):
    __tablename__ = "missions"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    difficulty: Mapped[MissionDifficulty] = mapped_column(
        str_enum(MissionDifficulty), default=MissionDifficulty.easy, nullable=False
    )
    verification_method: Mapped[MissionVerificationMethod] = mapped_column(
        str_enum(MissionVerificationMethod), nullable=False
    )
    required: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(), nullable=False)
    # AI 미션 후보는 운영자 승인 전까지 False (기획서 6.10). 직접 등록한 미션은 True.
    is_published: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class MissionSubmission(Base):
    __tablename__ = "mission_submissions"
    __table_args__ = (UniqueConstraint("mission_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    mission_id: Mapped[int] = mapped_column(ForeignKey("missions.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    submission_type: Mapped[MissionVerificationMethod] = mapped_column(
        str_enum(MissionVerificationMethod), nullable=False
    )
    # 기획서 7.7의 submission_data를 MVP 유형(사진·텍스트)에 맞게 두 칼럼으로 나눔
    text: Mapped[str | None] = mapped_column(Text)
    image: Mapped[str | None] = mapped_column(String(500))
    # MVP는 운영자 검수 없이 제출 즉시 approved
    verification_status: Mapped[SubmissionStatus] = mapped_column(
        str_enum(SubmissionStatus), default=SubmissionStatus.approved, nullable=False
    )
    submitted_at: Mapped[datetime] = mapped_column(tz_datetime(), server_default=func.now(), nullable=False)

    mission: Mapped[Mission] = relationship(lazy="joined")
