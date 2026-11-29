"""D2 contract tests: LINE/demo auth, events list/map/detail and geo helpers.

Written from the wire contract (docs/SPEC.md §2-§3, docs/domains/D2-events-auth.md),
not from the implementation. No network and no database:

* Supabase is replaced by `_FakeSupabase`, an in-memory fake of exactly the
  supabase-py query surface D2 is allowed to use. It records every executed
  query so tests can check query counts (no N+1).
* Like PostgREST/Supabase, the fake answers at most `max_rows` rows per request
  (default 1000), raises `PGRST103` (HTTP 416) for a `range()` offset past the end,
  and raises `23505` on a duplicate `users.line_user_id`.
* LINE is replaced by `httpx.MockTransport` through `app.services.line_auth._http_client`.

Event dates are relative to "now" so the tests do not rot. App modules that D2
owns are imported lazily, so collection works even while they are being written.
"""

import importlib
import logging
import math
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.core.config import get_settings
from app.core.security import create_access_token, decode_access_token
from app.db.supabase import get_supabase

KST = timezone(timedelta(hours=9))
KST_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00$")

LINE_CHANNEL_ID = "1234567890"
LINE_CHANNEL_SECRET = "test-line-channel-secret-not-real"
REDIRECT_URI = "http://localhost:5173/login"
OTHER_REDIRECT_URI = "https://app.example.test/login"
LINE_TOKEN_URL = "https://api.line.me/oauth2/v2.1/token"
LINE_VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"
LINE_AUTHORIZE_URL = "https://access.line.me/oauth2/v2.1/authorize"

KOREC = (37.5582, 126.9370)

SUMMARY_KEYS = {
    "id",
    "title",
    "titleJa",
    "category",
    "startDate",
    "endDate",
    "venueName",
    "venueNameJa",
    "lat",
    "lng",
    "imageUrl",
    "isFree",
    "companionCount",
    "source",
    "rawCategory",
}
# D13: the caller's heart, on the list item and the detail only (not on the map summary).
FAVORITE_KEYS = {"isFavorite"}
# D16: the organizer and its Japanese form, on the list item and the detail (not on the map).
ORGANIZER_KEYS = {"organizer", "organizerJa"}
LIST_ITEM_KEYS = SUMMARY_KEYS | {"distance"} | FAVORITE_KEYS | ORGANIZER_KEYS
DETAIL_KEYS = SUMMARY_KEYS | {
    "officialUrl",
    "organizer",
    "address",
    "addressJa",
    "hours",
    "hoursJa",
    "fee",
    "feeJa",
    "reservationRequired",
    "howToJoin",
    "howToJoinJa",
    "description",
    "descriptionJa",
    "verificationRadius",
    "missionCount",
    "myParticipationStatus",
}
DETAIL_KEYS |= FAVORITE_KEYS | ORGANIZER_KEYS
LOGIN_KEYS = {"accessToken", "expiresAt", "user"}
LOGIN_USER_KEYS = {"id", "displayName", "pictureUrl", "avatarEmoji"}


# --------------------------------------------------------------------------
# In-memory Supabase fake (allowed supabase-py query surface only)
# --------------------------------------------------------------------------

_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}.*)?$")

# Columns with a UNIQUE constraint usable as an ON CONFLICT target, per table.
_CONFLICT_TARGETS: dict[str, set[str]] = {
    "users": {"line_user_id", "email", "id"},
    "participations": {"user_id,event_id", "id"},
}

_TABLE_DEFAULTS: dict[str, dict[str, Any]] = {
    "users": {
        "provider": "demo",
        "line_user_id": None,
        "email": None,
        "picture_url": None,
        "bio": "",
        "language": "ja",
        "is_admin": False,
    },
}


