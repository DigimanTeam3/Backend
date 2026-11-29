"""Event favorite wire schema (D13): the answer of `POST|DELETE /api/events/{eventId}/favorite`."""

from app.schemas.base import CamelModel


class FavoriteState(CamelModel):
    """Whether the caller has a heart on the event after the write."""

    event_id: int
    is_favorite: bool
