"""Companion posts (S06-S08): list, create, request, cancel, accept, reject.

Read this file top to bottom:
1. the rules (seats, status, contact info),
2. small database helpers,
3. builders that turn rows into response models,
4. one public function per endpoint.

Only plain PostgREST calls are used (`select("*")` with `eq`/`in_`, `insert`, `update`,
`delete`, and one `rpc`). Sorting, filtering by the derived status and pagination are done
in Python. Accepting a request is the `accept_companion_request` RPC, which locks the rows
and assigns the seat in one transaction.
"""

import logging
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any

from postgrest.exceptions import APIError
from supabase import Client

from app.core.exceptions import AppError
from app.core.time import as_utc, parse_datetime, to_kst_iso, utcnow
from app.schemas.companion import (
    CompanionListFilter,
    CompanionMember,
    CompanionMyRequest,
    CompanionPostCreate,
    CompanionPostDetail,
    CompanionPostList,
    CompanionPostSummary,
    CompanionRequestItem,
    CompanionStatus,
    EventSummary,
    UserSummary,
)

logger = logging.getLogger(__name__)

# --- Rules ---------------------------------------------------------------------------------

# Ticket seats in order. The author always sits in 1A; accepted people get the next free seat.
SEATS = ("1A", "1B", "1C", "1D")
AUTHOR_SEAT = SEATS[0]

# A meeting may be set up to this long after the event ends.
MEET_AT_GRACE_AFTER_EVENT = timedelta(hours=24)

# Order of statuses in the list: open posts first.
STATUS_ORDER = {"OPEN": 0, "FULL": 1, "CLOSED": 2}


def post_status(
    meet_at: datetime, member_count: int, capacity: int, now: datetime
) -> CompanionStatus:
    """CLOSED once the meeting time has passed, FULL when every seat is taken, else OPEN."""
    if meet_at <= now:
        return "CLOSED"
    if member_count >= capacity:
        return "FULL"
    return "OPEN"


# Contact details are not allowed in the intro. These are the frontend's own patterns
# (Frontend `src/features/companion/validation.ts`), plus '.' as a phone separator:
# URLs, bare domains, and phone numbers such as 010-1234-5678 or 010.1234.5678.
# Dates and times such as "2026-11-28 18:00" or "2026.11.27 18시" do not match.
URL_PATTERN = re.compile(
    r"(https?://|www\.)\S+|\b[\w-]+\.(com|net|jp|kr|me|io|ly)\b", re.IGNORECASE
)
PHONE_PATTERN = re.compile(r"\d{2,4}[-.\s]?\d{3,4}[-.\s]?\d{4}")


def has_contact_info(text: str) -> bool:
    """True if the text contains a URL or a phone-like number (checked after NFKC)."""
    normalized = unicodedata.normalize("NFKC", text)
    return bool(URL_PATTERN.search(normalized) or PHONE_PATTERN.search(normalized))


# Errors raised by the `accept_companion_request` RPC (`RAISE EXCEPTION '<TOKEN>'`):
# token -> (status, API code, message). The SQL token `POST_NOT_FOUND` stays as it is in
# migration 0002; the client is told `COMPANION_NOT_FOUND`, the code its not-found screen reads.
RPC_ERRORS: dict[str, tuple[int, str, str]] = {
    "POST_NOT_FOUND": (404, "COMPANION_NOT_FOUND", "Companion post not found"),
    "NOT_AUTHOR": (403, "NOT_AUTHOR", "Only the author can decide on requests"),
    "POST_CLOSED": (409, "POST_CLOSED", "The meeting time has passed"),
    "REQUEST_NOT_FOUND": (404, "REQUEST_NOT_FOUND", "Request not found"),
    "REQUEST_NOT_PENDING": (409, "REQUEST_NOT_PENDING", "The request has already been decided"),
    "POST_FULL": (409, "POST_FULL", "Every seat is taken"),
}

UNIQUE_VIOLATION = "23505"
# The token's user id has no `users` row (for example, the user was deleted).
FOREIGN_KEY_VIOLATION = "23503"


def _unknown_user(exc: APIError) -> AppError:
    return AppError(401, "UNAUTHORIZED", "The signed-in user no longer exists")


# --- Database helpers ----------------------------------------------------------------------


def _select(db: Client, table: str, **filters: Any) -> list[dict[str, Any]]:
    """`SELECT *` with `column = value` filters."""
    query = db.table(table).select("*")
    for column, value in filters.items():
        query = query.eq(column, value)
    return query.execute().data or []