def _normalize(value: Any) -> Any:
    """Timestamps (datetime or ISO-8601 string) become aware UTC datetimes."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, str) and _TIMESTAMP.match(value):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
        return _normalize(parsed)
    return value


def _coerce_pair(row_value: Any, filter_value: Any) -> tuple[Any, Any]:
    """PostgREST compares typed columns; emulate the casts a filter string would get."""
    a, b = _normalize(row_value), _normalize(filter_value)
    if isinstance(a, datetime) or isinstance(b, datetime):
        if not (isinstance(a, datetime) and isinstance(b, datetime)):
            raise AssertionError(
                f"timestamp compared with non-timestamp: {row_value!r} vs {filter_value!r}"
            )
        return a, b
    if isinstance(a, bool) and isinstance(b, str):
        return a, b.lower() == "true"
    if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, str):
        return a, float(b)
    return a, b


def _like_regex(pattern: str) -> re.Pattern[str]:
    """ILIKE as in Postgres: `%` (or PostgREST's `*`) is any run, `_` is one character."""
    parts = []
    for char in pattern:
        if char in "*%":
            parts.append(".*")
        elif char == "_":
            parts.append(".")
        else:
            parts.append(re.escape(char))
    return re.compile("".join(parts), re.IGNORECASE | re.DOTALL)


class _Result:
    def __init__(self, data: list[dict[str, Any]], count: int | None = None) -> None:
        self.data = data
        self.count = count


class _Query:
    def __init__(self, db: "_FakeSupabase", table: str) -> None:
        self.db = db
        self.table_name = table
        self.op: str | None = None
        self.columns: str = "*"
        self.count_mode: str | None = None
        self.payload: Any = None
        self.on_conflict: str | None = None
        self.filters: list[tuple[str, str, Any, bool]] = []
        self.or_filters: list[str] = []
        self.orders: list[tuple[str, bool]] = []
        self.range_: tuple[int, int] | None = None
        self.limit_n: int | None = None
        self._negate_next = False

    # -- operations ---------------------------------------------------------
    def select(self, columns: str = "*", count: str | None = None, **_: Any) -> "_Query":
        assert count in (None, "exact"), f"unsupported count mode {count!r}"
        self.op, self.columns, self.count_mode = "select", columns, count
        return self

    def insert(self, row: Any, **_: Any) -> "_Query":
        self.op, self.payload = "insert", row
        return self

    def upsert(self, row: Any, on_conflict: str = "", **_: Any) -> "_Query":
        allowed = _CONFLICT_TARGETS.get(self.table_name, {"id"})
        if on_conflict.replace(" ", "") not in allowed:
            raise AssertionError(
                f"42P10: no unique constraint on {self.table_name}({on_conflict!r})"
            )
        self.op, self.payload, self.on_conflict = "upsert", row, on_conflict.replace(" ", "")
        return self

    # -- filters ------------------------------------------------------------
    def _add(self, kind: str, column: str, value: Any) -> "_Query":
        self.filters.append((kind, column, value, self._negate_next))
        self._negate_next = False
        return self

    def eq(self, column: str, value: Any) -> "_Query":
        return self._add("eq", column, value)

    def in_(self, column: str, values: Any) -> "_Query":
        return self._add("in", column, list(values))

    def gt(self, column: str, value: Any) -> "_Query":
        return self._add("gt", column, value)

    def gte(self, column: str, value: Any) -> "_Query":
        return self._add("gte", column, value)

    def lt(self, column: str, value: Any) -> "_Query":
        return self._add("lt", column, value)

    def lte(self, column: str, value: Any) -> "_Query":
        return self._add("lte", column, value)

    def is_(self, column: str, value: Any) -> "_Query":
        assert value in (None, "null"), f"is_ only supports null, got {value!r}"
        return self._add("is_null", column, None)

    @property
    def not_(self) -> "_Query":
        self._negate_next = True
        return self

    def or_(self, filters: str, **_: Any) -> "_Query":
        self.or_filters.append(filters)
        return self

    # -- modifiers ----------------------------------------------------------
    def order(self, column: str, desc: bool = False, **_: Any) -> "_Query":
        self.orders.append((column, desc))
        return self

    def range(self, start: int, end: int, **_: Any) -> "_Query":
        self.range_ = (start, end)
        return self

    def limit(self, n: int, **_: Any) -> "_Query":
        self.limit_n = n
        return self

    # -- evaluation ---------------------------------------------------------
    def _check_column(self, column: str) -> None:
        known = self.db.columns.get(self.table_name)
        if known is not None and column not in known:
            raise AssertionError(f"42703: column {self.table_name}.{column} does not exist")

    def _filter_ok(self, row: dict[str, Any], kind: str, column: str, value: Any) -> bool:
        self._check_column(column)
        current = row.get(column)
        if kind == "is_null":
            return current is None
        if current is None:
            return False  # SQL NULL never satisfies a comparison
        if kind == "in":
            return any(a == b for a, b in (_coerce_pair(current, item) for item in value))
        a, b = _coerce_pair(current, value)
        if kind == "eq":
            return a == b
        if kind == "gt":
            return a > b
        if kind == "gte":
            return a >= b
        if kind == "lt":
            return a < b
        if kind == "lte":
            return a <= b
        raise AssertionError(f"unsupported filter {kind}")

    def _or_ok(self, row: dict[str, Any], expression: str) -> bool:
        for clause in expression.split(","):
            column, operator, pattern = clause.split(".", 2)
            if operator != "ilike":
                raise AssertionError(f"or_ is only allowed with ilike clauses, got {clause!r}")
            self._check_column(column)
            current = row.get(column)
            if isinstance(current, str) and _like_regex(pattern).fullmatch(current):
                return True
        return False

    def _match(self, row: dict[str, Any]) -> bool:
        for kind, column, value, negate in self.filters:
            if self._filter_ok(row, kind, column, value) == negate:
                return False
        return all(self._or_ok(row, expression) for expression in self.or_filters)

    def _sorted(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for column, desc in reversed(self.orders):
            self._check_column(column)
            present = [r for r in rows if r.get(column) is not None]
            missing = [r for r in rows if r.get(column) is None]
            present.sort(key=lambda r, c=column: _normalize(r[c]), reverse=desc)
            # PostgreSQL default: NULLS LAST for ASC, NULLS FIRST for DESC.
            rows = missing + present if desc else present + missing
        return rows

    def _project(self, row: dict[str, Any]) -> dict[str, Any]:
        if self.columns.strip() == "*":
            return dict(row)
        names = [name.strip() for name in self.columns.split(",") if name.strip()]
        for name in names:
            self._check_column(name)
        return {name: row.get(name) for name in names}

    def _record(self) -> None:
        self.db.queries.append(
            {
                "table": self.table_name,
                "op": self.op,
                "columns": self.columns,
                "count": self.count_mode,
                "filters": [(k, c, v, n) for k, c, v, n in self.filters],
                "or": list(self.or_filters),
                "order": list(self.orders),
                "range": self.range_,
                "limit": self.limit_n,
                "payload": self.payload,
                "on_conflict": self.on_conflict,
            }
        )

    def execute(self) -> _Result:
        self._record()
        rows = self.db.tables.setdefault(self.table_name, [])
        if self.op == "select":
            found = self._sorted([row for row in rows if self._match(row)])
            total = len(found) if self.count_mode == "exact" else None
            if self.range_ is not None:
                start, end = self.range_
                if start > 0 and start >= len(found):
                    # PostgREST answers HTTP 416 for an offset past the last row.
                    self.db.range_errors += 1
                    raise APIError(
                        {"code": "PGRST103", "message": "Requested range not satisfiable"}
                    )
                found = found[start : end + 1]
            if self.limit_n is not None:
                found = found[: self.limit_n]
            found = found[: self.db.max_rows]  # Supabase's per-response row cap
            return _Result([self._project(row) for row in found], total)

        items = self.payload if isinstance(self.payload, list) else [self.payload]
        written: list[dict[str, Any]] = []
        for item in items:
            for column in item:
                self._check_column(column)
            if self.op == "upsert":
                keys = self.on_conflict.split(",")  # type: ignore[union-attr]
                existing = next(
                    (r for r in rows if all(r.get(k) == item.get(k) for k in keys)),
                    None,
                )
                if existing is not None:
                    existing.update(item)
                    existing["updated_at"] = datetime.now(UTC).isoformat()
                    written.append(existing)
                    continue
            elif self.op != "insert":
                raise AssertionError(f"unsupported operation {self.op!r}")
            written.append(self.db.insert_row(self.table_name, item))
        return _Result([dict(row) for row in written])


class _FakeSupabase:
    def __init__(self, max_rows: int = 1000) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.columns: dict[str, set[str]] = {}
        self.queries: list[dict[str, Any]] = []
        self.max_rows = max_rows
        self.range_errors = 0
        # Test hook run before each inserted row is stored, e.g. to simulate a race.
        self.before_insert: Callable[[str, dict[str, Any]], None] | None = None

    def table(self, name: str) -> _Query:
        return _Query(self, name)

    def seed(self, table: str, rows: list[dict[str, Any]], columns: set[str]) -> None:
        self.columns[table] = set(columns)
        self.tables[table] = [dict(row) for row in rows]

    def insert_row(self, table: str, item: dict[str, Any]) -> dict[str, Any]:
        if self.before_insert is not None:
            self.before_insert(table, item)
        rows = self.tables.setdefault(table, [])
        if table == "users" and item.get("line_user_id") is not None:
            if any(r.get("line_user_id") == item["line_user_id"] for r in rows):
                raise APIError(
                    {
                        "code": "23505",
                        "message": "duplicate key value violates unique constraint "
                        '"users_line_user_id_key"',
                    }
                )
        now = datetime.now(UTC).isoformat()
        row = {**_TABLE_DEFAULTS.get(table, {}), **item}
        row["id"] = max((r["id"] for r in rows), default=0) + 1
        row.setdefault("created_at", now)
        row.setdefault("updated_at", now)
        rows.append(row)
        return row

    def queries_for(self, table: str) -> list[dict[str, Any]]:
        return [q for q in self.queries if q["table"] == table]


# --------------------------------------------------------------------------
# Seed data (relative to now)
# --------------------------------------------------------------------------

EVENT_COLUMNS = {
    "id", "source", "external_id", "title", "title_ja", "category", "raw_category",
    "area", "region", "start_date", "end_date", "venue_name", "venue_name_ja",
    "address", "address_ja", "hours", "hours_ja", "is_free", "fee", "fee_ja",
    "reservation_required", "how_to_join", "how_to_join_ja", "description",
    "description_ja", "lat", "lng", "verification_radius", "image_url", "organizer",
    "organizer_ja", "official_url", "source_data", "synced_at", "created_at", "updated_at",
}  # fmt: skip
USER_COLUMNS = {
    "id", "provider", "line_user_id", "email", "display_name", "picture_url", "bio",
    "language", "is_admin", "created_at", "updated_at", "avatar_emoji",
}  # fmt: skip
COMPANION_COLUMNS = {
    "id", "event_id", "author_id", "intro", "meet_at", "capacity", "created_at", "updated_at",
}  # fmt: skip
MISSION_COLUMNS = {
    "id", "event_id", "title", "title_ja", "description", "description_ja",
    "verification_method", "required", "sort_order", "is_published", "created_at",
    "updated_at",
}  # fmt: skip
PARTICIPATION_COLUMNS = {
    "id", "user_id", "event_id", "status", "joined_at", "verified_at", "completed_at",
    "created_at", "updated_at",
}  # fmt: skip


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat()


def _event(event_id: int, now: datetime, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": event_id,
        "source": "seed",
        "external_id": f"test-{event_id}",
        "title": f"Event {event_id}",
        "title_ja": None,
        "category": "festival",
        "raw_category": "축제-문화/예술",
        "area": "jongno-jung",
        "region": "종로구",
        "start_date": _iso(now - timedelta(days=1)),
        "end_date": _iso(now + timedelta(days=1)),
        "venue_name": f"Venue {event_id}",
        "venue_name_ja": None,
        "address": f"Seoul address {event_id}",
        "address_ja": None,
        "hours": None,
        "hours_ja": None,
        "is_free": True,
        "fee": None,
        "fee_ja": None,
        "reservation_required": False,
        "how_to_join": None,
        "how_to_join_ja": None,
        "description": f"Description {event_id}",
        "description_ja": None,
        "lat": 37.57,
        "lng": 126.98,
        "verification_radius": 300,
        "image_url": None,
        "organizer": "",
        "organizer_ja": None,
        "official_url": None,
        "source_data": {"raw": "internal"},
        "synced_at": None,
        "created_at": _iso(now - timedelta(days=30)),
        "updated_at": _iso(now - timedelta(days=30)),
    }
    row.update(overrides)
    return row


def _seed_events(now: datetime) -> list[dict[str, Any]]:
    d = timedelta(days=1)
    return [
        _event(
            1, now,
            title="Shinchon Light Festival", title_ja="新村ライトフェスティバル",
            category="festival", area="mapo-seodaemun", region="서대문구",
            start_date=_iso(now - 1 * d), end_date=_iso(now + 8 * d),
            venue_name="KOREC Hall", venue_name_ja="KOREC ホール",
            address="서울 서대문구 신촌로", address_ja="ソウル西大門区新村路",
            hours="10:00-18:00", hours_ja="10:00〜18:00", is_free=False,
            fee="5,000원", fee_ja="5,000ウォン", reservation_required=True,
            how_to_join="현장 접수", how_to_join_ja="当日受付",
            description="빛 축제", description_ja="光の祭り",
            lat=KOREC[0], lng=KOREC[1], verification_radius=500,
            image_url="https://img.example.test/1.jpg",
        ),
        _event(
            2, now,
            title="Jongno Art Week", category="exhibition", area="jongno-jung",
            start_date=_iso(now + 2 * d), end_date=_iso(now + 10 * d),
            venue_name="Insadong Gallery", lat=37.5704, lng=126.9920,
        ),
        _event(
            3, now,
            title="Jamsil Concert", category="performance", area="gangnam-songpa",
            region="송파구", start_date=_iso(now + 5 * d), end_date=_iso(now + 6 * d),
            venue_name="Olympic Arena", venue_name_ja="オリンピックアリーナ",
            lat=37.5112, lng=127.0981,
        ),
        _event(
            4, now,
            title="Yeouido Night Market", category="festival", area="yongsan-yeouido",
            region="영등포구", start_date=_iso(now + 3 * d), end_date=_iso(now + 4 * d),
            venue_name="Hangang Park", lat=None, lng=None,
        ),
        _event(
            5, now,
            title="Past Exhibition", category="exhibition", area="jongno-jung",
            start_date=_iso(now - 20 * d), end_date=_iso(now - 10 * d),
            venue_name="Old Museum", lat=37.5796, lng=126.9770,
        ),
        _event(
            6, now,
            title="Itaewon Jazz Night", category="performance", area="yongsan-yeouido",
            region="용산구", start_date=_iso(now + 1 * d), end_date=_iso(now + 2 * d),
            venue_name="Blue Note Club", venue_name_ja="ブルーノートクラブ",
            lat=37.5340, lng=126.9940,
        ),
    ]  # fmt: skip


# Ongoing or upcoming events (end_date >= now): every event except id 5.
ACTIVE_IDS = {1, 2, 3, 4, 6}
# start_date ascending, then id.
ACTIVE_BY_DATE = [1, 6, 2, 4, 3]
# Events with coordinates that have not ended.
MAP_IDS_BY_DATE = [1, 6, 2, 3]


def _companion(post_id: int, event_id: int, meet_at: datetime) -> dict[str, Any]:
    return {
        "id": post_id,
        "event_id": event_id,
        "author_id": 100 + post_id,
        "intro": "Let's go together",
        "meet_at": _iso(meet_at),
        "capacity": 3,
        "created_at": _iso(meet_at - timedelta(days=2)),
        "updated_at": _iso(meet_at - timedelta(days=2)),
    }


def _mission(mission_id: int, event_id: int, published: bool) -> dict[str, Any]:
    return {
        "id": mission_id,
        "event_id": event_id,
        "title": f"Mission {mission_id}",
        "title_ja": None,
        "description": "",
        "description_ja": None,
        "verification_method": "photo",
        "required": True,
        "sort_order": mission_id,
        "is_published": published,
        "created_at": "2026-11-01T00:00:00+00:00",
        "updated_at": "2026-11-01T00:00:00+00:00",
    }


def _participation(pid: int, user_id: int, event_id: int, status: str) -> dict[str, Any]:
    return {
        "id": pid,
        "user_id": user_id,
        "event_id": event_id,
        "status": status,
        "joined_at": "2026-11-01T00:00:00+00:00",
        "verified_at": None,
        "completed_at": None,
        "created_at": "2026-11-01T00:00:00+00:00",
        "updated_at": "2026-11-01T00:00:00+00:00",
    }


EXPECTED_COMPANION_COUNTS = {1: 2, 2: 0, 3: 1, 4: 0, 5: 0, 6: 0}
PARTICIPANT_USER_ID = 7
OTHER_USER_ID = 8


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Dummy, test-only settings; nothing real is read and no network is used."""
    for name in (
        "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_ANON_KEY",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JWT_SECRET_KEY", "test-only-jwt-secret-not-real-0123456789abcdef")
    monkeypatch.setenv("LINE_CHANNEL_ID", LINE_CHANNEL_ID)
    monkeypatch.setenv("LINE_CHANNEL_SECRET", LINE_CHANNEL_SECRET)
    monkeypatch.setenv("LINE_REDIRECT_URIS", f"{REDIRECT_URI},{OTHER_REDIRECT_URI}")
    monkeypatch.setenv("DEMO_LOGIN_ENABLED", "true")
    monkeypatch.setenv("API_PREFIX", "/api")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _set_env(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    get_settings.cache_clear()


@pytest.fixture
def now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def fake_db(now: datetime) -> _FakeSupabase:
    db = _FakeSupabase()
    db.seed("events", _seed_events(now), EVENT_COLUMNS)
    db.seed("users", [], USER_COLUMNS)
    db.seed(
        "companion_posts",
        [
            _companion(1, 1, now + timedelta(days=1)),
            _companion(2, 1, now + timedelta(hours=2)),
            _companion(3, 1, now - timedelta(hours=1)),  # already met: not counted
            _companion(4, 2, now - timedelta(days=1)),  # already met: not counted
            _companion(5, 3, now + timedelta(days=4)),
        ],
        COMPANION_COLUMNS,
    )
    db.seed(
        "missions",
        [_mission(1, 1, True), _mission(2, 1, True), _mission(3, 1, False), _mission(4, 3, False)],
        MISSION_COLUMNS,
    )
    db.seed(
        "participations",
        [
            _participation(1, PARTICIPANT_USER_ID, 1, "verified"),
            _participation(2, OTHER_USER_ID, 1, "joined"),
            _participation(3, OTHER_USER_ID, 3, "completed"),
        ],
        PARTICIPATION_COLUMNS,
    )
    return db


@pytest.fixture
def client(fake_db: _FakeSupabase) -> Iterator[TestClient]:
    main = importlib.import_module("app.main")
    app = main.create_app()
    app.dependency_overrides[get_supabase] = lambda: fake_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


class _LineMock:
    """Records every request sent to LINE and answers with configurable responses."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_response: Callable[[httpx.Request], httpx.Response] = lambda _: httpx.Response(
            200,
            json={
                "access_token": "line-access-token-dummy",
                "expires_in": 2592000,
                "id_token": "line-id-token-dummy",
                "refresh_token": "line-refresh-token-dummy",
                "scope": "profile openid",
                "token_type": "Bearer",
            },
        )
        self.verify_payload: dict[str, Any] = {
            "iss": "https://access.line.me",
            "sub": "U-line-user-1",
            "aud": LINE_CHANNEL_ID,
            "exp": 4102444800,
            "iat": 1700000000,
            "name": "Taro",
            "picture": "https://profile.line-scdn.net/taro",
        }
        self.verify_response: Callable[[httpx.Request], httpx.Response] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url).split("?")[0]
        if url == LINE_TOKEN_URL:
            return self.token_response(request)
        if url == LINE_VERIFY_URL:
            if self.verify_response is not None:
                return self.verify_response(request)
            payload = dict(self.verify_payload)
            # By default echo the nonce that was sent, as LINE does for a matching id_token.
            payload.setdefault("nonce", _form(request).get("nonce"))
            return httpx.Response(200, json=payload)
        return httpx.Response(404, json={"error": "unexpected test URL"})

    def form_of(self, url: str) -> dict[str, str]:
        matches = [r for r in self.requests if str(r.url).split("?")[0] == url]
        assert len(matches) == 1, f"expected exactly one request to {url}, got {len(matches)}"
        assert matches[0].method == "POST"
        return _form(matches[0])

    def urls(self) -> list[str]:
        return [str(r.url).split("?")[0] for r in self.requests]


