"""Wire schemas for the AI concierge (S16), 予約券 saved conditions (S17) and notifications (S18).

snake_case in Python, camelCase on the wire (`CamelModel`). The last section holds the
internal shapes the LLM is asked to fill: they are untrusted input, so their types are
lenient on purpose and `app/services/concierge.py` validates and normalises every value.
"""

from datetime import date
from typing import Annotated, Literal

from pydantic import (
    AliasChoices,
    Field,
    StringConstraints,
    ValidationInfo,
    computed_field,
    field_validator,
)

from app.core.mapping import EventArea, EventCategory
from app.schemas.base import CamelModel
from app.schemas.event import EventSummary
from app.schemas.reward import EventBrief

ChatRole = Literal["user", "assistant"]
Companion = Literal["alone", "together"]
ConciergeState = Literal["clarifying", "speaking", "not_found"]
# The frontend's names for the state and for "together" (S16 `ConciergeReply`).
ConciergeKind = Literal["answer", "clarify", "notFound"]
FrontendCompanion = Literal["alone", "group"]

_KIND_BY_STATE: dict[str, ConciergeKind] = {
    "speaking": "answer",
    "clarifying": "clarify",
    "not_found": "notFound",
}
_FRONTEND_COMPANION: dict[str, FrontendCompanion] = {"alone": "alone", "together": "group"}

MAX_TEXT_LENGTH = 500
MAX_TURN_LENGTH = 2000
MAX_HISTORY_TURNS = 20
MAX_LABEL_LENGTH = 120
MAX_SAVED_KEYWORDS = 10
MAX_SAVED_KEYWORD_LENGTH = 50

SavedKeyword = Annotated[str, StringConstraints(min_length=1, max_length=MAX_SAVED_KEYWORD_LENGTH)]


# --------------------------------------------------------------------------
# S16 concierge
# --------------------------------------------------------------------------


class ChatTurn(CamelModel):
    """One history turn. The frontend sends `text`; it is accepted in place of `content`."""

    role: ChatRole
    # `content` is tried first, so it wins when both are given, and a turn with neither
    # still reports `content` as missing.
    content: str = Field(
        min_length=1,
        max_length=MAX_TURN_LENGTH,
        validation_alias=AliasChoices("content", "text"),
    )


class ConciergeMessageRequest(CamelModel):
    """`POST /api/concierge/messages` body. `text` is stored stripped."""

    text: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)
    history: list[ChatTurn] = Field(default_factory=list, max_length=MAX_HISTORY_TURNS)

    @field_validator("text")
    @classmethod
    def _text_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("text must not be blank")
        return stripped


class ConciergeFilters(CamelModel):
    """Search conditions the reply was grounded on; all six keys are always serialised."""

    date_from: str | None = None  # YYYY-MM-DD
    date_to: str | None = None  # YYYY-MM-DD
    area: EventArea | None = None
    category: EventCategory | None = None
    companion: Companion | None = None
    keywords: list[str] = Field(default_factory=list)


class ConciergeEvent(CamelModel):
    event: EventSummary
    reason_ja: str


class ConciergeRecommendation(CamelModel):
    event: EventSummary
    reason: str


class ConciergeConditions(CamelModel):
    """`filters` under the frontend's name, with `together` shown as `group`."""

    date_from: str | None
    date_to: str | None
    area: EventArea | None
    category: EventCategory | None
    companion: FrontendCompanion | None
    keywords: list[str]


class ConciergeMessageResponse(CamelModel):
    """The five backend keys, then the frontend's names for the same data.

    The frontend keys are computed from the backend ones, so no construction site can omit
    them or let them disagree; computed fields serialise after the declared ones.
    """

    state: ConciergeState
    reply: str
    filters: ConciergeFilters
    events: list[ConciergeEvent]
    suggest_ticket: bool

    @computed_field  # type: ignore[prop-decorator]
    @property
    def kind(self) -> ConciergeKind:
        return _KIND_BY_STATE[self.state]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def recommendations(self) -> list[ConciergeRecommendation]:
        return [
            ConciergeRecommendation(event=item.event, reason=item.reason_ja) for item in self.events
        ]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def suggestions(self) -> list[str]:
        # The backend has no follow-up suggestions to offer.
        return []

    @computed_field  # type: ignore[prop-decorator]
    @property
    def conditions(self) -> ConciergeConditions:
        filters = self.filters
        companion = None if filters.companion is None else _FRONTEND_COMPANION[filters.companion]
        return ConciergeConditions(
            date_from=filters.date_from,
            date_to=filters.date_to,
            area=filters.area,
            category=filters.category,
            companion=companion,
            keywords=list(filters.keywords),
        )


class TranscribeResponse(CamelModel):
    text: str


MAX_SPEECH_TEXT_LENGTH = 600


class ConciergeSpeechRequest(CamelModel):
    """`POST /api/concierge/speech` body. `text` is read aloud stripped."""

    text: str = Field(min_length=1, max_length=MAX_SPEECH_TEXT_LENGTH)

    @field_validator("text", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        """Stripped before the length check, so 600 characters plus spaces is accepted."""
        return value.strip() if isinstance(value, str) else value


# --------------------------------------------------------------------------
# S17 saved conditions, S18 notifications
# --------------------------------------------------------------------------


class SavedConditionCreate(CamelModel):
    """`POST /api/saved-conditions` body; every field is optional and `{}` is valid."""

    label_ja: str | None = Field(default=None, max_length=MAX_LABEL_LENGTH)
    date_from: date | None = None
    date_to: date | None = None
    area: EventArea | None = None
    category: EventCategory | None = None
    companion: Companion | None = None
    keywords: list[SavedKeyword] | None = Field(default=None, max_length=MAX_SAVED_KEYWORDS)
    notify_line: bool = True

    @field_validator("date_to")
    @classmethod
    def _date_range_ordered(cls, value: date | None, info: ValidationInfo) -> date | None:
        # Declared after date_from, so a valid date_from is already in `info.data`.
        date_from = info.data.get("date_from")
        if value is not None and date_from is not None and date_from > value:
            raise ValueError("dateTo must not be before dateFrom")
        return value


class SavedCondition(CamelModel):
    id: int
    label_ja: str
    date_from: date | None = None
    date_to: date | None = None
    area: str | None = None
    category: str | None = None
    companion: str | None = None
    keywords: list[str]
    notify_line: bool
    created_at: str
    # Frontend ticket keys (S17 `Ticket`), built from the stored row and a notifications lookup.
    condition: str
    labels: list[str]
    matched: bool


class SavedConditionListResponse(CamelModel):
    items: list[SavedCondition]


class Notification(CamelModel):
    id: int
    event_id: int
    condition_id: int | None = None
    channel: str
    message_ja: str
    sent_at: str
    # Frontend keys (S18 `EventNotification`): the joined event and the condition's label.
    event: EventBrief | None
    condition: str | None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def created_at(self) -> str:
        return self.sent_at


class NotificationListResponse(CamelModel):
    items: list[Notification]


# --------------------------------------------------------------------------
# Internal, untrusted LLM outputs
# --------------------------------------------------------------------------


class ExtractedConditions(CamelModel):
    date_from: str | None = None
    date_to: str | None = None
    area: str | None = None
    category: str | None = None
    companion: str | None = None
    keywords: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    clarifying_question_ja: str | None = None


class RecommendationItem(CamelModel):
    event_id: int
    reason_ja: str


class RecommendationDraft(CamelModel):
    reply: str
    items: list[RecommendationItem] = Field(default_factory=list)
