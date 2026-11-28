"""popup-map-kr static JSON API (pop-up stores) -> Supabase `events`.

`GET https://shynewsky.github.io/popup-map-kr/api/v1/popups.json`, a personal
project (github.com/shynewsky/popup-map-kr) that collects the public listings
of 데이포유 and 팝플리 every Sunday for the following Monday to Sunday. No key.

Licence: "Source-dependent. Each record includes its source URL." So the
record's source URL goes in `official_url`, its provenance (`source`, `sources`,
`confidence`, `verificationStatus`) stays in `source_data`, and images are
referenced by URL only, never copied.

Kept by default (each rule counts what it dropped, in this order): a record with
an id, a title and a start date (`dropped`), `region == "서울"` (`outside_seoul`),
`confidence >= CONFIDENCE_FLOOR` (`low_confidence`), a period that has not ended
(`ended`). Coordinates outside Seoul are stored as NULL (`without_coords`).
"""

import json
import re
import time
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

import httpx

from app.core.mapping import SEOUL_GU_TO_AREA, EventCategory, map_seoul_area
from app.core.time import KST, now_kst
from pipelines import seoul_ingest
from pipelines.seoul_ingest import UNKNOWN_VENUE, _fit, _iso, _text

SOURCE = "popup_map_kr"
URL = "https://shynewsky.github.io/popup-map-kr/api/v1/popups.json"
HTTP_TIMEOUT_SECONDS = 30.0
SEOUL_REGION = "서울"

# Records below this confidence are left out. Seen 2026-11-28 for Seoul: 0.74 for every
# 데이포유 record, 0.82 for every 팝플리 record, so 0.7 keeps both and drops weaker guesses.
CONFIDENCE_FLOOR = 0.7

# The contract has no pop-up category. Pop-ups are visited like a small exhibition,
# so every class maps to `exhibition` until the owner decides otherwise (one line each).
POPUP_CATEGORY_TO_CATEGORY: dict[str, EventCategory] = {
    "전시·체험": "exhibition",
    "캐릭터·IP": "exhibition",
    "패션": "exhibition",
    "뷰티": "exhibition",
    "푸드": "exhibition",
    "리빙": "exhibition",
    "기타": "exhibition",
}
DEFAULT_POPUP_CATEGORY: EventCategory = "exhibition"

# Pop-ups are free to enter (owner's decision, 2026-11-28 16:08 KST), so rows are stored
# with `is_free=true` and no fee text. These texts are used by `tour_ingest`, whose list
# gives no price.
FEE_UNKNOWN = "요금은 공식 안내를 확인하세요"
FEE_UNKNOWN_JA = "料金は公式案内をご確認ください"

_GU_IN_ADDRESS = re.compile(r"(\S+구)(?=\s|$)")


