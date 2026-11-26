from datetime import date

from pydantic import BaseModel, Field

from app.core.enums import BadgeType
from app.schemas.common import KSTDateTime, ORMModel


class EventBrief(ORMModel):
    id: int
    name: str
    venue_name: str
    thumbnail_image: str | None
    start_datetime: KSTDateTime
    end_datetime: KSTDateTime


class BadgeOut(ORMModel):
    id: int
    event_id: int
    badge_type: BadgeType
    badge_image: str
    acquired_at: KSTDateTime
    event: EventBrief


class ExperienceCardOut(ORMModel):
    id: int
    event: EventBrief
    event_date: date
    venue: str
    event_image: str | None
    user_image: str | None
    memo: str | None
    participation_badge: BadgeOut
    complete_badge: BadgeOut
    created_at: KSTDateTime


class ExperienceCardUpdate(BaseModel):
    memo: str | None = Field(None, max_length=500)
    user_image: str | None = Field(None, max_length=500)
