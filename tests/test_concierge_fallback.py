"""D4 contract tests: AI concierge (S16), saved conditions (S17) and notifications (S18).

Written from the D4 interface contract, docs/domains/D4-ai-saved.md and docs/SPEC.md §6,
not from the implementation. Everything runs offline:

* Supabase is replaced by `_FakeSupabase`, an in-memory fake of the supabase-py query
  surface used by `app.services.events.list_events` plus `insert` and `delete`. Filters
  really filter, payloads must be JSON-serialisable (supabase-py sends them as JSON), an
  unknown table, column or operator raises, and touching `storage` raises (INV-8).
* The three OpenAI seams in `app.services.concierge` are replaced with `monkeypatch`;
  where a test needs "no key", the seams are left alone and sockets are guarded.
* Timeouts use a tiny monkeypatched `OPENAI_TIMEOUT_SECONDS`; the limiter clock is the
  monkeypatchable `_monotonic`. No test sleeps for real seconds.

App modules owned by D4 are imported lazily so collection works before they exist.
"""

import asyncio
import builtins
import importlib
import io
import json
import logging
import os
import re
import socket
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.security import create_access_token
from app.core.time import to_kst_iso
from app.db.supabase import get_supabase

KST = timezone(timedelta(hours=9))
KST_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00$")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

FAKE_OPENAI_KEY = "test-only-openai-key-not-real"
FAKE_JWT_SECRET = "test-only-jwt-secret-not-real-0123456789abcdef"

USER_A = 7
USER_B = 8

SUMMARY_KEYS = {
    "id", "title", "titleJa", "category", "startDate", "endDate", "venueName",
    "venueNameJa", "lat", "lng", "imageUrl", "isFree", "companionCount",
}  # fmt: skip
FILTER_KEYS = {"dateFrom", "dateTo", "area", "category", "companion", "keywords"}
RESPONSE_KEYS = {"state", "reply", "filters", "events", "suggestTicket"}
SAVED_CONDITION_KEYS = {
    "id", "labelJa", "dateFrom", "dateTo", "area", "category", "companion", "keywords",
    "notifyLine", "createdAt",
}  # fmt: skip
NOTIFICATION_KEYS = {"id", "eventId", "conditionId", "channel", "messageJa", "sentAt"}
EXTRACTED_KEYS = {
    "dateFrom", "dateTo", "area", "category", "companion", "keywords", "missing",
    "clarifyingQuestionJa",
}  # fmt: skip

SEAM_PARAMS: dict[str, tuple[str, ...]] = {
    "request_transcription": ("audio", "filename", "content_type"),
    "request_extraction": ("text", "history", "today"),
    "request_recommendation": ("text", "filters", "events"),
}


def _svc() -> Any:
    return importlib.import_module("app.services.concierge")


def _schemas() -> Any:
    return importlib.import_module("app.schemas.concierge")


def _today() -> date:
    return datetime.now(KST).date()


# --------------------------------------------------------------------------
# In-memory Supabase fake
# --------------------------------------------------------------------------

_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}.*)?$")

EVENT_COLUMNS = {
    "id", "source", "external_id", "title", "title_ja", "category", "raw_category",
    "area", "region", "start_date", "end_date", "venue_name", "venue_name_ja",
    "address", "address_ja", "hours", "hours_ja", "is_free", "fee", "fee_ja",
    "reservation_required", "how_to_join", "how_to_join_ja", "description",
    "description_ja", "lat", "lng", "verification_radius", "image_url", "organizer",
    "official_url", "source_data", "synced_at", "created_at", "updated_at",
}  # fmt: skip
COMPANION_COLUMNS = {
    "id", "event_id", "author_id", "intro", "meet_at", "capacity", "created_at", "updated_at",
}  # fmt: skip
SAVED_CONDITION_COLUMNS = {
    "id", "user_id", "label_ja", "date_from", "date_to", "area", "category", "companion",
    "keywords", "notify_line", "created_at",
}  # fmt: skip
NOTIFICATION_COLUMNS = {
    "id", "user_id", "event_id", "condition_id", "channel", "message_ja", "sent_at",
}  # fmt: skip

# Column defaults from supabase/migrations/0001_initial_schema.sql ("now" is filled in).
_TABLE_DEFAULTS: dict[str, dict[str, Any]] = {
    "saved_conditions": {
        "label_ja": "",
        "date_from": None,
        "date_to": None,
        "area": None,
        "category": None,
        "companion": None,
        "keywords": [],
        "notify_line": True,
        "created_at": "__now__",
    },
    "notifications": {
        "condition_id": None,
        "channel": "line",
        "message_ja": "",
        "sent_at": "__now__",
    },
}
_NOT_NULL: dict[str, set[str]] = {
    "saved_conditions": {"user_id", "label_ja", "keywords", "notify_line", "created_at"},
    "notifications": {"user_id", "event_id", "channel", "message_ja", "sent_at"},
}


def _normalize(value: Any) -> Any:
    """Timestamps and dates (datetime or ISO-8601 string) become aware UTC datetimes."""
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
    if isinstance(a, int | float) and not isinstance(a, bool) and isinstance(b, str):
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
        self.columns = "*"
        self.count_mode: str | None = None
        self.payload: Any = None
        self.filters: list[tuple[str, str, Any, bool]] = []
        self.or_filters: list[str] = []
        self.orders: list[tuple[str, bool]] = []
        self.range_: tuple[int, int] | None = None
        self.limit_n: int | None = None
        self._negate_next = False

    # -- operations ---------------------------------------------------------
    def _set_op(self, op: str) -> None:
        assert self.op is None, f"{op} after {self.op} on one builder"
        self.op = op

    def select(self, columns: str = "*", count: str | None = None, **_: Any) -> "_Query":
        assert count in (None, "exact"), f"unsupported count mode {count!r}"
        self._set_op("select")
        self.columns, self.count_mode = columns, count
        return self

    def insert(self, row: Any, **_: Any) -> "_Query":
        self._set_op("insert")
        try:
            # supabase-py sends the payload as JSON; a date/datetime object would fail there.
            self.payload = json.loads(json.dumps(row))
        except TypeError as exc:
            raise AssertionError(f"insert payload is not JSON-serialisable: {exc}") from None
        return self

    def delete(self, **_: Any) -> "_Query":
        self._set_op("delete")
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
        if column not in self.db.columns[self.table_name]:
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
            return json.loads(json.dumps(row))
        names = [name.strip() for name in self.columns.split(",") if name.strip()]
        for name in names:
            self._check_column(name)
        return json.loads(json.dumps({name: row.get(name) for name in names}))

    def execute(self) -> _Result:
        self.db.queries.append(
            {
                "table": self.table_name,
                "op": self.op,
                "filters": list(self.filters),
                "or": list(self.or_filters),
            }
        )
        rows = self.db.tables[self.table_name]
        if self.op == "select":
            found = self._sorted([row for row in rows if self._match(row)])
            total = len(found) if self.count_mode == "exact" else None
            if self.range_ is not None:
                start, end = self.range_
                found = found[start : end + 1]
            if self.limit_n is not None:
                found = found[: self.limit_n]
            return _Result([self._project(row) for row in found], total)
        if self.op == "delete":
            assert self.filters, "unfiltered delete"
            doomed = [row for row in rows if self._match(row)]
            self.db.tables[self.table_name] = [r for r in rows if not any(r is d for d in doomed)]
            return _Result([dict(row) for row in doomed])
        if self.op == "insert":
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            return _Result([dict(self.db.insert_row(self.table_name, item)) for item in items])
        raise AssertionError(f"unsupported operation {self.op!r}")


class _FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.columns: dict[str, set[str]] = {}
        self.queries: list[dict[str, Any]] = []
        self.storage_touched = 0

    def table(self, name: str) -> _Query:
        if name not in self.tables:
            raise AssertionError(f"42P01: relation {name!r} is not available in this test")
        return _Query(self, name)

    @property
    def storage(self) -> Any:
        # INV-8: no route in this domain may touch Supabase Storage.
        self.storage_touched += 1
        raise AssertionError("Supabase Storage must not be used by the concierge")

    def seed(self, table: str, rows: list[dict[str, Any]], columns: set[str]) -> None:
        self.columns[table] = set(columns)
        self.tables[table] = [dict(row) for row in rows]

    def insert_row(self, table: str, item: dict[str, Any]) -> dict[str, Any]:
        assert "id" not in item, "id is assigned by the database"
        for column in item:
            if column not in self.columns[table]:
                raise AssertionError(f"42703: column {table}.{column} does not exist")
        rows = self.tables[table]
        now = datetime.now(UTC).isoformat()
        row = {
            key: (now if value == "__now__" else value)
            for key, value in _TABLE_DEFAULTS.get(table, {}).items()
        }
        row.update(item)
        for column in _NOT_NULL.get(table, set()):
            if row.get(column) is None:
                raise AssertionError(f"23502: null value in {table}.{column}")
        row["id"] = max((r["id"] for r in rows), default=0) + 1
        rows.append(row)
        return row

    def queries_for(self, table: str) -> list[dict[str, Any]]:
        return [q for q in self.queries if q["table"] == table]


