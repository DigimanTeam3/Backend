"""D9: match new events against saved conditions, write notification rows, push LINE messages.

A saved condition with `notify_line = true` matches an event when every field it
sets agrees (category, area, overlapping dates, any keyword in the Korean or
Japanese title or venue). One notification row per user and event, never a
second. Users with a LINE user id get one push per new row, within the per-user
and per-run limits. A failed push is logged (without the token) and counted.
"""

import logging
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any

from app.core.time import as_utc, parse_datetime, to_kst
from app.services.line_messaging import LinePushError, Pusher

logger = logging.getLogger(__name__)

EVENT_COLUMNS = (
    "id,title,title_ja,category,area,start_date,end_date,venue_name,venue_name_ja,created_at"
)
CONDITION_COLUMNS = "id,user_id,label_ja,date_from,date_to,area,category,keywords,notify_line"
PAGE_SIZE = 1000
ID_CHUNK = 200
_KEYWORD_FIELDS = ("title", "title_ja", "venue_name", "venue_name_ja")


@dataclass
class AlertCounts:
    matched: int = 0
    written: int = 0
    pushed: int = 0
    skipped: int = 0
    failed: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)

    def summary(self) -> str:
        return " ".join(f"{name}={value}" for name, value in asdict(self).items())


# ---- matching ---------------------------------------------------------------
def _event_day(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return to_kst(value).date()
    return to_kst(parse_datetime(str(value))).date()


def _condition_day(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def condition_matches(condition: dict[str, Any], event: dict[str, Any]) -> bool:
    """True when every field the condition sets agrees with the event. `companion` is ignored."""
    if condition.get("category") and condition["category"] != event.get("category"):
        return False
    if condition.get("area") and condition["area"] != event.get("area"):
        return False

    date_from = _condition_day(condition.get("date_from"))
    date_to = _condition_day(condition.get("date_to"))
    if date_from or date_to:
        start = _event_day(event.get("start_date"))
        end = _event_day(event.get("end_date")) or start
        if start is None or end is None:
            return False
        if date_to and start > date_to:
            return False
        if date_from and end < date_from:
            return False

    keywords = [str(k).strip().casefold() for k in (condition.get("keywords") or [])]
    keywords = [k for k in keywords if k]
    if keywords:
        haystack = " ".join(str(event.get(field) or "") for field in _KEYWORD_FIELDS).casefold()
        if not any(keyword in haystack for keyword in keywords):
            return False
    return True


def _date_label(event: dict[str, Any]) -> str:
    start = _event_day(event.get("start_date"))
    end = _event_day(event.get("end_date"))
    if start is None:
        return ""
    if end is None or end == start:
        return f"{start.month}/{start.day}"
    return f"{start.month}/{start.day}〜{end.month}/{end.day}"


def build_message(condition: dict[str, Any] | None, event: dict[str, Any]) -> str:
    """One short Japanese sentence: condition label, Japanese (or original) title, dates."""
    title = event.get("title_ja") or event.get("title") or ""
    label = (condition or {}).get("label_ja") or ""
    dates = _date_label(event)
    when = f"（{dates}）" if dates else ""
    prefix = f"保存した条件「{label}」" if label else "保存した条件"
    return f"{prefix}に合う新しいイベント「{title}」{when}が追加されました。"


def notification_link(frontend_base_url: str, notification_id: Any) -> str:
    return f"{frontend_base_url.rstrip('/')}/notifications/{notification_id}"


def push_text_for(message: str, link: str) -> str:
    return f"{message}\n{link}"


# ---- reads --------------------------------------------------------------------
def new_events_since(client: Any, since: datetime) -> list[dict[str, Any]]:
    """Events whose `created_at` is at or after `since`."""
    iso = as_utc(since).isoformat()
    events: list[dict[str, Any]] = []
    start = 0
    while True:  # PostgREST caps one response (1000 rows by default), so read in pages
        page = (
            client.table("events")
            .select(EVENT_COLUMNS)
            .gte("created_at", iso)
            .order("id")
            .range(start, start + PAGE_SIZE - 1)
            .execute()
        ).data or []
        events.extend(page)
        if len(page) < PAGE_SIZE:
            return events
        start += PAGE_SIZE


def _rows_by_id(query_factory: Callable[[], Any]) -> Iterator[dict[str, Any]]:
    """Read to exhaustion even if the server's row cap is below PAGE_SIZE."""
    last_id = None
    while True:
        query = query_factory().order("id").limit(PAGE_SIZE)
        if last_id is not None:
            query = query.gt("id", last_id)
        page = query.execute().data or []
        if not page:
            return
        yield from page
        last_id = page[-1]["id"]


def load_conditions(client: Any) -> list[dict[str, Any]]:
    def query():
        return client.table("saved_conditions").select(CONDITION_COLUMNS).eq("notify_line", True)

    return list(_rows_by_id(query))


def _existing_pairs(client: Any, event_ids: list[Any]) -> set[tuple[Any, Any]]:
    pairs: set[tuple[Any, Any]] = set()
    for i in range(0, len(event_ids), ID_CHUNK):
        event_chunk = event_ids[i : i + ID_CHUNK]

        def query(ids=event_chunk):
            return (
                client.table("notifications").select("id,user_id,event_id").in_("event_id", ids)
            )

        pairs.update((row["user_id"], row["event_id"]) for row in _rows_by_id(query))
    return pairs


def _line_ids(client: Any, user_ids: list[Any]) -> dict[Any, str]:
    line_ids: dict[Any, str] = {}
    for i in range(0, len(user_ids), ID_CHUNK):
        user_chunk = user_ids[i : i + ID_CHUNK]

        def query(ids=user_chunk):
            return client.table("users").select("id,line_user_id").in_("id", ids)

        line_ids.update(
            (row["id"], row["line_user_id"])
            for row in _rows_by_id(query)
            if row.get("line_user_id")
        )
    return line_ids


def _insert_notification(
    client: Any, user_id: Any, event_id: Any, condition_id: Any, message: str
) -> dict[str, Any]:
    created = (
        client.table("notifications")
        .insert(
            {
                "user_id": user_id,
                "event_id": event_id,
                "condition_id": condition_id,
                "channel": "line",
                "message_ja": message,
            }
        )
        .execute()
    )
    return created.data[0]


def _push(push: Pusher, to: str, text: str, notification_id: Any, counts: AlertCounts) -> bool:
    try:
        push(to, text)
    except LinePushError as exc:
        logger.warning("line push failed for notification %s: %s", notification_id, exc)
        counts.failed += 1
        return False
    except Exception as exc:  # never fail the run, never log the exception text
        logger.warning(
            "line push failed for notification %s: %s", notification_id, type(exc).__name__
        )
        counts.failed += 1
        return False
    counts.pushed += 1
    return True


# ---- the run ------------------------------------------------------------------
_LAST = datetime.max.replace(tzinfo=UTC)


def _soonest_first(event: dict[str, Any]) -> tuple[datetime, int]:
    """Sort key: earliest start date first, then lowest id. No start date sorts last."""
    value = event.get("start_date")
    start = as_utc(parse_datetime(str(value))) if value else _LAST
    return (start, int(event["id"]))


def notify_events(
    client: Any,
    events: list[dict[str, Any]],
    *,
    push: Pusher | None,
    frontend_base_url: str,
    max_per_user: int,
    max_per_run: int,
    max_rows_per_user: int = 20,
    dry_run: bool = False,
) -> AlertCounts:
    """Match, write rows and push. With `dry_run` nothing is written or sent.

    At most `max_rows_per_user` new rows per user: the events that start soonest
    (earliest start date, then lowest id) win, the rest are counted as skipped. The push
    limits apply after.
    `push` is None when no token is configured: rows are written, pushes are skipped.
    `skipped` counts matches over the row cap and new rows that got no push (guest,
    a push limit reached, no token). A dry run reports the row cap only.
    """
    counts = AlertCounts()
    if not events:
        return counts
    conditions = load_conditions(client)
    if not conditions:
        return counts

    # First matching condition (lowest id) per (user, event).
    matches: dict[tuple[Any, Any], tuple[dict[str, Any], dict[str, Any]]] = {}
    for event in events:
        for condition in conditions:
            key = (condition["user_id"], event["id"])
            if key not in matches and condition_matches(condition, event):
                matches[key] = (condition, event)
    counts.matched = len(matches)

    existing = _existing_pairs(client, sorted({key[1] for key in matches}))
    fresh = [(key, value) for key, value in matches.items() if key not in existing]
    fresh.sort(key=lambda item: _soonest_first(item[1][1]))
    rows_per_user: dict[Any, int] = {}
    kept = []
    for item in fresh:
        user_id = item[0][0]
        if rows_per_user.get(user_id, 0) >= max_rows_per_user:
            counts.skipped += 1
            continue
        rows_per_user[user_id] = rows_per_user.get(user_id, 0) + 1
        kept.append(item)
    fresh = kept
    if dry_run:
        counts.written = len(fresh)
        return counts

    line_ids = _line_ids(client, sorted({key[0] for key, _ in fresh}))
    per_user: dict[Any, int] = {}
    total = 0
    for (user_id, event_id), (condition, event) in fresh:
        message = build_message(condition, event)
        row = _insert_notification(client, user_id, event_id, condition["id"], message)
        counts.written += 1

        to = line_ids.get(user_id)
        if (
            push is None
            or not to
            or total >= max_per_run
            or per_user.get(user_id, 0) >= max_per_user
        ):
            counts.skipped += 1
            continue
        per_user[user_id] = per_user.get(user_id, 0) + 1
        total += 1
        link = notification_link(frontend_base_url, row["id"])
        _push(push, to, push_text_for(message, link), row["id"], counts)
    return counts


def notify_test_user(
    client: Any,
    user_id: int,
    event_id: int,
    *,
    push: Pusher | None,
    frontend_base_url: str,
) -> dict[str, Any]:
    """Write (or reuse) the notification for one user and event and push it.

    Returns `{"notificationId", "created", "pushed", "reason"}`; `reason` says why
    nothing was sent (`no_token`, `no_line_user`, `push_failed`) or is None.
    """
    found = client.table("events").select(EVENT_COLUMNS).eq("id", event_id).limit(1).execute()
    if not found.data:
        raise LookupError(f"event {event_id} not found")
    event = found.data[0]
    users = client.table("users").select("id,line_user_id").eq("id", user_id).limit(1).execute()
    if not users.data:
        raise LookupError(f"user {user_id} not found")

    conditions = [
        c
        for c in load_conditions(client)
        if c["user_id"] == user_id and condition_matches(c, event)
    ]
    condition = conditions[0] if conditions else None
    message = build_message(condition, event)

    existing = (
        client.table("notifications")
        .select("id")
        .eq("user_id", user_id)
        .eq("event_id", event_id)
        .limit(1)
        .execute()
    )
    if existing.data:
        notification_id, created = existing.data[0]["id"], False
    else:
        row = _insert_notification(
            client, user_id, event_id, condition["id"] if condition else None, message
        )
        notification_id, created = row["id"], True

    result: dict[str, Any] = {
        "notificationId": notification_id,
        "created": created,
        "pushed": False,
        "reason": None,
    }
    to = users.data[0].get("line_user_id")
    if push is None:
        result["reason"] = "no_token"
    elif not to:
        result["reason"] = "no_line_user"
    else:
        counts = AlertCounts()
        text = push_text_for(message, notification_link(frontend_base_url, notification_id))
        result["pushed"] = _push(push, to, text, notification_id, counts)
        if not result["pushed"]:
            result["reason"] = "push_failed"
    return result