def _select_in(db: Client, table: str, column: str, values: list[Any]) -> list[dict[str, Any]]:
    """`SELECT * WHERE column IN (values)`; no query when the list is empty."""
    if not values:
        return []
    return db.table(table).select("*").in_(column, values).execute().data or []


def _get_event(db: Client, event_id: int) -> dict[str, Any]:
    rows = _select(db, "events", id=event_id)
    if not rows:
        raise AppError(404, "EVENT_NOT_FOUND", "Event not found")
    return rows[0]


def _get_post(db: Client, post_id: int) -> dict[str, Any]:
    rows = _select(db, "companion_posts", id=post_id)
    if not rows:
        raise AppError(404, "COMPANION_NOT_FOUND", "Companion post not found")
    return rows[0]


def _users_by_id(db: Client, user_ids: set[int]) -> dict[int, dict[str, Any]]:
    rows = _select_in(db, "users", "id", sorted(user_ids))
    return {row["id"]: row for row in rows}


def _group_by_post(rows: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["post_id"], []).append(row)
    return grouped


def _status_of(post: dict[str, Any], member_count: int, now: datetime) -> CompanionStatus:
    return post_status(parse_datetime(post["meet_at"]), member_count, post["capacity"], now)


# --- Builders: rows -> response models -----------------------------------------------------