# --------------------------------------------------------------------------
# Seed data (relative to now)
# --------------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat()


def _event(event_id: int, now: datetime, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": event_id,
        "source": "seed",
        "external_id": f"test-{event_id}",
        "title": f"행사 {event_id}",
        "title_ja": None,
        "category": "festival",
        "raw_category": "축제-문화/예술",
        "area": "jongno-jung",
        "region": "종로구",
        "start_date": _iso(now - timedelta(days=1)),
        "end_date": _iso(now + timedelta(days=1)),
        "venue_name": f"장소 {event_id}",
        "venue_name_ja": None,
        "address": f"서울 주소 {event_id}",
        "address_ja": None,
        "hours": None,
        "hours_ja": None,
        "is_free": True,
        "fee": None,
        "fee_ja": None,
        "reservation_required": False,
        "how_to_join": None,
        "how_to_join_ja": None,
        "description": f"설명 {event_id}",
        "description_ja": None,
        "lat": 37.57,
        "lng": 126.98,
        "verification_radius": 300,
        "image_url": None,
        "organizer": "",
        "official_url": None,
        "source_data": None,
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
            1, now, title="서울빛초롱축제", title_ja="ソウルランタンフェスティバル",
            category="festival", area="jongno-jung",
            start_date=_iso(now - 2 * d), end_date=_iso(now + 10 * d),
            venue_name="청계천", venue_name_ja="清渓川", lat=37.5692, lng=126.9784,
            image_url="https://img.example.test/1.jpg",
        ),
        _event(
            2, now, title="KOREC 신촌 데모 페스티벌", title_ja=None,
            category="festival", area="mapo-seodaemun", region="서대문구",
            start_date=_iso(now - 1 * d), end_date=_iso(now + 8 * d),
            venue_name="KOREC 신촌홀", lat=37.5582, lng=126.9370, is_free=False,
        ),
        _event(
            3, now, title="강남 재즈 콘서트", title_ja="江南ジャズコンサート",
            category="performance", area="gangnam-songpa", region="강남구",
            start_date=_iso(now + 3 * d), end_date=_iso(now + 4 * d),
            venue_name="코엑스 아티움", lat=37.5120, lng=127.0590,
        ),
        _event(
            4, now, title="현대미술 특별전", title_ja=None,
            category="exhibition", area="jongno-jung",
            start_date=_iso(now + 1 * d), end_date=_iso(now + 30 * d),
            venue_name="국립현대미술관", lat=37.5788, lng=126.9800,
        ),
        _event(
            5, now, title="한강 뮤지컬 갈라", title_ja="漢江ミュージカルガラ",
            category="performance", area="yongsan-yeouido", region="영등포구",
            start_date=_iso(now + 5 * d), end_date=_iso(now + 6 * d),
            venue_name="여의도 한강공원", venue_name_ja="汝矣島漢江公園", lat=None, lng=None,
        ),
        _event(  # ended: must never be recommended although its title matches "ランタン"
            6, now, title="지난 등불 전시회", title_ja="ランタン展",
            category="exhibition", area="gangnam-songpa", region="송파구",
            start_date=_iso(now - 20 * d), end_date=_iso(now - 10 * d),
            venue_name="옛 갤러리", lat=37.5110, lng=127.0980,
        ),
        _event(
            7, now, title="송파 뮤지컬 페스타", title_ja=None,
            category="performance", area="gangnam-songpa", region="송파구",
            start_date=_iso(now + 12 * d), end_date=_iso(now + 13 * d),
            venue_name="올림픽공원", lat=37.5203, lng=127.1214,
        ),
        _event(
            8, now, title="마포 북 페어", title_ja=None,
            category="exhibition", area="mapo-seodaemun", region="마포구",
            start_date=_iso(now + 2 * d), end_date=_iso(now + 3 * d),
            venue_name="홍대 문화센터", lat=37.5563, lng=126.9236,
        ),
    ]  # fmt: skip


# Ongoing/upcoming ids in `start_date` order (id 6 has ended).
ACTIVE_BY_DATE = [1, 2, 4, 8, 3, 5, 7]
ACTIVE_IDS = set(ACTIVE_BY_DATE)
GANGNAM_PERFORMANCE = [3, 7]  # also: every active gangnam-songpa event
MAPO_FESTIVAL = [2]


def _companion(post_id: int, event_id: int, meet_at: datetime) -> dict[str, Any]:
    return {
        "id": post_id,
        "event_id": event_id,
        "author_id": 100 + post_id,
        "intro": "一緒に行きましょう",
        "meet_at": _iso(meet_at),
        "capacity": 3,
        "created_at": _iso(meet_at - timedelta(days=2)),
        "updated_at": _iso(meet_at - timedelta(days=2)),
    }


def _saved(cid: int, user_id: int, created_at: str, **overrides: Any) -> dict[str, Any]:
    row = {
        "id": cid,
        "user_id": user_id,
        "label_ja": f"条件 {cid}",
        "date_from": None,
        "date_to": None,
        "area": None,
        "category": None,
        "companion": None,
        "keywords": [],
        "notify_line": True,
        "created_at": created_at,
    }
    row.update(overrides)
    return row


def _notification(nid: int, user_id: int, event_id: int, sent_at: str) -> dict[str, Any]:
    return {
        "id": nid,
        "user_id": user_id,
        "event_id": event_id,
        "condition_id": None,
        "channel": "line",
        "message_ja": f"新しいイベント {nid}",
        "sent_at": sent_at,
    }


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------


class _Client(TestClient):
    """TestClient that fails the test on any 500 response."""

    def request(self, method: str, url: Any, **kwargs: Any) -> httpx.Response:
        response = super().request(method, url, **kwargs)
        assert response.status_code != 500, f"500 response: {response.text}"
        return response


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
    # An empty value also overrides a key that a local `.env` file might hold.
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("JWT_SECRET_KEY", FAKE_JWT_SECRET)
    monkeypatch.setenv("API_PREFIX", "/api")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _limits() -> Iterator[None]:
    _svc().reset_rate_limits()
    yield
    _svc().reset_rate_limits()


@pytest.fixture
def openai_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the key look present. Every seam is first replaced by one that fails, so the
    real OpenAI client is never reached; a test then patches the seams it needs."""
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_OPENAI_KEY)
    get_settings.cache_clear()
    for name in SEAM_PARAMS:
        _patch_seam(monkeypatch, name, raises=RuntimeError("seam not patched in this test"))


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Record (and refuse) every outbound connection attempt."""
    attempts: list[Any] = []

    def refuse(*args: Any, **_: Any) -> Any:
        attempts.append(args)
        raise OSError("network disabled in tests")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    return attempts


@pytest.fixture
def now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def fake_db(now: datetime) -> _FakeSupabase:
    db = _FakeSupabase()
    db.seed("events", _seed_events(now), EVENT_COLUMNS)
    db.seed(
        "companion_posts",
        [
            _companion(1, 1, now + timedelta(days=1)),
            _companion(2, 1, now - timedelta(hours=3)),  # already met: not counted
            _companion(3, 3, now + timedelta(days=2)),
        ],
        COMPANION_COLUMNS,
    )
    db.seed(
        "saved_conditions",
        [
            _saved(1, USER_A, "2026-11-20T00:00:00+00:00"),
            _saved(2, USER_B, "2026-11-21T00:00:00+00:00"),
            _saved(3, USER_A, "2026-11-22T00:00:00+00:00", area="gangnam-songpa"),
            _saved(4, USER_A, "2026-11-22T00:00:00+00:00", keywords=["ジャズ"]),
        ],
        SAVED_CONDITION_COLUMNS,
    )
    db.seed(
        "notifications",
        [
            _notification(1, USER_A, 1, "2026-11-20T01:00:00+00:00"),
            _notification(2, USER_A, 3, "2026-11-25T01:00:00+00:00"),
            _notification(3, USER_B, 2, "2026-11-26T01:00:00+00:00"),
            _notification(4, USER_A, 4, "2026-11-25T01:00:00+00:00"),
        ],
        NOTIFICATION_COLUMNS,
    )
    return db


