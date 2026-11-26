from datetime import datetime

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.enums import ParticipationStatus, ParticipationVerificationMethod
from app.db.base import Base, CreatedAtMixin, str_enum, tz_datetime
from app.models.event import Event


class Participation(Base, CreatedAtMixin):
    """행사 참여 + 위치 인증 결과 (기획서 7.5: 별도 Verification 테이블 없이 통합).

    위치 좌표는 판정에만 쓰고 저장하지 않는다 (기획서 8.9).
    """

    __tablename__ = "participations"
    __table_args__ = (UniqueConstraint("user_id", "event_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    status: Mapped[ParticipationStatus] = mapped_column(
        str_enum(ParticipationStatus), default=ParticipationStatus.joined, nullable=False
    )
    verification_method: Mapped[ParticipationVerificationMethod | None] = mapped_column(
        str_enum(ParticipationVerificationMethod)
    )
    verified_at: Mapped[datetime | None] = mapped_column(tz_datetime())

    event: Mapped[Event] = relationship(lazy="joined")