def _form(request: httpx.Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "")
    assert content_type.startswith("application/x-www-form-urlencoded"), content_type
    parsed = parse_qs(request.content.decode(), keep_blank_values=True)
    return {key: values[-1] for key, values in parsed.items()}


@pytest.fixture
def line(monkeypatch: pytest.MonkeyPatch) -> _LineMock:
    mock = _LineMock()
    line_auth = importlib.import_module("app.services.line_auth")
    monkeypatch.setattr(
        line_auth,
        "_http_client",
        lambda *_a, **_k: httpx.Client(transport=httpx.MockTransport(mock.handler)),
    )
    return mock


def _geo() -> Any:
    return importlib.import_module("app.services.geo")


def _haversine(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _kst_iso(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(KST).isoformat(timespec="seconds")


def _ids(body: dict[str, Any]) -> list[int]:
    return [item["id"] for item in body["items"]]


def _assert_error(
    response: httpx.Response, status: int, code: str, field: str | None = None
) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"]
    assert set(body) <= {"code", "message", "field", "detail"}
    if field is not None:
        assert body.get("field") == field, body


def _bearer(user_id: int) -> dict[str, str]:
    token, _ = create_access_token(user_id)
    return {"Authorization": f"Bearer {token}"}


def test_d2_route_modules_are_mounted() -> None:
    router = importlib.import_module("app.api.router")
    assert {"auth", "events"} <= set(router.MOUNTED_OPTIONAL_ROUTES)


# --------------------------------------------------------------------------
# Geo helpers
# --------------------------------------------------------------------------


def test_haversine_zero_distance() -> None:
    geo = _geo()
    assert geo.haversine_meters(*KOREC, *KOREC) == 0


def test_haversine_known_distances_are_rounded_int_meters() -> None:
    geo = _geo()
    north_500m = KOREC[0] + 500 / (6_371_000 * math.pi / 180)
    result = geo.haversine_meters(KOREC[0], KOREC[1], north_500m, KOREC[1])
    assert isinstance(result, int)
    assert abs(result - 500) <= 1

    # Seoul City Hall -> Gangnam Station, about 9 km.
    city_hall, gangnam = (37.5663, 126.9779), (37.4979, 127.0276)
    expected = _haversine(*city_hall, *gangnam)
    got = geo.haversine_meters(*city_hall, *gangnam)
    assert isinstance(got, int)
    assert abs(got - expected) <= 1
    assert 8_000 < got < 10_000
    assert geo.haversine_meters(*gangnam, *city_hall) == got


@pytest.mark.parametrize(
    ("lat", "lng", "valid"),
    [
        (37.5582, 126.9370, True),
        (37.35, 126.70, True),
        (37.75, 127.25, True),
        (37.34, 126.9, False),
        (37.76, 126.9, False),
        (37.5, 126.69, False),
        (37.5, 127.26, False),
        (126.9370, 37.5582, False),  # swapped lat/lng
        (None, 126.9, False),
        (37.5, None, False),
        (None, None, False),
    ],
)
def test_is_valid_seoul_coord(lat: float | None, lng: float | None, valid: bool) -> None:
    assert _geo().is_valid_seoul_coord(lat, lng) is valid


# --------------------------------------------------------------------------
# GET /api/events — shape, envelope, time format
# --------------------------------------------------------------------------


def test_list_default_envelope_shape_and_order(client: TestClient, fake_db: _FakeSupabase) -> None:
    response = client.get("/api/events")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"items", "page", "size", "total"}
    assert (body["page"], body["size"], body["total"]) == (1, 20, len(ACTIVE_IDS))
    assert _ids(body) == ACTIVE_BY_DATE
    for item in body["items"]:
        assert set(item) == LIST_ITEM_KEYS
        assert item["distance"] is None
        assert KST_ISO.match(item["startDate"]) and KST_ISO.match(item["endDate"])


def test_list_item_values_are_camel_case_and_kst(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    row = next(r for r in fake_db.tables["events"] if r["id"] == 1)
    body = client.get("/api/events").json()
    item = next(i for i in body["items"] if i["id"] == 1)
    assert item == {
        "id": 1,
        "title": "Shinchon Light Festival",
        "titleJa": "新村ライトフェスティバル",
        "category": "festival",
        "startDate": _kst_iso(row["start_date"]),
        "endDate": _kst_iso(row["end_date"]),
        "venueName": "KOREC Hall",
        "venueNameJa": "KOREC ホール",
        "lat": KOREC[0],
        "lng": KOREC[1],
        "imageUrl": "https://img.example.test/1.jpg",
        "isFree": False,
        "companionCount": 2,
        "distance": None,
        "source": "seed",
        "rawCategory": "축제-문화/예술",
        "isFavorite": False,  # D13: no token
        "organizer": None,  # D16: stored as ""
        "organizerJa": None,
    }
    null_coords = next(i for i in body["items"] if i["id"] == 4)
    assert null_coords["lat"] is None and null_coords["lng"] is None
    assert null_coords["titleJa"] is None and null_coords["venueNameJa"] is None


def test_list_paging_by_date(client: TestClient) -> None:
    body = client.get("/api/events", params={"page": 2, "size": 2}).json()
    assert (body["page"], body["size"], body["total"]) == (2, 2, len(ACTIVE_IDS))
    assert _ids(body) == ACTIVE_BY_DATE[2:4]

    body = client.get("/api/events", params={"page": 3, "size": 2}).json()
    assert _ids(body) == ACTIVE_BY_DATE[4:]

    body = client.get("/api/events", params={"page": 9, "size": 2}).json()
    assert body["items"] == [] and body["total"] == len(ACTIVE_IDS)


def test_list_size_100_allowed(client: TestClient) -> None:
    response = client.get("/api/events", params={"size": 100})
    assert response.status_code == 200
    assert response.json()["size"] == 100


def test_ended_events_hidden_by_default(client: TestClient) -> None:
    ids = _ids(client.get("/api/events", params={"size": 100}).json())
    assert 5 not in ids
    ids = _ids(client.get("/api/events", params={"category": "exhibition"}).json())
    assert ids == [2]


# --------------------------------------------------------------------------
# GET /api/events — filters
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("category", "expected"),
    [("festival", {1, 4}), ("exhibition", {2}), ("performance", {3, 6})],
)
def test_filter_by_category(client: TestClient, category: str, expected: set[int]) -> None:
    body = client.get("/api/events", params={"category": category}).json()
    assert set(_ids(body)) == expected
    assert body["total"] == len(expected)
    assert all(item["category"] == category for item in body["items"])


@pytest.mark.parametrize(
    ("area", "expected"),
    [
        ("jongno-jung", {2}),
        ("mapo-seodaemun", {1}),
        ("yongsan-yeouido", {4, 6}),
        ("gangnam-songpa", {3}),
    ],
)
def test_filter_by_area(client: TestClient, area: str, expected: set[int]) -> None:
    body = client.get("/api/events", params={"area": area}).json()
    assert set(_ids(body)) == expected
    assert body["total"] == len(expected)


def test_filter_category_and_area_combined(client: TestClient) -> None:
    body = client.get(
        "/api/events", params={"category": "performance", "area": "yongsan-yeouido"}
    ).json()
    assert _ids(body) == [6]


@pytest.mark.parametrize(
    ("keyword", "expected"),
    [
        ("light", {1}),  # title, case-insensitive
        ("SHINCHON", {1}),
        ("新村", {1}),  # title_ja
        ("gallery", {2}),  # venue_name
        ("オリンピック", {3}),  # venue_name_ja
        ("ブルーノート", {6}),
        ("e", {1, 2, 3, 4, 6}),  # substring, ended event 5 still hidden
        ("nothing-matches-this", set()),
        ("  light  ", {1}),  # trimmed
        ("light,(*)", {1}),  # PostgREST syntax characters are stripped
    ],
)
def test_filter_by_keyword(client: TestClient, keyword: str, expected: set[int]) -> None:
    response = client.get("/api/events", params={"keyword": keyword})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(_ids(body)) == expected
    assert body["total"] == len(expected)


@pytest.mark.parametrize("keyword", ["", "   ", ",()*"])
def test_blank_keyword_means_no_filter(client: TestClient, keyword: str) -> None:
    body = client.get("/api/events", params={"keyword": keyword}).json()
    assert set(_ids(body)) == ACTIVE_IDS


def test_keyword_of_50_chars_is_allowed(client: TestClient) -> None:
    response = client.get("/api/events", params={"keyword": "x" * 50})
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_fake_ilike_wildcards_match_postgres() -> None:
    assert _like_regex("*a_b*").fullmatch("xa-by")
    assert not _like_regex("*a_b*").fullmatch("xaby")
    assert _like_regex("%ab%").fullmatch("Fab Lab")


@pytest.mark.parametrize("keyword", ["_", "__", " _ % "])
def test_keyword_of_only_wildcards_means_no_filter(
    client: TestClient, fake_db: _FakeSupabase, keyword: str
) -> None:
    fake_db.queries.clear()
    body = client.get("/api/events", params={"keyword": keyword}).json()
    assert set(_ids(body)) == ACTIVE_IDS
    assert all(not q["or"] for q in fake_db.queries_for("events"))


def test_keyword_underscore_is_not_a_wildcard(
    client: TestClient, fake_db: _FakeSupabase, now: datetime
) -> None:
    fake_db.tables["events"].append(_event(7, now, title="Fab Lab Seoul"))
    fake_db.tables["events"].append(_event(8, now, title="a-b Market"))  # matches `a_b` as ILIKE
    fake_db.queries.clear()
    body = client.get("/api/events", params={"keyword": "a_b"}).json()
    assert _ids(body) == [7]
    (expression,) = next(q["or"] for q in fake_db.queries_for("events") if q["or"])
    assert expression == (
        "title.ilike.*ab*,title_ja.ilike.*ab*,venue_name.ilike.*ab*,venue_name_ja.ilike.*ab*"
    )


def _kst_day(now: datetime, days: int) -> str:
    return (now.astimezone(KST) + timedelta(days=days)).date().isoformat()


def test_date_from_includes_ended_events_that_overlap(client: TestClient, now: datetime) -> None:
    body = client.get("/api/events", params={"dateFrom": _kst_day(now, -15), "size": 100}).json()
    assert set(_ids(body)) == ACTIVE_IDS | {5}


def test_date_from_filters_by_end_date(client: TestClient, now: datetime) -> None:
    # end_date >= start of the KST day: events 4 (ends now+4d) and 6 (now+2d) drop out.
    body = client.get("/api/events", params={"dateFrom": _kst_day(now, 5)}).json()
    assert set(_ids(body)) == {1, 2, 3}


def test_date_to_filters_by_start_date_inclusive_day(client: TestClient, now: datetime) -> None:
    params = {"dateFrom": _kst_day(now, -30), "dateTo": _kst_day(now, 1)}
    body = client.get("/api/events", params=params).json()
    # start_date before the end of the KST day `dateTo`: 1 (now-1d), 5 (now-20d), 6 (now+1d).
    assert set(_ids(body)) == {1, 5, 6}


def test_date_to_alone_still_hides_ended(client: TestClient, now: datetime) -> None:
    body = client.get("/api/events", params={"dateTo": _kst_day(now, 1)}).json()
    assert set(_ids(body)) == {1, 6}


def test_same_day_range_is_valid(client: TestClient, now: datetime) -> None:
    day = _kst_day(now, 3)
    response = client.get("/api/events", params={"dateFrom": day, "dateTo": day})
    assert response.status_code == 200
    # Overlapping the KST day now+3d: 1 (ongoing), 2 (from now+2d), 4 (now+3d..now+4d).
    assert set(_ids(response.json())) == {1, 2, 4}


def test_bbox_filter(client: TestClient) -> None:
    body = client.get("/api/events", params={"bbox": "126.90,37.50,127.00,37.60"}).json()
    # Event 3 is east of the box, 4 has no coordinates, 5 has ended.
    assert set(_ids(body)) == {1, 2, 6}


# --------------------------------------------------------------------------
# GET /api/events — distance
# --------------------------------------------------------------------------


def _expected_distance(
    fake_db: _FakeSupabase, event_id: int, origin: tuple[float, float]
) -> float | None:
    row = next(r for r in fake_db.tables["events"] if r["id"] == event_id)
    if row["lat"] is None or row["lng"] is None:
        return None
    return _haversine(origin[0], origin[1], row["lat"], row["lng"])


def test_distance_computed_with_lat_lng_under_date_sort(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    body = client.get("/api/events", params={"lat": KOREC[0], "lng": KOREC[1]}).json()
    assert _ids(body) == ACTIVE_BY_DATE  # sort stays by date
    for item in body["items"]:
        expected = _expected_distance(fake_db, item["id"], KOREC)
        if expected is None:
            assert item["distance"] is None
        else:
            assert isinstance(item["distance"], int)
            assert abs(item["distance"] - expected) <= 1
    assert next(i for i in body["items"] if i["id"] == 1)["distance"] == 0


def test_sort_by_distance_nulls_last(client: TestClient, fake_db: _FakeSupabase) -> None:
    params = {"sort": "distance", "lat": KOREC[0], "lng": KOREC[1]}
    body = client.get("/api/events", params=params).json()
    with_coords = [i for i in ACTIVE_IDS if _expected_distance(fake_db, i, KOREC) is not None]
    expected_order = sorted(with_coords, key=lambda i: _expected_distance(fake_db, i, KOREC))
    expected_order += [i for i in ACTIVE_IDS if i not in with_coords]
    assert expected_order[0] == 1 and expected_order[-1] == 4
    assert _ids(body) == expected_order
    assert body["total"] == len(ACTIVE_IDS)
    distances = [i["distance"] for i in body["items"]]
    assert distances[-1] is None
    assert distances[:-1] == sorted(distances[:-1])


def test_sort_by_distance_paging(client: TestClient, fake_db: _FakeSupabase) -> None:
    params = {"sort": "distance", "lat": KOREC[0], "lng": KOREC[1]}
    full = _ids(client.get("/api/events", params=params).json())
    pages = []
    for page in (1, 2, 3):
        body = client.get("/api/events", params={**params, "page": page, "size": 2}).json()
        assert (body["page"], body["size"], body["total"]) == (page, 2, len(ACTIVE_IDS))
        pages.extend(_ids(body))
    assert pages == full
    body = client.get("/api/events", params={**params, "page": 4, "size": 2}).json()
    assert body["items"] == [] and body["total"] == len(ACTIVE_IDS)


def test_sort_by_distance_with_filters(client: TestClient) -> None:
    params = {"sort": "distance", "lat": KOREC[0], "lng": KOREC[1], "category": "performance"}
    body = client.get("/api/events", params=params).json()
    assert _ids(body) == [6, 3]
    assert body["total"] == 2


# --------------------------------------------------------------------------
# GET /api/events — companionCount without N+1
# --------------------------------------------------------------------------


def test_companion_count_only_future_and_single_query(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    fake_db.queries.clear()
    body = client.get("/api/events").json()
    counts = {item["id"]: item["companionCount"] for item in body["items"]}
    assert counts == {i: EXPECTED_COMPANION_COUNTS[i] for i in ACTIVE_IDS}
    assert len(fake_db.queries_for("companion_posts")) == 1


def test_companion_count_single_query_under_distance_sort(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    fake_db.queries.clear()
    params = {"sort": "distance", "lat": KOREC[0], "lng": KOREC[1]}
    body = client.get("/api/events", params=params).json()
    assert {i["id"]: i["companionCount"] for i in body["items"]} == {
        i: EXPECTED_COMPANION_COUNTS[i] for i in ACTIVE_IDS
    }
    assert len(fake_db.queries_for("companion_posts")) == 1


def test_empty_page_needs_no_companion_query(client: TestClient, fake_db: _FakeSupabase) -> None:
    fake_db.queries.clear()
    body = client.get("/api/events", params={"keyword": "nothing-matches-this"}).json()
    assert body["items"] == []
    assert len(fake_db.queries_for("companion_posts")) <= 1


LARGE_EVENT_COUNT = 1200
LARGE_ORIGIN = (37.40, 126.98)


@pytest.fixture
def large_db(fake_db: _FakeSupabase, now: datetime) -> _FakeSupabase:
    """1200 ongoing events; distance from LARGE_ORIGIN grows with the id (~11 m per id)."""
    fake_db.seed(
        "events",
        [
            _event(i, now, lat=LARGE_ORIGIN[0] + i * 0.0001, lng=LARGE_ORIGIN[1])
            for i in range(1, LARGE_EVENT_COUNT + 1)
        ],
        EVENT_COLUMNS,
    )
    fake_db.seed(
        "companion_posts",
        [
            _companion(1, 1150, now + timedelta(days=1)),
            _companion(2, 1150, now + timedelta(hours=2)),
            _companion(3, 1150, now - timedelta(hours=1)),  # already met: not counted
            _companion(4, 3, now + timedelta(days=1)),
        ],
        COMPANION_COLUMNS,
    )
    return fake_db


def test_fake_caps_rows_per_response(large_db: _FakeSupabase) -> None:
    assert large_db.max_rows == 1000
    assert len(large_db.table("events").select("id").execute().data) == 1000


def test_map_returns_every_row_past_the_response_cap(
    client: TestClient, large_db: _FakeSupabase
) -> None:
    response = client.get("/api/events/map")
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == list(range(1, LARGE_EVENT_COUNT + 1))
    counts = {item["id"]: item["companionCount"] for item in items}
    assert counts[1150] == 2 and counts[3] == 1
    assert sum(counts.values()) == 3


def test_distance_sort_pages_past_the_response_cap(
    client: TestClient, large_db: _FakeSupabase
) -> None:
    params = {
        "sort": "distance",
        "lat": LARGE_ORIGIN[0],
        "lng": LARGE_ORIGIN[1],
        "size": 100,
        "page": 12,
    }
    response = client.get("/api/events", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["page"], body["size"], body["total"]) == (12, 100, LARGE_EVENT_COUNT)
    assert _ids(body) == list(range(1101, LARGE_EVENT_COUNT + 1))
    distances = [item["distance"] for item in body["items"]]
    assert distances == sorted(distances)
    counts = {item["id"]: item["companionCount"] for item in body["items"]}
    assert counts[1150] == 2
    assert sum(counts.values()) == 2


# --------------------------------------------------------------------------
# GET /api/events — 400 INVALID_PARAMETER
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"category": "concert"}, "category"),
        ({"category": "Festival"}, "category"),
        ({"area": "seoul"}, "area"),
        ({"area": "jongno"}, "area"),
        ({"sort": "popular"}, "sort"),
        ({"dateFrom": "2026-02-30"}, "dateFrom"),
        ({"dateFrom": "2026-1-05"}, "dateFrom"),
        ({"dateFrom": "2026-12-05T00:00:00"}, "dateFrom"),
        ({"dateTo": "20261205"}, "dateTo"),
        ({"dateTo": "2026-13-01"}, "dateTo"),
        ({"dateFrom": "2026-12-05", "dateTo": "2026-12-01"}, "dateTo"),
        ({"lat": "abc", "lng": "126.9"}, "lat"),
        ({"lat": "nan", "lng": "126.9"}, "lat"),
        ({"lat": "inf", "lng": "126.9"}, "lat"),
        ({"lat": "91", "lng": "126.9"}, "lat"),
        ({"lat": "-90.5", "lng": "126.9"}, "lat"),
        ({"lat": "37.5", "lng": "181"}, "lng"),
        ({"lat": "37.5", "lng": "xyz"}, "lng"),
        ({"lat": "37.5"}, "lng"),
        ({"lng": "126.9"}, "lat"),
        ({"sort": "distance"}, "lat"),
        ({"sort": "distance", "lat": "37.5"}, "lng"),
        ({"sort": "distance", "lng": "126.9"}, "lat"),
        ({"bbox": "126.9,37.5,127.0"}, "bbox"),
        ({"bbox": "126.9,37.5,127.0,37.6,1"}, "bbox"),
        ({"bbox": "a,b,c,d"}, "bbox"),
        ({"bbox": "126.9,37.5,127.0,inf"}, "bbox"),
        ({"bbox": "127.0,37.5,126.9,37.6"}, "bbox"),  # minLng > maxLng
        ({"bbox": "126.9,37.6,127.0,37.5"}, "bbox"),  # minLat > maxLat
        ({"page": "0"}, "page"),
        ({"page": "-1"}, "page"),
        ({"page": "abc"}, "page"),
        ({"page": "1.5"}, "page"),
        ({"size": "0"}, "size"),
        ({"size": "101"}, "size"),
        ({"size": "x"}, "size"),
        ({"keyword": "x" * 51}, "keyword"),
    ],
)
def test_list_invalid_parameter(client: TestClient, params: dict[str, str], field: str) -> None:
    _assert_error(client.get("/api/events", params=params), 400, "INVALID_PARAMETER", field)


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"dateFrom": "0001-01-01"}, "dateFrom"),  # used to overflow the KST->UTC shift (500)
        ({"dateTo": "9999-12-31"}, "dateTo"),  # dateTo + 1 day overflows
        ({"dateFrom": "1899-12-31"}, "dateFrom"),
        ({"dateTo": "9999-01-01"}, "dateTo"),
    ],
)
def test_list_date_year_out_of_range_is_400(
    client: TestClient, params: dict[str, str], field: str
) -> None:
    _assert_error(client.get("/api/events", params=params), 400, "INVALID_PARAMETER", field)