@pytest.fixture
def app(fake_db: _FakeSupabase) -> Iterator[FastAPI]:
    application = importlib.import_module("app.main").create_app()
    application.dependency_overrides[get_supabase] = lambda: fake_db
    yield application
    application.dependency_overrides.clear()


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with _Client(app) as test_client:
        yield test_client


def _bearer(user_id: int) -> dict[str, str]:
    token, _ = create_access_token(user_id)
    return {"Authorization": f"Bearer {token}"}


def _patch_seam(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    returns: Any = None,
    raises: BaseException | None = None,
    delay: float = 0.0,
) -> list[dict[str, Any]]:
    """Replace one OpenAI seam with an async fake; returns the list of recorded calls."""
    params = SEAM_PARAMS[name]
    calls: list[dict[str, Any]] = []

    async def fake(*args: Any, **kwargs: Any) -> Any:
        call = dict(zip(params, args, strict=False))
        call.update(kwargs)
        calls.append(call)
        if delay:
            await asyncio.sleep(delay)
        if raises is not None:
            raise raises
        return returns() if callable(returns) else returns

    monkeypatch.setattr(f"app.services.concierge.{name}", fake)
    return calls


def _extracted(raw: dict[str, Any] | None = None, **fields: Any) -> Any:
    """An `ExtractedConditions` from camelCase fields; `raw` sets attributes unvalidated."""
    data: dict[str, Any] = {
        "dateFrom": None,
        "dateTo": None,
        "area": None,
        "category": None,
        "companion": None,
        "keywords": [],
        "missing": [],
        "clarifyingQuestionJa": None,
    }
    data.update(fields)
    model = _schemas().ExtractedConditions.model_validate(data)
    assert set(model.model_dump(by_alias=True)) >= EXTRACTED_KEYS
    for attr, value in (raw or {}).items():
        model.__dict__[attr] = value  # untrusted LLM output that skipped validation
    return model


def _draft(reply: str, reasons: dict[int, str]) -> Any:
    return _schemas().RecommendationDraft.model_validate(
        {
            "reply": reply,
            "items": [{"eventId": eid, "reasonJa": text} for eid, text in reasons.items()],
        }
    )


def _ask(client: TestClient, text: str, history: list[dict[str, str]] | None = None) -> Any:
    body: dict[str, Any] = {"text": text}
    if history is not None:
        body["history"] = history
    return client.post("/api/concierge/messages", json=body)


def _ids(body: dict[str, Any]) -> list[int]:
    return [item["event"]["id"] for item in body["events"]]


def _assert_message_shape(body: dict[str, Any]) -> None:
    assert set(body) == RESPONSE_KEYS
    assert body["state"] in ("clarifying", "speaking", "not_found")
    assert isinstance(body["reply"], str) and body["reply"].strip()
    assert set(body["filters"]) == FILTER_KEYS
    assert isinstance(body["filters"]["keywords"], list)
    assert isinstance(body["suggestTicket"], bool)
    for item in body["events"]:
        assert set(item) == {"event", "reasonJa"}
        assert set(item["event"]) == SUMMARY_KEYS
        assert KST_ISO.match(item["event"]["startDate"])
        assert KST_ISO.match(item["event"]["endDate"])
        assert isinstance(item["reasonJa"], str) and item["reasonJa"].strip()
        assert len(item["reasonJa"]) <= 200
        assert item["event"]["id"] in ACTIVE_IDS, "only ongoing/upcoming DB events"


def _assert_speaking(body: dict[str, Any], expected_ids: list[int]) -> None:
    _assert_message_shape(body)
    assert body["state"] == "speaking"
    assert body["suggestTicket"] is False
    assert _ids(body) == expected_ids


def _assert_not_found(body: dict[str, Any]) -> None:
    _assert_message_shape(body)
    assert body["state"] == "not_found"
    assert body["reply"] == _svc().REPLY_NOT_FOUND_JA
    assert body["events"] == []
    assert body["suggestTicket"] is True


def _history(assistant_turns: int, user_turns: int = 1) -> list[dict[str, str]]:
    turns: list[dict[str, str]] = []
    for i in range(max(assistant_turns, user_turns)):
        if i < user_turns:
            turns.append({"role": "user", "content": f"ユーザー発話 {i}"})
        if i < assistant_turns:
            turns.append({"role": "assistant", "content": f"いつ行きますか？ {i}"})
    return turns


def _log_text(caplog: pytest.LogCaptureFixture) -> str:
    parts = []
    for record in caplog.records:
        parts.append(record.getMessage())
        parts.append(repr(record.args))
        if record.exc_text:
            parts.append(record.exc_text)
        if record.exc_info and record.exc_info[1] is not None:
            parts.append(str(record.exc_info[1]))
    return "\n".join(parts)


# --------------------------------------------------------------------------
# Mounting
# --------------------------------------------------------------------------


def test_concierge_router_is_mounted_without_recruitments(app: FastAPI) -> None:
    router_module = importlib.import_module("app.api.router")
    assert "concierge" in router_module.MOUNTED_OPTIONAL_ROUTES

    # The OpenAPI schema lists every mounted operation (app.routes may hold nested routers).
    paths = app.openapi()["paths"]
    routes = {(method.upper(), path) for path, ops in paths.items() for method in ops}
    for expected in (
        ("POST", "/api/concierge/transcribe"),
        ("POST", "/api/concierge/messages"),
        ("GET", "/api/saved-conditions"),
        ("POST", "/api/saved-conditions"),
        ("DELETE", "/api/saved-conditions/{conditionId}"),
        ("GET", "/api/notifications"),
        ("GET", "/api/notifications/{notificationId}"),
    ):
        assert expected in routes
    assert not any("/recruitments" in path for path in paths)


# --------------------------------------------------------------------------
# POST /api/concierge/transcribe
# --------------------------------------------------------------------------

SMALL_AUDIO = b"\x1aE\xdf\xa3" + b"test-only-audio" * 20

# (declared content type, extension, accepted canonical content types)
AUDIO_TYPES: list[tuple[str, str, set[str]]] = [
    ("audio/webm", "webm", {"audio/webm"}),
    ("video/webm", "webm", {"audio/webm"}),
    ("audio/webm;codecs=opus", "webm", {"audio/webm"}),
    ("audio/webm; codecs=opus", "webm", {"audio/webm"}),
    ("audio/mp4", "mp4", {"audio/mp4"}),
    ("video/mp4", "mp4", {"audio/mp4"}),
    ("audio/m4a", "m4a", {"audio/m4a", "audio/x-m4a", "audio/mp4"}),
    ("audio/x-m4a", "m4a", {"audio/m4a", "audio/x-m4a", "audio/mp4"}),
    ("audio/wav", "wav", {"audio/wav", "audio/x-wav"}),
    ("audio/x-wav", "wav", {"audio/wav", "audio/x-wav"}),
    ("audio/wave", "wav", {"audio/wav", "audio/x-wav"}),
    ("audio/vnd.wave", "wav", {"audio/wav", "audio/x-wav"}),
    ("audio/ogg", "ogg", {"audio/ogg"}),
    ("application/ogg", "ogg", {"audio/ogg"}),
]


def _upload(
    client: TestClient,
    data: bytes,
    content_type: str = "audio/webm",
    filename: str = "../../etc/私の録音.webm",
    field: str = "audio",
) -> Any:
    return client.post("/api/concierge/transcribe", files={field: (filename, data, content_type)})


def _assert_error(response: Any, status: int, code: str, field: str | None = None) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code
    assert isinstance(body["message"], str) and body["message"]
    if field is not None:
        assert body.get("field") == field


@pytest.mark.parametrize(("content_type", "ext", "canonical"), AUDIO_TYPES)
def test_transcribe_forwards_exact_bytes_with_canonical_name_and_type(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    content_type: str,
    ext: str,
    canonical: set[str],
) -> None:
    calls = _patch_seam(
        monkeypatch, "request_transcription", returns="  今週末、一人でも行ける？  "
    )

    response = _upload(client, SMALL_AUDIO, content_type)

    assert response.status_code == 200, response.text
    assert response.json() == {"text": "今週末、一人でも行ける？"}
    assert len(calls) == 1
    assert calls[0]["audio"] == SMALL_AUDIO
    assert calls[0]["filename"] == f"audio.{ext}"
    assert calls[0]["content_type"] in canonical
    assert ";" not in calls[0]["content_type"]


