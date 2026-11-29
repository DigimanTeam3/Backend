"""Event wire schemas (`/api/events`, `/api/events/map`, `/api/events/{eventId}`).

snake_case in Python, camelCase on the wire (`CamelModel`). Times are KST ISO-8601
strings (`2026-11-26T10:00:00+09:00`) produced by `app.core.time.to_kst_iso`.
"""

from typing import Literal

from app.schemas.base import CamelModel

ParticipationStatus = Literal["joined", "verified", "completed"]


class _EventCard(CamelModel):
    """The card keys every event response starts with, in wire order."""

    id: int
    title: str
    title_ja: str | None = None
    category: str
    start_date: str
    end_date: str
    venue_name: str
    venue_name_ja: str | None = None
    lat: float | None = None
    lng: float | None = None
    image_url: str | None = None
    is_free: bool
    companion_count: int = 0


# Origin keys come after the keys each response already had, so no existing key moves.
# `source` is the stored feed name (`seed`, `seoul_culture`, `seoul_reservation`,
# `popup_map_kr`, `kto_tour`, `curated`, `manual`); `raw_category` is the feed's own class
# (pop-ups: `팝업/뷰티` and so on), null when the row has none.


class EventSummary(_EventCard):
    """One event card (S04 map, and the event inside concierge results)."""

    source: str | None = None
    raw_category: str | None = None


class EventListItem(_EventCard):
    """Item of `GET /api/events`: distance in meters when `lat`+`lng` were given, else null."""

    distance: int | None = None
    source: str | None = None
    raw_category: str | None = None
    # D13: the caller has a heart on this event; false when not signed in. Last, so no key moves.
    is_favorite: bool = False


class EventDetail(_EventCard):
    """`GET /api/events/{eventId}` (S05)."""

    address: str
    address_ja: str | None = None
    hours: str | None = None
    hours_ja: str | None = None
    fee: str | None = None
    fee_ja: str | None = None
    reservation_required: bool
    how_to_join: str | None = None
    how_to_join_ja: str | None = None
    description: str
    description_ja: str | None = None
    verification_radius: int
    mission_count: int = 0
    my_participation_status: ParticipationStatus | None = None
    source: str | None = None
    raw_category: str | None = None
    official_url: str | None = None
    organizer: str | None = None
    # D13: the caller has a heart on this event; false when not signed in.
    is_favorite: bool = False


class EventMapResponse(CamelModel):
    """`GET /api/events/map`: every ongoing/upcoming event with coordinates."""

    items: list[EventSummary]
