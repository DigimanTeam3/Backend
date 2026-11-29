"""Event queries for `/api/events`, `/api/events/map` and `/api/events/{eventId}`.

Query strings are parsed here by hand, so every bad value is a
`400 INVALID_PARAMETER` whose `field` is the camelCase query name.

Only a small part of supabase-py is used: `table().select(cols, count=)`, `eq`,
`in_`, `gt/gte/lt/lte`, `not_.is_(col, "null")`, `or_` (keyword filter only),
`order`, `range`, `limit`, `execute()`.
"""

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from supabase import Client

from app.core.exceptions import AppError
from app.core.mapping import VALID_AREAS, VALID_CATEGORIES
from app.core.time import kst_day_start_utc, parse_datetime, to_kst_iso, utcnow
from app.core.urls import http_url
from app.schemas.base import PageResponse
from app.schemas.event import (
    EventDetail,
    EventListItem,
    EventMapResponse,
    EventSummary,
    ParticipationStatus,
)
from app.services.geo import haversine_meters

SUMMARY_COLUMNS = (
    "id,title,title_ja,category,start_date,end_date,venue_name,venue_name_ja,"
    "lat,lng,image_url,is_free,source,raw_category,organizer,organizer_ja"
)
DETAIL_COLUMNS = (
    SUMMARY_COLUMNS + ",address,address_ja,hours,hours_ja,fee,fee_ja,reservation_required,"
    "how_to_join,how_to_join_ja,description,description_ja,verification_radius,"
    "official_url"
)

FETCH_CHUNK = 1000  # Supabase's default max rows per request
FETCH_CAP = 5000  # hard cap for in-memory distance sort and the map
IN_CHUNK = 500  # ids per `in_` filter
COMPANION_FETCH_CAP = 50_000  # safety stop for the companion_posts count scan
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_PAGE = 100_000  # keeps the PostgREST offset far from integer overflow
MAX_KEYWORD_LENGTH = 50
MAX_BIGINT = 2**63 - 1
MAX_INT_PARAM_DIGITS = 6  # page/size; checked before int() (Python's 4300-digit limit)
MAX_EVENT_ID_DIGITS = 19  # len(str(MAX_BIGINT))
MIN_DATE_YEAR = 1900
MAX_DATE_YEAR = 9998  # keeps `dateTo + 1 day` and the KST->UTC shift inside `datetime`
SORTS = ("date", "distance")
PARTICIPATION_STATUSES = ("joined", "verified", "completed")
ORGANIZER_PLACEHOLDER = "기타"  # "other": what some feeds store when they have no organizer

_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_FLOAT_RE = re.compile(r"^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?$")
_INT_RE = re.compile(r"[0-9]+")  # always used with fullmatch
# Characters that would break the PostgREST `or=(...)` filter syntax, plus the
# ILIKE wildcards `%` and `_` so a keyword is always matched literally.
_KEYWORD_STRIP_RE = re.compile(r'[,()*%_"\\:]')
_WHITESPACE_RE = re.compile(r"\s+")


# --------------------------------------------------------------------------
# Query parsing
# --------------------------------------------------------------------------


def _invalid(field: str, message: str) -> AppError:
    return AppError(400, "INVALID_PARAMETER", message, field=field)


def _parse_float(value: str | None, field: str, low: float, high: float) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not _FLOAT_RE.match(text):
        raise _invalid(field, f"{field} must be a number")
    number = float(text)
    if not math.isfinite(number) or not low <= number <= high:
        raise _invalid(field, f"{field} must be between {low:g} and {high:g}")
    return number


def _parse_int(value: str | None, field: str, low: int, high: int, default: int) -> int:
    if value is None:
        return default
    text = value.strip()
    if (
        len(text) > MAX_INT_PARAM_DIGITS
        or not _INT_RE.fullmatch(text)
        or not low <= int(text) <= high
    ):
        raise _invalid(field, f"{field} must be an integer between {low} and {high}")
    return int(text)