def test_list_date_year_bounds_are_allowed(client: TestClient) -> None:
    params = {"dateFrom": "1900-01-01", "dateTo": "9998-12-31", "size": 100}
    response = client.get("/api/events", params=params)
    assert response.status_code == 200, response.text
    assert set(_ids(response.json())) == ACTIVE_IDS | {5}


@pytest.mark.parametrize("field", ["page", "size"])
@pytest.mark.parametrize("value", ["9" * 5000, "1234567", "0000001"])
def test_list_overlong_int_param_is_400(client: TestClient, field: str, value: str) -> None:
    # 5000 digits is past Python's int-string limit (ValueError, formerly a 500).
    response = client.get("/api/events", params={field: value})
    _assert_error(response, 400, "INVALID_PARAMETER", field)


def test_list_page_past_the_end_is_empty_with_total(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    response = client.get("/api/events", params={"page": 999})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["items"], body["page"], body["size"], body["total"]) == (
        [],
        999,
        20,
        len(ACTIVE_IDS),
    )
    assert fake_db.range_errors >= 1  # the fake answered PGRST103 like PostgREST


@pytest.mark.parametrize("path", ["/api/events", "/api/events/map"])
def test_list_and_map_ignore_a_stale_bearer_token(client: TestClient, path: str) -> None:
    # Decision: list and map read no user data, so a stale token must not turn the
    # public home and map screens into 401s. Detail (which reads the user) still 401s.
    response = client.get(path, headers={"Authorization": "Bearer not-a-real-token"})
    assert response.status_code == 200, response.text


