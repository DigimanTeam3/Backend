"""Seoul Open Data OA-2269 (`ListPublicReservationCulture`) -> Supabase `events`.

Cultural programmes booked through yeyak.seoul.go.kr. Same host, key and JSON
envelope as OA-15486, so fetching, coordinate repair, key redaction and the
idempotent write are the helpers of `pipelines.seoul_ingest`.

What is kept by default (each rule counts what it dropped, in this order):

1. a row with an id, a title and a service start date (`dropped`)
2. a district inside Seoul, or no district at all (`outside_seoul`)
3. a service period that has not ended (`ended`; `include_ended` keeps them)
4. `PAYATNM == "무료"` (`paid`; `include_paid` keeps them)
5. a status that still lets a person book (`closed`; `include_closed` keeps them)
6. a programme class that maps to a frontend category (`skipped_classes`, per class;
   `include_unmapped` keeps them as `festival`)
7. one listing per programme: the feed lists the same programme once a month
   under a new `SVCID` (`monthly_duplicates`)

Rows without usable coordinates are kept with NULL `lat`/`lng` (`without_coords`).
"""

import html
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from app.core.mapping import SEOUL_GU_TO_AREA, EventCategory, map_seoul_area
from app.core.time import now_kst
from app.core.urls import http_url
from pipelines import seoul_ingest
from pipelines.seoul_ingest import UNKNOWN_VENUE, _fit, _iso, _parse_dt, _text

SOURCE = "seoul_reservation"
SERVICE = "ListPublicReservationCulture"

FREE_VALUE = "무료"

# `SVCSTATNM` values under which a person can still book: open now, or announced
# with booking still to open. `접수종료`, `예약마감` and `예약일시중지` cannot be booked.
JOINABLE_STATUSES: frozenset[str] = frozenset({"접수중", "안내중"})

# `MINCLASSNM` -> frontend category. None: no category fits, so the row is skipped
# by default and counted per class. Classes seen live on 2026-11-28 (819 rows, all
# under `MAXCLASSNM == "문화체험"`). Changing a verdict is a one-line edit here.
CLASS_TO_CATEGORY: dict[str, EventCategory | None] = {
    "전시/관람": "exhibition",  # exhibition tours and museum visits
    "문화행사": None,  # mixed: walking tours, talks, concerts, film screenings, workshops
    "교육체험": None,  # classes and hands-on education
    "산림여가": None,  # forest and outdoor leisure
    "서울형키즈카페": None,  # children's play cafés
    "공원탐방": None,  # park walks
    "농장체험": None,  # farm programmes
}
UNMAPPED_FALLBACK_CATEGORY: EventCategory = "festival"

# The detail text starts with the reservation site's standard terms (sections 1
# and 2); the programme's own text follows this heading.
_DETAIL_HEADING = re.compile(r"3\.\s*상세\s*내용")
_BLOCK_TAGS = re.compile(r"<\s*(br|/p|/div|/li|/h[1-6]|/tr)\b[^>]*>", re.IGNORECASE)
_TAGS = re.compile(r"<[^>]+>")
DESCRIPTION_MAX_CHARS = 2000