def _parse_date(value: str | None, field: str) -> date | None:
    if value is None:
        return None
    if not _DATE_RE.match(value):
        raise _invalid(field, f"{field} must be YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise _invalid(field, f"{field} is not a valid date") from None
    if not MIN_DATE_YEAR <= parsed.year <= MAX_DATE_YEAR:
        raise _invalid(field, f"{field} year must be between {MIN_DATE_YEAR} and {MAX_DATE_YEAR}")
    return parsed


def _parse_choice(value: str | None, field: str, choices: Iterable[str]) -> str | None:
    if value is None:
        return None
    allowed = tuple(choices)
    if value not in allowed:
        raise _invalid(field, f"{field} must be one of: {', '.join(allowed)}")
    return value


def sanitize_keyword(keyword: str) -> str:
    """Drop characters that break PostgREST filter syntax and collapse whitespace."""
    return _WHITESPACE_RE.sub(" ", _KEYWORD_STRIP_RE.sub("", keyword)).strip()


@dataclass(frozen=True)
class EventListQuery:
    keyword: str | None = None
    category: str | None = None
    area: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    sort: str = "date"
    lat: float | None = None
    lng: float | None = None
    bbox: tuple[float, float, float, float] | None = None  # minLng, minLat, maxLng, maxLat
    page: int = 1
    size: int = DEFAULT_PAGE_SIZE
    free_only: bool = False  # concierge only; `GET /api/events` never sets it


@dataclass(frozen=True)
class MapBounds:
    min_lat: float | None = None
    min_lng: float | None = None
    max_lat: float | None = None
    max_lng: float | None = None


def parse_list_query(
    *,
    keyword: str | None = None,
    category: str | None = None,
    area: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    sort: str | None = None,
    lat: str | None = None,
    lng: str | None = None,
    bbox: str | None = None,
    page: str | None = None,
    size: str | None = None,
) -> EventListQuery:
    """Validate the raw `GET /api/events` query strings."""
    clean_keyword: str | None = None
    if keyword is not None and keyword.strip():
        if len(keyword.strip()) > MAX_KEYWORD_LENGTH:
            raise _invalid("keyword", f"keyword must be at most {MAX_KEYWORD_LENGTH} characters")
        clean_keyword = sanitize_keyword(keyword) or None

    parsed_category = _parse_choice(category, "category", VALID_CATEGORIES)
    parsed_area = _parse_choice(area, "area", VALID_AREAS)

    parsed_from = _parse_date(date_from, "dateFrom")
    parsed_to = _parse_date(date_to, "dateTo")
    if parsed_from and parsed_to and parsed_from > parsed_to:
        raise _invalid("dateTo", "dateTo must not be before dateFrom")

    parsed_sort = _parse_choice(sort, "sort", SORTS) or "date"

    parsed_lat = _parse_float(lat, "lat", -90.0, 90.0)
    parsed_lng = _parse_float(lng, "lng", -180.0, 180.0)
    if (parsed_lat is None) != (parsed_lng is None):
        missing = "lat" if parsed_lat is None else "lng"
        raise _invalid(missing, "lat and lng must be given together")
    if parsed_sort == "distance" and parsed_lat is None:
        raise _invalid("lat", "sort=distance requires lat and lng")

    parsed_bbox: tuple[float, float, float, float] | None = None
    if bbox is not None:
        parts = bbox.split(",")
        numbers: list[float] = []
        for part in parts:
            text = part.strip()
            if not _FLOAT_RE.match(text) or not math.isfinite(float(text)):
                raise _invalid("bbox", "bbox must be minLng,minLat,maxLng,maxLat")
            numbers.append(float(text))
        if len(numbers) != 4 or numbers[0] > numbers[2] or numbers[1] > numbers[3]:
            raise _invalid("bbox", "bbox must be minLng,minLat,maxLng,maxLat")
        parsed_bbox = (numbers[0], numbers[1], numbers[2], numbers[3])

    return EventListQuery(
        keyword=clean_keyword,
        category=parsed_category,
        area=parsed_area,
        date_from=parsed_from,
        date_to=parsed_to,
        sort=parsed_sort,
        lat=parsed_lat,
        lng=parsed_lng,
        bbox=parsed_bbox,
        page=_parse_int(page, "page", 1, MAX_PAGE, 1),
        size=_parse_int(size, "size", 1, MAX_PAGE_SIZE, DEFAULT_PAGE_SIZE),
    )


def parse_map_bounds(
    *,
    min_lat: str | None = None,
    min_lng: str | None = None,
    max_lat: str | None = None,
    max_lng: str | None = None,
) -> MapBounds:
    """Validate the raw `GET /api/events/map` bounds; min > max reports the `max*` field."""
    bounds = MapBounds(
        min_lat=_parse_float(min_lat, "minLat", -90.0, 90.0),
        min_lng=_parse_float(min_lng, "minLng", -180.0, 180.0),
        max_lat=_parse_float(max_lat, "maxLat", -90.0, 90.0),
        max_lng=_parse_float(max_lng, "maxLng", -180.0, 180.0),
    )
    if bounds.min_lat is not None and bounds.max_lat is not None:
        if bounds.min_lat > bounds.max_lat:
            raise _invalid("maxLat", "maxLat must not be less than minLat")
    if bounds.min_lng is not None and bounds.max_lng is not None:
        if bounds.min_lng > bounds.max_lng:
            raise _invalid("maxLng", "maxLng must not be less than minLng")
    return bounds


def parse_event_id(value: str) -> int:
    """A positive integer id, else `404 EVENT_NOT_FOUND`. The raw path text must be digits only."""
    if len(value) <= MAX_EVENT_ID_DIGITS and _INT_RE.fullmatch(value):
        event_id = int(value)
        if 1 <= event_id <= MAX_BIGINT:
            return event_id
    raise _event_not_found()


def _event_not_found() -> AppError:
    return AppError(404, "EVENT_NOT_FOUND", "Event not found")


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------


def _is_range_not_satisfiable(exc: Exception) -> bool:
    """PostgREST answers an offset past the end with PGRST103 (HTTP 416)."""
    return getattr(exc, "code", None) == "PGRST103"


def _fetch_all(build_query: Any, cap: int = FETCH_CAP) -> list[dict[str, Any]]:
    """Run an ordered query in `FETCH_CHUNK` pages until a short page, at most `cap` rows."""
    rows: list[dict[str, Any]] = []
    start = 0
    while start < cap:
        end = min(start + FETCH_CHUNK, cap) - 1
        try:
            chunk = build_query().range(start, end).execute().data or []
        except Exception as exc:
            if _is_range_not_satisfiable(exc):
                break
            raise
        rows.extend(chunk)
        if len(chunk) < end - start + 1:
            break
        start = end + 1
    return rows


def companion_counts(db: Client, event_ids: Iterable[int]) -> dict[int, int]:
    """Active companion posts (`meet_at > now`) per event, batched by `IN_CHUNK` ids."""
    ids = sorted(set(event_ids))
    counts: Counter[int] = Counter()
    if not ids:
        return {}
    now_iso = utcnow().isoformat()
    for i in range(0, len(ids), IN_CHUNK):
        chunk = ids[i : i + IN_CHUNK]
        rows = _fetch_all(
            lambda chunk=chunk: (
                db.table("companion_posts")
                .select("event_id")
                .in_("event_id", chunk)
                .gt("meet_at", now_iso)
                .order("id")
            ),
            cap=COMPANION_FETCH_CAP,
        )
        counts.update(int(row["event_id"]) for row in rows)
    return dict(counts)


def favorite_ids(db: Client, user_id: int | None, event_ids: Iterable[int]) -> set[int]:
    """The ids among `event_ids` the user has a heart on (D13): one query, none when signed out.

    A page holds at most `MAX_PAGE_SIZE` ids, far below `IN_CHUNK`, so one `in_` suffices.
    """
    ids = sorted(set(event_ids))
    if user_id is None or not ids:
        return set()
    rows = (
        db.table("favorites")
        .select("event_id")
        .eq("user_id", user_id)
        .in_("event_id", ids)
        .execute()
        .data
    ) or []
    return {int(row["event_id"]) for row in rows}


def _float_or_none(value: Any) -> float | None:
    return None if value is None else float(value)


def _summary_fields(row: dict[str, Any], companion_count: int) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "title": row["title"],
        "title_ja": row.get("title_ja"),
        "category": row["category"],
        "start_date": to_kst_iso(row["start_date"]),
        "end_date": to_kst_iso(row["end_date"]),
        "venue_name": row["venue_name"],
        "venue_name_ja": row.get("venue_name_ja"),
        "lat": _float_or_none(row.get("lat")),
        "lng": _float_or_none(row.get("lng")),
        "image_url": row.get("image_url"),
        "is_free": bool(row.get("is_free")),
        "companion_count": companion_count,
        "source": row.get("source"),
        "raw_category": row.get("raw_category") or None,
    }