# --------------------------------------------------------------------------
# GET /api/events/map
# --------------------------------------------------------------------------


def test_map_excludes_null_coords_and_ended(client: TestClient, fake_db: _FakeSupabase) -> None:
    fake_db.queries.clear()
    response = client.get("/api/events/map")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"items"}
    assert _ids(body) == MAP_IDS_BY_DATE
    for item in body["items"]:
        assert set(item) == SUMMARY_KEYS
        assert item["lat"] is not None and item["lng"] is not None
        assert item["companionCount"] == EXPECTED_COMPANION_COUNTS[item["id"]]
        assert KST_ISO.match(item["startDate"]) and KST_ISO.match(item["endDate"])
    assert len(fake_db.queries_for("companion_posts")) == 1


def test_map_bounds(client: TestClient) -> None:
    params = {"minLat": 37.50, "maxLat": 37.60, "minLng": 126.90, "maxLng": 127.00}
    assert set(_ids(client.get("/api/events/map", params=params).json())) == {1, 2, 6}
    assert set(_ids(client.get("/api/events/map", params={"minLat": 37.55}).json())) == {1, 2}
    assert set(_ids(client.get("/api/events/map", params={"minLng": 127.05}).json())) == {3}


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"minLat": "abc"}, "minLat"),
        ({"maxLng": "east"}, "maxLng"),
        ({"minLat": "37.6", "maxLat": "37.5"}, "maxLat"),
        ({"minLng": "127.2", "maxLng": "126.8"}, "maxLng"),
    ],
)
def test_map_invalid_parameter(client: TestClient, params: dict[str, str], field: str) -> None:
    _assert_error(client.get("/api/events/map", params=params), 400, "INVALID_PARAMETER", field)


# --------------------------------------------------------------------------
# GET /api/events/{eventId}
# --------------------------------------------------------------------------


def test_detail_shape_and_values_anonymous(client: TestClient, fake_db: _FakeSupabase) -> None:
    row = next(r for r in fake_db.tables["events"] if r["id"] == 1)
    response = client.get("/api/events/1")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == DETAIL_KEYS
    assert body == {
        "id": 1,
        "title": "Shinchon Light Festival",
        "titleJa": "新村ライトフェスティバル",
        "category": "festival",
        "startDate": _kst_iso(row["start_date"]),
        "endDate": _kst_iso(row["end_date"]),
        "venueName": "KOREC Hall",
        "venueNameJa": "KOREC ホール",
        "lat": KOREC[0],
        "lng": KOREC[1],
        "imageUrl": "https://img.example.test/1.jpg",
        "isFree": False,
        "companionCount": 2,
        "address": "서울 서대문구 신촌로",
        "addressJa": "ソウル西大門区新村路",
        "hours": "10:00-18:00",
        "hoursJa": "10:00〜18:00",
        "fee": "5,000원",
        "feeJa": "5,000ウォン",
        "reservationRequired": True,
        "howToJoin": "현장 접수",
        "howToJoinJa": "当日受付",
        "description": "빛 축제",
        "descriptionJa": "光の祭り",
        "verificationRadius": 500,
        "missionCount": 2,  # the unpublished mission is not counted
        "myParticipationStatus": None,
        "source": "seed",
        "rawCategory": "축제-문화/예술",
        "officialUrl": None,
        "organizer": None,  # stored as ""
        "isFavorite": False,  # D13: no token
        "organizerJa": None,  # D16
    }
    assert KST_ISO.match(body["startDate"])


def test_detail_counts_for_other_events(client: TestClient) -> None:
    body = client.get("/api/events/3").json()
    assert body["missionCount"] == 0  # only an unpublished mission
    assert body["companionCount"] == 1
    body = client.get("/api/events/2").json()
    assert body["missionCount"] == 0
    assert body["companionCount"] == 0  # only a past meet_at


def test_detail_null_coordinates(client: TestClient) -> None:
    body = client.get("/api/events/4").json()
    assert body["lat"] is None and body["lng"] is None
    assert set(body) == DETAIL_KEYS


@pytest.mark.parametrize(
    ("user_id", "event_id", "status"),
    [
        (PARTICIPANT_USER_ID, 1, "verified"),
        (OTHER_USER_ID, 1, "joined"),
        (OTHER_USER_ID, 3, "completed"),
        (PARTICIPANT_USER_ID, 2, None),  # no participation row for this event
    ],
)
def test_detail_my_participation_status_for_user(
    client: TestClient, user_id: int, event_id: int, status: str | None
) -> None:
    response = client.get(f"/api/events/{event_id}", headers=_bearer(user_id))
    assert response.status_code == 200, response.text
    assert response.json()["myParticipationStatus"] == status


def test_detail_ended_event_is_still_readable(client: TestClient) -> None:
    response = client.get("/api/events/5")
    assert response.status_code == 200
    assert response.json()["id"] == 5


@pytest.mark.parametrize("event_id", ["999", "abc", "0", "-1", "1.5"])
def test_detail_not_found(client: TestClient, event_id: str) -> None:
    _assert_error(client.get(f"/api/events/{event_id}"), 404, "EVENT_NOT_FOUND")


