"""Request and sourced answer for the selected-event helper."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from app.schemas.base import CamelModel

EventFact = Literal["date", "hours", "venue", "fee", "officialUrl", "reservation"]


class EventHelperRequest(CamelModel):
    event_id: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class EventCitation(CamelModel):
    field: EventFact
    value: str


class EventHelperResponse(CamelModel):
    event_id: int
    answer: str
    citations: list[EventCitation]
    not_in_source: bool