def organizer_fields(row: dict[str, Any]) -> dict[str, str | None]:
    """`organizer` and `organizer_ja` for the list item and the detail (D16), by one rule.

    A blank name or the placeholder `기타` is no organizer: both are None. The Japanese form
    is None when the column is empty, and never stands without the name it translates.
    The map item and the concierge's event do not carry these keys.
    """
    organizer = (row.get("organizer") or "").strip()
    if not organizer or organizer == ORGANIZER_PLACEHOLDER:
        return {"organizer": None, "organizer_ja": None}
    return {"organizer": organizer, "organizer_ja": (row.get("organizer_ja") or "").strip() or None}


def _distance(row: dict[str, Any], lat: float | None, lng: float | None) -> int | None:
    if lat is None or lng is None or row.get("lat") is None or row.get("lng") is None:
        return None
    return haversine_meters(lat, lng, float(row["lat"]), float(row["lng"]))


def _apply_list_filters(query: Any, params: EventListQuery, now: datetime) -> Any:
    if params.category:
        query = query.eq("category", params.category)
    if params.area:
        query = query.eq("area", params.area)
    if params.free_only:
        query = query.eq("is_free", True)
    if params.keyword:
        kw = params.keyword
        query = query.or_(
            f"title.ilike.*{kw}*,title_ja.ilike.*{kw}*,"
            f"venue_name.ilike.*{kw}*,venue_name_ja.ilike.*{kw}*"
        )
    if params.date_from is not None:
        query = query.gte("end_date", kst_day_start_utc(params.date_from).isoformat())
    else:
        # Decision: without dateFrom, only ongoing and upcoming events are listed.
        query = query.gte("end_date", now.isoformat())
    if params.date_to is not None:
        next_day = params.date_to + timedelta(days=1)
        query = query.lt("start_date", kst_day_start_utc(next_day).isoformat())
    if params.bbox is not None:
        min_lng, min_lat, max_lng, max_lat = params.bbox
        query = (
            query.gte("lng", min_lng).lte("lng", max_lng).gte("lat", min_lat).lte("lat", max_lat)
        )
    return query