def _text_or_none(value: Any) -> str | None:
    """A blank or missing text column is null on the wire."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _user_summary(
    users: dict[int, dict[str, Any]],
    user_id: int,
    *,
    with_bio: bool = False,
    with_picture: bool = True,
) -> UserSummary:
    """`with_bio` is set only by the post detail, which needs a sign-in.

    `with_picture` is false for a viewer who is not signed in: a picture is shown only to
    signed-in viewers. The emoji, which the user chose to be seen, is always answered.
    """
    user = users.get(user_id, {})
    return UserSummary(
        id=user_id,
        nickname=user.get("display_name") or "",
        picture_url=_text_or_none(user.get("picture_url")) if with_picture else None,
        avatar_emoji=_text_or_none(user.get("avatar_emoji")),
        bio=_text_or_none(user.get("bio")) if with_bio else None,
    )


def _event_summary(event: dict[str, Any]) -> EventSummary:
    return EventSummary(
        id=event["id"],
        title=event["title"],
        title_ja=event.get("title_ja"),
        venue_name=event["venue_name"],
        venue_name_ja=event.get("venue_name_ja"),
        image_url=event.get("image_url"),
        start_date=to_kst_iso(event["start_date"]),
        end_date=to_kst_iso(event["end_date"]),
    )


def _summary_fields(
    post: dict[str, Any],
    users: dict[int, dict[str, Any]],
    member_count: int,
    my_request: dict[str, Any] | None,
    user_id: int | None,
    now: datetime,
) -> dict[str, Any]:
    """Fields shared by the list card and the detail."""
    is_mine = user_id is not None and post["author_id"] == user_id
    return {
        "id": post["id"],
        "event_id": post["event_id"],
        "author": _user_summary(users, post["author_id"], with_picture=user_id is not None),
        "intro": post["intro"],
        "meet_at": to_kst_iso(post["meet_at"]),
        "capacity": post["capacity"],
        "member_count": member_count,
        "status": _status_of(post, member_count, now),
        "is_mine": is_mine,
        "my_request_status": my_request["status"] if my_request and not is_mine else None,
        "created_at": to_kst_iso(post["created_at"]),
    }


def _sort_by_created(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (parse_datetime(row["created_at"]), row["id"]))


def _build_detail(db: Client, post_id: int, user_id: int) -> CompanionPostDetail:
    """Load a post with its event, seats and requests. Every endpoint answers with this."""
    post = _get_post(db, post_id)
    event = _get_event(db, post["event_id"])
    members = _select(db, "companion_members", post_id=post_id)
    requests = _select(db, "companion_requests", post_id=post_id)

    user_ids = {post["author_id"]}
    user_ids.update(row["user_id"] for row in members)
    user_ids.update(row["user_id"] for row in requests)
    users = _users_by_id(db, user_ids)

    is_mine = post["author_id"] == user_id
    my_request = None
    if not is_mine:
        my_request = next((row for row in requests if row["user_id"] == user_id), None)

    members.sort(key=lambda row: SEATS.index(row["seat"]))
    member_models = [
        CompanionMember(
            user=_user_summary(users, row["user_id"], with_bio=True),
            seat=row["seat"],
            joined_at=to_kst_iso(row["joined_at"]),
            is_me=row["user_id"] == user_id,
        )
        for row in members
    ]

    # Only the author sees requests. Accepted ones are already in `members`.
    request_models: list[CompanionRequestItem] = []
    if is_mine:
        request_models = [
            CompanionRequestItem(
                id=row["id"],
                user=_user_summary(users, row["user_id"], with_bio=True),
                status=row["status"],
                created_at=to_kst_iso(row["created_at"]),
            )
            for row in _sort_by_created(requests)
            if row["status"] != "ACCEPTED"
        ]

    my_request_model = None
    if my_request is not None:
        my_request_model = CompanionMyRequest(
            id=my_request["id"],
            status=my_request["status"],
            created_at=to_kst_iso(my_request["created_at"]),
        )

    fields = _summary_fields(post, users, len(members), my_request, user_id, utcnow())
    fields["author"] = _user_summary(users, post["author_id"], with_bio=True)
    return CompanionPostDetail(
        **fields,
        event=_event_summary(event),
        members=member_models,
        my_request=my_request_model,
        requests=request_models,
    )


# --- Endpoints -----------------------------------------------------------------------------


def list_posts(
    db: Client,
    event_id: int,
    user_id: int | None,
    status_filter: CompanionListFilter,
    page: int,
    size: int,
) -> CompanionPostList:
    """Posts of an event: OPEN first, then FULL, then CLOSED; each by meeting time."""
    event = _get_event(db, event_id)
    posts = _select(db, "companion_posts", event_id=event_id)
    post_ids = [post["id"] for post in posts]

    members_by_post = _group_by_post(_select_in(db, "companion_members", "post_id", post_ids))
    my_requests: dict[int, dict[str, Any]] = {}
    if user_id is not None and post_ids:
        rows = (
            db.table("companion_requests")
            .select("*")
            .eq("user_id", user_id)
            .in_("post_id", post_ids)
            .execute()
            .data
            or []
        )
        my_requests = {row["post_id"]: row for row in rows}
    users = _users_by_id(db, {post["author_id"] for post in posts})

    now = utcnow()
    summaries = [
        CompanionPostSummary(
            **_summary_fields(
                post,
                users,
                len(members_by_post.get(post["id"], [])),
                my_requests.get(post["id"]),
                user_id,
                now,
            )
        )
        for post in posts
    ]
    if status_filter == "OPEN":
        summaries = [item for item in summaries if item.status == "OPEN"]
    summaries.sort(
        key=lambda item: (STATUS_ORDER[item.status], parse_datetime(item.meet_at), item.id)
    )

    start = (page - 1) * size
    return CompanionPostList(
        event=_event_summary(event),
        items=summaries[start : start + size],
        page=page,
        size=size,
        total=len(summaries),
    )


def create_post(
    db: Client, event_id: int, author_id: int, body: CompanionPostCreate
) -> CompanionPostDetail:
    """Create a post and seat the author in 1A."""
    if has_contact_info(body.intro):
        raise AppError(
            400,
            "CONTACT_INFO_NOT_ALLOWED",
            "The intro must not contain contact details",
            field="intro",
        )

    event = _get_event(db, event_id)
    now = utcnow()
    event_end = parse_datetime(event["end_date"])
    if event_end <= now:
        raise AppError(422, "EVENT_ENDED", "The event has already ended")

    meet_at = as_utc(body.meet_at)
    if meet_at <= now:
        raise AppError(400, "VALIDATION_ERROR", "meetAt must be in the future", field="meetAt")
    if meet_at > event_end + MEET_AT_GRACE_AFTER_EVENT:
        raise AppError(
            400,
            "VALIDATION_ERROR",
            "meetAt must be at most 24 hours after the event ends",
            field="meetAt",
        )

    # One OPEN post per author per event.
    own_posts = _select(db, "companion_posts", event_id=event_id, author_id=author_id)
    members_by_post = _group_by_post(
        _select_in(db, "companion_members", "post_id", [post["id"] for post in own_posts])
    )
    for post in own_posts:
        if _status_of(post, len(members_by_post.get(post["id"], [])), now) == "OPEN":
            raise AppError(409, "ALREADY_POSTED", "You already have an open post for this event")

    new_post = {
        "event_id": event_id,
        "author_id": author_id,
        "intro": body.intro,
        "meet_at": meet_at.isoformat(),
        "capacity": body.capacity,
    }
    try:
        post = db.table("companion_posts").insert(new_post).execute().data[0]
    except APIError as exc:
        if exc.code == FOREIGN_KEY_VIOLATION:
            raise _unknown_user(exc) from exc
        raise

    # Two writes without a transaction: never leave a post without its author seat.
    try:
        db.table("companion_members").insert(
            {"post_id": post["id"], "user_id": author_id, "seat": AUTHOR_SEAT}
        ).execute()
    except Exception as exc:
        try:
            db.table("companion_posts").delete().eq("id", post["id"]).execute()
        except Exception:
            logger.exception("Could not delete companion post %s after a failed create", post["id"])
        raise AppError(500, "POST_CREATE_FAILED", "Could not create the companion post") from exc

    return _build_detail(db, post["id"], author_id)


def get_post(db: Client, post_id: int, user_id: int) -> CompanionPostDetail:
    return _build_detail(db, post_id, user_id)


def request_to_join(db: Client, post_id: int, user_id: int) -> CompanionPostDetail:
    """Send a join request (PENDING) to someone else's post."""
    post = _get_post(db, post_id)
    if post["author_id"] == user_id:
        raise AppError(403, "OWN_POST", "You cannot request to join your own post")
    if _select(db, "companion_requests", post_id=post_id, user_id=user_id):
        raise AppError(409, "ALREADY_REQUESTED", "You have already requested to join")

    member_count = len(_select(db, "companion_members", post_id=post_id))
    status = _status_of(post, member_count, utcnow())
    if status == "CLOSED":
        raise AppError(409, "POST_CLOSED", "The meeting time has passed")
    if status == "FULL":
        raise AppError(409, "POST_FULL", "Every seat is taken")

    try:
        db.table("companion_requests").insert({"post_id": post_id, "user_id": user_id}).execute()
    except APIError as exc:
        if exc.code == UNIQUE_VIOLATION:
            raise AppError(409, "ALREADY_REQUESTED", "You have already requested to join") from exc
        if exc.code == FOREIGN_KEY_VIOLATION:
            raise _unknown_user(exc) from exc
        raise

    return _build_detail(db, post_id, user_id)