@pytest.mark.parametrize(
    "raw_id",
    ["9" * 5000, "1" + "0" * 19, "9223372036854775808", "%205", "5%20", "%2B5", "%EF%BC%95"],
    ids=["5000-digits", "20-digits", "bigint-plus-one", "leading-space", "trailing-space",
         "plus-sign", "fullwidth-digit"],
)  # fmt: skip
def test_detail_odd_ids_are_404(client: TestClient, raw_id: str) -> None:
    assert client.get("/api/events/5").status_code == 200  # the plain id exists
    _assert_error(client.get(f"/api/events/{raw_id}"), 404, "EVENT_NOT_FOUND")


def test_invalid_bearer_token_on_public_detail_is_401(client: TestClient) -> None:
    response = client.get("/api/events/1", headers={"Authorization": "Bearer garbage"})
    _assert_error(response, 401, "UNAUTHORIZED")


# --------------------------------------------------------------------------
# POST /api/auth/demo-login
# --------------------------------------------------------------------------


def _assert_login_response(body: dict[str, Any]) -> int:
    assert set(body) == LOGIN_KEYS
    assert set(body["user"]) == LOGIN_USER_KEYS
    assert isinstance(body["accessToken"], str) and body["accessToken"]
    assert KST_ISO.match(body["expiresAt"]), body["expiresAt"]
    user_id = body["user"]["id"]
    assert isinstance(user_id, int)
    assert decode_access_token(body["accessToken"]) == user_id
    return user_id


def test_demo_login_without_body(client: TestClient, fake_db: _FakeSupabase) -> None:
    response = client.post("/api/auth/demo-login")
    assert response.status_code == 201, response.text
    body = response.json()
    user_id = _assert_login_response(body)
    assert body["user"]["displayName"] == "ゲスト"
    assert body["user"]["pictureUrl"] is None
    (row,) = fake_db.tables["users"]
    assert row["id"] == user_id
    assert row["provider"] == "demo"
    assert row["line_user_id"] is None
    assert row["display_name"] == "ゲスト"
    assert row["language"] == "ja"


@pytest.mark.parametrize(
    "kwargs",
    [{"json": {}}, {"content": b"null", "headers": {"content-type": "application/json"}}],
)
def test_demo_login_empty_and_null_body(client: TestClient, kwargs: dict[str, Any]) -> None:
    response = client.post("/api/auth/demo-login", **kwargs)
    assert response.status_code == 201, response.text
    assert response.json()["user"]["displayName"] == "ゲスト"