def html_to_text(value: Any, *, limit: int = DESCRIPTION_MAX_CHARS) -> str:
    """Plain text from the feed's HTML detail, without the site's standard terms, capped."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = _BLOCK_TAGS.sub("\n", value)
    text = html.unescape(_TAGS.sub(" ", text))
    parts = _DETAIL_HEADING.split(text, maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        text = parts[1]
    lines = (" ".join(line.split()) for line in text.replace("\r", "\n").split("\n"))
    text = "\n".join(line for line in lines if line)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _short_dt(value: Any) -> str:
    moment = _parse_dt(value)
    return moment.strftime("%Y-%m-%d %H:%M") if moment else ""


def parse_row(row: Mapping[str, Any], *, now: datetime | None = None) -> dict[str, Any] | None:
    """One API row -> a dict of `events` columns, or None without an id, title or start.

    `category` is None when the class maps to no frontend category; the caller
    decides whether such a row is kept. The dict never has `id`, `created_at` or a
    `*_ja` column, so an update keeps translations. Every dict has the same keys.
    """
    service_id = _text(row, "SVCID")
    title = _text(row, "SVCNM")
    start = _parse_dt(row.get("SVCOPNBGNDT"))
    if not service_id or not title or start is None:
        return None

    end = _parse_dt(row.get("SVCOPNENDDT"))
    if end is None or end < start:
        end = start
    if (end.hour, end.minute, end.second) == (0, 0, 0):
        end = end.replace(hour=23, minute=59, second=59)  # a date: the service runs through it

    lat, lng = seoul_ingest.normalize_coords(row.get("Y"), row.get("X"))  # Y = lat, X = lng
    gu = _text(row, "AREANM")
    place = _text(row, "PLACENM")
    pay = _text(row, "PAYATNM")
    is_free = pay == FREE_VALUE
    raw_class = _text(row, "MINCLASSNM")
    stamp = _iso(now or now_kst())

    reception = " ~ ".join(
        part for part in (_short_dt(row.get("RCPTBGNDT")), _short_dt(row.get("RCPTENDDT"))) if part
    )
    how_to_join = "\n".join(
        f"{label}: {value}"
        for label, value in (
            ("예약 접수", reception),
            ("예약 상태", _text(row, "SVCSTATNM")),
            ("이용대상", _text(row, "USETGTINFO")),
            ("문의", _text(row, "TELNO")),
        )
        if value
    )
    address_parts = ["서울특별시", gu, place] if gu in SEOUL_GU_TO_AREA else [place]
    source_data = {
        key: (value.strip() if isinstance(value, str) else value)
        for key, value in row.items()
        if key != "DTLCONT"  # HTML; its plain text is in `description`
    }

    return {
        "source": SOURCE,
        "external_id": service_id,
        "title": _fit("title", title),
        "category": CLASS_TO_CATEGORY.get(raw_class),
        "raw_category": _fit("raw_category", raw_class),
        "area": map_seoul_area(gu),
        "region": _fit("region", gu),
        "start_date": _iso(start),
        "end_date": _iso(end),
        "venue_name": _fit("venue_name", place or UNKNOWN_VENUE),
        "address": _fit("address", " ".join(part for part in address_parts if part)),
        "hours": None,
        "is_free": is_free,
        "fee": None if is_free else (_fit("fee", pay) or None),
        "reservation_required": True,
        "how_to_join": how_to_join or None,
        "description": html_to_text(row.get("DTLCONT")),
        "lat": lat,
        "lng": lng,
        "image_url": _text(row, "IMGURL") or None,
        "organizer": "",
        "official_url": http_url(row.get("SVCURL")),
        "source_data": source_data,
        "synced_at": stamp,
        "updated_at": stamp,
    }


def _listing_rank(event: Mapping[str, Any], moment: datetime) -> tuple[int, float]:
    """Running now first (earliest start), then the next to start, then the latest to end."""
    start = datetime.fromisoformat(event["start_date"])
    end = datetime.fromisoformat(event["end_date"])
    if start <= moment <= end:
        return 0, start.timestamp()
    if start > moment:
        return 1, start.timestamp()
    return 2, -end.timestamp()


def pick_monthly_listings(
    events: Iterable[Mapping[str, Any]], *, now: datetime | None = None
) -> tuple[list[dict[str, Any]], int]:
    """One listing per programme (same title and place). Returns `(kept, removed)`.

    The kept listing is the one whose period contains `now`, else the next one.
    Input order is preserved for the kept rows.
    """
    moment = now or now_kst()
    best: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    total = 0
    for event in events:
        total += 1
        source_data = event.get("source_data") or {}
        key = (event["title"], _text(source_data, "PLACENM"))
        current = best.get(key)
        if current is None:
            order.append(key)
            best[key] = dict(event)
        elif _listing_rank(event, moment) < _listing_rank(current, moment):
            best[key] = dict(event)
    kept = [best[key] for key in order]
    return kept, total - len(kept)


def transform_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    include_ended: bool = False,
    include_paid: bool = False,
    include_closed: bool = False,
    include_unmapped: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse and filter API rows. Returns the events to store and what each rule dropped.

    `stats["skipped_classes"]` maps each unmapped class to the rows it dropped.
    """
    moment = now or now_kst()
    stats: dict[str, Any] = {
        "fetched": 0,
        "dropped": 0,
        "outside_seoul": 0,
        "ended": 0,
        "paid": 0,
        "closed": 0,
        "unmapped_class": 0,
        "skipped_classes": {},
    }
    candidates: list[dict[str, Any]] = []
    for row in rows:
        stats["fetched"] += 1
        event = parse_row(row, now=moment)
        if event is None:
            stats["dropped"] += 1
            continue
        if event["region"] and event["region"] not in SEOUL_GU_TO_AREA:
            stats["outside_seoul"] += 1
            continue
        if not include_ended and datetime.fromisoformat(event["end_date"]) < moment:
            stats["ended"] += 1
            continue
        if not include_paid and not event["is_free"]:
            stats["paid"] += 1
            continue
        if not include_closed and _text(row, "SVCSTATNM") not in JOINABLE_STATUSES:
            stats["closed"] += 1
            continue
        if event["category"] is None:
            if not include_unmapped:
                stats["unmapped_class"] += 1
                label = event["raw_category"] or "(none)"
                stats["skipped_classes"][label] = stats["skipped_classes"].get(label, 0) + 1
                continue
            event["category"] = UNMAPPED_FALLBACK_CATEGORY
        candidates.append(event)

    events, stats["monthly_duplicates"] = pick_monthly_listings(candidates, now=moment)
    stats["without_coords"] = sum(1 for event in events if event["lat"] is None)
    stats["parsed"] = len(events)
    return events, stats


def fetch_all(api_key: str, *, max_rows: int | None = None, **kwargs: Any) -> list[dict[str, Any]]:
    """Every row of OA-2269 (see `seoul_ingest.fetch_all`; errors are `SeoulApiError`)."""
    return seoul_ingest.fetch_all(api_key, max_rows=max_rows, service=SERVICE, **kwargs)


def format_stats(stats: Mapping[str, Any]) -> str:
    """The counts as one `key=value` line, skipped classes last."""
    keys = (
        "fetched",
        "dropped",
        "outside_seoul",
        "ended",
        "paid",
        "closed",
        "unmapped_class",
        "monthly_duplicates",
        "without_coords",
    )
    line = " ".join(f"{key}={stats.get(key, 0)}" for key in keys)
    classes = stats.get("skipped_classes") or {}
    if classes:
        detail = ",".join(f"{name}:{count}" for name, count in sorted(classes.items()))
        line += f" skipped_classes={detail}"
    return line
