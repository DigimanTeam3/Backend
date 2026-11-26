from pydantic import BaseModel

from app.core.enums import EventCategory, EventStatus, SeoulRegion
from app.schemas.common import KSTDateTime
from app.schemas.participation import ParticipationOut


class EventSummary(BaseModel):
    """목록·지도용."""

    id: int
    name: str
    category: EventCategory
    thumbnail_image: str | None
    start_datetime: KSTDateTime
    end_datetime: KSTDateTime
    venue_name: str
    region: SeoulRegion
    latitude: float
    longitude: float
    is_free: bool
    fee_text: str | None
    status: EventStatus
    is_verifiable_now: bool  # 지금 위치 인증 가능한 기간인지
    recruitment_count: int  # > 0 이면 "모집 중" 표시
    distance_m: float | None = None  # 요청에 lat/lng를 보냈을 때만


class EventDetail(EventSummary):
    description: str | None
    address: str | None
    verification_radius: int
    participation_information: str | None
    organizer: str | None
    official_url: str | None
    mission_count: int
    my_participation: ParticipationOut | None  # 로그인했을 때만


class EventMapResponse(BaseModel):
    items: list[EventSummary]