def test_transcribe_canonical_type_is_the_same_for_every_alias(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="テスト")
    for content_type, _, _ in AUDIO_TYPES:
        assert _upload(client, SMALL_AUDIO, content_type).status_code == 200
        _svc().reset_rate_limits()
    by_ext: dict[str, set[str]] = {}
    for call in calls:
        by_ext.setdefault(call["filename"], set()).add(call["content_type"])
    assert all(len(types) == 1 for types in by_ext.values()), by_ext


@pytest.mark.parametrize("declared", ["", "application/octet-stream"])
@pytest.mark.parametrize("ext", ["webm", "mp4", "m4a", "wav", "ogg"])
def test_transcribe_uses_extension_only_without_a_real_type(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    declared: str,
    ext: str,
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="テスト")

    response = _upload(client, SMALL_AUDIO, declared, filename=f"録音.{ext}")

    assert response.status_code == 200, response.text
    assert calls[0]["filename"] == f"audio.{ext}"
    canonical = {t for _, e, types in AUDIO_TYPES if e == ext for t in types}
    assert calls[0]["content_type"] in canonical


@pytest.mark.parametrize(
    ("declared", "filename"),
    [
        ("image/png", "clip.png"),
        ("audio/mpeg", "clip.mp3"),
        ("text/plain", "clip.webm"),  # a real declared type wins over the extension
        ("application/octet-stream", "clip.mp3"),
        ("application/octet-stream", "clip"),
        ("", "clip.exe"),
    ],
)
def test_transcribe_rejects_unsupported_type(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    declared: str,
    filename: str,
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="テスト")

    response = _upload(client, SMALL_AUDIO, declared, filename=filename)

    _assert_error(response, 400, "UNSUPPORTED_AUDIO_TYPE", "audio")
    assert calls == []


