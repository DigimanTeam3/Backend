"""My Page and experience cards (S14-S15): `/me`, `/me/summary`, `/me/*` lists, `/experience-cards`.

Every query is scoped by the user id from the access token; no endpoint takes a user id
from the client. There is no rewards service module, so the small query helpers live
here (L10). Card models are built only by `app.services.missions.build_experience_cards`.
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, Query
from postgrest.exceptions import APIError
from supabase import Client

from app.core.emoji import normalize_avatar_emoji
from app.core.exceptions import AppError
from app.core.security import CurrentUser
from app.core.time import to_kst_iso, utcnow
from app.db.supabase import SupabaseDep
from app.schemas.base import PageResponse
from app.schemas.reward import (
    Badge,
    EventBrief,
    ExperienceCard,
    ExperienceCardUpdate,
    MyCompanionItem,
    MyParticipationItem,
    MySummary,
    UserProfile,
    UserProfileUpdate,
)
from app.services.missions import build_experience_cards, event_briefs_by_id
from app.services.storage import is_public_storage_url

router = APIRouter(tags=["rewards"])

PageQuery = Annotated[int, Query(ge=1, le=1_000_000)]
SizeQuery = Annotated[int, Query(ge=1, le=100)]
# Ids are Postgres BIGINT: out-of-range values are a 400 with the camelCase field, not a
# 500 from PostgREST (R20).
BIGINT_MAX = 2**63 - 1
CardIdPath = Annotated[int, Path(alias="cardId", ge=1, le=BIGINT_MAX)]

# Columns that are NOT NULL in the database: an explicit JSON null cannot be applied.
_USER_NOT_NULL = {"display_name": "displayName", "bio": "bio", "language": "language"}


# --- private query helpers -------------------------------------------------------------


def _page_range(page: int, size: int) -> tuple[int, int]:
    """PostgREST range bounds; the end is inclusive."""
    start = (page - 1) * size
    return start, start + size - 1


def _count(query: Any) -> int:
    # limit(1): only the exact count is needed, not every id.
    return query.limit(1).execute().count or 0


def _fetch_page(
    client: Client,
    table: str,
    filters: list[tuple[str, Any]],
    order: list[str],
    page: int,
    size: int,
) -> tuple[list[dict[str, Any]], int]:
    """One page of `table` newest first, plus the exact total (R19).

    `filters` are `(column, value)` equality pairs. PostgREST answers
    an offset past the last row with HTTP 416 (APIError PGRST103) when a count is asked
    for; that page is empty and the total comes from a second count-only query.
    """

    def build(columns: str) -> Any:
        query = client.table(table).select(columns, count="exact")
        for column, value in filters:
            query = query.eq(column, value)
        return query

    query = build("*")
    for column in order:
        query = query.order(column, desc=True)
    start, end = _page_range(page, size)
    try:
        result = query.range(start, end).execute()
    except APIError as exc:
        if exc.code != "PGRST103":
            raise
        return [], _count(build("id"))
    return result.data or [], result.count or 0


def _get_user_row(client: Client, user_id: int) -> dict[str, Any]:
    rows = client.table("users").select("*").eq("id", user_id).execute().data
    if not rows:
        # R21: a valid token whose user row is gone (e.g. after a database reset) is a 401,
        # so the frontend's ordinary 401 handling sends the user back to login.
        raise AppError(401, "UNAUTHORIZED", "The signed-in user no longer exists")
    return rows[0]


def _get_owned_card_row(client: Client, card_id: int, user_id: int) -> dict[str, Any]:
    """Fetch by id first so a foreign card is told apart from a missing one (404, then 403)."""
    rows = client.table("experience_cards").select("*").eq("id", card_id).execute().data
    if not rows:
        raise AppError(404, "CARD_NOT_FOUND", "Experience card not found")
    row = rows[0]
    if row["user_id"] != user_id:
        raise AppError(403, "FORBIDDEN", "This experience card belongs to another user")
    return row


def _events_by_id(client: Client, event_ids: list[int]) -> dict[int, EventBrief]:
    return event_briefs_by_id(client, event_ids)


def _unique(values: list[Any]) -> list[Any]:
    return list(dict.fromkeys(values))


# --- profile -------------------------------------------------------------------------------


@router.get("/me", response_model=UserProfile)
def get_me(user_id: CurrentUser, supabase: SupabaseDep) -> UserProfile:
    return UserProfile.from_row(_get_user_row(supabase, user_id))


@router.patch("/me", response_model=UserProfile)
def patch_me(body: UserProfileUpdate, user_id: CurrentUser, supabase: SupabaseDep) -> UserProfile:
    changes = body.model_dump(exclude_unset=True)
    for column, field in _USER_NOT_NULL.items():
        if column in changes and changes[column] is None:
            raise AppError(400, "VALIDATION_ERROR", f"{field}: must not be null", field=field)
    picture_url = changes.get("picture_url")
    # LINE profile pictures live off our bucket, so only the scheme is checked (R18).
    if picture_url is not None and not picture_url.startswith("https://"):
        raise AppError(
            400, "VALIDATION_ERROR", "pictureUrl: must be an https URL", field="pictureUrl"
        )
    # D18: null removes the emoji; a string must be one emoji and is stored trimmed. The
    # picture is left alone either way: clients show the emoji instead of it when both exist.
    if changes.get("avatar_emoji") is not None:
        avatar_emoji = normalize_avatar_emoji(changes["avatar_emoji"])
        if avatar_emoji is None:
            raise AppError(
                400, "VALIDATION_ERROR", "avatarEmoji: must be one emoji", field="avatarEmoji"
            )
        changes["avatar_emoji"] = avatar_emoji

    row = _get_user_row(supabase, user_id)
    # R22: an empty body writes nothing, not even updated_at; it returns the current row.
    if not changes:
        return UserProfile.from_row(row)
    changes["updated_at"] = to_kst_iso(utcnow())
    supabase.table("users").update(changes).eq("id", user_id).execute()
    return UserProfile.from_row(_get_user_row(supabase, user_id))


@router.get("/me/summary", response_model=MySummary)
def get_my_summary(user_id: CurrentUser, supabase: SupabaseDep) -> MySummary:
    def counted(table: str) -> Any:
        return supabase.table(table).select("id", count="exact").eq("user_id", user_id)

    # The existing counts run first and in their old order; the frontend names reuse them.
    participated = _count(counted("participations"))
    verified = _count(counted("participations").in_("status", ["verified", "completed"]))
    badges = _count(counted("badges"))
    cards = _count(counted("experience_cards"))
    # L8/R6: accepted seats only (the author holds seat 1A); requests are not counted.
    companions = _count(counted("companion_members"))
    return MySummary(
        participated_count=participated,
        verified_count=verified,
        badge_count=badges,
        card_count=cards,
        companion_count=companions,
        participated_event_count=participated,
        verified_event_count=verified,
        experience_card_count=cards,
        participation_badge_count=_count(counted("badges").eq("badge_type", "participation")),
        complete_badge_count=_count(counted("badges").eq("badge_type", "complete")),
        recruitment_count=_count(
            supabase.table("companion_posts").select("id", count="exact").eq("author_id", user_id)
        ),
    )


# --- /me lists -----------------------------------------------------------------------------


@router.get("/me/participations", response_model=PageResponse[MyParticipationItem])
def list_my_participations(
    user_id: CurrentUser,
    supabase: SupabaseDep,
    page: PageQuery = 1,
    size: SizeQuery = 20,
) -> PageResponse[MyParticipationItem]:
    rows, total = _fetch_page(
        supabase,
        "participations",
        [("user_id", user_id)],
        ["created_at", "id"],
        page,
        size,
    )
    events = _events_by_id(supabase, _unique([row["event_id"] for row in rows]))
    # The FK cascades on event delete, so a missing event only means a concurrent delete.
    items = [
        MyParticipationItem.from_row(row, events[row["event_id"]])
        for row in rows
        if row["event_id"] in events
    ]
    return PageResponse(items=items, page=page, size=size, total=total)


@router.get("/me/companions", response_model=PageResponse[MyCompanionItem])
def list_my_companions(
    user_id: CurrentUser,
    supabase: SupabaseDep,
    page: PageQuery = 1,
    size: SizeQuery = 20,
) -> PageResponse[MyCompanionItem]:
    memberships, total = _fetch_page(
        supabase,
        "companion_members",
        [("user_id", user_id)],
        ["joined_at", "id"],
        page,
        size,
    )
    post_ids = _unique([row["post_id"] for row in memberships])

    posts: dict[int, dict[str, Any]] = {}
    member_counts: dict[int, int] = {}
    if post_ids:
        post_rows = supabase.table("companion_posts").select("*").in_("id", post_ids).execute()
        posts = {row["id"]: row for row in post_rows.data}
        all_members = (
            supabase.table("companion_members").select("post_id").in_("post_id", post_ids).execute()
        )
        for row in all_members.data:
            member_counts[row["post_id"]] = member_counts.get(row["post_id"], 0) + 1
    events = _events_by_id(supabase, _unique([post["event_id"] for post in posts.values()]))

    # R16: the clock is read here so the schema stays free of it.
    now = utcnow()
    items: list[MyCompanionItem] = []
    for membership in memberships:
        post = posts.get(membership["post_id"])
        if post is None or post["event_id"] not in events:
            continue  # deleted concurrently (FK cascade)
        items.append(
            MyCompanionItem.from_row(
                post,
                member_count=member_counts.get(post["id"], 0),
                seat=membership["seat"],
                user_id=user_id,
                now=now,
                event=events[post["event_id"]],
            )
        )
    return PageResponse(items=items, page=page, size=size, total=total)


@router.get("/me/badges", response_model=PageResponse[Badge])
def list_my_badges(
    user_id: CurrentUser,
    supabase: SupabaseDep,
    badge_type: Annotated[Literal["participation", "complete"] | None, Query(alias="type")] = None,
    page: PageQuery = 1,
    size: SizeQuery = 20,
    # The frontend sends `badgeType` (M5); `type` wins when both are given.
    badge_type_alias: Annotated[
        Literal["participation", "complete"] | None, Query(alias="badgeType")
    ] = None,
) -> PageResponse[Badge]:
    if badge_type is None:
        badge_type = badge_type_alias
    filters: list[tuple[str, Any]] = [("user_id", user_id)]
    if badge_type is not None:
        filters.append(("badge_type", badge_type))
    rows, total = _fetch_page(supabase, "badges", filters, ["acquired_at", "id"], page, size)
    events = _events_by_id(supabase, _unique([row["event_id"] for row in rows]))
    # Never drop a badge: its event is null only after a concurrent event delete.
    items = [Badge.from_row(row, event=events.get(row["event_id"])) for row in rows]
    return PageResponse(items=items, page=page, size=size, total=total)


@router.get("/me/experience-cards", response_model=PageResponse[ExperienceCard])
def list_my_experience_cards(
    user_id: CurrentUser,
    supabase: SupabaseDep,
    page: PageQuery = 1,
    size: SizeQuery = 20,
) -> PageResponse[ExperienceCard]:
    rows, total = _fetch_page(
        supabase,
        "experience_cards",
        [("user_id", user_id)],
        ["created_at", "id"],
        page,
        size,
    )
    items = build_experience_cards(supabase, rows)
    return PageResponse(items=items, page=page, size=size, total=total)


# --- experience cards ----------------------------------------------------------------------


@router.get("/experience-cards/{cardId}", response_model=ExperienceCard)
def get_experience_card(
    card_id: CardIdPath, user_id: CurrentUser, supabase: SupabaseDep
) -> ExperienceCard:
    row = _get_owned_card_row(supabase, card_id, user_id)
    return build_experience_cards(supabase, [row])[0]


@router.patch("/experience-cards/{cardId}", response_model=ExperienceCard)
def patch_experience_card(
    card_id: CardIdPath,
    body: ExperienceCardUpdate,
    user_id: CurrentUser,
    supabase: SupabaseDep,
) -> ExperienceCard:
    changes = body.model_dump(exclude_unset=True)
    # Validation (400) comes before the existence and ownership checks (A14).
    if "memo" in changes and changes["memo"] is None:
        raise AppError(400, "VALIDATION_ERROR", "memo: must not be null", field="memo")
    user_image = changes.get("user_image")
    if user_image is not None and not is_public_storage_url(supabase, user_image):
        raise AppError(
            400, "VALIDATION_ERROR", "userImage: must be an uploaded image URL", field="userImage"
        )

    row = _get_owned_card_row(supabase, card_id, user_id)
    # R22: an empty body writes nothing, not even updated_at; it returns the current row.
    if changes:
        changes["updated_at"] = to_kst_iso(utcnow())
        (
            supabase.table("experience_cards")
            .update(changes)
            .eq("id", card_id)
            .eq("user_id", user_id)
            .execute()
        )
        row = _get_owned_card_row(supabase, card_id, user_id)
    return build_experience_cards(supabase, [row])[0]