def cancel_my_request(db: Client, post_id: int, user_id: int) -> CompanionPostDetail:
    """Withdraw a PENDING request. The row is deleted, so the user may request again later."""
    _get_post(db, post_id)
    rows = _select(db, "companion_requests", post_id=post_id, user_id=user_id)
    if not rows:
        raise AppError(404, "REQUEST_NOT_FOUND", "Request not found")
    request = rows[0]
    if request["status"] != "PENDING":
        raise AppError(409, "REQUEST_NOT_PENDING", "The request has already been decided")

    # `status = PENDING` in the filter: if the author accepted it a moment ago, nothing is
    # deleted and the caller is told so instead of getting a 200 while seated.
    deleted = (
        db.table("companion_requests")
        .delete()
        .eq("id", request["id"])
        .eq("status", "PENDING")
        .execute()
        .data
    )
    if not deleted:
        raise AppError(409, "REQUEST_NOT_PENDING", "The request has already been decided")
    return _build_detail(db, post_id, user_id)


def accept_request(
    db: Client, post_id: int, request_id: int, author_id: int
) -> CompanionPostDetail:
    """Accept a request. The RPC checks everything, assigns the seat and locks the rows."""
    try:
        db.rpc(
            "accept_companion_request",
            {"p_post_id": post_id, "p_request_id": request_id, "p_author_id": author_id},
        ).execute()
    except APIError as exc:
        code = exc.message or ""
        if code not in RPC_ERRORS:
            raise
        status_code, api_code, message = RPC_ERRORS[code]
        raise AppError(status_code, api_code, message) from exc

    return _build_detail(db, post_id, author_id)


def reject_request(
    db: Client, post_id: int, request_id: int, author_id: int
) -> CompanionPostDetail:
    """Reject a PENDING request on the caller's own post."""
    post = _get_post(db, post_id)
    if post["author_id"] != author_id:
        raise AppError(403, "NOT_AUTHOR", "Only the author can decide on requests")
    rows = _select(db, "companion_requests", id=request_id, post_id=post_id)
    if not rows:
        raise AppError(404, "REQUEST_NOT_FOUND", "Request not found")
    if rows[0]["status"] != "PENDING":
        raise AppError(409, "REQUEST_NOT_PENDING", "The request has already been decided")

    # Same guard as cancel: a concurrent accept (or its auto-reject) wins, and we say so.
    rejected = (
        db.table("companion_requests")
        .update({"status": "REJECTED", "decided_at": utcnow().isoformat()})
        .eq("id", request_id)
        .eq("status", "PENDING")
        .execute()
        .data
    )
    if not rejected:
        raise AppError(409, "REQUEST_NOT_PENDING", "The request has already been decided")
    return _build_detail(db, post_id, author_id)
