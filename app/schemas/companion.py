"""Companion (S06-S08) request and response models.

Field names are snake_case here and camelCase on the wire (see `CamelModel`).
The business rules (status, seats, contact-info check) live in `app/services/companions.py`.
"""

from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator

from app.schemas.base import CamelModel, PageResponse

# OPEN: seats left / FULL: every seat taken / CLOSED: the meeting time has passed.
CompanionStatus = Literal["OPEN", "FULL", "CLOSED"]

CompanionRequestStatus = Literal["PENDING", "ACCEPTED", "REJECTED"]

# Query filter for the list: only OPEN posts (default) or all of them.
CompanionListFilter = Literal["OPEN", "ALL"]

INTRO_MAX_LENGTH = 60


# --- Request -------------------------------------------------------------------------------


class CompanionPostCreate(CamelModel):
    """Body of `POST /events/{eventId}/companions`.

    A failure here is a 400 `VALIDATION_ERROR` whose `field` is the camelCase name.
    The contact-info check (400 `CONTACT_INFO_NOT_ALLOWED`) and the `meetAt` time
    window need the event, so the service does them.
    """

    meet_at: datetime
    capacity: int = Field(ge=2, le=4)
    intro: str

    @field_validator("intro")
    @classmethod
    def check_intro(cls, value: str) -> str:
        """One line of 1-60 characters (code points) after stripping surrounding whitespace."""
        value = value.strip()
        if not value:
            raise ValueError("intro must not be empty")
        if len(value) > INTRO_MAX_LENGTH:
            raise ValueError(f"intro must be at most {INTRO_MAX_LENGTH} characters")
        if len(value.splitlines()) > 1:
            raise ValueError("intro must be a single line")
        return value

    @field_validator("meet_at", mode="before")
    @classmethod
    def require_iso_datetime_string(cls, value: object) -> object:
        """Only an ISO-8601 date-time string such as `2026-11-28T18:00:00+09:00`.

        Without this, pydantic would also take a bare date or a unix number.
        """
        if not isinstance(value, str) or "T" not in value:
            raise ValueError("meetAt must be an ISO-8601 date-time string")
        return value


# --- Response ------------------------------------------------------------------------------


class UserSummary(CamelModel):
    """Only a display name is shared between users (`nickname` = `users.display_name`)."""

    # D18. The docstring above is the schema description in the OpenAPI document and is kept
    # as it was. `bio` is filled only in the post detail, which needs a sign-in; it is null
    # everywhere else. `avatar_emoji`, when set, is shown instead of the picture.
    id: int
    nickname: str
    picture_url: str | None = None
    avatar_emoji: str | None = None
    bio: str | None = None


class EventSummary(CamelModel):
    """Event fields the companion screens need.

    Local minimal copy: D2-Events owns the real `EventSummary` in `app/schemas/event.py`.
    Deduplicate (import D2's model) after both branches are merged.
    """

    id: int
    title: str
    title_ja: str | None
    venue_name: str
    venue_name_ja: str | None
    image_url: str | None
    start_date: str
    end_date: str


class CompanionMember(CamelModel):
    """A seat on the ticket: the author is `1A`, accepted people follow (`1B`..`1D`)."""

    user: UserSummary
    seat: str
    joined_at: str
    is_me: bool


class CompanionMyRequest(CamelModel):
    """The caller's own request on someone else's post."""

    id: int
    status: CompanionRequestStatus
    created_at: str


class CompanionRequestItem(CamelModel):
    """A request on the caller's own post (shown to the author only)."""

    id: int
    user: UserSummary
    status: CompanionRequestStatus
    created_at: str


class CompanionPostSummary(CamelModel):
    """One card in the list."""

    id: int
    event_id: int
    author: UserSummary
    intro: str
    meet_at: str
    capacity: int
    member_count: int
    status: CompanionStatus
    is_mine: bool
    my_request_status: CompanionRequestStatus | None
    created_at: str


class CompanionPostDetail(CompanionPostSummary):
    """The detail screen; every write endpoint also answers with this."""

    event: EventSummary
    members: list[CompanionMember]
    my_request: CompanionMyRequest | None
    requests: list[CompanionRequestItem]


class CompanionPostList(PageResponse[CompanionPostSummary]):
    """`{ event, items, page, size, total }`."""

    event: EventSummary