def test_transcribe_accepts_exactly_max_audio_bytes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    limit = _svc().MAX_AUDIO_BYTES
    assert limit == 1024 * 1024
    data = bytes(range(256)) * (limit // 256)
    assert len(data) == limit

    response = _upload(client, data)

    assert response.status_code == 200, response.text
    assert calls[0]["audio"] == data


@pytest.mark.parametrize("extra", [1, 4 * 1024 * 1024])
def test_transcribe_rejects_audio_over_the_cap(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, extra: int
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")

    response = _upload(client, b"\x00" * (_svc().MAX_AUDIO_BYTES + extra))

    _assert_error(response, 413, "AUDIO_TOO_LARGE")
    assert calls == []


def test_transcribe_size_is_checked_before_type(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, b"\x00" * (_svc().MAX_AUDIO_BYTES + 1), "image/png", "x.png")
    _assert_error(response, 413, "AUDIO_TOO_LARGE")
    assert calls == []


@pytest.mark.parametrize(
    "request_kwargs",
    [
        pytest.param({"files": {"file": ("a.webm", SMALL_AUDIO, "audio/webm")}}, id="wrong-field"),
        pytest.param({"files": {"audio": ("a.webm", b"", "audio/webm")}}, id="empty-file"),
        pytest.param({"files": {"audio": ("a.png", b"", "image/png")}}, id="empty-before-type"),
        pytest.param({"data": {"audio": "not a file"}}, id="text-field-not-file"),
        pytest.param({"json": {"audio": "base64?"}}, id="json-body"),
        pytest.param(
            {
                "content": b"--xyz\r\nbroken",
                "headers": {"Content-Type": "multipart/form-data; boundary=xyz"},
            },
            id="malformed-multipart",
        ),
        pytest.param({}, id="no-body"),
    ],
)
def test_transcribe_requires_an_audio_file_part(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    request_kwargs: dict[str, Any],
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")

    response = client.post("/api/concierge/transcribe", **request_kwargs)

    _assert_error(response, 400, "VALIDATION_ERROR", "audio")
    assert calls == []


def test_transcribe_without_api_key_is_503_and_never_calls_the_seam(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, SMALL_AUDIO)
    _assert_error(response, 503, "OPENAI_NOT_CONFIGURED")
    assert calls == []


def test_transcribe_without_api_key_attempts_no_network(
    client: TestClient, no_network: list[Any]
) -> None:
    response = _upload(client, SMALL_AUDIO)
    _assert_error(response, 503, "OPENAI_NOT_CONFIGURED")
    assert no_network == []


def test_transcribe_seam_failure_is_502_without_leaking_the_error(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _patch_seam(
        monkeypatch,
        "request_transcription",
        raises=RuntimeError("upstream exploded with test-only-secret-detail"),
    )

    response = _upload(client, SMALL_AUDIO)

    _assert_error(response, 502, "TRANSCRIBE_FAILED")
    assert "exploded" not in response.text
    assert "test-only-secret-detail" not in response.text
    assert FAKE_OPENAI_KEY not in response.text
    assert FAKE_OPENAI_KEY not in _log_text(caplog)


def test_transcribe_timeout_is_504_and_prompt(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    monkeypatch.setattr("app.services.concierge.OPENAI_TIMEOUT_SECONDS", 0.05)
    _patch_seam(monkeypatch, "request_transcription", returns="late", delay=5)

    started = time.monotonic()
    response = _upload(client, SMALL_AUDIO)
    elapsed = time.monotonic() - started

    _assert_error(response, 504, "TRANSCRIBE_TIMEOUT")
    assert elapsed < 2.0


def test_transcribe_empty_transcription_is_200_with_empty_text(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(monkeypatch, "request_transcription", returns="   ")
    response = _upload(client, SMALL_AUDIO)
    assert response.status_code == 200
    assert response.json() == {"text": ""}


def test_transcribe_never_touches_disk_storage_or_logs(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """INV-8: the audio stays in memory; nothing is spooled, written, stored or logged."""
    caplog.set_level(logging.DEBUG)
    marker = b"INV8-AUDIO-MARKER-"
    limit = _svc().MAX_AUDIO_BYTES
    audio = (marker * (limit // len(marker) + 1))[:limit]  # exactly at the cap
    transcript = "秘密の文字起こし-INV8-TRANSCRIPT"
    calls = _patch_seam(monkeypatch, "request_transcription", returns=transcript)

    disk_events: list[str] = []

    def forbid(name: str) -> Callable[..., Any]:
        def blocked(*args: Any, **kwargs: Any) -> Any:
            disk_events.append(name)
            raise AssertionError(f"{name} must not be used for voice audio")

        return blocked

    original_rollover = tempfile.SpooledTemporaryFile.rollover

    def recording_rollover(self: Any) -> Any:
        disk_events.append("SpooledTemporaryFile.rollover")
        return original_rollover(self)

    original_open = builtins.open
    original_os_open = os.open
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

    def guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in "wax+"):
            disk_events.append(f"open({file!r}, {mode!r})")
        return original_open(file, mode, *args, **kwargs)

    def guarded_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> Any:
        if flags & write_flags:
            disk_events.append(f"os.open({path!r})")
        return original_os_open(path, flags, *args, **kwargs)

    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(tempfile.SpooledTemporaryFile, "rollover", recording_rollover)
        for name in ("NamedTemporaryFile", "TemporaryFile", "mkstemp", "mkdtemp"):
            guard.setattr(tempfile, name, forbid(f"tempfile.{name}"))
        guard.setattr(builtins, "open", guarded_open)
        guard.setattr(io, "open", guarded_open)
        guard.setattr(os, "open", guarded_os_open)
        response = _upload(client, audio)

    assert response.status_code == 200, response.text
    assert response.json() == {"text": transcript}
    assert calls[0]["audio"] == audio
    assert disk_events == []
    assert fake_db.storage_touched == 0
    logs = _log_text(caplog)
    assert marker.decode() not in logs
    assert transcript not in logs


# --------------------------------------------------------------------------
# Rate limit (both concierge POST routes)
# --------------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The limiter clock, advanced by the test."""
    value = [10_000.0]
    monkeypatch.setattr("app.services.concierge._monotonic", lambda: value[0])
    return value


def _assert_rate_limited(response: Any) -> None:
    _assert_error(response, 429, "RATE_LIMITED")
    retry_after = response.headers.get("Retry-After")
    assert retry_after is not None and retry_after.isdigit()
    assert 1 <= int(retry_after) <= 60


def test_transcribe_rate_limit_and_independent_buckets(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    _patch_seam(monkeypatch, "request_transcription", returns="ok")
    assert _svc().RATE_LIMIT_MAX_REQUESTS == 10
    for _ in range(10):
        assert _upload(client, SMALL_AUDIO).status_code == 200

    _assert_rate_limited(_upload(client, SMALL_AUDIO))
    # Checked before validation: an invalid 11th request is still a 429.
    _assert_rate_limited(client.post("/api/concierge/transcribe", json={"x": 1}))
    _assert_rate_limited(_upload(client, SMALL_AUDIO, "image/png", "x.png"))
    # X-Forwarded-For is not trusted for the key.
    _assert_rate_limited(
        client.post(
            "/api/concierge/transcribe",
            files={"audio": ("a.webm", SMALL_AUDIO, "audio/webm")},
            headers={"X-Forwarded-For": "198.51.100.99"},
        )
    )

    # The messages bucket is independent.
    assert _ask(client, "何かある？").status_code == 200

    clock[0] += _svc().RATE_LIMIT_WINDOW_SECONDS + 1
    assert _upload(client, SMALL_AUDIO).status_code == 200


def test_rate_limit_is_per_client_ip(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    _patch_seam(monkeypatch, "request_transcription", returns="ok")
    with _Client(app, client=("203.0.113.10", 50000)) as first:
        for _ in range(10):
            assert _upload(first, SMALL_AUDIO).status_code == 200
        _assert_rate_limited(_upload(first, SMALL_AUDIO))
    with _Client(app, client=("203.0.113.11", 50000)) as second:
        assert _upload(second, SMALL_AUDIO).status_code == 200
    with _Client(app, client=("203.0.113.10", 50001)) as same_ip_other_port:
        _assert_rate_limited(_upload(same_ip_other_port, SMALL_AUDIO))


def test_messages_rate_limit_counts_rejected_requests(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    _patch_seam(monkeypatch, "request_transcription", returns="ok")
    for _ in range(10):
        assert _ask(client, "").status_code == 400  # rejected later, but counted
    _assert_rate_limited(_ask(client, "何かある？"))
    _assert_rate_limited(_ask(client, ""))
    # The transcribe bucket is independent.
    assert _upload(client, SMALL_AUDIO).status_code == 200

    clock[0] += _svc().RATE_LIMIT_WINDOW_SECONDS + 1
    assert _ask(client, "何かある？").status_code == 200


def test_messages_rate_limit_eleventh_request(client: TestClient, clock: list[float]) -> None:
    for _ in range(10):
        assert _ask(client, "何かある？").status_code == 200
    _assert_rate_limited(_ask(client, "何かある？"))


def test_rate_limit_window_slides(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    _patch_seam(monkeypatch, "request_transcription", returns="ok")
    window = _svc().RATE_LIMIT_WINDOW_SECONDS
    for _ in range(5):
        assert _upload(client, SMALL_AUDIO).status_code == 200
    clock[0] += window / 2
    for _ in range(5):
        assert _upload(client, SMALL_AUDIO).status_code == 200
    _assert_rate_limited(_upload(client, SMALL_AUDIO))
    # Past the first five only. A sliding window frees those five slots (four if the 429
    # above is also counted, which the contract leaves open); a fixed window would free all.
    clock[0] += window / 2 + 1
    passed = 0
    while passed <= 10 and _upload(client, SMALL_AUDIO).status_code == 200:
        passed += 1
    assert passed in (4, 5)


# --------------------------------------------------------------------------
# POST /api/concierge/messages — LLM path
# --------------------------------------------------------------------------


def test_messages_speaking_is_grounded_in_db_rows(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
) -> None:
    today = _today()
    date_to = (today + timedelta(days=7)).isoformat()
    extraction = _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(dateFrom=today.isoformat(), dateTo=date_to, companion="alone"),
    )
    recommendation = _patch_seam(
        monkeypatch,
        "request_recommendation",
        returns=_draft(
            "  今週は3つのイベントがおすすめです！  ",
            {
                1: "  清渓川で光の祭りを楽しめます。 ",
                2: "新村で気軽に参加できます。",
                4: "美術好きに。",
            },
        ),
    )
    history = [
        {"role": "user", "content": "イベントを探しています"},
        {"role": "assistant", "content": "どんなイベントがいいですか？"},
    ]

    response = _ask(client, "今週末、一人でも行けるイベントある？", history)

    assert response.status_code == 200, response.text
    body = response.json()
    _assert_speaking(body, [1, 2, 4])  # first three by start_date, at most 3
    assert body["reply"] == "今週は3つのイベントがおすすめです！"
    assert body["filters"] == {
        "dateFrom": today.isoformat(),
        "dateTo": date_to,
        "area": None,
        "category": None,
        "companion": "alone",
        "keywords": [],
    }
    reasons = {item["event"]["id"]: item["reasonJa"] for item in body["events"]}
    assert reasons == {
        1: "清渓川で光の祭りを楽しめます。",
        2: "新村で気軽に参加できます。",
        4: "美術好きに。",
    }

    # The card is the EventSummary of the real row, in camelCase with KST times.
    card = body["events"][0]["event"]
    row = next(r for r in fake_db.tables["events"] if r["id"] == 1)
    assert card["title"] == "서울빛초롱축제"
    assert card["titleJa"] == "ソウルランタンフェスティバル"
    assert card["category"] == "festival"
    assert card["venueName"] == "청계천"
    assert card["venueNameJa"] == "清渓川"
    assert card["startDate"] == to_kst_iso(row["start_date"])
    assert card["endDate"] == to_kst_iso(row["end_date"])
    assert card["lat"] == 37.5692 and card["lng"] == 126.9784
    assert card["imageUrl"] == "https://img.example.test/1.jpg"
    assert card["isFree"] is True
    assert card["companionCount"] == 1  # one future post, one already met
    assert body["events"][1]["event"]["titleJa"] is None
    assert body["events"][1]["event"]["isFree"] is False
    assert body["events"][1]["event"]["title"] == "KOREC 신촌 데모 페스티벌"

    # Seam inputs: the user's text and history, KST today, and only the DB rows.
    assert extraction[0]["text"] == "今週末、一人でも行けるイベントある？"
    assert [turn.role for turn in extraction[0]["history"]] == ["user", "assistant"]
    assert extraction[0]["today"] in {today, _today()}
    assert [event.id for event in recommendation[0]["events"]] == [1, 2, 4]
    assert recommendation[0]["filters"].companion == "alone"
    assert fake_db.queries_for("events"), "the events table was queried"
    assert fake_db.storage_touched == 0


def test_messages_area_and_category_filter_the_db(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", category="performance"),
    )
    _patch_seam(
        monkeypatch, "request_recommendation", returns=_draft("江南の公演です。", {3: "a", 7: "b"})
    )
    body = _ask(client, "江南の公演").json()
    _assert_speaking(body, GANGNAM_PERFORMANCE)
    assert body["filters"]["area"] == "gangnam-songpa"
    assert body["filters"]["category"] == "performance"
    assert body["reply"] == "江南の公演です。"


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({999: "存在しないイベントです。"}, id="unknown-id"),
        pytest.param({5: "漢江のミュージカル。"}, id="real-event-not-returned"),
        pytest.param({999: "架空", 5: "実在だが対象外"}, id="both"),
    ],
)
def test_messages_hallucinated_items_are_dropped(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    extra: dict[int, str],
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", category="performance"),
    )
    _patch_seam(
        monkeypatch,
        "request_recommendation",
        returns=_draft("ID 999 の架空イベントもおすすめ！", {3: "ジャズが好きな方に。", **extra}),
    )

    body = _ask(client, "江南の公演").json()

    _assert_speaking(body, GANGNAM_PERFORMANCE)
    assert body["reply"] == _svc().REPLY_FALLBACK_SPEAKING_JA
    reasons = {item["event"]["id"]: item["reasonJa"] for item in body["events"]}
    assert reasons[3] == "ジャズが好きな方に。"
    # No reason from the draft for event 7: a deterministic one, not a hallucinated text.
    assert reasons[7].strip()
    assert reasons[7] not in extra.values()


def test_messages_missing_reasons_are_deterministic(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", category="performance"),
    )
    _patch_seam(
        monkeypatch,
        "request_recommendation",
        returns=_draft("どうぞ。", {3: "   ", 7: "x" * 500}),
    )
    first = _ask(client, "江南の公演").json()
    second = _ask(client, "江南の公演").json()
    _assert_speaking(first, GANGNAM_PERFORMANCE)
    assert first["reply"] == "どうぞ。"
    assert [i["reasonJa"] for i in first["events"]] == [i["reasonJa"] for i in second["events"]]
    assert first["events"][0]["reasonJa"].strip()


@pytest.mark.parametrize("reply", ["", "   "])
def test_messages_blank_draft_reply_uses_fixed_text(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, reply: str
) -> None:
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted())
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft(reply, {1: "理由"}))
    body = _ask(client, "何かある？").json()
    _assert_speaking(body, [1, 2, 4])
    assert body["reply"] == _svc().REPLY_FALLBACK_SPEAKING_JA


def test_messages_long_draft_reply_is_bounded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted())
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("長" * 1000, {1: "理由"}))
    body = _ask(client, "何かある？").json()
    _assert_speaking(body, [1, 2, 4])
    assert len(body["reply"]) <= 300


# -- untrusted extraction output ------------------------------------------

_T = _today()
_FUTURE_A = (_T + timedelta(days=2)).isoformat()
_FUTURE_B = (_T + timedelta(days=10)).isoformat()


@pytest.mark.parametrize(
    ("fields", "raw", "expected"),
    [
        pytest.param(
            {"area": "shibuya", "category": "music", "companion": "family"},
            None,
            {"area": None, "category": None, "companion": None},
            id="invalid-enums",
        ),
        pytest.param(
            {"area": "gangnam-songpa", "category": "performance", "companion": "together"},
            None,
            {"area": "gangnam-songpa", "category": "performance", "companion": "together"},
            id="valid-enums-kept",
        ),
        pytest.param(
            {},
            {"area": 5, "category": ["festival"], "companion": True},
            {"area": None, "category": None, "companion": None},
            id="non-string-enums",
        ),
        pytest.param(
            {"dateFrom": "2026-13-45", "dateTo": "next week"},
            None,
            {"dateFrom": None, "dateTo": None},
            id="garbage-dates",
        ),
        pytest.param(
            {"dateFrom": "2026-02-30", "dateTo": "2026/12/01"},
            None,
            {"dateFrom": None, "dateTo": None},
            id="impossible-or-wrong-format-dates",
        ),
        pytest.param(
            {"dateFrom": "1899-12-31", "dateTo": "9999-12-31"},
            None,
            {"dateFrom": None, "dateTo": None},
            id="dates-out-of-year-range",
        ),
        pytest.param(
            {"dateFrom": _FUTURE_B, "dateTo": _FUTURE_A},
            None,
            {"dateFrom": _FUTURE_A, "dateTo": _FUTURE_B},
            id="reversed-dates-swapped",
        ),
        pytest.param(
            {},
            {"keywords": [1, None, "ランタン", {"x": 1}, ["KOREC"]]},
            {"keywords": ["ランタン"]},
            id="non-string-keywords",
        ),
        pytest.param(
            {"keywords": ["ラン,タン", "ランタン", "  ", "", "(KOREC)"]},
            None,
            {"keywords": ["ランタン", "KOREC"]},
            id="sanitised-deduplicated-keywords",
        ),
        pytest.param(
            {"keywords": ["k1", "k2", "k3", "k4", "k5", "k6", "k7"]},
            None,
            {"keywords": ["k1", "k2", "k3", "k4", "k5"]},
            id="at-most-five-keywords",
        ),
    ],
)
def test_messages_normalise_untrusted_extraction(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    fields: dict[str, Any],
    raw: dict[str, Any] | None,
    expected: dict[str, Any],
) -> None:
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(raw, **fields))
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))

    response = _ask(client, "何かある？")

    assert response.status_code == 200, response.text
    body = response.json()
    _assert_message_shape(body)
    for key, value in expected.items():
        assert body["filters"][key] == value, key
    for value in (body["filters"]["dateFrom"], body["filters"]["dateTo"]):
        assert value is None or ISO_DATE.match(value)


def test_messages_over_long_keyword_is_bounded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch, "request_extraction", returns=_extracted(keywords=["あ" * 60, "KOREC"])
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))
    body = _ask(client, "何かある？").json()
    _assert_message_shape(body)
    assert "KOREC" in body["filters"]["keywords"]
    assert all(isinstance(k, str) and 1 <= len(k) <= 50 for k in body["filters"]["keywords"])


