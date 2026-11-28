"""Hand-checked events (pop-ups, 한일교류 and the like) -> Supabase `events`.

Rows live in `pipelines/data/curated_events.json`: a JSON list, one object per
event, written and checked by a person with a source link per row. The loader
validates every row and refuses the whole file on the first bad one, naming the
row and the field; nothing is written from a file that fails.

Required per row: `external_id` (a stable lowercase slug), `title`, `title_ja`,
`category` (`festival|exhibition|performance`), `start_date` and `end_date`
(`YYYY-MM-DD`, or ISO-8601 with an offset), `venue_name`, `address`, `region`
(a Seoul district such as `서대문구`; it sets `area`), `lat` and `lng` (numbers
inside Seoul; they are not swapped for you), `is_free`, `official_url`
(`http(s)`), and `source_note` (where the row was checked; kept in `source_data`).

Optional: the `*_ja` columns, `hours`, `fee`, `how_to_join`, `description`,
`organizer`, `raw_category`, `image_url` (`http(s)`), `reservation_required`.
Any other key is refused, so a typo cannot be dropped silently.
"""

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.mapping import SEOUL_GU_TO_AREA, VALID_CATEGORIES
from app.core.time import KST, now_kst
from pipelines.seoul_ingest import COLUMN_WIDTHS, _in_seoul, _iso

SOURCE = "curated"
DATA_PATH = Path(__file__).resolve().parent / "data" / "curated_events.json"

REQUIRED_TEXT = ("title", "title_ja", "venue_name", "address", "source_note")
OPTIONAL_TEXT = (
    "venue_name_ja",
    "address_ja",
    "hours",
    "hours_ja",
    "fee",
    "fee_ja",
    "how_to_join",
    "how_to_join_ja",
    "description",
    "description_ja",
    "organizer",
    "raw_category",
)
ALLOWED_KEYS = frozenset(
    {
        "external_id",
        "category",
        "start_date",
        "end_date",
        "region",
        "lat",
        "lng",
        "is_free",
        "official_url",
        "image_url",
        "reservation_required",
        *REQUIRED_TEXT,
        *OPTIONAL_TEXT,
    }
)
# `VARCHAR(n)` widths of the columns a curated row fills (0001_initial_schema.sql).
WIDTHS: dict[str, int] = {
    **COLUMN_WIDTHS,
    "title_ja": 255,
    "venue_name_ja": 255,
    "address_ja": 500,
    "hours_ja": 200,
    "fee_ja": 150,
}
_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
_HTTP_URL = re.compile(r"https?://[^\s/]+\S*")


class CuratedDataError(ValueError):
    """The curated file is not usable. The message names the row and the field."""


def _fail(index: int, row: Any, field: str, problem: str) -> CuratedDataError:
    label = row.get("external_id") if isinstance(row, dict) else None
    where = f"row {index}" + (f" ({label})" if isinstance(label, str) and label else "")
    return CuratedDataError(f"{where}: {field}: {problem}")