def test_demo_login_with_display_name_and_language(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    response = client.post("/api/auth/demo-login", json={"displayName": "Judge", "language": "ko"})
    assert response.status_code == 201, response.text
    assert response.json()["user"]["displayName"] == "Judge"
    (row,) = fake_db.tables["users"]
    assert (row["display_name"], row["language"], row["provider"]) == ("Judge", "ko", "demo")


def test_demo_login_creates_new_user_every_call(client: TestClient, fake_db: _FakeSupabase) -> None:
    first = _assert_login_response(client.post("/api/auth/demo-login").json())
    second = _assert_login_response(client.post("/api/auth/demo-login").json())
    assert first != second
    rows = fake_db.tables["users"]
    assert len(rows) == 2
    assert {row["provider"] for row in rows} == {"demo"}


@pytest.mark.parametrize(
    "payload",
    [{"displayName": ""}, {"displayName": "x" * 51}, {"language": "fr"}],
)
def test_demo_login_invalid_body_is_400(
    client: TestClient, fake_db: _FakeSupabase, payload: dict[str, Any]
) -> None:
    response = client.post("/api/auth/demo-login", json=payload)
    assert response.status_code == 400, response.text
    assert fake_db.tables["users"] == []


def test_demo_login_disabled(
    client: TestClient, fake_db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_env(monkeypatch, "DEMO_LOGIN_ENABLED", "false")
    _assert_error(client.post("/api/auth/demo-login"), 403, "DEMO_LOGIN_DISABLED")
    assert fake_db.tables["users"] == []


# --------------------------------------------------------------------------
# POST /api/auth/line
# --------------------------------------------------------------------------


def _line_body(**overrides: Any) -> dict[str, Any]:
    body = {
        "code": "line-auth-code-dummy",
        "redirectUri": REDIRECT_URI,
        "codeVerifier": "pkce-verifier-" + "v" * 43,
        "nonce": "nonce-dummy-123",
    }
    body.update(overrides)
    return {key: value for key, value in body.items() if value is not None}


def test_line_login_happy_path_sends_pkce(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock
) -> None:
    posted = _line_body()
    response = client.post("/api/auth/line", json=posted)
    assert response.status_code == 200, response.text
    body = response.json()
    user_id = _assert_login_response(body)
    assert body["user"]["displayName"] == "Taro"
    assert body["user"]["pictureUrl"] == "https://profile.line-scdn.net/taro"

    token_form = line.form_of(LINE_TOKEN_URL)
    assert token_form["grant_type"] == "authorization_code"
    assert token_form["code"] == posted["code"]
    assert token_form["redirect_uri"] == posted["redirectUri"]
    assert token_form["code_verifier"] == posted["codeVerifier"]
    assert token_form["client_id"] == LINE_CHANNEL_ID
    assert token_form["client_secret"] == LINE_CHANNEL_SECRET

    verify_form = line.form_of(LINE_VERIFY_URL)
    assert verify_form["id_token"] == "line-id-token-dummy"
    assert verify_form["client_id"] == LINE_CHANNEL_ID
    assert verify_form["nonce"] == posted["nonce"]
    assert line.urls() == [LINE_TOKEN_URL, LINE_VERIFY_URL]

    (row,) = fake_db.tables["users"]
    assert row["id"] == user_id
    assert (row["provider"], row["line_user_id"]) == ("line", "U-line-user-1")
    assert row["display_name"] == "Taro"
    assert row["picture_url"] == "https://profile.line-scdn.net/taro"
    assert "line-access-token-dummy" not in response.text
    assert "line-id-token-dummy" not in response.text


def _users_with_sub(fake_db: _FakeSupabase, sub: str) -> list[dict[str, Any]]:
    return [r for r in fake_db.tables["users"] if r.get("line_user_id") == sub]


def test_line_login_same_sub_reuses_user(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock
) -> None:
    first = client.post("/api/auth/line", json=_line_body())
    assert first.status_code == 200, first.text
    line.verify_payload["name"] = "Taro Renamed"
    line.verify_payload["picture"] = "https://profile.line-scdn.net/renamed"
    second = client.post("/api/auth/line", json=_line_body(code="second-code"))
    assert second.status_code == 200, second.text
    assert first.json()["user"]["id"] == second.json()["user"]["id"]
    # A login never overwrites the profile (users edit it through PATCH /api/me).
    assert second.json()["user"]["displayName"] == "Taro"
    assert second.json()["user"]["pictureUrl"] == "https://profile.line-scdn.net/taro"
    (row,) = _users_with_sub(fake_db, "U-line-user-1")
    assert len(fake_db.tables["users"]) == 1
    assert (row["display_name"], row["picture_url"]) == (
        "Taro",
        "https://profile.line-scdn.net/taro",
    )
    assert all(q["op"] in ("select", "insert") for q in fake_db.queries_for("users"))


def test_line_login_keeps_a_profile_edited_after_signup(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock
) -> None:
    first = client.post("/api/auth/line", json=_line_body())
    assert first.status_code == 200, first.text
    (row,) = fake_db.tables["users"]
    edited = "https://example.com/edited.png"
    row.update(display_name="Edited Name", picture_url=edited)  # as PATCH /api/me would
    second = client.post("/api/auth/line", json=_line_body(code="second-code"))
    assert second.status_code == 200, second.text
    assert second.json()["user"] == {
        "id": first.json()["user"]["id"],
        "displayName": "Edited Name",
        "pictureUrl": edited,
        "avatarEmoji": None,
    }
    assert row["display_name"] == "Edited Name" and row["picture_url"] == edited


def _concurrent_winner(fake_db: _FakeSupabase, sub: str, user_id: int) -> None:
    """Make the next users insert find a row for `sub` that another login just created."""

    def race(table: str, item: dict[str, Any]) -> None:
        fake_db.before_insert = None
        assert table == "users" and item["line_user_id"] == sub
        stamp = datetime.now(UTC).isoformat()
        fake_db.tables["users"].append(
            {
                **_TABLE_DEFAULTS["users"],
                "id": user_id,
                "provider": "line",
                "line_user_id": sub,
                "display_name": "Winner",
                "picture_url": None,
                "created_at": stamp,
                "updated_at": stamp,
            }
        )

    fake_db.before_insert = race


def test_line_login_concurrent_first_login_reads_the_winning_row(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock
) -> None:
    _concurrent_winner(fake_db, "U-line-user-1", user_id=41)
    fake_db.queries.clear()
    response = client.post("/api/auth/line", json=_line_body())
    assert response.status_code == 200, response.text
    body = response.json()
    assert _assert_login_response(body) == 41
    assert body["user"] == {
        "id": 41,
        "displayName": "Winner",
        "pictureUrl": None,
        "avatarEmoji": None,
    }
    assert len(_users_with_sub(fake_db, "U-line-user-1")) == 1
    assert [q["op"] for q in fake_db.queries_for("users")] == ["select", "insert", "select"]


def test_line_user_insert_errors_other_than_unique_violation_propagate(
    fake_db: _FakeSupabase,
) -> None:
    line_auth = importlib.import_module("app.services.line_auth")
    profile = line_auth.LineProfile(line_user_id="U-x", display_name="X", picture_url=None)

    def fail(_table: str, _item: dict[str, Any]) -> None:
        raise APIError({"code": "57014", "message": "canceling statement due to timeout"})

    fake_db.before_insert = fail
    with pytest.raises(APIError) as caught:
        line_auth.get_or_create_line_user(fake_db, profile)
    assert caught.value.code == "57014"
    assert fake_db.tables["users"] == []


def test_line_user_unique_violation_without_a_row_is_500(fake_db: _FakeSupabase) -> None:
    line_auth = importlib.import_module("app.services.line_auth")
    exceptions = importlib.import_module("app.core.exceptions")
    profile = line_auth.LineProfile(line_user_id="U-x", display_name="X", picture_url=None)

    def fail(_table: str, _item: dict[str, Any]) -> None:
        raise APIError({"code": "23505", "message": "duplicate key"})

    fake_db.before_insert = fail
    with pytest.raises(exceptions.AppError) as caught:
        line_auth.get_or_create_line_user(fake_db, profile)
    assert caught.value.status_code == 500


def test_line_login_without_name_uses_fallback(client: TestClient, line: _LineMock) -> None:
    del line.verify_payload["name"]
    del line.verify_payload["picture"]
    response = client.post("/api/auth/line", json=_line_body())
    assert response.status_code == 200, response.text
    user = response.json()["user"]
    assert isinstance(user["displayName"], str) and user["displayName"]
    assert user["pictureUrl"] is None


@pytest.mark.parametrize(
    "claims",
    [
        {"nonce": "a-different-nonce"},
        {"aud": "9999999999"},
        {"iss": "https://evil.example.test"},
        {"sub": ""},
    ],
)
def test_line_login_rejects_bad_id_token_claims(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock, claims: dict[str, Any]
) -> None:
    line.verify_payload.update(claims)
    _assert_error(client.post("/api/auth/line", json=_line_body()), 401, "LINE_AUTH_FAILED")
    assert fake_db.tables["users"] == []


def test_line_verify_endpoint_error_is_401(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock
) -> None:
    line.verify_response = lambda _: httpx.Response(
        400, json={"error": "invalid_request", "error_description": "IdToken expired."}
    )
    response = client.post("/api/auth/line", json=_line_body())
    _assert_error(response, 401, "LINE_AUTH_FAILED")
    assert "IdToken expired" not in response.text
    assert fake_db.tables["users"] == []


def test_line_token_endpoint_error_is_401_without_leak(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock
) -> None:
    line.token_response = lambda _: httpx.Response(
        400,
        json={"error": "invalid_grant", "error_description": "LEAKY-UPSTREAM-DETAIL-42"},
    )
    posted = _line_body(code="very-secret-single-use-code")
    response = client.post("/api/auth/line", json=posted)
    _assert_error(response, 401, "LINE_AUTH_FAILED")
    for leaked in (
        "LEAKY-UPSTREAM-DETAIL-42",
        "invalid_grant",
        posted["code"],
        posted["codeVerifier"],
    ):
        assert leaked not in response.text
    assert LINE_VERIFY_URL not in line.urls()
    assert fake_db.tables["users"] == []


@pytest.mark.parametrize(
    "token_response",
    [
        lambda _: httpx.Response(200, json={"access_token": "x", "token_type": "Bearer"}),
        lambda _: httpx.Response(200, content=b"not json", headers={"content-type": "text/plain"}),
        lambda _: httpx.Response(502, text="bad gateway"),
    ],
    ids=["missing-id-token", "non-json", "5xx"],
)
def test_line_token_endpoint_bad_responses_are_401(
    client: TestClient, line: _LineMock, token_response: Callable[[httpx.Request], httpx.Response]
) -> None:
    line.token_response = token_response
    _assert_error(client.post("/api/auth/line", json=_line_body()), 401, "LINE_AUTH_FAILED")


def test_line_network_error_is_401(client: TestClient, line: _LineMock) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    line.token_response = boom
    _assert_error(client.post("/api/auth/line", json=_line_body()), 401, "LINE_AUTH_FAILED")


LINE_RESPONSE_MARKER = "LINE-RESPONSE-MARKER-7f3a"


def test_line_login_success_logs_no_secrets(
    client: TestClient, line: _LineMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    line.token_response = lambda _: httpx.Response(
        200,
        json={
            "access_token": "line-access-token-dummy",
            "id_token": "line-id-token-dummy",
            "refresh_token": "line-refresh-token-dummy",
            "token_type": "Bearer",
            "scope": LINE_RESPONSE_MARKER,
        },
    )
    line.verify_payload["amr"] = [LINE_RESPONSE_MARKER]
    posted = _line_body(code="secret-code-success-1", codeVerifier="secret-verifier-" + "s" * 40)
    response = client.post("/api/auth/line", json=posted)
    assert response.status_code == 200, response.text
    issued = response.json()["accessToken"]
    assert caplog.records, "expected log records (capture must be working)"
    for secret in (
        posted["code"],
        posted["codeVerifier"],
        "line-id-token-dummy",
        "line-access-token-dummy",
        "line-refresh-token-dummy",
        LINE_CHANNEL_SECRET,
        LINE_RESPONSE_MARKER,
        issued,
    ):
        assert secret not in caplog.text, secret
    for secret in ("line-id-token-dummy", "line-access-token-dummy", LINE_CHANNEL_SECRET):
        assert secret not in response.text


def test_line_login_failure_logs_no_secrets(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    line.token_response = lambda _: httpx.Response(
        400,
        json={"error": "invalid_grant", "error_description": LINE_RESPONSE_MARKER},
    )
    posted = _line_body(code="secret-code-failure-2", codeVerifier="secret-verifier-" + "f" * 40)
    response = client.post("/api/auth/line", json=posted)
    _assert_error(response, 401, "LINE_AUTH_FAILED")
    assert caplog.records, "expected log records (capture must be working)"
    for secret in (
        posted["code"],
        posted["codeVerifier"],
        "line-id-token-dummy",
        LINE_CHANNEL_SECRET,
        LINE_RESPONSE_MARKER,
    ):
        assert secret not in caplog.text, secret
        assert secret not in response.text, secret
    assert "accessToken" not in response.json()
    assert fake_db.tables["users"] == []


@pytest.mark.parametrize(
    "verify_response",
    [
        "no-nonce-claim",
        lambda _: httpx.Response(
            200, content=b"<html>ok</html>", headers={"content-type": "text/html"}
        ),
        lambda _: httpx.Response(200, json=[{"sub": "U-line-user-1"}]),
    ],
    ids=["no-nonce-claim", "non-json", "json-list"],
)
def test_line_verify_bad_payloads_are_401(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock, verify_response: Any
) -> None:
    if verify_response == "no-nonce-claim":
        assert "nonce" not in line.verify_payload
        payload = dict(line.verify_payload)
        line.verify_response = lambda _: httpx.Response(200, json=payload)
    else:
        line.verify_response = verify_response
    _assert_error(client.post("/api/auth/line", json=_line_body()), 401, "LINE_AUTH_FAILED")
    assert line.urls() == [LINE_TOKEN_URL, LINE_VERIFY_URL]
    assert fake_db.tables["users"] == []


@pytest.mark.parametrize("field", ["code", "redirectUri", "codeVerifier", "nonce"])
@pytest.mark.parametrize("mode", ["missing", "blank"])
def test_line_login_missing_field_is_400(
    client: TestClient, line: _LineMock, field: str, mode: str
) -> None:
    body = _line_body()
    if mode == "missing":
        del body[field]
    else:
        body[field] = "   "
    _assert_error(client.post("/api/auth/line", json=body), 400, "INVALID_REQUEST", field)
    assert line.requests == []


def test_line_login_first_missing_field_wins(client: TestClient, line: _LineMock) -> None:
    body = {"redirectUri": REDIRECT_URI}
    _assert_error(client.post("/api/auth/line", json=body), 400, "INVALID_REQUEST", "code")
    body = {"code": "c", "redirectUri": REDIRECT_URI}
    _assert_error(client.post("/api/auth/line", json=body), 400, "INVALID_REQUEST", "codeVerifier")
    assert line.requests == []


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "https://evil.example.test/login",
        REDIRECT_URI + "/",
        REDIRECT_URI + "?next=/admin",
        "HTTP://LOCALHOST:5173/login",
    ],
)
def test_line_login_rejects_unlisted_redirect_uri(
    client: TestClient, line: _LineMock, redirect_uri: str
) -> None:
    response = client.post("/api/auth/line", json=_line_body(redirectUri=redirect_uri))
    _assert_error(response, 400, "INVALID_REQUEST", "redirectUri")
    assert line.requests == []


def test_line_login_accepts_second_whitelisted_redirect_uri(
    client: TestClient, line: _LineMock
) -> None:
    response = client.post("/api/auth/line", json=_line_body(redirectUri=OTHER_REDIRECT_URI))
    assert response.status_code == 200, response.text
    assert line.form_of(LINE_TOKEN_URL)["redirect_uri"] == OTHER_REDIRECT_URI


@pytest.mark.parametrize("missing", ["LINE_CHANNEL_ID", "LINE_CHANNEL_SECRET"])
def test_line_login_not_configured(
    client: TestClient, line: _LineMock, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    _set_env(monkeypatch, missing, "")
    _assert_error(client.post("/api/auth/line", json=_line_body()), 503, "LINE_NOT_CONFIGURED")
    assert line.requests == []


def test_line_login_jwt_not_configured_does_not_spend_code(
    client: TestClient, line: _LineMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_env(monkeypatch, "JWT_SECRET_KEY", "")
    _assert_error(client.post("/api/auth/line", json=_line_body()), 503, "JWT_NOT_CONFIGURED")
    assert line.requests == []


# --------------------------------------------------------------------------
# GET /api/auth/line/authorize-url
# --------------------------------------------------------------------------


def _authorize(client: TestClient, **params: str) -> httpx.Response:
    return client.get("/api/auth/line/authorize-url", params=params)


def test_authorize_url_with_code_challenge(client: TestClient) -> None:
    response = _authorize(client, redirectUri=REDIRECT_URI, codeChallenge="challenge-abc")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"url", "state", "nonce"}
    assert len(body["state"]) >= 32 and len(body["nonce"]) >= 32
    assert body["state"] != body["nonce"]

    parts = urlsplit(body["url"])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == LINE_AUTHORIZE_URL
    query = {key: values[0] for key, values in parse_qs(parts.query).items()}
    assert query == {
        "response_type": "code",
        "client_id": LINE_CHANNEL_ID,
        "redirect_uri": REDIRECT_URI,
        "state": body["state"],
        "scope": "profile openid",
        "nonce": body["nonce"],
        "bot_prompt": "aggressive",
        "code_challenge": "challenge-abc",
        "code_challenge_method": "S256",
    }


def test_authorize_url_without_code_challenge(client: TestClient) -> None:
    body = _authorize(client, redirectUri=REDIRECT_URI).json()
    query = parse_qs(urlsplit(body["url"]).query)
    assert "code_challenge" not in query and "code_challenge_method" not in query
    assert query["state"] == [body["state"]] and query["nonce"] == [body["nonce"]]
    assert query["bot_prompt"] == ["aggressive"]
    other = _authorize(client, redirectUri=REDIRECT_URI).json()
    assert other["state"] != body["state"] and other["nonce"] != body["nonce"]


@pytest.mark.parametrize("params", [{"redirectUri": "https://evil.example.test/cb"}, {}])
def test_authorize_url_rejects_bad_redirect_uri(client: TestClient, params: dict[str, str]) -> None:
    _assert_error(_authorize(client, **params), 400, "INVALID_REQUEST", "redirectUri")


def test_authorize_url_not_configured(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_env(monkeypatch, "LINE_CHANNEL_ID", "")
    _assert_error(_authorize(client, redirectUri=REDIRECT_URI), 503, "LINE_NOT_CONFIGURED")


# --------------------------------------------------------------------------
# Origin keys (additive): source, rawCategory, officialUrl, organizer
# --------------------------------------------------------------------------

_CARD_ORDER = [
    "id", "title", "titleJa", "category", "startDate", "endDate", "venueName",
    "venueNameJa", "lat", "lng", "imageUrl", "isFree", "companionCount",
]  # fmt: skip
_DETAIL_ORDER = _CARD_ORDER + [
    "address", "addressJa", "hours", "hoursJa", "fee", "feeJa", "reservationRequired",
    "howToJoin", "howToJoinJa", "description", "descriptionJa", "verificationRadius",
    "missionCount", "myParticipationStatus",
]  # fmt: skip


def _add_popup(fake_db: _FakeSupabase, now: datetime) -> None:
    fake_db.tables["events"].append(
        _event(
            9,
            now,
            source="popup_map_kr",
            category="exhibition",
            raw_category="팝업/뷰티",
            official_url="https://popply.co.kr/popup/6551",
            organizer="상수리나무 아래",
            is_free=True,
        )
    )


def test_origin_keys_come_after_every_existing_key(
    client: TestClient, fake_db: _FakeSupabase, now: datetime
) -> None:
    _add_popup(fake_db, now)
    item = client.get("/api/events").json()["items"][0]
    assert list(item) == [
        *_CARD_ORDER,
        "distance",
        "source",
        "rawCategory",
        "isFavorite",
        "organizer",
        "organizerJa",
    ]
    map_item = client.get("/api/events/map").json()["items"][0]
    assert list(map_item) == [*_CARD_ORDER, "source", "rawCategory"]
    detail = client.get("/api/events/9").json()
    assert list(detail) == [
        *_DETAIL_ORDER,
        "source",
        "rawCategory",
        "officialUrl",
        "organizer",
        "isFavorite",
        "organizerJa",
    ]


def test_origin_keys_carry_the_stored_values(
    client: TestClient, fake_db: _FakeSupabase, now: datetime
) -> None:
    _add_popup(fake_db, now)
    fake_db.tables["events"].append(_event(10, now, source="kto_tour", raw_category=""))
    items = {i["id"]: i for i in client.get("/api/events", params={"size": 100}).json()["items"]}
    assert (items[9]["source"], items[9]["rawCategory"]) == ("popup_map_kr", "팝업/뷰티")
    assert (items[10]["source"], items[10]["rawCategory"]) == ("kto_tour", None)
    assert items[9]["category"] == "exhibition"  # category and its three values are unchanged
    map_items = {i["id"]: i for i in client.get("/api/events/map").json()["items"]}
    assert map_items[9]["source"] == "popup_map_kr"

    detail = client.get("/api/events/9").json()
    assert detail["officialUrl"] == "https://popply.co.kr/popup/6551"
    assert detail["organizer"] == "상수리나무 아래"
    assert (detail["source"], detail["rawCategory"]) == ("popup_map_kr", "팝업/뷰티")


# --------------------------------------------------------------------------
# D16: organizer and organizerJa on the list item and the detail, by one rule
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "stored_ja", "organizer", "organizer_ja"),
    [
        ("마포구청", "麻浦区庁", "마포구청", "麻浦区庁"),
        ("마포구청", None, "마포구청", None),  # not translated yet
        ("마포구청", "", "마포구청", None),
        ("마포구청", "  ", "마포구청", None),
        ("  마포구청 ", " 麻浦区庁 ", "마포구청", "麻浦区庁"),  # served trimmed
        ("KOREC / DigiMan Team 3", "KOREC / DigiMan Team 3", "KOREC / DigiMan Team 3",
         "KOREC / DigiMan Team 3"),
        ("", "麻浦区庁", None, None),  # no organizer: its Japanese form is not served alone
        ("   ", "麻浦区庁", None, None),
        (None, "麻浦区庁", None, None),
        ("기타", "その他", None, None),  # the feeds' placeholder "other"
        ("  기타 ", "その他", None, None),
        ("기타 단체", "その他の団体", "기타 단체", "その他の団体"),  # only exactly `기타`
    ],
)  # fmt: skip
def test_organizer_rule_is_the_same_on_the_list_and_the_detail(
    client: TestClient,
    fake_db: _FakeSupabase,
    now: datetime,
    stored: str | None,
    stored_ja: str | None,
    organizer: str | None,
    organizer_ja: str | None,
) -> None:
    fake_db.tables["events"].append(_event(9, now, organizer=stored, organizer_ja=stored_ja))
    items = client.get("/api/events", params={"size": 100}).json()["items"]
    item = next(i for i in items if i["id"] == 9)
    detail = client.get("/api/events/9").json()
    assert (item["organizer"], item["organizerJa"]) == (organizer, organizer_ja)
    assert (detail["organizer"], detail["organizerJa"]) == (organizer, organizer_ja)


def test_organizer_on_a_row_without_the_new_column_value(
    client: TestClient, fake_db: _FakeSupabase, now: datetime
) -> None:
    row = _event(9, now, organizer="마포구청")
    del row["organizer_ja"]  # PostgREST would send null; a fake row may lack the key
    fake_db.tables["events"].append(row)
    items = client.get("/api/events", params={"size": 100}).json()["items"]
    item = next(i for i in items if i["id"] == 9)
    assert (item["organizer"], item["organizerJa"]) == ("마포구청", None)
    detail = client.get("/api/events/9").json()
    assert (detail["organizer"], detail["organizerJa"]) == ("마포구청", None)


def test_organizer_under_distance_sort(
    client: TestClient, fake_db: _FakeSupabase, now: datetime
) -> None:
    fake_db.tables["events"].append(_event(9, now, organizer="마포구청", organizer_ja="麻浦区庁"))
    params = {"sort": "distance", "lat": KOREC[0], "lng": KOREC[1], "size": 100}
    items = client.get("/api/events", params=params).json()["items"]
    item = next(i for i in items if i["id"] == 9)
    assert (item["organizer"], item["organizerJa"]) == ("마포구청", "麻浦区庁")
    assert list(item)[-3:] == ["isFavorite", "organizer", "organizerJa"]


def test_map_item_has_no_organizer(
    client: TestClient, fake_db: _FakeSupabase, now: datetime
) -> None:
    fake_db.tables["events"].append(_event(9, now, organizer="마포구청", organizer_ja="麻浦区庁"))
    items = client.get("/api/events/map").json()["items"]
    assert 9 in {item["id"] for item in items}
    for item in items:
        assert list(item) == [*_CARD_ORDER, "source", "rawCategory"]


def test_organizer_is_selected_once() -> None:
    from app.services import events as event_service

    for columns in (event_service.SUMMARY_COLUMNS, event_service.DETAIL_COLUMNS):
        names = columns.split(",")
        assert len(names) == len(set(names))
        assert {"organizer", "organizer_ja"} <= set(names)


def test_openapi_organizer_keys(client: TestClient) -> None:
    schemas = client.app.openapi()["components"]["schemas"]
    item = schemas["EventListItem"]["properties"]
    assert list(item)[-3:] == ["isFavorite", "organizer", "organizerJa"]
    detail = schemas["EventDetail"]["properties"]
    assert list(detail)[-3:] == ["organizer", "isFavorite", "organizerJa"]
    for props, key in ((item, "organizer"), (item, "organizerJa"), (detail, "organizerJa")):
        assert props[key]["anyOf"] == [{"type": "string"}, {"type": "null"}], key
    assert detail["organizer"] == item["organizer"]  # the detail's own key, unchanged
    for name in ("app__schemas__event__EventSummary", "app__schemas__companion__EventSummary"):
        assert not ORGANIZER_KEYS & set(schemas[name]["properties"])
    for name in ("EventListItem", "EventDetail"):
        assert not ORGANIZER_KEYS & set(schemas[name].get("required", []))


# --------------------------------------------------------------------------
# officialUrl is served only for http(s) addresses
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://popply.co.kr/popup/6551", "https://popply.co.kr/popup/6551"),
        ("http://example.org/x?a=1", "http://example.org/x?a=1"),
        ("HTTPS://Example.org/A", "HTTPS://Example.org/A"),
        ("  https://example.org/a  ", "https://example.org/a"),
        ("javascript:alert(1)", None),
        (" JavaScript:alert(document.cookie)", None),
        ("data:text/html,<script>alert(1)</script>", None),
        ("//example.org/path", None),
        ("/path/only", None),
        ("example.org/no-scheme", None),
        ("https:///no-host", None),
        ("ftp://example.org/file", None),
        ("http://[::1", None),  # invalid IPv6 literal
        ("", None),
        ("   ", None),
        (None, None),
        (123, None),
    ],
)
def test_http_url_keeps_only_http_and_https(value: Any, expected: str | None) -> None:
    from app.core.urls import http_url

    assert http_url(value) == expected