# -- clarifying ------------------------------------------------------------


@pytest.mark.parametrize(
    "history",
    [
        pytest.param([], id="no-history"),
        pytest.param(_history(0, user_turns=3), id="users-only"),
        pytest.param(_history(1, user_turns=3), id="one-assistant-turn"),
    ],
)
def test_messages_clarifying_when_conditions_are_missing(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    history: list[dict[str, str]],
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(
            area="shibuya", missing=["dateFrom"], clarifyingQuestionJa="いつ頃行きたいですか？"
        ),
    )
    recommendation = _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {}))

    body = _ask(client, "イベントある？", history).json()

    _assert_message_shape(body)
    assert body["state"] == "clarifying"
    assert body["reply"] == "いつ頃行きたいですか？"
    assert body["events"] == []
    assert body["suggestTicket"] is False
    assert body["filters"]["area"] is None  # normalised even when clarifying
    assert fake_db.queries_for("events") == []
    assert recommendation == []


@pytest.mark.parametrize("question", [None, "", "   "])
def test_messages_clarifying_default_question(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, question: str | None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(missing=["area"], clarifyingQuestionJa=question),
    )
    body = _ask(client, "イベントある？").json()
    assert body["state"] == "clarifying"
    assert body["reply"] == _svc().REPLY_CLARIFY_DEFAULT_JA


@pytest.mark.parametrize("assistant_turns", [2, 3])
def test_messages_never_asks_a_third_time(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    assistant_turns: int,
) -> None:
    assert _svc().MAX_CLARIFYING_TURNS == 2
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(missing=["dateFrom"], clarifyingQuestionJa="いつですか？"),
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {1: "理由"}))

    body = _ask(client, "どれでもいい", _history(assistant_turns)).json()

    _assert_speaking(body, [1, 2, 4])
    assert fake_db.queries_for("events")


# -- not found and dates ---------------------------------------------------


def test_messages_not_found_on_the_llm_path_is_strict(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", keywords=["ドラゴン"]),
    )
    recommendation = _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {}))

    body = _ask(client, "江南のドラゴン").json()

    _assert_not_found(body)
    assert body["filters"]["keywords"] == ["ドラゴン"]
    assert body["filters"]["area"] == "gangnam-songpa"
    assert recommendation == []


def test_messages_keyword_never_returns_an_ended_event(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    # Event 6 ("ランタン展") has ended; only event 1 may be recommended.
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(keywords=["ランタン"]))
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {6: "終了"}))
    body = _ask(client, "ランタン").json()
    _assert_speaking(body, [1])
    assert body["reply"] == _svc().REPLY_FALLBACK_SPEAKING_JA  # draft named an unknown id


def test_messages_keywords_are_merged_in_order(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(keywords=["KOREC", "ランタン", "뮤지컬", "ジャズ"]),
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))
    body = _ask(client, "いろいろ").json()
    # KOREC -> [2]; ランタン -> [1]; 뮤지컬 -> [5, 7]; first three kept.
    _assert_speaking(body, [2, 1, 5])


def test_messages_past_date_to_is_not_found(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    past = _today() - timedelta(days=3)
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(
            dateFrom=(past - timedelta(days=30)).isoformat(), dateTo=past.isoformat()
        ),
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {6: "終了"}))
    _assert_not_found(_ask(client, "先月のイベント").json())


def test_messages_past_date_from_is_raised_to_today(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(
            dateFrom=(_today() - timedelta(days=60)).isoformat(), category="exhibition"
        ),
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))
    body = _ask(client, "展示").json()
    _assert_speaking(body, [4, 8])  # event 6 (ended exhibition) is excluded


# --------------------------------------------------------------------------
# POST /api/concierge/messages — fallback (no 5xx, real DB rows only)
# --------------------------------------------------------------------------


def _assert_fallback_speaking(body: dict[str, Any], expected_ids: list[int]) -> None:
    _assert_speaking(body, expected_ids)
    assert body["reply"] == _svc().REPLY_FALLBACK_SPEAKING_JA


def test_fallback_without_api_key_attempts_no_network(
    client: TestClient, no_network: list[Any]
) -> None:
    body = _ask(client, "江南の公演ある？").json()
    _assert_fallback_speaking(body, GANGNAM_PERFORMANCE)
    assert body["filters"]["area"] == "gangnam-songpa"
    assert body["filters"]["category"] == "performance"
    assert no_network == []


def test_fallback_on_extraction_error_logs_nothing_sensitive(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _patch_seam(
        monkeypatch,
        "request_extraction",
        raises=ValueError("model refused: test-only-exception-detail"),
    )
    recommendation = _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {}))
    text = "江南の公演ある？ USER-TEXT-MARKER"

    response = _ask(client, text)

    assert response.status_code == 200, response.text
    body = response.json()
    _assert_message_shape(body)
    assert body["state"] == "speaking"
    assert body["reply"] == _svc().REPLY_FALLBACK_SPEAKING_JA
    assert set(_ids(body)) <= set(GANGNAM_PERFORMANCE) and _ids(body)
    assert recommendation == []  # step 3 only runs when step 1 used the LLM
    logs = _log_text(caplog)
    assert "USER-TEXT-MARKER" not in logs
    assert "test-only-exception-detail" not in logs
    assert FAKE_OPENAI_KEY not in logs


