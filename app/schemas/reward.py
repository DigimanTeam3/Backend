"""Reward and My Page schemas: badges, experience cards, profile, summary and `/me` lists.

This is the only module that defines `Badge` and `ExperienceCard`; the participation and
mission schemas import them from here. Timestamps go out as KST ISO-8601 strings.
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AliasChoices,
    Field,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    field_validator,
)

from app.core.config import get_settings
from app.core.time import as_utc, parse_datetime, to_kst_iso
from app.schemas.base import CamelModel


def badge_image_url(value: str | None) -> str | None:
    """A stored badge image path as the client can load it.

    The reward RPCs store `/static/badges/<file>.svg`, but the frontend host proxies only the
    API prefix, and the app serves the same files under `<api_prefix>/static/`. So a
    root-relative path gets the prefix. Null, an absolute `http(s)` or protocol-relative URL,
    and a path already under the prefix pass through unchanged, as does every value when the
    prefix is empty.
    """
    # Only a root-relative path is rewritten: `https://...` does not start with `/`.
    if not value or not value.startswith("/") or value.startswith("//"):
        return value
    prefix = get_settings().api_prefix
    if not prefix or value == prefix or value.startswith(f"{prefix}/"):
        return value
    return f"{prefix}{value}"


class EventBrief(CamelModel):
    """Event summary embedded in `/me` list items (local stand-in for D2's `EventSummary`)."""

    id: int
    title: str
    title_ja: str | None
    venue_name: str
    venue_name_ja: str | None
    image_url: str | None
    start_date: str
    end_date: str

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "EventBrief":
        return cls(
            id=row["id"],
            title=row["title"],
            title_ja=row.get("title_ja"),
            venue_name=row["venue_name"],
            venue_name_ja=row.get("venue_name_ja"),
            image_url=row.get("image_url"),
            start_date=to_kst_iso(row["start_date"]),
            end_date=to_kst_iso(row["end_date"]),
        )


class Badge(CamelModel):
    id: int
    event_id: int
    badge_type: Literal["participation", "complete"]
    badge_name: str
    badge_name_ja: str
    badge_image: str | None
    acquired_at: str
    # Added for the frontend (Δ5); null only when the events row was deleted concurrently.
    event: EventBrief | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any], *, event: EventBrief | None = None) -> "Badge":
        return cls(
            id=row["id"],
            event_id=row["event_id"],
            badge_type=row["badge_type"],
            badge_name=row["badge_name"],
            badge_name_ja=row["badge_name_ja"],
            # Stored as `/static/badges/...` (no migration); served under the API prefix.
            badge_image=badge_image_url(row.get("badge_image")),
            acquired_at=to_kst_iso(row["acquired_at"]),
            event=event,
        )


# D10: a badge sticker on the card, its centre as fractions of the card box. Stickers may
# hang over the edge, hence the margin of half a card on each side.
STICKER_COORD_MIN = -0.5
STICKER_COORD_MAX = 1.5
STICKER_MAX_ITEMS = 10
STICKER_DECIMALS = 4


class StickerPlacement(CamelModel):
    """`{ type, x, y }`. The frontend's note calls the type `badgeType`; `type` wins."""

    type: Literal["participation", "complete"] = Field(
        validation_alias=AliasChoices("type", "badgeType")
    )
    x: float = Field(ge=STICKER_COORD_MIN, le=STICKER_COORD_MAX, allow_inf_nan=False)
    y: float = Field(ge=STICKER_COORD_MIN, le=STICKER_COORD_MAX, allow_inf_nan=False)

    @field_validator("x", "y", mode="before")
    @classmethod
    def _plain_number(cls, value: Any) -> Any:
        """A JSON number only: no numeric string, no boolean."""
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("must be a number")
        return value

    @field_validator("x", "y")
    @classmethod
    def _round(cls, value: float) -> float:
        return round(value, STICKER_DECIMALS)