class PopupApiError(RuntimeError):
    """A failed fetch of the pop-up feed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


def _parse_date(value: Any) -> datetime | None:
    text = value.strip()[:10] if isinstance(value, str) else ""
    try:
        return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=KST)
    except ValueError:
        return None


def _http_url(value: Any) -> str | None:
    text = value.strip() if isinstance(value, str) else ""
    return text if re.match(r"https?://", text) else None


def district(address: str) -> str:
    """The Seoul district named in an address such as `서울 성동구 성수이로 74`, or ``."""
    for match in _GU_IN_ADDRESS.finditer(address):
        if match.group(1) in SEOUL_GU_TO_AREA:
            return match.group(1)
    return ""


def map_category(raw: str) -> EventCategory:
    return POPUP_CATEGORY_TO_CATEGORY.get(raw, DEFAULT_POPUP_CATEGORY)


def confidence(record: Mapping[str, Any]) -> float | None:
    value = record.get("confidence")
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_record(
    record: Mapping[str, Any], *, now: datetime | None = None
) -> dict[str, Any] | None:
    """One record -> a dict of `events` columns, or None without an id, title or start.

    No `*_ja` column but `fee_ja` (always null) is written, so an update keeps translations.
    Every dict has the same keys.
    """
    record_id = _text(record, "id")
    title = _text(record, "title")
    period = record.get("period") if isinstance(record.get("period"), dict) else {}
    start = _parse_date(period.get("start"))
    if not record_id or not title or start is None:
        return None
    end = _parse_date(period.get("end"))
    if end is None or end < start:
        end = start
    end = end.replace(hour=23, minute=59, second=59)

    venue = record.get("venue") if isinstance(record.get("venue"), dict) else {}
    lat, lng = seoul_ingest.normalize_coords(venue.get("latitude"), venue.get("longitude"))
    address = _text(venue, "address")
    gu = district(address)
    raw = _text(record, "category")
    source = record.get("source") if isinstance(record.get("source"), dict) else {}
    stamp = _iso(now or now_kst())

    return {
        "source": SOURCE,
        "external_id": record_id,
        "title": _fit("title", title),
        "category": map_category(raw),
        "raw_category": _fit("raw_category", f"팝업/{raw}" if raw else "팝업"),
        "area": map_seoul_area(gu),
        "region": _fit("region", gu),
        "start_date": _iso(start),
        "end_date": _iso(end),
        "venue_name": _fit("venue_name", _text(venue, "name") or address or UNKNOWN_VENUE),
        "address": _fit("address", address),
        "hours": None,
        "is_free": True,
        "fee": None,
        "fee_ja": None,
        "how_to_join": None,
        "description": "",
        "lat": lat,
        "lng": lng,
        "image_url": _http_url(record.get("imageUrl")),
        "organizer": _fit("organizer", _text(record, "brandName")),
        "official_url": _http_url(source.get("url")),
        "source_data": dict(record),
        "synced_at": stamp,
        "updated_at": stamp,
    }


def records_of(payload: Any) -> list[dict[str, Any]]:
    """The record list of the feed (`{"items": [...]}`, or a bare list)."""
    items = payload.get("items") if isinstance(payload, dict) else payload
    return [item for item in items or [] if isinstance(item, dict)]


def transform_records(
    records: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    include_ended: bool = False,
    confidence_floor: float = CONFIDENCE_FLOOR,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse and filter records. Returns the events to store and what each rule dropped.

    `stats["confidence"]` counts every Seoul record by its confidence value.
    """
    moment = now or now_kst()
    stats: dict[str, Any] = {
        "fetched": 0,
        "dropped": 0,
        "outside_seoul": 0,
        "low_confidence": 0,
        "ended": 0,
        "without_coords": 0,
        "confidence": {},
    }
    events: list[dict[str, Any]] = []
    for record in records:
        stats["fetched"] += 1
        event = parse_record(record, now=moment)
        if event is None:
            stats["dropped"] += 1
            continue
        if _text(record, "region") != SEOUL_REGION:
            stats["outside_seoul"] += 1
            continue
        score = confidence(record)
        label = "none" if score is None else f"{score:g}"
        stats["confidence"][label] = stats["confidence"].get(label, 0) + 1
        if score is None or score < confidence_floor:
            stats["low_confidence"] += 1
            continue
        if not include_ended and datetime.fromisoformat(event["end_date"]) < moment:
            stats["ended"] += 1
            continue
        if event["lat"] is None:
            stats["without_coords"] += 1
        events.append(event)
    stats["parsed"] = len(events)
    return events, stats


def fetch_records(
    *,
    client: httpx.Client | None = None,
    url: str = URL,
    attempts: int = 3,
    backoff_seconds: float = 2.0,
) -> list[dict[str, Any]]:
    """Every record of the feed. Transport errors, 5xx and broken JSON are retried."""
    if client is None:
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=True) as owned:
            return fetch_records(
                client=owned, url=url, attempts=attempts, backoff_seconds=backoff_seconds
            )
    reason = "no attempt was made"
    for attempt in range(1, attempts + 1):
        try:
            with seoul_ingest.quiet_http_logs():
                response = client.get(url)
        except httpx.HTTPError as exc:
            reason = type(exc).__name__
        else:
            if 400 <= response.status_code < 500:
                raise PopupApiError(f"HTTP-{response.status_code}", "the feed was not found")
            if response.status_code >= 500:
                reason = f"HTTP {response.status_code}"
            else:
                try:
                    return records_of(json.loads(response.text))
                except ValueError:
                    reason = "response body is not valid JSON"
        if attempt < attempts:
            time.sleep(backoff_seconds * attempt)
    raise PopupApiError("NETWORK", f"request failed after {attempts} attempts ({reason})")


def format_stats(stats: Mapping[str, Any]) -> str:
    keys = ("fetched", "dropped", "outside_seoul", "low_confidence", "ended", "without_coords")
    line = " ".join(f"{key}={stats.get(key, 0)}" for key in keys)
    scores = stats.get("confidence") or {}
    if scores:
        line += " confidence=" + ",".join(f"{k}:{v}" for k, v in sorted(scores.items()))
    return line