def _parse_moment(value: Any, *, end: bool) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=KST)
        except ValueError:
            return None
        return day.replace(hour=23, minute=59, second=59) if end else day
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def validate_row(index: int, row: Any) -> dict[str, Any]:
    """One file row -> a dict of `events` columns, or `CuratedDataError`."""
    if not isinstance(row, dict):
        raise _fail(index, row, "row", "must be a JSON object")
    unknown = sorted(set(row) - ALLOWED_KEYS)
    if unknown:
        raise _fail(index, row, unknown[0], "unknown key")

    external_id = row.get("external_id")
    if not isinstance(external_id, str) or not _SLUG.fullmatch(external_id):
        raise _fail(index, row, "external_id", "must be a lowercase slug (a-z, 0-9, . _ -)")

    values: dict[str, Any] = {}
    for field in (*REQUIRED_TEXT, *OPTIONAL_TEXT):
        value = row.get(field)
        if value is None and field in OPTIONAL_TEXT:
            values[field] = None
            continue
        if not isinstance(value, str) or not value.strip():
            raise _fail(index, row, field, "must be a non-empty string")
        text = value.strip()
        width = WIDTHS.get(field)
        if width is not None and len(text) > width:
            raise _fail(index, row, field, f"longer than {width} characters")
        values[field] = text

    category = row.get("category")
    if category not in VALID_CATEGORIES:
        raise _fail(index, row, "category", f"must be one of {', '.join(VALID_CATEGORIES)}")
    region = row.get("region")
    if region not in SEOUL_GU_TO_AREA:
        raise _fail(index, row, "region", "must be a Seoul district such as 서대문구")

    start = _parse_moment(row.get("start_date"), end=False)
    if start is None:
        raise _fail(index, row, "start_date", "must be YYYY-MM-DD or ISO-8601 with an offset")
    end = _parse_moment(row.get("end_date"), end=True)
    if end is None:
        raise _fail(index, row, "end_date", "must be YYYY-MM-DD or ISO-8601 with an offset")
    if end < start:
        raise _fail(index, row, "end_date", "is before start_date")

    lat, lng = _number(row.get("lat")), _number(row.get("lng"))
    if lat is None or lng is None:
        raise _fail(index, row, "lat/lng", "must both be numbers")
    if not _in_seoul(lat, lng):
        hint = " (lat and lng look swapped)" if _in_seoul(lng, lat) else ""
        raise _fail(index, row, "lat/lng", f"outside Seoul{hint}")

    is_free = row.get("is_free")
    if not isinstance(is_free, bool):
        raise _fail(index, row, "is_free", "must be true or false")
    if is_free and (values["fee"] or values["fee_ja"]):
        raise _fail(index, row, "fee", "must be empty when is_free is true")
    reservation = row.get("reservation_required", False)
    if not isinstance(reservation, bool):
        raise _fail(index, row, "reservation_required", "must be true or false")

    official_url = row.get("official_url")
    if not isinstance(official_url, str) or not _HTTP_URL.fullmatch(official_url.strip()):
        raise _fail(index, row, "official_url", "must be an http(s) URL")
    image_url = row.get("image_url")
    if image_url is not None and (
        not isinstance(image_url, str) or not _HTTP_URL.fullmatch(image_url.strip())
    ):
        raise _fail(index, row, "image_url", "must be an http(s) URL")

    source_note = values.pop("source_note")
    return {
        "source": SOURCE,
        "external_id": external_id,
        **{field: values[field] for field in ("title", "title_ja", "venue_name", "address")},
        **{field: values[field] for field in OPTIONAL_TEXT if field != "raw_category"},
        "category": category,
        "raw_category": values["raw_category"] or "curated",
        "area": SEOUL_GU_TO_AREA[region],
        "region": region,
        "start_date": _iso(start),
        "end_date": _iso(end),
        "is_free": is_free,
        "reservation_required": reservation,
        "lat": lat,
        "lng": lng,
        "image_url": image_url.strip() if isinstance(image_url, str) else None,
        "official_url": official_url.strip(),
        "description": values["description"] or "",
        "organizer": values["organizer"] or "",
        "source_data": {"source_note": source_note, "official_url": official_url.strip()},
    }


def validate_rows(rows: Any) -> list[dict[str, Any]]:
    """Every row of the file as `events` columns, or `CuratedDataError` on the first bad one."""
    if not isinstance(rows, list):
        raise CuratedDataError("the file must hold a JSON list of rows")
    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows, start=1):
        event = validate_row(index, row)
        if event["external_id"] in seen:
            raise _fail(index, row, "external_id", "appears twice in the file")
        seen.add(event["external_id"])
        events.append(event)
    return events


def load_curated(path: Path = DATA_PATH, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Read and validate the file. Returns the rows ready for `upsert_events`."""
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CuratedDataError(f"{Path(path).name}: file not found") from None
    except ValueError as exc:
        raise CuratedDataError(f"{Path(path).name}: not valid JSON ({exc.args[0]})") from None
    events = validate_rows(rows)
    stamp = _iso(now or now_kst())
    return [{**event, "synced_at": stamp, "updated_at": stamp} for event in events]


def count_ended(events: Sequence[Mapping[str, Any]], *, now: datetime | None = None) -> int:
    moment = now or now_kst()
    return sum(1 for event in events if datetime.fromisoformat(event["end_date"]) < moment)