@pytest.mark.parametrize(
    "error",
    [RuntimeError("boom"), TimeoutError(), ConnectionError("down"), KeyError("choices")],
    ids=lambda e: type(e).__name__,
)
def test_fallback_on_any_extraction_exception(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, error: Exception
) -> None:
    _patch_seam(monkeypatch, "request_extraction", raises=error)
    _assert_fallback_speaking(_ask(client, "江南の公演ある？").json(), GANGNAM_PERFORMANCE)


def test_fallback_on_extraction_timeout_is_prompt(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    monkeypatch.setattr("app.services.concierge.OPENAI_TIMEOUT_SECONDS", 0.05)
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(), delay=5)
    recommendation = _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {}))

    started = time.monotonic()
    body = _ask(client, "江南の公演ある？").json()
    elapsed = time.monotonic() - started

    _assert_fallback_speaking(body, GANGNAM_PERFORMANCE)
    assert elapsed < 2.0
    assert recommendation == []


@pytest.mark.parametrize("mode", ["raises", "times-out"])
def test_fallback_when_recommendation_fails_keeps_extracted_filters(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, mode: str
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", category="performance", companion="together"),
    )
    if mode == "raises":
        _patch_seam(monkeypatch, "request_recommendation", raises=RuntimeError("bad json"))
    else:
        monkeypatch.setattr("app.services.concierge.OPENAI_TIMEOUT_SECONDS", 0.05)
        _patch_seam(monkeypatch, "request_recommendation", returns=_draft("late", {}), delay=5)

    started = time.monotonic()
    body = _ask(client, "誰かと公演に行きたい").json()
    elapsed = time.monotonic() - started

    _assert_fallback_speaking(body, GANGNAM_PERFORMANCE)
    assert body["filters"]["area"] == "gangnam-songpa"
    assert body["filters"]["category"] == "performance"
    assert body["filters"]["companion"] == "together"
    assert all(item["reasonJa"].strip() for item in body["events"])
    assert elapsed < 2.0


def test_llm_budget_is_shared_between_extraction_and_recommendation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    monkeypatch.setattr("app.services.concierge.OPENAI_TIMEOUT_SECONDS", 1.0)
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa"),
        delay=0.8,
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("late", {}), delay=5)

    started = time.monotonic()
    body = _ask(client, "江南").json()
    elapsed = time.monotonic() - started

    _assert_fallback_speaking(body, GANGNAM_PERFORMANCE)
    # A shared 1.0 s budget ends near 1.0 s; a fresh 1.0 s per call would take ~1.8 s.
    assert elapsed < 1.5


# Alias assumptions (the contract names the alias tables but not their entries): the
# Japanese kanji and Korean names of the districts (江南/강남, 麻浦/마포) and of the
# categories (公演/공연, 祭り/축제) are taken to be in them.
@pytest.mark.parametrize(
    ("text", "area", "category", "expected"),
    [
        ("江南の公演ある？", "gangnam-songpa", "performance", GANGNAM_PERFORMANCE),
        ("강남 공연 있어?", "gangnam-songpa", "performance", GANGNAM_PERFORMANCE),
        ("江南で何かある？", "gangnam-songpa", None, GANGNAM_PERFORMANCE),
        ("麻浦のお祭り", "mapo-seodaemun", "festival", MAPO_FESTIVAL),
        ("마포 축제", "mapo-seodaemun", "festival", MAPO_FESTIVAL),
    ],
)
def test_fallback_aliases_filter_by_area_and_category(
    client: TestClient,
    text: str,
    area: str,
    category: str | None,
    expected: list[int],
) -> None:
    body = _ask(client, text).json()
    _assert_fallback_speaking(body, expected)
    assert body["filters"]["area"] == area
    assert body["filters"]["category"] == category


@pytest.mark.parametrize(
    ("text", "keyword", "expected"),
    [
        pytest.param("ランタン見たい", "ランタン", [1], id="katakana-title-ja"),
        pytest.param("KORECのイベント", "KOREC", [2], id="latin-venue"),
        pytest.param("빛초롱 보고 싶어", "빛초롱", [1], id="hangul-title"),
    ],
)
def test_fallback_keywords_find_seeded_events(
    client: TestClient, text: str, keyword: str, expected: list[int]
) -> None:
    body = _ask(client, text).json()
    _assert_fallback_speaking(body, expected)
    assert keyword in body["filters"]["keywords"]
    assert len(body["filters"]["keywords"]) <= 5


def test_fallback_unmatched_keyword_relaxes_to_structured_filters(client: TestClient) -> None:
    body = _ask(client, "ドラゴン江南").json()
    _assert_fallback_speaking(body, GANGNAM_PERFORMANCE)
    assert body["filters"]["area"] == "gangnam-songpa"


def test_fallback_vague_text_is_never_clarifying(client: TestClient) -> None:
    body = _ask(client, "何かおすすめある？", _history(0)).json()
    _assert_fallback_speaking(body, [1, 2, 4])


def test_fallback_not_found_suggests_a_ticket(client: TestClient, fake_db: _FakeSupabase) -> None:
    fake_db.tables["events"] = [r for r in fake_db.tables["events"] if r["id"] == 6]  # ended only
    _assert_not_found(_ask(client, "何かある？").json())


@pytest.mark.parametrize(("word", "offset"), [("今日", 0), ("明日", 1)])
def test_fallback_date_words(client: TestClient, word: str, offset: int) -> None:
    body = _ask(client, f"{word}行けるイベントある？").json()
    _assert_message_shape(body)
    assert body["state"] in ("speaking", "not_found")
    day = (_today() + timedelta(days=offset)).isoformat()
    assert body["filters"]["dateFrom"] == day
    assert body["filters"]["dateTo"] == day


# --------------------------------------------------------------------------
# POST /api/concierge/messages — request validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "field"),
    [
        pytest.param({}, "text", id="missing-text"),
        pytest.param({"text": ""}, "text", id="empty-text"),
        pytest.param({"text": "   \n "}, "text", id="blank-text"),
        pytest.param({"text": "あ" * 501}, "text", id="long-text"),
        pytest.param({"text": 12}, "text", id="non-string-text"),
        pytest.param(
            {"text": "hi", "history": [{"role": "system", "content": "x"}]}, "role", id="role"
        ),
        pytest.param(
            {"text": "hi", "history": [{"role": "user", "content": ""}]}, "content", id="content"
        ),
        pytest.param(
            {"text": "hi", "history": [{"role": "user", "content": "あ" * 2001}]},
            "content",
            id="long-content",
        ),
        pytest.param(
            {"text": "hi", "history": [{"role": "user", "content": "x"}] * 21},
            "history",
            id="too-many-turns",
        ),
        pytest.param({"text": "hi", "history": "nope"}, "history", id="history-not-list"),
    ],
)
def test_messages_request_validation(client: TestClient, body: dict[str, Any], field: str) -> None:
    response = client.post("/api/concierge/messages", json=body)
    _assert_error(response, 400, "VALIDATION_ERROR", field)


def test_messages_accepts_limits(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted())
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))
    history = [{"role": "user", "content": "あ" * 2000}] * 20
    response = _ask(client, "あ" * 500, history)
    assert response.status_code == 200, response.text


# --------------------------------------------------------------------------
# Saved conditions (S17) and notifications (S18)
# --------------------------------------------------------------------------

PROTECTED_ROUTES = [
    ("GET", "/api/saved-conditions", None),
    ("POST", "/api/saved-conditions", {}),
    ("DELETE", "/api/saved-conditions/1", None),
    ("GET", "/api/notifications", None),
    ("GET", "/api/notifications/1", None),
]


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="no-token"),
        pytest.param({"Authorization": "Bearer not-a-jwt"}, id="malformed-token"),
        pytest.param({"Authorization": "Basic dXNlcjpwYXNz"}, id="wrong-scheme"),
    ],
)
@pytest.mark.parametrize(("method", "path", "body"), PROTECTED_ROUTES)
def test_protected_routes_require_a_valid_token(
    client: TestClient,
    fake_db: _FakeSupabase,
    headers: dict[str, str],
    method: str,
    path: str,
    body: Any,
) -> None:
    before = {name: [dict(r) for r in rows] for name, rows in fake_db.tables.items()}
    response = client.request(method, path, headers=headers, json=body)
    _assert_error(response, 401, "UNAUTHORIZED")
    assert fake_db.tables == before