@pytest.mark.parametrize(
    ("stored", "served"),
    [
        ("javascript:alert(1)", None),
        ("data:text/html,x", None),
        ("https://yeyak.seoul.go.kr/web/x", "https://yeyak.seoul.go.kr/web/x"),
    ],
)
def test_detail_serves_official_url_only_for_http_addresses(
    client: TestClient, fake_db: _FakeSupabase, now: datetime, stored: str, served: str | None
) -> None:
    fake_db.tables["events"].append(_event(9, now, official_url=stored))
    body = client.get("/api/events/9").json()
    assert body["officialUrl"] == served
    assert set(body) == DETAIL_KEYS


# --- D18: the emoji avatar in the sign-in answers ------------------------------------------


def test_login_user_carries_the_emoji_avatar_as_its_last_key(
    client: TestClient, fake_db: _FakeSupabase, line: _LineMock
) -> None:
    first = client.post("/api/auth/line", json=_line_body())
    assert first.status_code == 200, first.text
    assert list(first.json()["user"]) == ["id", "displayName", "pictureUrl", "avatarEmoji"]
    assert first.json()["user"]["avatarEmoji"] is None
    (row,) = fake_db.tables["users"]
    row["avatar_emoji"] = "🦊"  # as PATCH /api/me would

    second = client.post("/api/auth/line", json=_line_body(code="second-code"))

    assert second.status_code == 200, second.text
    assert second.json()["user"]["avatarEmoji"] == "🦊"
    assert second.json()["user"]["pictureUrl"] == row["picture_url"]  # neither clears the other


def test_demo_login_user_has_a_null_emoji_avatar_as_its_last_key(client: TestClient) -> None:
    response = client.post("/api/auth/demo-login")

    assert response.status_code == 201, response.text
    assert list(response.json()["user"]) == ["id", "displayName", "pictureUrl", "avatarEmoji"]
    assert response.json()["user"]["avatarEmoji"] is None
