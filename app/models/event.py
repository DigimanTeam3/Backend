from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, Float, Index, Integer, String, Text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.enums import EventCategory, SeoulRegion
from app.db.base import Base, TimestampMixin, str_enum, tz_datetime


class Event(Base, TimestampMixin):
    """행사. 상태(upcoming/ongoing/ended)는 저장하지 않고 일시로 계산한다 (services/events.py)."""

    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_period", "start_datetime", "end_datetime"),
        Index("ix_events_location", "latitude", "longitude"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # 데이터 출처와 원본 식별자 (중복 수집 방지). seed / seoul_culture 등
    source: Mapped[str] = mapped_column(String(30), default="seed", nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(100), unique=True)

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[EventCategory] = mapped_column(str_enum(EventCategory), nullable=False, index=True)
    start_datetime: Mapped[datetime] = mapped_column(tz_datetime(), nullable=False)
    end_datetime: Mapped[datetime] = mapped_column(tz_datetime(), nullable=False)

    venue_name: Mapped[str] = mapped_column(String(200), nullable=False)
    address: Mapped[str | None] = mapped_column(String(300))
    region: Mapped[SeoulRegion] = mapped_column(str_enum(SeoulRegion), default=SeoulRegion.etc, nullable=False, index=True)
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    verification_radius: Mapped[int] = mapped_column(Integer, default=300, nullable=False)  # m

    is_free: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(), nullable=False)
    fee_text: Mapped[str | None] = mapped_column(String(300))  # 유료일 때 요금 안내 원문
    participation_information: Mapped[str | None] = mapped_column(Text)
    organizer: Mapped[str | None] = mapped_column(String(200))
    official_url: Mapped[str | None] = mapped_column(String(500))
    thumbnail_image: Mapped[str | None] = mapped_column(String(500))

    # 외부 API 원본 한 건을 그대로 보관 (출연자·테마·이용시간 등 칼럼에 없는 정보 포함).
    # API 응답에는 내보내지 않고 AI 미션 생성 등 서버 내부에서만 쓴다. 시드 행사는 NULL.
    source_data: Mapped[dict[str, Any] | None] = mapped_column(JSON().with_variant(JSONB(), "postgresql"))