def _assert_condition_shape(item: dict[str, Any]) -> None:
    assert set(item) == SAVED_CONDITION_KEYS
    assert isinstance(item["id"], int)
    assert KST_ISO.match(item["createdAt"])
    for key in ("dateFrom", "dateTo"):
        assert item[key] is None or ISO_DATE.match(item[key])


def test_create_saved_condition_with_full_body(client: TestClient, fake_db: _FakeSupabase) -> None:
    date_from = (_today() + timedelta(days=3)).isoformat()
    date_to = (_today() + timedelta(days=4)).isoformat()
    payload = {
        "labelJa": "週末の江南ジャズ",
        "dateFrom": date_from,
        "dateTo": date_to,
        "area": "gangnam-songpa",
        "category": "performance",
        "companion": "alone",
        "keywords": [" ジャズ ", " ", "コンサート"],
        "notifyLine": False,
    }

    response = client.post("/api/saved-conditions", json=payload, headers=_bearer(USER_A))

    assert response.status_code == 201, response.text
    item = response.json()
    _assert_condition_shape(item)
    assert {k: v for k, v in item.items() if k not in ("id", "createdAt")} == {
        **payload,
        "keywords": ["ジャズ", "コンサート"],
    }
    stored = next(r for r in fake_db.tables["saved_conditions"] if r["id"] == item["id"])
    assert stored["user_id"] == USER_A
    assert stored["label_ja"] == "週末の江南ジャズ"
    assert item["createdAt"] == to_kst_iso(stored["created_at"])


def test_create_saved_condition_with_empty_body_uses_defaults(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    response = client.post("/api/saved-conditions", json={}, headers=_bearer(USER_B))
    assert response.status_code == 201, response.text
    item = response.json()
    _assert_condition_shape(item)
    assert item["labelJa"] == ""
    assert item["keywords"] == []
    assert item["notifyLine"] is True
    for key in ("dateFrom", "dateTo", "area", "category", "companion"):
        assert item[key] is None
    stored = next(r for r in fake_db.tables["saved_conditions"] if r["id"] == item["id"])
    assert stored["user_id"] == USER_B


def test_list_saved_conditions_is_caller_only_and_newest_first(client: TestClient) -> None:
    response = client.get("/api/saved-conditions", headers=_bearer(USER_A))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"items"}
    assert [item["id"] for item in body["items"]] == [4, 3, 1]  # tie on createdAt -> id desc
    for item in body["items"]:
        _assert_condition_shape(item)
    assert body["items"][0]["keywords"] == ["ジャズ"]
    assert body["items"][1]["area"] == "gangnam-songpa"

    created = client.post("/api/saved-conditions", json={}, headers=_bearer(USER_A)).json()
    listed = client.get("/api/saved-conditions", headers=_bearer(USER_A)).json()
    assert [i["id"] for i in listed["items"]] == [created["id"], 4, 3, 1]

    other = client.get("/api/saved-conditions", headers=_bearer(USER_B)).json()
    assert [item["id"] for item in other["items"]] == [2]
    assert client.get("/api/saved-conditions", headers=_bearer(999)).json() == {"items": []}


def test_delete_own_saved_condition(client: TestClient, fake_db: _FakeSupabase) -> None:
    response = client.delete("/api/saved-conditions/3", headers=_bearer(USER_A))
    assert response.status_code == 204
    assert response.content == b""
    remaining = client.get("/api/saved-conditions", headers=_bearer(USER_A)).json()
    assert [item["id"] for item in remaining["items"]] == [4, 1]
    assert all(r["id"] != 3 for r in fake_db.tables["saved_conditions"])

    again = client.delete("/api/saved-conditions/3", headers=_bearer(USER_A))
    _assert_error(again, 404, "CONDITION_NOT_FOUND")


def test_delete_another_users_saved_condition_is_forbidden(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    response = client.delete("/api/saved-conditions/2", headers=_bearer(USER_A))
    _assert_error(response, 403, "FORBIDDEN")
    assert any(r["id"] == 2 for r in fake_db.tables["saved_conditions"])
    listed = client.get("/api/saved-conditions", headers=_bearer(USER_B)).json()
    assert [i["id"] for i in listed["items"]] == [2]


BAD_IDS = ["999999", "0", "-1", "abc", "1.5", "１", "99999999999999999999", str(2**63)]


@pytest.mark.parametrize("condition_id", BAD_IDS)
def test_delete_unknown_saved_condition_is_404(
    client: TestClient, fake_db: _FakeSupabase, condition_id: str
) -> None:
    before = [dict(r) for r in fake_db.tables["saved_conditions"]]
    response = client.delete(f"/api/saved-conditions/{condition_id}", headers=_bearer(USER_A))
    _assert_error(response, 404, "CONDITION_NOT_FOUND")
    assert fake_db.tables["saved_conditions"] == before


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"area": "shibuya"}, "area"),
        ({"category": "music"}, "category"),
        ({"companion": "family"}, "companion"),
        ({"keywords": [f"k{i}" for i in range(11)]}, "keywords"),
        ({"keywords": ["あ" * 51]}, "keywords"),
        ({"keywords": [""]}, "keywords"),
        ({"keywords": "ジャズ"}, "keywords"),
        ({"labelJa": "あ" * 121}, "labelJa"),
        ({"dateFrom": "2026-02-30"}, "dateFrom"),
        ({"dateTo": "next week"}, "dateTo"),
        ({"notifyLine": "maybe"}, "notifyLine"),
        ({"dateFrom": "2026-12-10", "dateTo": "2026-12-01"}, "dateTo"),
    ],
)
def test_create_saved_condition_validation(
    client: TestClient, fake_db: _FakeSupabase, payload: dict[str, Any], field: str
) -> None:
    before = len(fake_db.tables["saved_conditions"])
    response = client.post("/api/saved-conditions", json=payload, headers=_bearer(USER_A))
    _assert_error(response, 400, "VALIDATION_ERROR", field)
    assert len(fake_db.tables["saved_conditions"]) == before


def test_create_saved_condition_accepts_limits(client: TestClient) -> None:
    payload = {
        "labelJa": "あ" * 120,
        "keywords": ["い" * 50] + [f"k{i}" for i in range(9)],
        "dateFrom": "2026-12-01",
        "dateTo": "2026-12-01",
    }
    response = client.post("/api/saved-conditions", json=payload, headers=_bearer(USER_A))
    assert response.status_code == 201, response.text
    assert len(response.json()["keywords"]) == 10


def _assert_notification_shape(item: dict[str, Any]) -> None:
    assert set(item) == NOTIFICATION_KEYS
    assert isinstance(item["id"], int)
    assert isinstance(item["eventId"], int)
    assert KST_ISO.match(item["sentAt"])


def test_list_notifications_is_caller_only_and_newest_first(client: TestClient) -> None:
    response = client.get("/api/notifications", headers=_bearer(USER_A))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"items"}
    assert [item["id"] for item in body["items"]] == [4, 2, 1]  # tie on sentAt -> id desc
    for item in body["items"]:
        _assert_notification_shape(item)
    assert [item["eventId"] for item in body["items"]] == [4, 3, 1]
    assert body["items"][0]["channel"] == "line"
    assert body["items"][0]["messageJa"] == "新しいイベント 4"
    assert body["items"][0]["conditionId"] is None
    assert body["items"][0]["sentAt"] == to_kst_iso("2026-11-25T01:00:00+00:00")

    other = client.get("/api/notifications", headers=_bearer(USER_B)).json()
    assert [item["id"] for item in other["items"]] == [3]


def test_get_own_notification(client: TestClient) -> None:
    response = client.get("/api/notifications/2", headers=_bearer(USER_A))
    assert response.status_code == 200, response.text
    item = response.json()
    _assert_notification_shape(item)
    assert item["id"] == 2 and item["eventId"] == 3


def test_get_another_users_notification_is_forbidden(client: TestClient) -> None:
    _assert_error(client.get("/api/notifications/3", headers=_bearer(USER_A)), 403, "FORBIDDEN")


@pytest.mark.parametrize("notification_id", BAD_IDS)
def test_get_unknown_notification_is_404(client: TestClient, notification_id: str) -> None:
    response = client.get(f"/api/notifications/{notification_id}", headers=_bearer(USER_A))
    _assert_error(response, 404, "NOTIFICATION_NOT_FOUND")