# --------------------------------------------------------------------------
# Public service functions
# --------------------------------------------------------------------------


def list_events(
    db: Client, params: EventListQuery, user_id: int | None = None
) -> PageResponse[EventListItem]:
    """`GET /api/events`: date sort is paged in the DB, distance sort in memory (cap 5000).

    `user_id` only sets `isFavorite`; it never changes which events are listed.
    """
    now = utcnow()
    offset = (params.page - 1) * params.size

    def base(count: str | None = None) -> Any:
        query = db.table("events").select(SUMMARY_COLUMNS, count=count)
        return _apply_list_filters(query, params, now).order("start_date").order("id")

    if params.sort == "distance":
        rows = _fetch_all(base)
        total = len(rows)
        keyed = [(row, _distance(row, params.lat, params.lng)) for row in rows]
        keyed.sort(
            key=lambda item: (
                item[1] is None,
                item[1] or 0,
                parse_datetime(item[0]["start_date"]),
                int(item[0]["id"]),
            )
        )
        page_items = keyed[offset : offset + params.size]
    else:
        try:
            result = base("exact").range(offset, offset + params.size - 1).execute()
            data = result.data or []
            total = int(result.count) if result.count is not None else offset + len(data)
        except Exception as exc:
            if not _is_range_not_satisfiable(exc):
                raise
            data = []
            count_query = db.table("events").select("id", count="exact")
            total = int(_apply_list_filters(count_query, params, now).limit(1).execute().count or 0)
        page_items = [(row, _distance(row, params.lat, params.lng)) for row in data]

    counts = companion_counts(db, (int(row["id"]) for row, _ in page_items))
    hearts = favorite_ids(db, user_id, (int(row["id"]) for row, _ in page_items))
    items = [
        EventListItem(
            **_summary_fields(row, counts.get(int(row["id"]), 0)),
            distance=distance,
            is_favorite=int(row["id"]) in hearts,
            **organizer_fields(row),
        )
        for row, distance in page_items
    ]
    return PageResponse[EventListItem](items=items, page=params.page, size=params.size, total=total)