def _check_placements(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """Report every problem at `stickerPlacements` itself, not at a nested item key."""
    try:
        placements = handler(value)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise ValueError(f"{where}: {first['msg']}" if where else first["msg"]) from None
    if placements is None:
        return None
    if len(placements) > STICKER_MAX_ITEMS:
        raise ValueError(f"at most {STICKER_MAX_ITEMS} placements")
    types = [placement.type for placement in placements]
    if len(types) != len(set(types)):
        raise ValueError("at most one placement per badge type")
    return placements


StickerPlacements = Annotated[list[StickerPlacement] | None, WrapValidator(_check_placements)]


class ExperienceCard(CamelModel):
    id: int
    event_id: int
    event_title: str | None = None
    event_title_ja: str | None = None
    event_image: str | None
    user_image: str | None
    event_date: str | None
    venue: str
    venue_ja: str | None
    memo: str
    participation_badge: Badge | None = None
    complete_badge: Badge | None = None
    created_at: str
    updated_at: str
    # Added for the frontend (Δ5); null only when the events row was deleted concurrently.
    event: EventBrief | None = None
    # D10: null when never saved; the frontend then places the stickers itself.
    sticker_placements: list[StickerPlacement] | None = None

    @classmethod
    def from_row(
        cls,
        row: dict[str, Any],
        *,
        participation_badge: Badge | None = None,
        complete_badge: Badge | None = None,
        event_title: str | None = None,
        event_title_ja: str | None = None,
        event: EventBrief | None = None,
    ) -> "ExperienceCard":
        return cls(
            id=row["id"],
            event_id=row["event_id"],
            event_title=event_title,
            event_title_ja=event_title_ja,
            event_image=row.get("event_image"),
            user_image=row.get("user_image"),
            event_date=to_kst_iso(row.get("event_date")),
            venue=row["venue"],
            venue_ja=row.get("venue_ja"),
            memo=row["memo"],
            sticker_placements=row.get("sticker_placements"),
            participation_badge=participation_badge,
            complete_badge=complete_badge,
            created_at=to_kst_iso(row["created_at"]),
            updated_at=to_kst_iso(row["updated_at"]),
            event=event,
        )


class ExperienceCardUpdate(CamelModel):
    """PATCH body. An explicit `memo: null` is rejected by the service (column is NOT NULL)."""

    memo: str | None = Field(None, max_length=500)
    user_image: str | None = None
    # A list replaces the stored one, `null` clears it, a missing key keeps it.
    sticker_placements: StickerPlacements = None


class UserProfile(CamelModel):
    id: int
    display_name: str
    picture_url: str | None
    bio: str
    language: str
    # Frontend names (Δ1), returned beside the existing keys with the same values.
    nickname: str
    profile_image: str | None
    # A plain string, so an unexpected stored value cannot turn `/me` into a 500.
    provider: str
    created_at: str
    # D18: one emoji the client shows instead of the picture when it is set. Last key.
    avatar_emoji: str | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "UserProfile":
        return cls(
            id=row["id"],
            display_name=row["display_name"],
            picture_url=row.get("picture_url"),
            bio=row["bio"],
            language=row["language"],
            nickname=row["display_name"],
            profile_image=row.get("picture_url"),
            provider=row["provider"],
            created_at=to_kst_iso(row["created_at"]),
            avatar_emoji=row.get("avatar_emoji") or None,
        )


class UserProfileUpdate(CamelModel):
    """PATCH body. Explicit nulls on NOT NULL columns are rejected by the service."""

    display_name: str | None = Field(None, min_length=1, max_length=50)
    bio: str | None = Field(None, max_length=300)
    picture_url: str | None = None
    language: Literal["ja", "ko"] | None = None
    # One emoji, or `null` to remove it; a missing key keeps it. Checked by the route.
    avatar_emoji: str | None = None


class MySummary(CamelModel):
    participated_count: int
    verified_count: int
    badge_count: int
    card_count: int
    companion_count: int
    # Frontend names (Δ2). The first three repeat the counts above.
    participated_event_count: int
    verified_event_count: int
    experience_card_count: int
    participation_badge_count: int
    complete_badge_count: int
    # Posts the user authored; companion_count counts memberships instead.
    recruitment_count: int


class MyParticipationRecord(CamelModel):
    """The participations row nested as `participation` in a `/me/participations` item (Δ3)."""

    id: int
    event_id: int
    user_id: int
    status: Literal["joined", "verified", "completed"]
    verification_method: str | None
    verified_at: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "MyParticipationRecord":
        return cls(
            id=row["id"],
            event_id=row["event_id"],
            user_id=row["user_id"],
            status=row["status"],
            verification_method=row.get("verification_method"),
            verified_at=to_kst_iso(row.get("verified_at")),
            created_at=to_kst_iso(row["created_at"]),
        )


class MyParticipationItem(CamelModel):
    id: int
    event_id: int
    status: Literal["joined", "verified", "completed"]
    verified_at: str | None
    created_at: str
    event: EventBrief
    # The frontend destructures `{participation, event}` (Δ3); the flat keys stay beside it.
    participation: MyParticipationRecord

    @classmethod
    def from_row(cls, row: dict[str, Any], event: EventBrief) -> "MyParticipationItem":
        return cls(
            id=row["id"],
            event_id=row["event_id"],
            status=row["status"],
            verified_at=to_kst_iso(row.get("verified_at")),
            created_at=to_kst_iso(row["created_at"]),
            event=event,
            participation=MyParticipationRecord.from_row(row),
        )


class MyCompanionItem(CamelModel):
    id: int  # companion post id
    event_id: int
    intro: str
    meet_at: str
    capacity: int
    member_count: int
    status: Literal["OPEN", "FULL", "CLOSED"]
    seat: str
    is_author: bool
    event: EventBrief
    # Frontend name (Δ4), always equal to is_author.
    is_mine: bool

    @classmethod
    def from_row(
        cls,
        post_row: dict[str, Any],
        *,
        member_count: int,
        seat: str,
        user_id: int,
        now: datetime,
        event: EventBrief,
    ) -> "MyCompanionItem":
        meet_at = post_row["meet_at"]
        meet_dt = parse_datetime(meet_at) if isinstance(meet_at, str) else meet_at
        capacity = post_row["capacity"]
        # Same rule as D5 (SPEC S:150): a past meeting time closes the post before
        # the seat count is looked at. `now` is passed in so the schema reads no clock.
        if as_utc(meet_dt) <= as_utc(now):
            status = "CLOSED"
        elif member_count >= capacity:
            status = "FULL"
        else:
            status = "OPEN"
        return cls(
            id=post_row["id"],
            event_id=post_row["event_id"],
            intro=post_row["intro"],
            meet_at=to_kst_iso(meet_dt),
            capacity=capacity,
            member_count=member_count,
            status=status,
            seat=seat,
            is_author=post_row["author_id"] == user_id,
            event=event,
            is_mine=post_row["author_id"] == user_id,
        )