def list_map_events(db: Client, bounds: MapBounds) -> EventMapResponse:
    """`GET /api/events/map`: ongoing/upcoming events with coordinates, at most 5000."""
    now_iso = utcnow().isoformat()

    def base() -> Any:
        query = (
            db.table("events")
            .select(SUMMARY_COLUMNS)
            .not_.is_("lat", "null")
            .not_.is_("lng", "null")
            .gte("end_date", now_iso)
        )
        if bounds.min_lat is not None:
            query = query.gte("lat", bounds.min_lat)
        if bounds.max_lat is not None:
            query = query.lte("lat", bounds.max_lat)
        if bounds.min_lng is not None:
            query = query.gte("lng", bounds.min_lng)
        if bounds.max_lng is not None:
            query = query.lte("lng", bounds.max_lng)
        return query.order("start_date").order("id")

    rows = _fetch_all(base)
    counts = companion_counts(db, (int(row["id"]) for row in rows))
    return EventMapResponse(
        items=[EventSummary(**_summary_fields(row, counts.get(int(row["id"]), 0))) for row in rows]
    )


def get_event_detail(db: Client, event_id: int, user_id: int | None) -> EventDetail:
    """`GET /api/events/{eventId}`; unknown id -> `404 EVENT_NOT_FOUND`."""
    rows = db.table("events").select(DETAIL_COLUMNS).eq("id", event_id).limit(1).execute().data
    if not rows:
        raise _event_not_found()
    row = rows[0]

    missions = (
        db.table("missions")
        .select("id", count="exact")
        .eq("event_id", event_id)
        .eq("is_published", True)
        .execute()
    )
    mission_count = int(missions.count) if missions.count is not None else len(missions.data or [])

    status: ParticipationStatus | None = None
    if user_id is not None:
        participation = (
            db.table("participations")
            .select("status")
            .eq("user_id", user_id)
            .eq("event_id", event_id)
            .limit(1)
            .execute()
            .data
        )
        if participation and participation[0].get("status") in PARTICIPATION_STATUSES:
            status = participation[0]["status"]

    counts = companion_counts(db, [event_id])
    is_favorite = event_id in favorite_ids(db, user_id, [event_id])
    return EventDetail(
        **_summary_fields(row, counts.get(event_id, 0)),
        address=row.get("address") or "",
        address_ja=row.get("address_ja"),
        hours=row.get("hours"),
        hours_ja=row.get("hours_ja"),
        fee=row.get("fee"),
        fee_ja=row.get("fee_ja"),
        reservation_required=bool(row.get("reservation_required")),
        how_to_join=row.get("how_to_join"),
        how_to_join_ja=row.get("how_to_join_ja"),
        description=row.get("description") or "",
        description_ja=row.get("description_ja"),
        verification_radius=300
        if row.get("verification_radius") is None
        else int(row["verification_radius"]),
        mission_count=mission_count,
        my_participation_status=status,
        official_url=http_url(row.get("official_url")),  # never javascript:, data:, ...
        is_favorite=is_favorite,
        **organizer_fields(row),
    )
