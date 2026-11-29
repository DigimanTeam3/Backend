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
import math
import os
import random
import re
import socket
import struct
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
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
    "source", "rawCategory",
}  # fmt: skip
FILTER_KEYS = {"dateFrom", "dateTo", "area", "category", "companion", "keywords"}
RESPONSE_KEYS = {
    "state", "reply", "filters", "events", "suggestTicket",
    "kind", "recommendations", "suggestions", "conditions",
}  # fmt: skip
SAVED_CONDITION_KEYS = {
    "id", "labelJa", "dateFrom", "dateTo", "area", "category", "companion", "keywords",
    "notifyLine", "createdAt", "condition", "labels", "matched",
}  # fmt: skip
NOTIFICATION_KEYS = {
    "id", "eventId", "conditionId", "channel", "messageJa", "sentAt",
    "event", "condition", "createdAt",
}  # fmt: skip
EXTRACTED_KEYS = {
    "dateFrom", "dateTo", "area", "category", "companion", "keywords", "missing",
    "clarifyingQuestionJa",
}  # fmt: skip

# D15: the settings that choose and shape the ElevenLabs voice.
D15_SETTINGS = (
    "SPEECH_PROVIDER",
    "ELEVENLABS_API_KEY",
    "ELEVENLABS_VOICE_ID",
    "ELEVENLABS_TTS_MODEL",
    "ELEVENLABS_TTS_FALLBACK_MODEL",
    "ELEVENLABS_PRIMARY_TIMEOUT_SECONDS",
)

SEAM_PARAMS: dict[str, tuple[str, ...]] = {
    "request_transcription": ("audio", "filename", "content_type"),
    "request_extraction": ("text", "history", "today"),
    "request_recommendation": ("text", "filters", "events"),
    "request_speech": ("text",),
    "request_elevenlabs_speech": ("text", "model"),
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
    "organizer_ja",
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
        *D15_SETTINGS,
    ):
        monkeypatch.delenv(name, raising=False)
    # An empty value also overrides a key that a local `.env` file might hold.
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "")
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
# Rate limits behind the hosting proxy (the container runs uvicorn with --proxy-headers
# and FORWARDED_ALLOW_IPS defaulting to `*`; see the Dockerfile)
# --------------------------------------------------------------------------

_PLATFORM_PROXY = ("10.1.2.3", 443)  # every request reaches the app from the platform proxy


def _transcribe_as(client: TestClient, forwarded_for: str) -> Any:
    return client.post(
        "/api/concierge/transcribe",
        files={"audio": ("a.webm", SMALL_AUDIO, "audio/webm")},
        headers={"X-Forwarded-For": forwarded_for},
    )


def test_rate_limit_is_per_forwarded_client_behind_the_trusted_proxy(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    _patch_seam(monkeypatch, "request_transcription", returns="ok")
    # As the container runs it: proxy headers on, forwarders trusted from FORWARDED_ALLOW_IPS=*.
    proxied = ProxyHeadersMiddleware(app, trusted_hosts="*")
    with _Client(proxied, client=_PLATFORM_PROXY) as via_proxy:
        for _ in range(_svc().RATE_LIMIT_MAX_REQUESTS):
            assert _transcribe_as(via_proxy, "198.51.100.1").status_code == 200
        _assert_rate_limited(_transcribe_as(via_proxy, "198.51.100.1"))
        # A second user behind the same proxy has their own bucket ...
        for _ in range(_svc().RATE_LIMIT_MAX_REQUESTS):
            assert _transcribe_as(via_proxy, "198.51.100.2").status_code == 200
        # ... and their 11th call is limited too; the first user is still limited.
        _assert_rate_limited(_transcribe_as(via_proxy, "198.51.100.2"))
        _assert_rate_limited(_transcribe_as(via_proxy, "198.51.100.1"))


def test_untrusted_proxy_puts_every_forwarded_client_in_one_bucket(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    """uvicorn's default (trust 127.0.0.1 only): the gap the container command closes."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    _patch_seam(monkeypatch, "request_transcription", returns="ok")
    proxied = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    with _Client(proxied, client=_PLATFORM_PROXY) as via_proxy:
        for index in range(_svc().RATE_LIMIT_MAX_REQUESTS):
            assert _transcribe_as(via_proxy, f"198.51.100.{index + 1}").status_code == 200
        _assert_rate_limited(_transcribe_as(via_proxy, "198.51.100.200"))


def test_forwarded_client_choice_with_star_and_with_the_proxy_range(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    """A platform that appends to X-Forwarded-For sends `<client-supplied>, <real client>`.

    With `*` (the container default) uvicorn keys on the leftmost entry, which the client
    chose; with FORWARDED_ALLOW_IPS narrowed to the proxy it keys on the appended address.
    """
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    _patch_seam(monkeypatch, "request_transcription", returns="ok")
    limit = _svc().RATE_LIMIT_MAX_REQUESTS

    narrowed = ProxyHeadersMiddleware(app, trusted_hosts=_PLATFORM_PROXY[0])
    with _Client(narrowed, client=_PLATFORM_PROXY) as via_proxy:
        for index in range(limit):
            spoofed = f"203.0.113.{index + 1}, 198.51.100.7"
            assert _transcribe_as(via_proxy, spoofed).status_code == 200
        _assert_rate_limited(_transcribe_as(via_proxy, "203.0.113.250, 198.51.100.7"))

    _svc().reset_rate_limits()
    star = ProxyHeadersMiddleware(app, trusted_hosts="*")
    with _Client(star, client=_PLATFORM_PROXY) as via_proxy:
        for index in range(limit + 1):
            spoofed = f"203.0.113.{index + 1}, 198.51.100.7"
            assert _transcribe_as(via_proxy, spoofed).status_code == 200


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

    response = _ask(client, "一人でも行けるイベントある？", history)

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
    assert extraction[0]["text"] == "一人でも行けるイベントある？"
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
            # One keyword matches, so the keywords are the applied filters (not relaxed).
            {"keywords": ["KOREC", "k2", "k3", "k4", "k5", "k6", "k7"]},
            None,
            {"keywords": ["KOREC", "k2", "k3", "k4", "k5"]},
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


def test_messages_keyword_miss_on_the_llm_path_retries_without_keywords(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", keywords=["ドラゴン"]),
    )
    recommendation = _patch_seam(
        monkeypatch, "request_recommendation", returns=_draft("ドラゴンのイベントです。", {})
    )

    body = _ask(client, "江南のドラゴン").json()

    _assert_speaking(body, GANGNAM_PERFORMANCE)
    # The filters are the ones that produced the answer: the keyword is gone.
    assert body["filters"]["keywords"] == [] and body["filters"]["area"] == "gangnam-songpa"
    assert body["conditions"]["keywords"] == []
    assert body["reply"] == (
        "「ドラゴン」に一致するイベントは見つかりませんでした。"
        "代わりに、江南・松坡の条件に合うイベントをご紹介します。"
    )
    assert "ドラゴン" not in "".join(item["reasonJa"] for item in body["events"])
    assert recommendation == []  # model wording could claim the dropped word matched


def _set_paid(db: _FakeSupabase, *event_ids: int) -> None:
    for row in db.tables["events"]:
        if row["id"] in event_ids:
            row["is_free"] = False


def test_messages_weekend_free_exhibition_question_is_answered(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
) -> None:
    """The live 21:13 case: 無料 is the free filter, and 전시회 only restates the chosen
    category, so the search succeeds as asked and the reply is a plain positive one."""
    _set_paid(fake_db, 8)  # a paid exhibition in the same window must not be offered
    date_from = (_today() + timedelta(days=1)).isoformat()
    date_to = (_today() + timedelta(days=3)).isoformat()
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(
            dateFrom=date_from, dateTo=date_to, category="exhibition", keywords=["無料", "전시회"]
        ),
    )
    recommendation = _patch_seam(
        monkeypatch,
        "request_recommendation",
        returns=_draft("今週末は無料の展示があります。", {4: "無料で見られます"}),
    )

    # No relative date word (it would set the dates itself): the model's window is used.
    body = _ask(client, "無料で行ける展示はありますか").json()

    _assert_speaking(body, [4])
    assert all(item["event"]["isFree"] for item in body["events"])
    assert body["filters"] == {
        "dateFrom": date_from,
        "dateTo": date_to,
        "area": None,
        "category": "exhibition",
        "companion": None,
        "keywords": [],
    }
    assert body["reply"] == "今週末は無料の展示があります。"
    assert "見つかりません" not in body["reply"]
    assert len(recommendation) == 1 and recommendation[0]["filters"].keywords == []


@pytest.mark.parametrize(
    ("category", "keywords", "expected_ids"),
    [
        ("festival", ["フェスティバル", "축제", "Festival", "イベント"], [1, 2]),
        ("exhibition", ["展示会", "展覧会", "전시", "exhibition", "행사"], [4, 8]),
        ("performance", ["公演", "공연", "Performance", "event", "行事"], [3, 5, 7]),
    ],
)
def test_messages_keywords_that_restate_the_category_are_dropped(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    category: str,
    keywords: list[str],
    expected_ids: list[int],
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(category=category, keywords=keywords),
    )
    recommendation = _patch_seam(
        monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {})
    )
    body = _ask(client, "おすすめは？").json()
    _assert_speaking(body, expected_ids)
    assert body["filters"]["keywords"] == []
    assert body["reply"] == "どうぞ。"
    assert len(recommendation) == 1  # nothing was relaxed


def test_messages_a_keyword_that_adds_something_is_kept(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(category="festival", keywords=["ランタン", "등불", "祭り", "イベント"]),
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("ランタンです。", {}))
    body = _ask(client, "ランタン祭りのイベント").json()
    _assert_speaking(body, [1])
    assert body["filters"]["keywords"] == ["ランタン", "등불"]
    assert body["reply"] == "ランタンです。"


def test_restating_keywords_are_kept_without_a_category() -> None:
    svc = _svc()
    assert svc.drop_redundant_keywords(["전시회", "イベント"], None) == ["전시회"]
    assert svc.drop_redundant_keywords(["전시회"], "festival") == ["전시회"]
    assert svc.drop_redundant_keywords(["전시회", "美術館"], "exhibition") == ["美術館"]


def test_messages_free_plus_a_real_keyword_on_the_llm_path(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
) -> None:
    _set_paid(fake_db, 7)  # 송파 뮤지컬 페스타 is a musical too, but paid
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(keywords=["無料", "ミュージカル", "뮤지컬", "무료"]),
    )
    recommendation = _patch_seam(
        monkeypatch,
        "request_recommendation",
        returns=_draft("無料のミュージカルです。", {5: "理由"}),
    )

    body = _ask(client, "タダで見られるミュージカルある？").json()

    _assert_speaking(body, [5])
    assert body["filters"]["keywords"] == ["ミュージカル", "뮤지컬"]
    assert body["reply"] == "無料のミュージカルです。"
    assert recommendation[0]["filters"].keywords == ["ミュージカル", "뮤지컬"]


def test_messages_free_word_alone_on_the_llm_path_is_a_filter(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
) -> None:
    _set_paid(fake_db, 1)
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(keywords=["free"]))
    recommendation = _patch_seam(
        monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {})
    )
    body = _ask(client, "free events?").json()
    _assert_speaking(body, [4, 8, 3])  # id 1 (paid) and 2 (paid) are left out
    assert body["filters"]["keywords"] == []
    assert len(recommendation) == 1  # nothing was relaxed, so the model words the reply


@pytest.mark.parametrize(
    ("text", "expected_ids", "keywords"),
    [
        ("無料の展示を教えて", [4], []),
        ("무료 전시 추천해줘", [4], []),
        ("無料のランタン", [1], ["ランタン"]),
    ],
)
def test_messages_free_filter_on_the_fallback_path(
    client: TestClient,
    fake_db: _FakeSupabase,
    text: str,
    expected_ids: list[int],
    keywords: list[str],
) -> None:
    _set_paid(fake_db, 8)
    body = _ask(client, text).json()
    _assert_speaking(body, expected_ids)
    assert body["filters"]["keywords"] == keywords
    assert all(item["event"]["isFree"] for item in body["events"])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("無料", True),
        ("無料で行ける", True),
        ("入場無料", True),
        ("タダで", True),
        ("free", True),
        ("FREE entry", True),
        ("무료", True),
        ("무료로", True),
        ("공짜", True),
        ("0円", True),
        ("フリーマーケット", False),
        ("ただいま", False),
        ("freedom", False),
        ("展示", False),
        # (a) a price that ends in 0 is not "free"
        ("100円以内", False),
        ("1000円まで", False),
        ("1,000円", False),
        ("２０００円", False),
        ("500円以内で行ける展示", False),
        ("０円で", True),
        # (b) price does not matter, or "free" is negated
        ("有料・無料問わず", False),
        ("無料でも有料でも", False),
        ("無料じゃなくてもいい", False),
        ("無料でなくても大丈夫", False),
        ("展示だけでなく公演も無料で", True),  # だけでなく is "not only", not a negation
        ("無料・有料を問わず", False),
        ("무료가 아니어도 괜찮아요", False),
        ("有料でもいいです、無料なら嬉しい", False),
        # the indifference or negation word belongs to something else: still free only
        ("ジャンル問わず無料の展示", True),
        ("週末じゃなくてもいいので無料の展示", True),
        ("장소 상관없이 무료 전시", True),
        ("有料のは嫌、無料だけ", True),
        ("유료 말고 무료로", True),
        ("無料で場所問わず", True),
        ("무료 아니어도 돼요", False),
        ("무료든 유료든 상관없어요", False),
        # (b) 무료하다 means "bored"
        ("무료한 주말", False),
        ("무료해서", False),
        ("무료하다", False),
        ("무료 전시", True),
        ("무료로", True),
        # (b) compounds with -free are not about price
        ("barrier-free", False),
        ("free-entry exhibition", True),
        ("free-admission", True),
        ("tax-free shopping", False),
    ],
)
def test_free_words(text: str, expected: bool) -> None:
    assert _svc().free_requested(text) is expected


def test_messages_price_limit_is_not_free_only_on_the_fallback_path(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    _set_paid(fake_db, 8)
    body = _ask(client, "1000円以内で行ける展示").json()
    _assert_speaking(body, [4, 8])  # the paid exhibition is offered too


def test_messages_price_indifference_removes_the_word_but_sets_no_filter(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
) -> None:
    _set_paid(fake_db, 8)
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(category="exhibition", keywords=["無料", "무료"]),
    )
    recommendation = _patch_seam(
        monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {})
    )
    body = _ask(client, "有料・無料問わず展示を教えて").json()
    _assert_speaking(body, [4, 8])
    assert body["filters"]["keywords"] == []
    assert len(recommendation) == 1


def test_messages_bored_in_korean_is_not_free_on_the_fallback_path(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    _set_paid(fake_db, 8)
    body = _ask(client, "무료한 날 갈만한 전시").json()
    assert 8 in _ids(body)  # the paid exhibition is not filtered out
    assert all("무료" not in keyword for keyword in body["filters"]["keywords"])


def test_messages_free_from_an_earlier_user_turn_survives_a_clarify_turn(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
) -> None:
    _set_paid(fake_db, 8)
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(category="exhibition"))
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))
    history = [
        {"role": "user", "content": "無料の展示ある？"},
        {"role": "assistant", "content": "いつ行きますか？"},
    ]
    body = _ask(client, "いつでも", history).json()
    _assert_speaking(body, [4])


def test_messages_a_later_turn_against_paid_keeps_the_earlier_free_request(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
) -> None:
    _set_paid(fake_db, 8)
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(category="exhibition"))
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))
    history = [
        {"role": "user", "content": "無料の展示ある？"},
        {"role": "assistant", "content": "いつ行きますか？"},
    ]
    body = _ask(client, "有料のは要りません", history).json()
    _assert_speaking(body, [4])


def test_messages_a_later_negation_turns_free_off(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
) -> None:
    _set_paid(fake_db, 8)
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(category="exhibition"))
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))
    history = [
        {"role": "user", "content": "無料の展示ある？"},
        {"role": "assistant", "content": "見つかりませんでした。"},
    ]
    body = _ask(client, "無料じゃなくてもいいです", history).json()
    _assert_speaking(body, [4, 8])


def test_free_words_are_removed_from_keywords() -> None:
    found, rest = _svc().split_free_keywords(["無料", "無料展示", "무료로", "ランタン", "Free"])
    assert found is True
    assert rest == ["展示", "ランタン"]
    assert _svc().split_free_keywords(["ランタン"]) == (False, ["ランタン"])


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("江南のドラゴン", "「ドラゴン」"),
        ("강남 드래곤 행사", "「드래곤」"),
    ],
)
def test_relaxed_reply_lists_only_words_in_the_users_language(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, text: str, shown: str
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", keywords=["ドラゴン", "드래곤"]),
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {}))
    body = _ask(client, text).json()
    _assert_speaking(body, GANGNAM_PERFORMANCE)
    assert body["reply"] == (
        f"{shown}に一致するイベントは見つかりませんでした。"
        "代わりに、江南・松坡の条件に合うイベントをご紹介します。"
    )


def test_messages_keyword_hit_on_the_llm_path_keeps_keywords_and_model_wording(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(keywords=["ランタン"]))
    recommendation = _patch_seam(
        monkeypatch, "request_recommendation", returns=_draft("ランタン祭りです。", {1: "光"})
    )
    body = _ask(client, "ランタン").json()
    _assert_speaking(body, [1])
    assert body["filters"]["keywords"] == ["ランタン"]
    assert body["reply"] == "ランタン祭りです。" and body["events"][0]["reasonJa"] == "光"
    assert len(recommendation) == 1


def test_messages_not_found_on_the_llm_path_when_the_relaxed_search_is_empty(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    # Gangnam has no active exhibition (event 6 has ended), with or without the keyword.
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", category="exhibition", keywords=["ドラゴン"]),
    )
    recommendation = _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {}))

    body = _ask(client, "江南のドラゴン展").json()

    _assert_not_found(body)
    assert body["filters"]["keywords"] == ["ドラゴン"]
    assert body["filters"]["area"] == "gangnam-songpa"
    assert recommendation == []


def test_relaxed_reply_shortens_long_keywords_and_names_open_conditions() -> None:
    svc = _svc()
    today = _today()
    filters = _schemas().ConciergeFilters(date_from=(today - timedelta(days=5)).isoformat())
    reply = svc.relaxed_reply(["あ" * 50] * 5, filters, today)
    assert reply.startswith(svc.REPLY_RELAXED_KEYWORDS_SHORT_JA)
    assert f"{today.month}/{today.day}以降" in reply and len(reply) <= svc.MAX_REPLY_LENGTH
    assert svc.relaxed_reply(["x"], _schemas().ConciergeFilters(), today).endswith(
        svc.REPLY_RELAXED_ANY_JA
    )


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
    span = "〜".join(
        f"{d.month}/{d.day}" for d in (date.fromisoformat(date_from), date.fromisoformat(date_to))
    )
    assert {k: v for k, v in item.items() if k not in ("id", "createdAt")} == {
        **payload,
        "keywords": ["ジャズ", "コンサート"],
        "condition": "週末の江南ジャズ",
        "labels": [span, "江南・松坡", "公演", "一人で", "ジャズ", "コンサート"],
        "matched": False,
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


# --------------------------------------------------------------------------
# Audio duration (INV-8 / SPEC 6.1: at most 15 s, read from the container in memory)
#
# Every sample container below is built from bytes by the small writers in this section.
# --------------------------------------------------------------------------


def _duration(data: bytes) -> float | None:
    return _svc().audio_duration_seconds(data)


# -- WAV ----------------------------------------------------------------


def _wav(
    seconds: float = 5.0,
    *,
    byte_rate: int = 16000,
    sample_rate: int = 8000,
    declared: int | None = None,
    present: int | None = None,
) -> bytes:
    """RIFF/WAVE. `declared` overrides the data chunk size field; `present` the real bytes."""
    present_bytes = round(seconds * byte_rate) if present is None else present
    size = present_bytes if declared is None else declared
    fmt = struct.pack("<HHIIHH", 1, 1, sample_rate, byte_rate, 2, 16)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"data" + struct.pack("<I", size) + bytes(present_bytes)
    return b"RIFF" + struct.pack("<I", len(body)) + body


# -- ISO BMFF (MP4 / M4A) -------------------------------------------------


def _box(kind: bytes, payload: bytes = b"", mode: str = "normal") -> bytes:
    if mode == "large":
        return struct.pack(">I", 1) + kind + struct.pack(">Q", 16 + len(payload)) + payload
    if mode == "zero":
        return struct.pack(">I", 0) + kind + payload
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def _mvhd(duration: int, timescale: int = 1000, version: int = 0) -> bytes:
    if version == 1:
        head = struct.pack(">B3xQQIQ", 1, 0, 0, timescale, duration)
    else:
        head = struct.pack(">B3xIIII", 0, 0, 0, timescale, duration)
    return _box(b"mvhd", head + bytes(80))


def _tkhd(track_id: int = 1) -> bytes:
    return _box(b"tkhd", struct.pack(">B3xIIII", 0, 0, 0, track_id, 0) + bytes(64))


def _mdhd(timescale: int) -> bytes:
    return _box(b"mdhd", struct.pack(">B3xIIIIHH", 0, 0, 0, timescale, 0, 0x55C4, 0))


def _trak(track_id: int, timescale: int) -> bytes:
    return _box(b"trak", _tkhd(track_id) + _box(b"mdia", _mdhd(timescale)))


def _trex(track_id: int = 1, default_duration: int = 0) -> bytes:
    return _box(b"trex", struct.pack(">B3xIIIII", 0, track_id, 1, default_duration, 0, 0))


def _mehd(fragment_duration: int, version: int = 0) -> bytes:
    if version == 1:
        return _box(b"mehd", struct.pack(">B3xQ", 1, fragment_duration))
    return _box(b"mehd", struct.pack(">B3xI", 0, fragment_duration))


def _tfhd(track_id: int = 1, default_duration: int | None = None) -> bytes:
    flags = 0x020000  # default-base-is-moof
    extra = b""
    if default_duration is not None:
        flags |= 0x08
        extra = struct.pack(">I", default_duration)
    return _box(b"tfhd", struct.pack(">I", flags) + struct.pack(">I", track_id) + extra)


def _trun(count: int, sample_durations: list[int] | None = None) -> bytes:
    """`count` samples; when `sample_durations` is given each sample carries its duration
    (flag 0x100) together with a size (0x200)."""
    if sample_durations is None:
        return _box(b"trun", struct.pack(">II", 0x000001, count) + struct.pack(">i", 0))
    flags = 0x000001 | 0x100 | 0x200
    out = struct.pack(">II", flags, len(sample_durations)) + struct.pack(">i", 0)
    for duration in sample_durations:
        out += struct.pack(">II", duration, 100)
    return _box(b"trun", out)


def _moof(traf_children: bytes) -> bytes:
    return _box(b"moof", _box(b"mfhd", struct.pack(">II", 0, 1)) + _box(b"traf", traf_children))


FTYP = _box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2mp41")


def _mp4(
    *, mvhd: bytes, extra_moov: bytes = b"", after: bytes = b"", mode: str = "normal"
) -> bytes:
    return FTYP + _box(b"moov", mvhd + extra_moov, mode) + after + _box(b"mdat", bytes(32))


# -- WebM / Matroska (EBML) ----------------------------------------------

UNKNOWN_SIZE = b"\x01\xff\xff\xff\xff\xff\xff\xff"


def _vint_size(n: int) -> bytes:
    for length in range(1, 9):
        if n < (1 << (7 * length)) - 1:
            return (n | (1 << (7 * length))).to_bytes(length, "big")
    raise ValueError(n)


def _el(ident: bytes, payload: bytes = b"", *, unknown: bool = False) -> bytes:
    size = UNKNOWN_SIZE if unknown else _vint_size(len(payload))
    return ident + size + payload


def _uint(value: int) -> bytes:
    return value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")


EBML_HEAD = _el(b"\x1a\x45\xdf\xa3", _el(b"\x42\x82", b"webm"))


def _simple_block(rel_ms: int, track: int = 1, payload: bytes = b"\x00\x00") -> bytes:
    return _el(b"\xa3", bytes([0x80 | track]) + struct.pack(">h", rel_ms) + b"\x80" + payload)


def _block_group(rel_ms: int, duration_ms: int | None, track: int = 1) -> bytes:
    block = _el(b"\xa1", bytes([0x80 | track]) + struct.pack(">h", rel_ms) + b"\x00" + b"\x00\x00")
    extra = _el(b"\x9b", _uint(duration_ms)) if duration_ms is not None else b""
    return _el(b"\xa0", block + extra)


def _cluster(timecode_ms: int, blocks: bytes, *, unknown: bool = False) -> bytes:
    return _el(b"\x1f\x43\xb6\x75", _el(b"\xe7", _uint(timecode_ms)) + blocks, unknown=unknown)


def _webm_info(*, duration: bytes | None = None, scale: int | None = None) -> bytes:
    body = b""
    if scale is not None:
        body += _el(b"\x2a\xd7\xb1", _uint(scale))
    if duration is not None:
        body += _el(b"\x44\x89", duration)
    return _el(b"\x15\x49\xa9\x66", body)


def _f64(value: float) -> bytes:
    return struct.pack(">d", value)


def _f32(value: float) -> bytes:
    return struct.pack(">f", value)


def _webm(info: bytes, clusters: bytes = b"", *, unknown_segment: bool = False) -> bytes:
    return EBML_HEAD + _el(b"\x18\x53\x80\x67", info + clusters, unknown=unknown_segment)


def _webm_stream(seconds: float, *, step_ms: int = 20, per_cluster_s: int = 1) -> bytes:
    """Chrome-like recorder output: unknown-size Segment and Clusters, no Duration."""
    total_ms = round(seconds * 1000)
    clusters = b""
    for start in range(0, total_ms + 1, per_cluster_s * 1000):
        blocks = b"".join(
            _simple_block(rel)
            for rel in range(0, min(per_cluster_s * 1000, total_ms + 1 - start), step_ms)
        )
        clusters += _cluster(start, blocks, unknown=True)
    return _webm(_webm_info(), clusters, unknown_segment=True)


# -- Ogg --------------------------------------------------------------------


def _ogg_page(granule: int, packets: list[bytes], *, serial: int = 1, seq: int = 0, htype: int = 0):
    lacing = b""
    for packet in packets:
        lacing += b"\xff" * (len(packet) // 255) + bytes([len(packet) % 255])
    head = b"OggS" + struct.pack("<BBqIIIB", 0, htype, granule, serial, seq, 0, len(lacing))
    return head + lacing + b"".join(packets)


def _opus_head(pre_skip: int) -> bytes:
    return b"OpusHead" + struct.pack("<BBHIhB", 1, 1, pre_skip, 48000, 0, 0)


def _ogg_opus(seconds: float, pre_skip: int = 312, *, tail: bytes = b"") -> bytes:
    final = round(seconds * 48000) + pre_skip
    return (
        _ogg_page(0, [_opus_head(pre_skip)], seq=0, htype=2)
        + _ogg_page(0, [b"OpusTags" + struct.pack("<II", 0, 0)], seq=1)
        + _ogg_page(final // 2, [b"\x00" * 40], seq=2)
        + _ogg_page(final, [b"\x00" * 40], seq=3, htype=4)
        + tail
    )


def _vorbis_id(rate: int) -> bytes:
    return b"\x01vorbis" + struct.pack("<IBIiiiBB", 0, 1, rate, 0, 0, 0, 0xB8, 1)


def _ogg_vorbis(seconds: float, rate: int = 44100) -> bytes:
    return _ogg_page(0, [_vorbis_id(rate)], htype=2) + _ogg_page(
        round(seconds * rate), [b"\x00" * 40], seq=1, htype=4
    )


# -- 1. Declared durations ----------------------------------------------------


@pytest.mark.parametrize("seconds", [5.0, 30.0])
def test_duration_wav_reads_data_size_over_byte_rate(seconds: float) -> None:
    assert _duration(_wav(seconds)) == pytest.approx(seconds, abs=0.01)


def test_duration_wav_uses_the_fmt_byte_rate_not_the_sample_rate() -> None:
    assert _duration(_wav(4.0, byte_rate=32000, sample_rate=16000)) == pytest.approx(4.0, abs=0.01)


@pytest.mark.parametrize("seconds", [5.0, 30.0])
def test_duration_mp4_reads_mvhd_version_0(seconds: float) -> None:
    data = _mp4(mvhd=_mvhd(round(seconds * 1000), 1000))
    assert _duration(data) == pytest.approx(seconds, abs=0.01)


@pytest.mark.parametrize("seconds", [5.0, 30.0])
def test_duration_mp4_reads_mvhd_version_1(seconds: float) -> None:
    data = _mp4(mvhd=_mvhd(round(seconds * 90000), 90000, version=1))
    assert _duration(data) == pytest.approx(seconds, abs=0.01)


def test_duration_mp4_divides_by_the_mvhd_timescale() -> None:
    assert _duration(_mp4(mvhd=_mvhd(240000, 48000))) == pytest.approx(5.0, abs=0.01)


def test_duration_mp4_reads_a_box_with_a_64_bit_largesize() -> None:
    data = _mp4(mvhd=_mvhd(30000), mode="large")
    assert _duration(data) == pytest.approx(30.0, abs=0.01)


def test_duration_mp4_reads_a_moov_that_extends_to_end_of_file() -> None:
    data = FTYP + _box(b"moov", _mvhd(5000), mode="zero")
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_mp4_finds_moov_after_a_large_mdat() -> None:
    data = FTYP + _box(b"mdat", bytes(5000), mode="large") + _box(b"moov", _mvhd(30000))
    assert _duration(data) == pytest.approx(30.0, abs=0.01)


@pytest.mark.parametrize("seconds", [5.0, 30.0])
@pytest.mark.parametrize("width", ["f64", "f32"])
def test_duration_webm_reads_the_header_duration(seconds: float, width: str) -> None:
    raw = _f64(seconds * 1000) if width == "f64" else _f32(seconds * 1000)
    data = _webm(_webm_info(duration=raw))
    assert _duration(data) == pytest.approx(seconds, abs=0.01)


def test_duration_webm_applies_a_non_default_timecode_scale() -> None:
    # 5000 ticks of 1 ms vs the same 5000 ticks of 10 ms: the latter is 50 s.
    data = _webm(_webm_info(duration=_f64(5000.0), scale=10_000_000))
    assert _duration(data) == pytest.approx(50.0, abs=0.01)


def test_duration_webm_applies_a_timecode_scale_below_the_default() -> None:
    data = _webm(_webm_info(duration=_f64(5_000_000.0), scale=1000))
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_webm_reads_a_header_duration_inside_an_unknown_size_segment() -> None:
    data = _webm(_webm_info(duration=_f64(30000.0)), unknown_segment=True)
    assert _duration(data) == pytest.approx(30.0, abs=0.01)


@pytest.mark.parametrize("seconds", [5.0, 30.0])
def test_duration_ogg_opus_subtracts_pre_skip(seconds: float) -> None:
    assert _duration(_ogg_opus(seconds, pre_skip=312)) == pytest.approx(seconds, abs=0.01)


@pytest.mark.parametrize("seconds", [5.0, 30.0])
def test_duration_ogg_vorbis_divides_granule_by_the_sample_rate(seconds: float) -> None:
    assert _duration(_ogg_vorbis(seconds, 44100)) == pytest.approx(seconds, abs=0.01)


def test_duration_ogg_opus_ignores_a_truncated_last_page() -> None:
    whole = _ogg_opus(5.0)
    cut = _ogg_page(48000 * 99, [b"\x00" * 40], seq=9)[:-10]
    assert _duration(whole + cut) == pytest.approx(5.0, abs=0.01)


def test_duration_ogg_uses_only_the_first_logical_stream() -> None:
    other = _ogg_page(48000 * 99, [b"\x00" * 40], serial=77, seq=0)
    assert _duration(_ogg_opus(5.0, tail=other)) == pytest.approx(5.0, abs=0.01)


def test_duration_ogg_flac_is_unknown() -> None:
    flac = _ogg_page(0, [b"\x7fFLAC" + bytes(40)], htype=2) + _ogg_page(
        44100 * 30, [b"\x00" * 40], seq=1
    )
    assert _duration(flac) is None


# -- 2. Streamed recorder output ------------------------------------------------


@pytest.mark.parametrize("seconds", [10.0, 30.0])
def test_duration_webm_stream_without_duration_is_read_from_block_timestamps(
    seconds: float,
) -> None:
    assert _duration(_webm_stream(seconds)) == pytest.approx(seconds, abs=0.1)


def test_duration_webm_stream_over_the_limit_is_measured_in_seconds_not_ticks() -> None:
    value = _duration(_webm_stream(30.0))
    assert value is not None and 29.0 <= value <= 31.0


def test_duration_webm_stream_subtracts_the_earliest_block_start() -> None:
    blocks = b"".join(_simple_block(rel) for rel in range(0, 5000, 20))
    data = _webm(_webm_info(), _cluster(40_000, blocks, unknown=True), unknown_segment=True)
    assert _duration(data) == pytest.approx(5.0, abs=0.1)


def test_duration_webm_stream_adds_the_signed_relative_timecode_to_the_cluster() -> None:
    first = _cluster(10_000, _simple_block(-500) + _simple_block(0), unknown=True)
    last = _cluster(14_000, _simple_block(0) + _simple_block(500), unknown=True)
    data = _webm(_webm_info(), first + last, unknown_segment=True)
    assert _duration(data) == pytest.approx(5.0, abs=0.05)  # 14.5 s - 9.5 s


def test_duration_webm_stream_ends_the_last_block_after_its_block_duration() -> None:
    blocks = _block_group(0, 1000) + _block_group(1000, 4000)
    data = _webm(_webm_info(), _cluster(0, blocks), unknown_segment=True)
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_webm_stream_reads_a_block_group_without_block_duration() -> None:
    blocks = _block_group(0, None) + _block_group(5000, None)
    data = _webm(_webm_info(), _cluster(0, blocks), unknown_segment=True)
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_webm_stream_with_known_size_clusters_and_scale() -> None:
    blocks = b"".join(_simple_block(rel) for rel in range(0, 3000, 20))
    clusters = _cluster(0, blocks) + _cluster(3000, blocks)
    data = _webm(_webm_info(scale=2_000_000), clusters)  # ticks of 2 ms
    assert _duration(data) == pytest.approx(12.0, abs=0.2)


def test_duration_webm_with_no_blocks_and_no_duration_is_unknown() -> None:
    assert _duration(_webm(_webm_info(), b"", unknown_segment=True)) is None


def _fragmented_mp4(moov_extra: bytes, moofs: bytes, mvhd_duration: int = 0) -> bytes:
    moov_children = _trak(1, 48000) + moov_extra
    return FTYP + _box(b"moov", _mvhd(mvhd_duration, 1000) + moov_children) + moofs


def test_duration_fragmented_mp4_prefers_mvex_mehd_fragment_duration() -> None:
    data = _fragmented_mp4(_box(b"mvex", _mehd(30000) + _trex(1, 960)), b"")
    assert _duration(data) == pytest.approx(30.0, abs=0.01)


def test_duration_fragmented_mp4_reads_mehd_version_1() -> None:
    data = _fragmented_mp4(_box(b"mvex", _mehd(5000, version=1) + _trex(1, 960)), b"")
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


@pytest.mark.parametrize(("samples", "seconds"), [(250, 5.0), (1500, 30.0)])
def test_duration_fragmented_mp4_sums_trun_sample_durations(samples: int, seconds: float) -> None:
    moofs = b""
    for _ in range(samples // 50):
        moofs += _moof(_tfhd(1) + _trun(0, [960] * 50))
    data = _fragmented_mp4(_box(b"mvex", _trex(1, 0)), moofs)
    assert _duration(data) == pytest.approx(seconds, abs=0.01)


def test_duration_fragmented_mp4_falls_back_to_the_tfhd_default_sample_duration() -> None:
    moofs = b"".join(_moof(_tfhd(1, 960) + _trun(50)) for _ in range(5))
    data = _fragmented_mp4(_box(b"mvex", _trex(1, 111)), moofs)
    assert _duration(data) == pytest.approx(5.0, abs=0.01)  # 250 * 960 / 48000


def test_duration_fragmented_mp4_falls_back_to_the_trex_default_sample_duration() -> None:
    moofs = b"".join(_moof(_tfhd(1) + _trun(50)) for _ in range(5))
    data = _fragmented_mp4(_box(b"mvex", _trex(1, 960)), moofs)
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_fragmented_mp4_per_sample_duration_beats_the_defaults() -> None:
    moofs = _moof(_tfhd(1, 111) + _trun(0, [960] * 100))
    data = _fragmented_mp4(_box(b"mvex", _trex(1, 222)), moofs)
    assert _duration(data) == pytest.approx(2.0, abs=0.01)


def test_duration_fragmented_mp4_uses_the_timescale_of_the_matching_track() -> None:
    traks = _trak(1, 8000) + _trak(2, 48000)
    moofs = _moof(_tfhd(2) + _trun(0, [960] * 250))
    data = FTYP + _box(b"moov", _mvhd(0) + traks + _box(b"mvex", _trex(2, 0))) + moofs
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_fragmented_mp4_without_any_duration_source_is_unknown() -> None:
    data = _fragmented_mp4(_box(b"mvex", _trex(1, 0)), b"")
    assert _duration(data) is None


@pytest.mark.parametrize("declared", [0, 0xFFFFFFFF])
def test_duration_streamed_wav_uses_the_bytes_actually_present(declared: int) -> None:
    data = _wav(30.0, declared=declared)
    assert _duration(data) == pytest.approx(30.0, abs=0.01)


def test_duration_truncated_wav_uses_the_bytes_actually_present() -> None:
    data = _wav(30.0, declared=16000 * 60, present=16000 * 30)
    assert _duration(data) == pytest.approx(30.0, abs=0.01)


def test_duration_wav_ignores_a_declared_size_below_the_present_bytes() -> None:
    assert _duration(_wav(5.0, declared=16000 * 2, present=16000 * 5)) == pytest.approx(
        2.0, abs=0.01
    )


def test_duration_ogg_opus_with_a_large_pre_skip() -> None:
    assert _duration(_ogg_opus(5.0, pre_skip=3840)) == pytest.approx(5.0, abs=0.01)


# -- 3. The threshold at the route ----------------------------------------------


def test_audio_limit_constants() -> None:
    assert _svc().MAX_AUDIO_SECONDS == 15.0
    assert _svc().AUDIO_DURATION_TOLERANCE_SECONDS == 1.0


def _wav_of(seconds: float) -> bytes:
    return _wav(seconds, byte_rate=8000)


def test_transcribe_accepts_a_clip_of_exactly_sixteen_seconds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, _wav_of(16.0), "audio/wav")
    assert response.status_code == 200, response.text
    assert len(calls) == 1


def test_transcribe_refuses_a_clip_over_sixteen_seconds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, _wav_of(16.5), "audio/wav")
    _assert_error(response, 400, "AUDIO_TOO_LONG", "audio")
    assert calls == []


def test_transcribe_accepts_a_recorder_overrun_of_fifteen_point_four_seconds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, _wav_of(15.4), "audio/wav")
    assert response.status_code == 200, response.text
    assert len(calls) == 1


def test_transcribe_refuses_a_thirty_second_webm_stream_without_a_header_duration(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, _webm_stream(30.0), "audio/webm")
    _assert_error(response, 400, "AUDIO_TOO_LONG", "audio")
    assert calls == []


def test_transcribe_accepts_a_ten_second_webm_stream(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    assert _upload(client, _webm_stream(10.0), "audio/webm").status_code == 200
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        (_mp4(mvhd=_mvhd(30000)), "audio/mp4"),
        (_ogg_opus(30.0), "audio/ogg"),
        (_webm(_webm_info(duration=_f64(30000.0))), "audio/webm"),
    ],
    ids=["mp4", "ogg", "webm"],
)
def test_transcribe_refuses_a_thirty_second_clip_in_each_container(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    data: bytes,
    content_type: str,
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    _assert_error(_upload(client, data, content_type), 400, "AUDIO_TOO_LONG", "audio")
    assert calls == []


def test_transcribe_accepts_a_clip_whose_duration_is_unknown(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    assert _duration(SMALL_AUDIO) is None
    response = _upload(client, SMALL_AUDIO)
    assert response.status_code == 200, response.text
    assert len(calls) == 1


def test_transcribe_refuses_a_too_long_clip_with_400_before_the_missing_key_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, _wav_of(30.0), "audio/wav")
    _assert_error(response, 400, "AUDIO_TOO_LONG", "audio")
    assert calls == []


def test_transcribe_still_answers_503_for_a_short_clip_without_a_key(
    client: TestClient,
) -> None:
    _assert_error(_upload(client, _wav_of(5.0), "audio/wav"), 503, "OPENAI_NOT_CONFIGURED")


def test_transcribe_measures_by_magic_bytes_not_the_declared_content_type(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, _wav_of(30.0), "audio/webm")
    _assert_error(response, 400, "AUDIO_TOO_LONG", "audio")
    assert calls == []


def test_transcribe_empty_and_oversize_checks_still_come_before_the_duration_check(
    client: TestClient, openai_key: None
) -> None:
    _assert_error(_upload(client, b""), 400, "VALIDATION_ERROR", "audio")
    too_big = _wav(1.0, byte_rate=8000, present=_svc().MAX_AUDIO_BYTES + 1)
    assert _upload(client, too_big, "audio/wav").json()["code"] != "AUDIO_TOO_LONG"


# -- 4. Robustness ----------------------------------------------------------------

_VALID_SAMPLES: dict[str, bytes] = {
    "wav": _wav(0.01, byte_rate=1000),
    "mp4": _mp4(mvhd=_mvhd(5000)),
    "mp4-frag": _fragmented_mp4(
        _box(b"mvex", _trex(1, 960)), _moof(_tfhd(1) + _trun(0, [960] * 4))
    ),
    "webm-header": _webm(_webm_info(duration=_f64(5000.0))),
    "webm-stream": _webm(
        _webm_info(),
        _cluster(0, _simple_block(0) + _simple_block(20), unknown=True),
        unknown_segment=True,
    ),
    "webm-group": _webm(_webm_info(), _cluster(0, _block_group(0, 20) + _block_group(20, 20))),
    "ogg-opus": _ogg_opus(0.1),
    "ogg-vorbis": _ogg_vorbis(0.1),
}


def _assert_safe(value: Any) -> None:
    assert value is None or (isinstance(value, float | int) and math.isfinite(value) and value >= 0)


@pytest.mark.parametrize("name", sorted(_VALID_SAMPLES))
def test_duration_never_raises_on_any_prefix_of_a_valid_sample(name: str) -> None:
    sample = _VALID_SAMPLES[name]
    assert len(sample) < 1500
    for cut in range(len(sample) + 1):
        _assert_safe(_duration(sample[:cut]))


@pytest.mark.parametrize("name", sorted(_VALID_SAMPLES))
def test_duration_never_raises_when_one_byte_of_a_valid_sample_is_corrupted(name: str) -> None:
    sample = _VALID_SAMPLES[name]
    rng = random.Random(7)
    for position in range(len(sample)):
        mutated = bytearray(sample)
        mutated[position] = rng.choice([0x00, 0xFF, 0x7F, 0x80, rng.randrange(256)])
        _assert_safe(_duration(bytes(mutated)))


_MAGIC_HEADERS: dict[str, bytes] = {
    "wav": b"RIFF\x00\x00\x00\x00WAVE",
    "mp4": FTYP,
    "webm": EBML_HEAD,
    "webm-segment": EBML_HEAD + b"\x18\x53\x80\x67" + UNKNOWN_SIZE,
    "ogg": b"OggS\x00\x02",
}


@pytest.mark.parametrize("name", sorted(_MAGIC_HEADERS))
def test_duration_never_raises_on_random_bytes_after_a_magic_header(name: str) -> None:
    rng = random.Random(1234)
    for _ in range(300):
        tail = rng.randbytes(rng.randrange(0, 400))
        _assert_safe(_duration(_MAGIC_HEADERS[name] + tail))


def test_duration_never_raises_on_purely_random_bytes() -> None:
    rng = random.Random(99)
    for _ in range(300):
        _assert_safe(_duration(rng.randbytes(rng.randrange(0, 300))))


@pytest.mark.parametrize("data", [b"", b"\x00", b"RIFF", b"OggS", b"ftyp", b"\x1a\x45\xdf\xa3"])
def test_duration_of_tiny_or_header_only_input_is_unknown(data: bytes) -> None:
    assert _duration(data) is None


def test_duration_of_mp3_bytes_is_unknown() -> None:
    mp3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" + bytes(400)
    assert _duration(mp3) is None


@pytest.mark.parametrize("size", [0, 0xFFFFFFFF, 2**31])
def test_duration_wav_with_zero_or_huge_riff_size_never_raises(size: int) -> None:
    sample = _wav(1.0)
    _assert_safe(_duration(b"RIFF" + struct.pack("<I", size) + sample[8:]))


def test_duration_wav_with_zero_byte_rate_is_unknown_or_safe() -> None:
    _assert_safe(_duration(_wav(1.0, byte_rate=0, present=100)))


def test_duration_wav_with_zero_sample_rate_is_safe() -> None:
    _assert_safe(_duration(_wav(1.0, sample_rate=0)))


def test_duration_wav_with_a_huge_chunk_size_before_data_never_raises() -> None:
    fmt = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    body = b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"LIST" + struct.pack("<I", 0xFFFFFFF0) + bytes(20)
    _assert_safe(_duration(b"RIFF" + struct.pack("<I", len(body)) + body))


def test_duration_mp4_with_a_zero_timescale_is_unknown_or_safe() -> None:
    _assert_safe(_duration(_mp4(mvhd=_mvhd(5000, 0))))


def test_duration_mp4_with_a_zero_mdhd_timescale_is_safe() -> None:
    moofs = _moof(_tfhd(1) + _trun(0, [960] * 10))
    data = FTYP + _box(b"moov", _mvhd(0) + _trak(1, 0) + _box(b"mvex", _trex(1, 0))) + moofs
    _assert_safe(_duration(data))


def test_duration_mp4_box_size_smaller_than_its_header_never_raises() -> None:
    for size in (2, 4, 7):
        bad = struct.pack(">I", size) + b"moov" + _mvhd(5000)
        _assert_safe(_duration(FTYP + bad))


def test_duration_mp4_nested_box_larger_than_its_parent_never_raises() -> None:
    inner = struct.pack(">I", 0x00FFFFFF) + b"mvhd" + bytes(100)
    _assert_safe(_duration(FTYP + _box(b"moov", inner)))
    huge_large = struct.pack(">I", 1) + b"moov" + struct.pack(">Q", 2**63) + bytes(50)
    _assert_safe(_duration(FTYP + huge_large))
    short_large = struct.pack(">I", 1) + b"moov" + struct.pack(">Q", 3) + bytes(50)
    _assert_safe(_duration(FTYP + short_large))


def test_duration_mp4_trun_claiming_four_billion_samples_in_a_tiny_box_is_safe() -> None:
    trun = _box(b"trun", struct.pack(">II", 0x100, 2**32 - 1) + struct.pack(">I", 960))
    moofs = _moof(_tfhd(1) + trun)
    data = FTYP + _box(b"moov", _mvhd(0) + _trak(1, 48000) + _box(b"mvex", _trex(1, 960))) + moofs
    started = time.perf_counter()
    value = _duration(data)
    assert time.perf_counter() - started < 2.0
    _assert_safe(value)
    # Only the 4 bytes of sample data exist; the claimed 2**32-1 samples are not believable
    # as a 90 000-hour clip, so a known value must stay within what the box can hold.
    assert value is None or value < 3600


def test_duration_mp4_trun_without_per_sample_durations_and_huge_count_is_bounded() -> None:
    moofs = _moof(_tfhd(1, 960) + _trun(2**32 - 1))
    data = FTYP + _box(b"moov", _mvhd(0) + _trak(1, 48000) + _box(b"mvex", _trex(1, 0))) + moofs
    started = time.perf_counter()
    _assert_safe(_duration(data))
    assert time.perf_counter() - started < 2.0


def test_duration_webm_with_a_zero_length_vint_never_raises() -> None:
    _assert_safe(_duration(EBML_HEAD + b"\x18\x53\x80\x67" + b"\x00" + bytes(40)))
    _assert_safe(_duration(EBML_HEAD + b"\x00" * 64))
    _assert_safe(_duration(b"\x00\x00\x00\x00" + EBML_HEAD))


def test_duration_webm_with_a_size_larger_than_its_parent_never_raises() -> None:
    info = b"\x15\x49\xa9\x66" + _vint_size(10**6) + _el(b"\x44\x89", _f64(5000.0))
    _assert_safe(_duration(EBML_HEAD + _el(b"\x18\x53\x80\x67", info)))
    cluster = b"\x1f\x43\xb6\x75" + b"\x01\x00\x00\x00\x00\x00\x00\x10" + _el(b"\xe7", b"\x00")
    _assert_safe(_duration(_webm(_webm_info(), cluster, unknown_segment=True)))


def test_duration_webm_with_a_zero_timecode_scale_is_safe() -> None:
    _assert_safe(_duration(_webm(_webm_info(duration=_f64(5000.0), scale=0))))


def test_duration_webm_with_a_gigantic_timecode_scale_is_safe() -> None:
    _assert_safe(_duration(_webm(_webm_info(duration=_f64(5000.0), scale=2**63))))


@pytest.mark.parametrize("width", ["f64", "f32"])
@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, -5000.0, -0.0, 3e38])
def test_duration_webm_nan_inf_negative_or_absurd_duration_is_none_or_finite_non_negative(
    width: str, bad: float
) -> None:
    raw = _f64(bad) if width == "f64" else _f32(bad)
    value = _duration(_webm(_webm_info(duration=raw)))
    assert value is None or (math.isfinite(value) and value >= 0)


def test_duration_webm_negative_duration_is_never_reported_as_negative() -> None:
    value = _duration(_webm(_webm_info(duration=_f64(-5000.0))))
    assert value is None or value >= 0


def test_duration_webm_duration_with_a_non_float_width_is_safe() -> None:
    for width in (0, 1, 2, 3, 5, 16):
        _assert_safe(_duration(_webm(_webm_info(duration=bytes([0x40]) * width))))


def test_duration_ogg_with_zero_sample_rate_is_safe() -> None:
    _assert_safe(_duration(_ogg_vorbis(5.0, rate=0)))


def test_duration_ogg_opus_granule_below_pre_skip_is_safe() -> None:
    page = _ogg_page(0, [_opus_head(312)], htype=2) + _ogg_page(100, [b"\x00" * 10], seq=1)
    _assert_safe(_duration(page))


def test_duration_ogg_with_a_negative_or_huge_granule_is_safe() -> None:
    for granule in (-1, -(2**62), 2**62, 2**63 - 1):
        page = _ogg_page(0, [_opus_head(312)], htype=2) + _ogg_page(granule, [b"\x00"], seq=1)
        _assert_safe(_duration(page))


def test_duration_ogg_with_a_lacing_table_longer_than_the_data_is_safe() -> None:
    page = b"OggS" + struct.pack("<BBqIIIB", 0, 2, 0, 1, 0, 0, 255) + b"\xff" * 255 + b"x"
    _assert_safe(_duration(page))


_ONE_MB = 1_000_000


def _timed(data: bytes) -> tuple[Any, float]:
    started = time.perf_counter()
    value = _duration(data)
    return value, time.perf_counter() - started


def test_duration_one_megabyte_of_tiny_webm_elements_finishes_quickly() -> None:
    void = _el(b"\xec")  # a 2-byte Void element
    data = EBML_HEAD + _el(b"\x18\x53\x80\x67", void * (_ONE_MB // 2), unknown=True)
    value, elapsed = _timed(data)
    _assert_safe(value)
    assert elapsed < 2.0


def test_duration_one_megabyte_of_tiny_webm_blocks_in_one_cluster_finishes_quickly() -> None:
    blocks = _simple_block(0, payload=b"") * (_ONE_MB // 6)
    data = _webm(_webm_info(), _cluster(0, blocks, unknown=True), unknown_segment=True)
    value, elapsed = _timed(data)
    _assert_safe(value)
    assert elapsed < 2.0


def test_duration_one_megabyte_of_tiny_webm_clusters_finishes_quickly() -> None:
    clusters = _cluster(0, b"", unknown=True) * (_ONE_MB // 11)
    value, elapsed = _timed(_webm(_webm_info(), clusters, unknown_segment=True))
    _assert_safe(value)
    assert elapsed < 2.0


def test_duration_one_megabyte_of_tiny_mp4_boxes_finishes_quickly() -> None:
    data = FTYP + _box(b"free") * (_ONE_MB // 8)
    value, elapsed = _timed(data)
    _assert_safe(value)
    assert elapsed < 2.0


def test_duration_one_megabyte_of_tiny_nested_moof_boxes_finishes_quickly() -> None:
    tiny_moof = _moof(_tfhd(1) + _trun(0, [1]))
    moov = _box(b"moov", _mvhd(0) + _trak(1, 48000) + _box(b"mvex", _trex(1, 0)))
    data = FTYP + moov + tiny_moof * (_ONE_MB // len(tiny_moof))
    value, elapsed = _timed(data)
    _assert_safe(value)
    assert elapsed < 2.0


def test_duration_one_megabyte_of_deeply_nested_boxes_finishes_quickly() -> None:
    # Headers are collected innermost first and joined once (prepending would be quadratic).
    headers, size = [], 16
    while size <= _ONE_MB:
        size += 8
        headers.append(struct.pack(">I", size) + b"moov")
    inner = b"".join(reversed(headers)) + b"\x00" * 16
    value, elapsed = _timed(FTYP + inner)
    _assert_safe(value)
    assert elapsed < 2.0


def test_duration_one_megabyte_of_deeply_nested_ebml_finishes_quickly() -> None:
    headers, size = [], 2
    while size < _ONE_MB:
        header = b"\x18\x53\x80\x67" + _vint_size(size)
        headers.append(header)
        size += len(header)
    inner = b"".join(reversed(headers)) + b"\xec\x80"
    value, elapsed = _timed(EBML_HEAD + inner)
    _assert_safe(value)
    assert elapsed < 2.0


def test_duration_one_megabyte_of_tiny_ogg_pages_finishes_quickly() -> None:
    page = _ogg_page(0, [b""], seq=0)
    data = _ogg_page(0, [_opus_head(0)], htype=2) + page * (_ONE_MB // len(page))
    value, elapsed = _timed(data)
    _assert_safe(value)
    assert elapsed < 2.0


def test_duration_one_megabyte_of_zero_bytes_after_each_magic_finishes_quickly() -> None:
    for header in _MAGIC_HEADERS.values():
        value, elapsed = _timed(header + bytes(_ONE_MB))
        _assert_safe(value)
        assert elapsed < 2.0


# -- 5. No copy of the audio is kept ----------------------------------------------


def test_duration_measurement_writes_nothing_to_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    disk_events: list[str] = []

    def forbid(name: str) -> Callable[..., Any]:
        def blocked(*args: Any, **kwargs: Any) -> Any:
            disk_events.append(name)
            raise AssertionError(f"{name} must not be used for voice audio")

        return blocked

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

    for name in (
        "NamedTemporaryFile",
        "TemporaryFile",
        "SpooledTemporaryFile",
        "mkstemp",
        "mkdtemp",
    ):
        monkeypatch.setattr(tempfile, name, forbid(f"tempfile.{name}"))
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)

    for sample in _VALID_SAMPLES.values():
        _duration(sample)
    _duration(_webm_stream(30.0))

    assert disk_events == []


def test_transcribe_too_long_refusal_never_touches_disk_or_logs_the_audio(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    disk_events: list[str] = []
    original_open = builtins.open

    def guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in "wax+"):
            disk_events.append(f"open({file!r}, {mode!r})")
        return original_open(file, mode, *args, **kwargs)

    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(builtins, "open", guarded_open)
        response = _upload(client, _wav_of(30.0), "audio/wav")

    _assert_error(response, 400, "AUDIO_TOO_LONG", "audio")
    assert calls == []
    assert disk_events == []
    assert fake_db.storage_touched == 0


# -- 6. Optional fields, ordering and sentinels ------------------------------------


def _tfhd_flags(
    flags: int, *, track_id: int = 1, base_offset: int = 0, desc: int = 0, duration: int = 0
) -> bytes:
    body = struct.pack(">II", 0x020000 | flags, track_id)
    if flags & 0x01:
        body += struct.pack(">Q", base_offset)
    if flags & 0x02:
        body += struct.pack(">I", desc)
    if flags & 0x08:
        body += struct.pack(">I", duration)
    return _box(b"tfhd", body)


def _trun_flags(flags: int, durations: list[int]) -> bytes:
    body = struct.pack(">II", flags, len(durations))
    if flags & 0x01:
        body += struct.pack(">i", 0x1234)
    if flags & 0x04:
        body += struct.pack(">I", 0x02000000)  # first_sample_flags
    for duration in durations:
        if flags & 0x100:
            body += struct.pack(">I", duration)
        if flags & 0x200:
            body += struct.pack(">I", 100)
    return _box(b"trun", body)


@pytest.mark.parametrize("tfhd_flags", [0x01 | 0x02 | 0x08, 0x02 | 0x08, 0x01 | 0x08])
def test_duration_fragmented_mp4_reads_tfhd_default_after_the_optional_fields(
    tfhd_flags: int,
) -> None:
    tfhd = _tfhd_flags(tfhd_flags, base_offset=0x0000_0001_0000_0003, desc=0x7777, duration=960)
    moofs = b"".join(_moof(tfhd + _trun(50)) for _ in range(5))
    data = _fragmented_mp4(_box(b"mvex", _trex(1, 111)), moofs)
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


@pytest.mark.parametrize("trun_flags", [0x04 | 0x100, 0x01 | 0x04 | 0x100, 0x01 | 0x100])
def test_duration_fragmented_mp4_reads_trun_durations_after_the_optional_fields(
    trun_flags: int,
) -> None:
    moofs = _moof(_tfhd(1) + _trun_flags(trun_flags, [960] * 250))
    data = _fragmented_mp4(_box(b"mvex", _trex(1, 111)), moofs)
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_fragmented_mp4_trun_with_first_sample_flags_and_sizes() -> None:
    moofs = _moof(_tfhd(1) + _trun_flags(0x04 | 0x100 | 0x200, [960] * 250))
    data = _fragmented_mp4(_box(b"mvex", _trex(1, 111)), moofs)
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_webm_stream_takes_the_earliest_block_from_any_cluster_not_the_first() -> None:
    late = _cluster(5000, _simple_block(0), unknown=True)
    early = _cluster(0, _simple_block(0) + _simple_block(1000), unknown=True)
    data = _webm(_webm_info(), late + early, unknown_segment=True)
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_webm_stream_ignores_a_block_before_its_clusters_timecode() -> None:
    first = _cluster(1000, _simple_block(0), unknown=True)
    # The 9000 ms block precedes this cluster's Timecode: reusing the previous
    # cluster's timecode (1000) would put it at 10 s and give a 9 s clip.
    second = _el(
        b"\x1f\x43\xb6\x75",
        _simple_block(9000) + _el(b"\xe7", _uint(2000)) + _simple_block(0),
        unknown=True,
    )
    data = _webm(_webm_info(), first + second, unknown_segment=True)
    assert _duration(data) == pytest.approx(1.0, abs=0.01)


def test_duration_wav_skips_the_pad_byte_after_an_odd_sized_chunk() -> None:
    plain = _wav(5.0)
    fmt_end = 12 + 8 + 16
    odd = b"LIST" + struct.pack("<I", 3) + b"abc" + b"\x00"
    body = plain[8:fmt_end] + odd + plain[fmt_end:]
    data = b"RIFF" + struct.pack("<I", len(body)) + body
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_mp4_mvhd_all_ones_v0_falls_back_to_mehd() -> None:
    data = _fragmented_mp4(
        _box(b"mvex", _mehd(5000) + _trex(1, 960)), b"", mvhd_duration=0xFFFFFFFF
    )
    assert _duration(data) == pytest.approx(5.0, abs=0.01)


def test_duration_mp4_mvhd_all_ones_v1_falls_back_to_mehd() -> None:
    moov = _box(
        b"moov",
        _mvhd(2**64 - 1, 1000, version=1) + _trak(1, 48000) + _box(b"mvex", _mehd(5000)),
    )
    assert _duration(FTYP + moov) == pytest.approx(5.0, abs=0.01)


@pytest.mark.parametrize("version", [0, 1])
def test_duration_mp4_mvhd_all_ones_falls_back_to_fragments(version: int) -> None:
    ones = 2**32 - 1 if version == 0 else 2**64 - 1
    moofs = b"".join(_moof(_tfhd(1) + _trun(0, [960] * 50)) for _ in range(5))
    moov = _box(
        b"moov",
        _mvhd(ones, 1000, version=version) + _trak(1, 48000) + _box(b"mvex", _trex(1, 0)),
    )
    assert _duration(FTYP + moov + moofs) == pytest.approx(5.0, abs=0.01)


@pytest.mark.parametrize("version", [0, 1])
def test_duration_mp4_mvhd_all_ones_without_a_fallback_is_unknown(version: int) -> None:
    ones = 2**32 - 1 if version == 0 else 2**64 - 1
    assert _duration(_mp4(mvhd=_mvhd(ones, 1000, version=version))) is None


def test_transcribe_checks_the_content_type_before_the_duration(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_transcription", returns="ok")
    response = _upload(client, _wav_of(30.0), "image/png")
    _assert_error(response, 400, "UNSUPPORTED_AUDIO_TYPE", "audio")
    assert calls == []


def test_duration_long_low_bitrate_webm_stream_past_the_element_budget_is_still_refused() -> None:
    """About 65k blocks in under 1 MB (a long, low-bitrate recording) exceeds the parser's
    element budget; the span read so far is a lower bound and already over the limit."""
    data = _webm_stream(1300, step_ms=20, per_cluster_s=10)
    assert len(data) <= _svc().MAX_AUDIO_BYTES
    seconds = _duration(data)
    assert seconds is not None
    assert 16.0 < seconds <= 1300.0


# ==========================================================================
# Frontend compatibility keys (additive)
#
# The backend returns the keys the frontend reads BESIDE the existing ones (decided
# 2026-11-28). Every expected value below comes from the spec (C1 to C4) and from the rows
# seeded here or the replies the fake LLM is told to give.
# ==========================================================================

OLD_RESPONSE_ORDER = ["state", "reply", "filters", "events", "suggestTicket"]
NEW_RESPONSE_KEYS = {"kind", "recommendations", "suggestions", "conditions"}
KIND_BY_STATE = {"speaking": "answer", "clarifying": "clarify", "not_found": "notFound"}
OLD_CONDITION_ORDER = [
    "id", "labelJa", "dateFrom", "dateTo", "area", "category", "companion", "keywords",
    "notifyLine", "createdAt",
]  # fmt: skip
NEW_CONDITION_KEYS = {"condition", "labels", "matched"}
OLD_NOTIFICATION_ORDER = ["id", "eventId", "conditionId", "channel", "messageJa", "sentAt"]
NEW_NOTIFICATION_KEYS = {"event", "condition", "createdAt"}
BRIEF_KEYS = {
    "id", "title", "titleJa", "venueName", "venueNameJa", "imageUrl", "startDate", "endDate",
}  # fmt: skip


def _assert_compat_message(body: dict[str, Any]) -> None:
    """C1 invariants that hold on every response path."""
    keys = list(body)
    assert keys[:5] == OLD_RESPONSE_ORDER, "existing keys keep their order and come first"
    assert len(keys) == 9 and set(keys[5:]) == NEW_RESPONSE_KEYS
    assert body["kind"] == KIND_BY_STATE[body["state"]]
    assert body["suggestions"] == []
    assert len(body["recommendations"]) == len(body["events"])
    for rec, item in zip(body["recommendations"], body["events"], strict=True):
        assert set(item) == {"event", "reasonJa"}, "events entries gain no key"
        assert set(rec) == {"event", "reason"}
        assert rec["event"] == item["event"]
        assert list(rec["event"]) == list(item["event"])
        assert rec["reason"] == item["reasonJa"]
    filters, conditions = body["filters"], body["conditions"]
    assert set(filters) == FILTER_KEYS
    assert set(conditions) == FILTER_KEYS
    for key in FILTER_KEYS - {"companion"}:
        assert conditions[key] == filters[key], key
    assert filters["companion"] in (None, "alone", "together")
    assert conditions["companion"] == {"together": "group"}.get(
        filters["companion"], filters["companion"]
    )


# -- C1: LLM path ----------------------------------------------------------


def test_compat_llm_speaking_with_together_shows_group(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", category="performance", companion="together"),
    )
    _patch_seam(
        monkeypatch,
        "request_recommendation",
        returns=_draft("江南の公演です。", {3: "ジャズ好きに。", 7: "ミュージカル好きに。"}),
    )

    response = _ask(client, "友達と江南の公演")

    assert response.status_code == 200, response.text
    body = response.json()
    _assert_speaking(body, GANGNAM_PERFORMANCE)
    _assert_compat_message(body)
    assert body["state"] == "speaking" and body["kind"] == "answer"
    assert body["reply"] == "江南の公演です。"
    assert body["suggestTicket"] is False
    assert [item["reasonJa"] for item in body["events"]] == [
        "ジャズ好きに。",
        "ミュージカル好きに。",
    ]
    assert body["recommendations"] == [
        {"event": body["events"][0]["event"], "reason": "ジャズ好きに。"},
        {"event": body["events"][1]["event"], "reason": "ミュージカル好きに。"},
    ]
    assert [rec["event"]["id"] for rec in body["recommendations"]] == [3, 7]
    assert body["filters"] == {
        "dateFrom": None,
        "dateTo": None,
        "area": "gangnam-songpa",
        "category": "performance",
        "companion": "together",
        "keywords": [],
    }
    assert body["conditions"] == {
        "dateFrom": None,
        "dateTo": None,
        "area": "gangnam-songpa",
        "category": "performance",
        "companion": "group",
        "keywords": [],
    }
    assert body["suggestions"] == []


def test_compat_llm_speaking_alone_keeps_alone_and_dates(
    client: TestClient, fake_db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    today = _today()
    date_to = (today + timedelta(days=7)).isoformat()
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(
            dateFrom=today.isoformat(), dateTo=date_to, companion="alone", keywords=[]
        ),
    )
    _patch_seam(
        monkeypatch,
        "request_recommendation",
        returns=_draft("どうぞ。", {1: "光の祭り。", 2: "新村で。", 4: "美術好きに。"}),
    )

    body = _ask(client, "一人で行けるイベント").json()

    _assert_speaking(body, [1, 2, 4])
    _assert_compat_message(body)
    assert body["kind"] == "answer"
    expected = {
        "dateFrom": today.isoformat(),
        "dateTo": date_to,
        "area": None,
        "category": None,
        "companion": "alone",
        "keywords": [],
    }
    assert body["filters"] == expected
    assert body["conditions"] == expected
    assert [(r["event"]["id"], r["reason"]) for r in body["recommendations"]] == [
        (1, "光の祭り。"),
        (2, "新村で。"),
        (4, "美術好きに。"),
    ]
    # The event inside a recommendation is the EventSummary of the real row.
    row = next(r for r in fake_db.tables["events"] if r["id"] == 1)
    card = body["recommendations"][0]["event"]
    assert set(card) == SUMMARY_KEYS
    assert card["titleJa"] == "ソウルランタンフェスティバル"
    assert card["startDate"] == to_kst_iso(row["start_date"])


def test_compat_llm_clarifying(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(
            companion="together", missing=["dateFrom"], clarifyingQuestionJa="いつ頃ですか？"
        ),
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {}))

    body = _ask(client, "友達とイベントに行きたい").json()

    _assert_message_shape(body)
    _assert_compat_message(body)
    assert body["state"] == "clarifying"
    assert body["kind"] == "clarify"
    assert body["reply"] == "いつ頃ですか？"
    assert body["events"] == [] and body["recommendations"] == []
    assert body["suggestions"] == []
    assert body["suggestTicket"] is False
    assert body["filters"]["companion"] == "together"
    assert body["conditions"] == {
        "dateFrom": None,
        "dateTo": None,
        "area": None,
        "category": None,
        "companion": "group",
        "keywords": [],
    }


def test_compat_llm_not_found(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", category="exhibition", keywords=["ドラゴン"]),
    )
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("x", {}))

    body = _ask(client, "江南のドラゴン").json()

    _assert_not_found(body)
    _assert_compat_message(body)
    assert body["kind"] == "notFound"
    assert body["recommendations"] == [] and body["suggestions"] == []
    assert body["conditions"] == {
        "dateFrom": None,
        "dateTo": None,
        "area": "gangnam-songpa",
        "category": "exhibition",
        "companion": None,
        "keywords": ["ドラゴン"],
    }
    assert body["conditions"] == body["filters"]


# -- C1: keyword fallback ----------------------------------------------------


@pytest.mark.parametrize(
    ("text", "stored", "shown"),
    [
        pytest.param("友達と江南の公演ある？", "together", "group", id="together"),
        pytest.param("一人で江南の公演ある？", "alone", "alone", id="alone"),
        pytest.param("江南の公演ある？", None, None, id="no-companion"),
    ],
)
def test_compat_fallback_speaking(
    client: TestClient, no_network: list[Any], text: str, stored: str | None, shown: str | None
) -> None:
    body = _ask(client, text).json()

    _assert_fallback_speaking(body, GANGNAM_PERFORMANCE)
    _assert_compat_message(body)
    assert body["kind"] == "answer"
    assert [rec["event"]["id"] for rec in body["recommendations"]] == GANGNAM_PERFORMANCE
    assert [rec["reason"] for rec in body["recommendations"]] == [
        item["reasonJa"] for item in body["events"]
    ]
    assert body["filters"]["companion"] == stored
    assert body["conditions"]["companion"] == shown
    assert body["conditions"]["area"] == body["filters"]["area"] == "gangnam-songpa"
    assert body["conditions"]["category"] == body["filters"]["category"] == "performance"
    assert body["suggestions"] == []
    assert no_network == []


def test_compat_fallback_after_recommendation_failure_keeps_together(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    _patch_seam(
        monkeypatch,
        "request_extraction",
        returns=_extracted(area="gangnam-songpa", category="performance", companion="together"),
    )
    _patch_seam(monkeypatch, "request_recommendation", raises=RuntimeError("bad json"))

    body = _ask(client, "誰かと公演に行きたい").json()

    _assert_fallback_speaking(body, GANGNAM_PERFORMANCE)
    _assert_compat_message(body)
    assert body["filters"]["companion"] == "together"
    assert body["conditions"]["companion"] == "group"


def test_compat_fallback_not_found(client: TestClient, fake_db: _FakeSupabase) -> None:
    fake_db.tables["events"] = [r for r in fake_db.tables["events"] if r["id"] == 6]  # ended only
    body = _ask(client, "友達と何かある？").json()

    _assert_not_found(body)
    _assert_compat_message(body)
    assert body["kind"] == "notFound"
    assert body["recommendations"] == []
    assert body["suggestions"] == []
    assert body["filters"]["companion"] == "together"
    assert body["conditions"]["companion"] == "group"


# -- C2: history[].text as an alias of content -------------------------------

_LLM_EXTRACTION_JSON = json.dumps(
    {
        "dateFrom": None,
        "dateTo": None,
        "area": "gangnam-songpa",
        "category": "performance",
        "companion": None,
        "keywords": [],
        "missing": [],
        "clarifyingQuestionJa": None,
    }
)
_LLM_RECOMMENDATION_JSON = json.dumps({"reply": "どうぞ。", "items": []})


@pytest.fixture
def llm_messages(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[dict[str, Any]]]]:
    """Fake the one OpenAI call below the seams; records the exact messages it is sent."""
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_OPENAI_KEY)
    get_settings.cache_clear()
    sent: list[tuple[str, list[dict[str, Any]]]] = []

    async def fake(messages: Any, schema_name: str, schema: Any) -> str:
        sent.append((schema_name, json.loads(json.dumps(list(messages)))))
        if schema_name == "extracted_conditions":
            return _LLM_EXTRACTION_JSON
        return _LLM_RECOMMENDATION_JSON

    monkeypatch.setattr("app.services.concierge._structured_completion", fake)
    return sent


def _extraction_messages(sent: list[tuple[str, list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    found = [messages for name, messages in sent if name == "extracted_conditions"]
    assert len(found) == 1
    return found[0]


_TURNS = [("user", "イベントを探しています"), ("assistant", "どんなイベントがいいですか？")]


def test_compat_history_text_alias_reaches_the_llm_like_content(
    client: TestClient,
    llm_messages: list[tuple[str, list[dict[str, Any]]]],
    no_network: list[Any],
) -> None:
    with_content = _ask(client, "江南の公演", [{"role": r, "content": c} for r, c in _TURNS])
    assert with_content.status_code == 200, with_content.text
    content_messages = _extraction_messages(llm_messages)
    llm_messages.clear()

    with_text = _ask(client, "江南の公演", [{"role": r, "text": c} for r, c in _TURNS])

    assert with_text.status_code == 200, with_text.text  # a 400 before the alias
    text_messages = _extraction_messages(llm_messages)
    assert text_messages == content_messages
    assert text_messages[1:3] == [{"role": r, "content": c} for r, c in _TURNS]
    assert text_messages[-1] == {"role": "user", "content": "江南の公演"}
    assert with_text.json() == with_content.json()
    assert with_text.json()["state"] == "speaking"
    assert no_network == []


def test_compat_history_text_alias_at_the_seam(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    extraction = _patch_seam(monkeypatch, "request_extraction", returns=_extracted())
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {}))
    history = [{"role": "user", "text": "あ" * 2000}, {"role": "assistant", "text": "はい"}]

    response = _ask(client, "何かある？", history)

    assert response.status_code == 200, response.text
    turns = extraction[0]["history"]
    assert [(t.role, t.content) for t in turns] == [("user", "あ" * 2000), ("assistant", "はい")]


def test_compat_history_content_wins_over_text(
    client: TestClient, llm_messages: list[tuple[str, list[dict[str, Any]]]]
) -> None:
    history = [{"role": "user", "content": "本当の内容", "text": "無視される文"}]
    response = _ask(client, "江南の公演", history)
    assert response.status_code == 200, response.text
    messages = _extraction_messages(llm_messages)
    assert messages[1] == {"role": "user", "content": "本当の内容"}
    assert "無視される文" not in json.dumps(messages, ensure_ascii=False)


def test_compat_history_without_content_or_text_is_the_same_400(client: TestClient) -> None:
    response = client.post(
        "/api/concierge/messages", json={"text": "hi", "history": [{"role": "user"}]}
    )
    assert response.status_code == 400
    assert response.json() == {
        "code": "VALIDATION_ERROR",
        "message": "content: Field required",
        "field": "content",
        "detail": {
            "errors": [
                {
                    "loc": ["body", "history", 0, "content"],
                    "msg": "Field required",
                    "type": "missing",
                }
            ]
        },
    }


@pytest.mark.parametrize(
    "turn",
    [
        pytest.param({"role": "user", "text": ""}, id="empty-text"),
        pytest.param({"role": "user", "text": "あ" * 2001}, id="long-text"),
    ],
)
def test_compat_history_text_limits(client: TestClient, turn: dict[str, str]) -> None:
    response = client.post("/api/concierge/messages", json={"text": "hi", "history": [turn]})
    _assert_error(response, 400, "VALIDATION_ERROR")


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        pytest.param(
            {"role": "user", "content": ""},
            {
                "code": "VALIDATION_ERROR",
                "message": "content: String should have at least 1 character",
                "field": "content",
                "detail": {
                    "errors": [
                        {
                            "loc": ["body", "history", 0, "content"],
                            "msg": "String should have at least 1 character",
                            "type": "string_too_short",
                        }
                    ]
                },
            },
            id="empty-content",
        ),
        pytest.param(
            {"role": "system", "content": "x"},
            {
                "code": "VALIDATION_ERROR",
                "message": "role: Input should be 'user' or 'assistant'",
                "field": "role",
                "detail": {
                    "errors": [
                        {
                            "loc": ["body", "history", 0, "role"],
                            "msg": "Input should be 'user' or 'assistant'",
                            "type": "literal_error",
                        }
                    ]
                },
            },
            id="bad-role",
        ),
    ],
)
def test_compat_todays_invalid_history_bodies_are_unchanged(
    client: TestClient, turn: dict[str, str], expected: dict[str, Any]
) -> None:
    response = client.post("/api/concierge/messages", json={"text": "hi", "history": [turn]})
    assert response.status_code == 400
    assert response.json() == expected


def test_compat_request_conditions_key_is_ignored(
    client: TestClient, no_network: list[Any]
) -> None:
    plain = _ask(client, "江南の公演ある？", [{"role": "user", "content": "こんにちは"}])
    frontend = client.post(
        "/api/concierge/messages",
        json={
            "text": "江南の公演ある？",
            "history": [{"role": "user", "text": "こんにちは"}],
            "conditions": {
                "dateFrom": "2026-12-01",
                "dateTo": "2026-12-02",
                "area": "jongno-jung",
                "category": "festival",
                "companion": "group",
                "keywords": ["ランタン"],
            },
        },
    )
    assert plain.status_code == 200, plain.text
    assert frontend.status_code == 200, frontend.text
    assert frontend.json() == plain.json()
    assert frontend.json()["filters"]["area"] == "gangnam-songpa"


def test_compat_todays_request_shape_still_works(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    extraction = _patch_seam(monkeypatch, "request_extraction", returns=_extracted())
    _patch_seam(monkeypatch, "request_recommendation", returns=_draft("どうぞ。", {1: "理由"}))
    history = [{"role": "user", "content": "前の質問"}, {"role": "assistant", "content": "はい"}]
    response = _ask(client, "何かある？", history)
    assert response.status_code == 200, response.text
    _assert_speaking(response.json(), [1, 2, 4])
    _assert_compat_message(response.json())
    assert [(t.role, t.content) for t in extraction[0]["history"]] == [
        ("user", "前の質問"),
        ("assistant", "はい"),
    ]


def test_compat_openapi_documents_text_on_a_history_item(app: FastAPI) -> None:
    operation = app.openapi()["paths"]["/api/concierge/messages"]["post"]
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["text"]
    assert schema["properties"]["text"] == {"type": "string", "minLength": 1, "maxLength": 500}
    history = schema["properties"]["history"]
    assert history["type"] == "array" and history["maxItems"] == 20
    item = history["items"]
    assert item["required"] == ["role", "content"]
    assert item["properties"]["role"] == {"type": "string", "enum": ["user", "assistant"]}
    assert item["properties"]["content"] == {"type": "string", "minLength": 1, "maxLength": 2000}
    text = item["properties"]["text"]
    assert text["type"] == "string"
    assert "text" not in item["required"]


# -- C3: saved conditions ----------------------------------------------------

# Stored rows (USER_A unless said otherwise) and the labels C3 builds from them.
_COMPAT_CONDITIONS: list[tuple[dict[str, Any], list[str]]] = [
    (
        _saved(
            11, USER_A, "2026-11-23T00:00:00+00:00", label_ja="",
            date_from="2026-11-28", date_to="2026-11-29", area="jongno-jung",
            category="festival", companion="together", keywords=["ランタン", "夜"],
        ),
        ["11/28〜11/29", "鍾路・中区", "祭り", "誰かと", "ランタン", "夜"],
    ),
    (
        _saved(
            12, USER_A, "2026-11-24T00:00:00+00:00", label_ja="雨の日の展示",
            date_from="2026-12-05", date_to="2026-12-05", area="mapo-seodaemun",
            category="exhibition", companion="alone",
        ),
        ["12/5", "麻浦・西大門", "展示", "一人で"],
    ),
    (
        _saved(
            13, USER_A, "2026-11-25T00:00:00+00:00", label_ja="新年の公演",
            date_from="2026-01-03", area="yongsan-yeouido", category="performance",
        ),
        ["1/3", "龍山・汝矣島", "公演"],
    ),
    (
        _saved(
            14, USER_A, "2026-11-26T00:00:00+00:00", label_ja="未知の値",
            date_to="2026-12-10", area="shibuya", category="music", companion="family",
            keywords=["ジャズ"],
        ),
        ["12/10", "ジャズ"],
    ),
    (
        _saved(
            15, USER_A, "2026-11-27T00:00:00+00:00", label_ja="江南", area="gangnam-songpa",
            keywords=[],
        ),
        ["江南・松坡"],
    ),
]  # fmt: skip
# The fixture's own USER_A rows: 1 stores nothing, 3 an area, 4 one keyword.
_FIXTURE_LABELS = {1: [], 3: ["江南・松坡"], 4: ["ジャズ"]}
_EXPECTED_LABELS = {row["id"]: labels for row, labels in _COMPAT_CONDITIONS} | _FIXTURE_LABELS
# Conditions of USER_A that one of USER_A's notifications points at (see _seed_compat).
_MATCHED_IDS = {3, 11, 12}


def _seed_compat(fake_db: _FakeSupabase) -> None:
    fake_db.tables["saved_conditions"] += [dict(row) for row, _ in _COMPAT_CONDITIONS]
    by_id = {row["id"]: row for row in fake_db.tables["notifications"]}
    by_id[1]["condition_id"] = 11  # its condition's label is ""
    by_id[2]["condition_id"] = 3
    # Notification 4 keeps condition_id null (its condition was deleted: ON DELETE SET NULL).
    fake_db.tables["notifications"] += [
        {**_notification(5, USER_A, 2, "2026-11-27T01:00:00+00:00"), "condition_id": 12},
        # Another user's notification naming USER_A's condition 13: not "of this user".
        {**_notification(6, USER_B, 2, "2026-11-27T02:00:00+00:00"), "condition_id": 13},
    ]


def _assert_compat_condition(item: dict[str, Any], row: dict[str, Any]) -> None:
    """The existing ten keys keep their order, come first and carry the stored values."""
    keys = list(item)
    assert keys[:10] == OLD_CONDITION_ORDER
    assert len(keys) == 13 and set(keys[10:]) == NEW_CONDITION_KEYS
    assert item["id"] == row["id"]
    assert item["labelJa"] == row["label_ja"]
    assert item["dateFrom"] == row["date_from"]
    assert item["dateTo"] == row["date_to"]
    assert item["keywords"] == row["keywords"]
    assert item["notifyLine"] == row["notify_line"]
    assert item["createdAt"] == to_kst_iso(row["created_at"])
    assert item["condition"] == row["label_ja"]
    assert isinstance(item["matched"], bool)


def test_compat_list_saved_conditions(client: TestClient, fake_db: _FakeSupabase) -> None:
    _seed_compat(fake_db)
    rows = {r["id"]: r for r in fake_db.tables["saved_conditions"] if r["user_id"] == USER_A}

    response = client.get("/api/saved-conditions", headers=_bearer(USER_A))

    assert response.status_code == 200, response.text
    items = {item["id"]: item for item in response.json()["items"]}
    assert set(items) == {1, 3, 4, 11, 12, 13, 14, 15}
    for cid, item in items.items():
        _assert_compat_condition(item, rows[cid])
        assert item["labels"] == _EXPECTED_LABELS[cid], cid
        assert item["matched"] is (cid in _MATCHED_IDS), cid

    assert items[11]["labelJa"] == "" and items[11]["condition"] == ""
    assert items[12]["labelJa"] == "雨の日の展示" and items[12]["condition"] == "雨の日の展示"
    assert items[1]["condition"] == "条件 1"
    # The stored companion values are unchanged; only the chip says 誰かと.
    assert items[11]["companion"] == "together"
    assert items[12]["companion"] == "alone"
    assert items[1]["companion"] is None
    assert items[15]["area"] == "gangnam-songpa"
    # Values outside the label table are kept in their own keys, but give no chip.
    assert items[14]["area"] == "shibuya"
    assert items[14]["category"] == "music"
    assert items[14]["companion"] == "family"
    assert items[1]["labels"] == []
    assert items[13]["matched"] is False  # only another user's notification names it
    assert items[4]["matched"] is False


def test_compat_list_saved_conditions_of_another_user(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    _seed_compat(fake_db)
    fake_db.tables["notifications"].append(
        {**_notification(7, USER_B, 1, "2026-11-27T03:00:00+00:00"), "condition_id": 2}
    )
    items = client.get("/api/saved-conditions", headers=_bearer(USER_B)).json()["items"]
    assert [item["id"] for item in items] == [2]
    assert items[0]["matched"] is True
    assert items[0]["condition"] == "条件 2"
    assert items[0]["labels"] == []


def test_compat_create_saved_condition_full_body(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    payload = {
        "labelJa": "友達と鍾路の祭り",
        "dateFrom": "2026-12-01",
        "dateTo": "2026-12-03",
        "area": "jongno-jung",
        "category": "festival",
        "companion": "together",
        "keywords": ["ランタン"],
        "notifyLine": True,
    }
    fake_db.queries.clear()

    response = client.post("/api/saved-conditions", json=payload, headers=_bearer(USER_A))

    assert response.status_code == 201, response.text
    item = response.json()
    stored = next(r for r in fake_db.tables["saved_conditions"] if r["id"] == item["id"])
    _assert_compat_condition(item, stored)
    # matched comes from a real query of notifications, also in the POST response.
    notification_queries = fake_db.queries_for("notifications")
    assert notification_queries, "matched must come from a real query"
    assert all(q["op"] == "select" for q in notification_queries)
    assert {k: item[k] for k in OLD_CONDITION_ORDER if k not in ("id", "createdAt")} == payload
    assert item["companion"] == "together"
    assert stored["companion"] == "together"
    assert item["condition"] == "友達と鍾路の祭り"
    assert item["labels"] == ["12/1〜12/3", "鍾路・中区", "祭り", "誰かと", "ランタン"]
    assert item["matched"] is False


@pytest.mark.parametrize(
    ("payload", "labels"),
    [
        pytest.param({}, [], id="empty"),
        pytest.param(
            {"dateFrom": "2026-12-24", "dateTo": "2026-12-24", "companion": "alone"},
            ["12/24", "一人で"],
            id="same-day",
        ),
        pytest.param({"dateTo": "2027-02-07"}, ["2/7"], id="only-date-to"),
        pytest.param(
            {"labelJa": "公演", "dateFrom": "2026-12-09", "category": "performance"},
            ["12/9", "公演"],
            id="only-date-from",
        ),
        pytest.param(
            {"area": "yongsan-yeouido", "category": "exhibition", "keywords": ["b", "a"]},
            ["龍山・汝矣島", "展示", "b", "a"],
            id="no-dates",
        ),
    ],
)
def test_compat_create_saved_condition_labels(
    client: TestClient, fake_db: _FakeSupabase, payload: dict[str, Any], labels: list[str]
) -> None:
    response = client.post("/api/saved-conditions", json=payload, headers=_bearer(USER_A))
    assert response.status_code == 201, response.text
    item = response.json()
    stored = next(r for r in fake_db.tables["saved_conditions"] if r["id"] == item["id"])
    _assert_compat_condition(item, stored)
    assert item["labels"] == labels
    assert item["condition"] == payload.get("labelJa", "")
    assert item["labelJa"] == payload.get("labelJa", "")
    assert item["matched"] is False
    listed = client.get("/api/saved-conditions", headers=_bearer(USER_A)).json()["items"]
    again = next(i for i in listed if i["id"] == item["id"])
    assert again == item


# -- C4: notifications -------------------------------------------------------


def _brief(fake_db: _FakeSupabase, event_id: int) -> dict[str, Any]:
    """The EventBrief of the seeded events row, written out key by key."""
    row = next(r for r in fake_db.tables["events"] if r["id"] == event_id)
    return {
        "id": row["id"],
        "title": row["title"],
        "titleJa": row["title_ja"],
        "venueName": row["venue_name"],
        "venueNameJa": row["venue_name_ja"],
        "imageUrl": row["image_url"],
        "startDate": to_kst_iso(row["start_date"]),
        "endDate": to_kst_iso(row["end_date"]),
    }


def _assert_compat_notification(item: dict[str, Any], row: dict[str, Any]) -> None:
    keys = list(item)
    assert keys[:6] == OLD_NOTIFICATION_ORDER
    assert len(keys) == 9 and set(keys[6:]) == NEW_NOTIFICATION_KEYS
    assert item["id"] == row["id"]
    assert item["eventId"] == row["event_id"]
    assert item["conditionId"] == row["condition_id"]
    assert item["channel"] == row["channel"]
    assert item["messageJa"] == row["message_ja"]
    assert item["sentAt"] == to_kst_iso(row["sent_at"])
    assert item["createdAt"] == item["sentAt"]


# notification id -> (event id, condition label) after _seed_compat, for USER_A.
_NOTIFICATION_EXPECTED: dict[int, tuple[int, str | None]] = {
    1: (1, ""),
    2: (3, "条件 3"),
    4: (4, None),
    5: (2, "雨の日の展示"),
}


def test_compat_list_notifications(client: TestClient, fake_db: _FakeSupabase) -> None:
    _seed_compat(fake_db)
    rows = {r["id"]: r for r in fake_db.tables["notifications"]}

    response = client.get("/api/notifications", headers=_bearer(USER_A))

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == [5, 4, 2, 1]
    for item in items:
        _assert_compat_notification(item, rows[item["id"]])
        event_id, label = _NOTIFICATION_EXPECTED[item["id"]]
        assert item["eventId"] == event_id
        assert item["event"] == _brief(fake_db, event_id)
        assert set(item["event"]) == BRIEF_KEYS
        assert KST_ISO.match(item["event"]["startDate"])
        assert KST_ISO.match(item["event"]["endDate"])
        assert item["condition"] == label
    by_id = {item["id"]: item for item in items}
    assert by_id[1]["event"]["titleJa"] == "ソウルランタンフェスティバル"
    assert by_id[1]["event"]["venueNameJa"] == "清渓川"
    assert by_id[1]["event"]["imageUrl"] == "https://img.example.test/1.jpg"
    assert by_id[2]["event"]["title"] == "강남 재즈 콘서트"
    assert by_id[5]["event"]["title"] == "KOREC 신촌 데모 페스티벌"
    assert by_id[5]["event"]["titleJa"] is None
    assert by_id[4]["conditionId"] is None and by_id[4]["condition"] is None
    assert by_id[1]["conditionId"] == 11 and by_id[1]["condition"] == ""
    assert by_id[2]["createdAt"] == to_kst_iso("2026-11-25T01:00:00+00:00")

    other = client.get("/api/notifications", headers=_bearer(USER_B)).json()["items"]
    assert [item["id"] for item in other] == [6, 3]
    # Notification 6 names USER_A's condition 13: a label is read only from the caller's
    # own conditions, so USER_B does not see "新年の公演".
    assert other[0]["conditionId"] == 13 and other[0]["condition"] is None
    assert other[0]["event"] == _brief(fake_db, 2)
    assert other[1]["condition"] is None
    assert other[1]["event"] == _brief(fake_db, 2)


@pytest.mark.parametrize("notification_id", [1, 2, 4, 5])
def test_compat_get_notification(
    client: TestClient, fake_db: _FakeSupabase, notification_id: int
) -> None:
    _seed_compat(fake_db)
    row = next(r for r in fake_db.tables["notifications"] if r["id"] == notification_id)

    response = client.get(f"/api/notifications/{notification_id}", headers=_bearer(USER_A))

    assert response.status_code == 200, response.text
    item = response.json()
    _assert_compat_notification(item, row)
    event_id, label = _NOTIFICATION_EXPECTED[notification_id]
    assert item["event"] == _brief(fake_db, event_id)
    assert item["condition"] == label


def test_compat_notification_after_its_condition_is_deleted(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    _seed_compat(fake_db)
    deleted = client.delete("/api/saved-conditions/12", headers=_bearer(USER_A))
    assert deleted.status_code == 204
    # The fake has no foreign keys: apply ON DELETE SET NULL the way Postgres would.
    for row in fake_db.tables["notifications"]:
        if row["condition_id"] == 12:
            row["condition_id"] = None

    item = client.get("/api/notifications/5", headers=_bearer(USER_A)).json()
    assert item["conditionId"] is None
    assert item["condition"] is None
    assert item["event"] == _brief(fake_db, 2)


def test_compat_notification_whose_condition_row_is_missing(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    _seed_compat(fake_db)
    # condition_id still set but the saved_conditions row is gone (concurrent delete).
    fake_db.tables["saved_conditions"] = [
        r for r in fake_db.tables["saved_conditions"] if r["id"] != 12
    ]
    item = client.get("/api/notifications/5", headers=_bearer(USER_A)).json()
    assert item["conditionId"] == 12
    assert item["condition"] is None
    listed = client.get("/api/notifications", headers=_bearer(USER_A)).json()["items"]
    assert next(i for i in listed if i["id"] == 5)["condition"] is None


def test_compat_notification_whose_event_row_is_gone(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    _seed_compat(fake_db)
    # The FK cascades, so this is the concurrent-delete edge: the notification row stays.
    fake_db.tables["events"] = [r for r in fake_db.tables["events"] if r["id"] != 3]

    item = client.get("/api/notifications/2", headers=_bearer(USER_A)).json()
    assert item["eventId"] == 3
    assert item["event"] is None
    assert item["condition"] == "条件 3"

    listed = client.get("/api/notifications", headers=_bearer(USER_A)).json()["items"]
    assert [i["id"] for i in listed] == [5, 4, 2, 1], "the notification is never dropped"
    by_id = {i["id"]: i for i in listed}
    assert by_id[2]["event"] is None
    assert by_id[4]["event"] == _brief(fake_db, 4)


def test_compat_notification_errors_are_unchanged_and_checked_first(
    client: TestClient, fake_db: _FakeSupabase
) -> None:
    _seed_compat(fake_db)
    fake_db.queries.clear()

    forbidden = client.get("/api/notifications/3", headers=_bearer(USER_A))
    assert forbidden.status_code == 403
    assert forbidden.json() == {
        "code": "FORBIDDEN",
        "message": "This resource belongs to another user",
    }
    missing = client.get("/api/notifications/999999", headers=_bearer(USER_A))
    assert missing.status_code == 404
    assert missing.json() == {"code": "NOTIFICATION_NOT_FOUND", "message": "Notification not found"}

    # The extra lookups run only after the ownership check has passed.
    assert fake_db.queries_for("events") == []
    assert fake_db.queries_for("saved_conditions") == []


# --------------------------------------------------------------------------
# Relative dates come from the rule table on the model path too (2026-11-29)
# --------------------------------------------------------------------------

_SUN = date(2026, 11, 29)
_SAT = date(2026, 11, 28)
_WED = date(2026, 11, 25)
_WRONG = {"dateFrom": "2026-12-03", "dateTo": "2026-12-04"}  # what the live model returned


def _ask_on(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    day: date,
    text: str,
    history: list[dict[str, str]] | None = None,
    **extracted: Any,
) -> dict[str, Any]:
    """`POST /messages` on `day` (KST) with the model faked to return `extracted`."""
    monkeypatch.setattr(
        _svc(), "now_kst", lambda: datetime(day.year, day.month, day.day, 12, tzinfo=KST)
    )
    _patch_seam(monkeypatch, "request_extraction", returns=_extracted(**extracted))
    _patch_seam(monkeypatch, "request_recommendation", raises=TimeoutError())
    response = _ask(client, text, history)
    assert response.status_code == 200, response.text
    return response.json()["filters"]


def _dates(filters: dict[str, Any]) -> tuple[str | None, str | None]:
    return filters["dateFrom"], filters["dateTo"]


@pytest.mark.parametrize(
    ("text", "day", "expected"),
    [
        (
            "今週末、新村で日韓カルチャー体験できるフェスに行きたい",
            _SUN,
            ("2026-11-29", "2026-11-29"),
        ),
        ("今週末、無料で行ける展示はありますか", _SUN, ("2026-11-29", "2026-11-29")),
        ("이번 주말 신촌에서 한일 컬처 축제 추천해줘", _SUN, ("2026-11-29", "2026-11-29")),
        (
            "今週末、新村で日韓カルチャー体験できるフェスに行きたい",
            _SAT,
            ("2026-11-28", "2026-11-29"),
        ),
        ("이번 주말 신촌에서 한일 컬처 축제 추천해줘", _SAT, ("2026-11-28", "2026-11-29")),
        ("今週末、無料で行ける展示はありますか", _WED, ("2026-11-28", "2026-11-29")),
        ("이번주말 전시 알려줘", _WED, ("2026-11-28", "2026-11-29")),
        ("今日、新村で行けるイベントはありますか", _SUN, ("2026-11-29", "2026-11-29")),
        ("오늘 갈 수 있는 전시", _SUN, ("2026-11-29", "2026-11-29")),
        ("明日行ける展示を教えて", _SUN, ("2026-11-30", "2026-11-30")),
        ("내일 공연 있어?", _WED, ("2026-11-26", "2026-11-26")),
        ("今週の展示", _WED, ("2026-11-25", "2026-11-29")),
        ("이번 주 축제", _WED, ("2026-11-25", "2026-11-29")),
        ("来週の公演", _SUN, ("2026-11-30", "2026-12-06")),
        ("다음 주 축제 추천", _WED, ("2026-11-30", "2026-12-06")),
    ],
)
def test_relative_date_word_overrides_the_model_dates(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    text: str,
    day: date,
    expected: tuple[str, str],
) -> None:
    filters = _ask_on(client, monkeypatch, day, text, category="festival", **_WRONG)
    assert _dates(filters) == expected
    assert filters["category"] == "festival"  # the other filters stay the model's
    fallback = _svc().fallback_filters(text, day)
    assert (fallback.date_from, fallback.date_to) == expected  # same dates on both paths


def test_text_without_relative_word_keeps_the_model_dates(
    client: TestClient, fake_db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    filters = _ask_on(client, monkeypatch, _SUN, "12月3日と4日に行ける展示", **_WRONG)
    assert _dates(filters) == ("2026-12-03", "2026-12-04")


def test_no_relative_word_and_no_model_dates_stays_null(
    client: TestClient, fake_db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    filters = _ask_on(client, monkeypatch, _SUN, "新村で行ける展示", category="exhibition")
    assert _dates(filters) == (None, None)


@pytest.mark.parametrize(
    "text",
    [
        "週末じゃなくてもいいので無料の展示",
        "무료한 주말",
        "今週末、無料で行ける展示はありますか",
        "新村で行ける展示",
        "12月3日に行きたい",
    ],
)
@pytest.mark.parametrize("day", [_SUN, _SAT, _WED])
def test_model_path_and_fallback_give_the_same_relative_dates(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    text: str,
    day: date,
) -> None:
    """Whatever the rule table makes of a wording, both paths make the same of it."""
    rule = _svc().relative_date_range(text, day)
    fallback = _svc().fallback_filters(text, day)
    model = _ask_on(client, monkeypatch, day, text)  # the model gives no dates
    expected = (rule[0].isoformat(), rule[1].isoformat()) if rule else (None, None)
    assert (fallback.date_from, fallback.date_to) == expected
    assert _dates(model) == expected


def _turns(*pairs: tuple[str, str]) -> list[dict[str, str]]:
    return [{"role": role, "content": content} for role, content in pairs]


@pytest.mark.parametrize(
    ("first", "question", "answer"),
    [
        ("今週末、フェスに行きたい", "どのエリアがいいですか？", "新村"),
        ("이번 주말 축제 가고 싶어", "어느 지역이 좋으세요?", "신촌"),
    ],
    ids=["ja", "ko"],
)
def test_relative_date_survives_a_clarifying_question(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    first: str,
    question: str,
    answer: str,
) -> None:
    history = _turns(("user", first), ("assistant", question))
    filters = _ask_on(client, monkeypatch, _SUN, answer, history, area="mapo-seodaemun", **_WRONG)
    assert _dates(filters) == ("2026-11-29", "2026-11-29")
    assert filters["area"] == "mapo-seodaemun"


def test_relative_date_two_user_turns_back(
    client: TestClient, fake_db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    history = _turns(
        ("user", "来週、展示を見たい"),
        ("assistant", "どのエリアがいいですか？"),
        ("user", "新村"),
        ("assistant", "一人ですか？"),
    )
    filters = _ask_on(client, monkeypatch, _SUN, "友達と", history, **_WRONG)
    assert _dates(filters) == ("2026-11-30", "2026-12-06")


def test_newest_relative_word_wins_over_an_older_one(
    client: TestClient, fake_db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    history = _turns(("user", "来週の展示"), ("assistant", "エリアは？"), ("user", "やっぱり明日"))
    filters = _ask_on(client, monkeypatch, _SUN, "新村", history, **_WRONG)
    assert _dates(filters) == ("2026-11-30", "2026-11-30")


@pytest.mark.parametrize(
    "later", ["やっぱり12月5日", "12월 5일로 할게", "12/5にする", "2026-12-05で"]
)
def test_explicit_date_after_a_relative_word_keeps_the_model_dates(
    client: TestClient,
    fake_db: _FakeSupabase,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    later: str,
) -> None:
    model = {"dateFrom": "2026-12-05", "dateTo": "2026-12-05"}
    history = _turns(
        ("user", "今週末、フェスに行きたい"), ("assistant", "どのエリアがいいですか？")
    )
    # the explicit date in the current text
    filters = _ask_on(client, monkeypatch, _SUN, later, history, **model)
    assert _dates(filters) == ("2026-12-05", "2026-12-05")
    # the explicit date one user turn back, then a message with no date word
    history += _turns(("user", later), ("assistant", "エリアは？"))
    filters = _ask_on(client, monkeypatch, _SUN, "新村", history, **model)
    assert _dates(filters) == ("2026-12-05", "2026-12-05")


def test_history_without_date_words_keeps_the_model_dates(
    client: TestClient, fake_db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    history = _turns(("user", "フェスに行きたい"), ("assistant", "どのエリアがいいですか？"))
    filters = _ask_on(client, monkeypatch, _SUN, "新村", history, **_WRONG)
    assert _dates(filters) == ("2026-12-03", "2026-12-04")
    filters = _ask_on(client, monkeypatch, _SUN, "新村", history)
    assert _dates(filters) == (None, None)


def test_assistant_turns_are_ignored(
    client: TestClient, fake_db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    history = _turns(("user", "フェスに行きたい"), ("assistant", "今週末ですか、来週ですか？"))
    filters = _ask_on(client, monkeypatch, _SUN, "新村", history, **_WRONG)
    assert _dates(filters) == ("2026-12-03", "2026-12-04")


# --------------------------------------------------------------------------
# D12: POST /api/concierge/speech (text to mp3, OpenAI faked)
# --------------------------------------------------------------------------

_MP3 = b"ID3\x04\x00fake-mp3-bytes"
_SPEECH_INSTRUCTIONS = (
    "日本語のネイティブ話者として話してください。"
    "イベント案内カウンターの係員のように、明るく、丁寧で、落ち着いた自然な口調で。"
)


@pytest.fixture(autouse=True)
def _speech_cache() -> Iterator[None]:
    _svc().reset_speech_cache()
    yield
    _svc().reset_speech_cache()


def _speak(client: TestClient, body: Any, **kwargs: Any) -> Any:
    return client.post("/api/concierge/speech", json=body, **kwargs)


class _FakeSpeechClient:
    """Stands in for `AsyncOpenAI`: records `audio.speech.create` and returns mp3 bytes."""

    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.calls = calls
        self.audio = SimpleNamespace(speech=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(content=_MP3)

    async def __aenter__(self) -> "_FakeSpeechClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


def test_speech_returns_mp3_and_sends_the_documented_parameters(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_OPENAI_KEY)
    get_settings.cache_clear()
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(_svc(), "_openai_client", lambda: _FakeSpeechClient(calls))
    response = _speak(client, {"text": "  今週末は新村でお祭りがあります。  "})
    assert response.status_code == 200, response.text
    assert response.content == _MP3
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["cache-control"] == "no-store"
    assert calls == [
        {
            "model": "gpt-4o-mini-tts-2025-12-15",
            "voice": "coral",
            "input": "今週末は新村でお祭りがあります。",
            "instructions": _SPEECH_INSTRUCTIONS,
            "response_format": "mp3",
        }
    ]
    assert _svc().SPEECH_INSTRUCTIONS_JA == _SPEECH_INSTRUCTIONS


def test_speech_model_and_voice_come_from_settings(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_OPENAI_KEY)
    monkeypatch.setenv("OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
    monkeypatch.setenv("OPENAI_TTS_VOICE", "cedar")
    get_settings.cache_clear()
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(_svc(), "_openai_client", lambda: _FakeSpeechClient(calls))
    assert _speak(client, {"text": "こんにちは"}).status_code == 200
    assert (calls[0]["model"], calls[0]["voice"]) == ("gpt-4o-mini-tts", "cedar")


@pytest.mark.parametrize(
    "body",
    [{}, {"text": ""}, {"text": "   "}, {"text": "\n\t "}, {"text": "あ" * 601}, {"text": 5}],
    ids=["missing", "empty", "blank", "whitespace", "601-chars", "not-a-string"],
)
def test_speech_bad_text_is_400_and_never_reaches_the_model(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, body: Any
) -> None:
    calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    _assert_error(_speak(client, body), 400, "VALIDATION_ERROR", field="text")
    assert calls == []


def test_speech_exactly_600_chars_is_accepted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    response = _speak(client, {"text": "  " + "あ" * 600 + "  "})
    assert response.status_code == 200, response.text
    assert calls == [{"text": "あ" * 600}]


def test_speech_oversized_body_is_413(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    body = json.dumps({"text": "a", "pad": "x" * (64 * 1024)})
    response = client.post(
        "/api/concierge/speech", content=body, headers={"Content-Type": "application/json"}
    )
    _assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert calls == []


def _speech_limit(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    monkeypatch.setenv("SPEECH_RATE_LIMIT_PER_MINUTE", str(value))
    get_settings.cache_clear()


def test_speech_rate_limit_default_is_300_per_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPEECH_RATE_LIMIT_PER_MINUTE", raising=False)
    get_settings.cache_clear()
    assert get_settings().speech_rate_limit_per_minute == 300


def test_speech_rate_limit_must_be_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    _speech_limit(monkeypatch, 0)
    with pytest.raises(ValueError, match="speech_rate_limit_per_minute"):
        get_settings()


def test_speech_rate_limit_follows_the_setting_and_is_its_own_bucket(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    _speech_limit(monkeypatch, 5)
    for _ in range(5):
        assert _speak(client, {"text": "同じ文"}).status_code == 200  # cache hits count too
    _assert_rate_limited(_speak(client, {"text": "同じ文"}))
    # The other concierge buckets keep their constant limit of 10, whatever the setting.
    _speech_limit(monkeypatch, 50)
    assert _svc().RATE_LIMIT_MAX_REQUESTS == 10
    for bucket in ("messages", "transcribe"):
        for _ in range(10):
            _svc().check_rate_limit(bucket, "testclient")
        with pytest.raises(_svc().AppError) as refused:
            _svc().check_rate_limit(bucket, "testclient")
        assert refused.value.status_code == 429
    # A raised setting applies to the next request without a restart.
    for _ in range(45):
        assert _speak(client, {"text": "同じ文"}).status_code == 200
    _assert_rate_limited(_speak(client, {"text": "同じ文"}))
    clock[0] += 61  # the window slides: the client is let in again
    assert _speak(client, {"text": "同じ文"}).status_code == 200


def test_speech_rate_limit_separates_clients_over_http(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, openai_key: None, clock: list[float]
) -> None:
    _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    _speech_limit(monkeypatch, 3)
    with (
        _Client(app, client=("10.0.0.1", 1)) as first,
        _Client(app, client=("10.0.0.2", 1)) as second,
    ):
        for _ in range(3):
            assert _speak(first, {"text": "あ"}).status_code == 200
        _assert_rate_limited(_speak(first, {"text": "あ"}))
        assert _speak(second, {"text": "あ"}).status_code == 200


def test_speech_cache_same_text_calls_the_model_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    assert _speak(client, {"text": "こんにちは"}).content == _MP3
    assert _speak(client, {"text": " こんにちは "}).content == _MP3
    assert len(calls) == 1
    assert _speak(client, {"text": "こんばんは"}).status_code == 200
    assert [call["text"] for call in calls] == ["こんにちは", "こんばんは"]


def test_speech_cache_keeps_64_and_drops_the_oldest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    for index in range(65):
        _svc()._speech_cache_put(("m", "v", f"text {index}"), _MP3)
    assert _svc().SPEECH_CACHE_MAX_CLIPS == 64
    assert _svc()._speech_cache_get(("m", "v", "text 0")) is None
    assert _svc()._speech_cache_get(("m", "v", "text 1")) == _MP3
    _svc().reset_speech_cache()
    # Through the route: 65 distinct texts, then the first one again calls the model again.
    for index in range(65):
        _svc().reset_rate_limits()
        assert _speak(client, {"text": f"文 {index}"}).status_code == 200
    assert _speak(client, {"text": "文 64"}).status_code == 200
    assert len(calls) == 65  # 文 64 is still cached
    assert _speak(client, {"text": "文 0"}).status_code == 200
    assert len(calls) == 66  # 文 0 was dropped


def test_speech_cache_key_includes_model_and_voice(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    assert _speak(client, {"text": "こんにちは"}).status_code == 200
    monkeypatch.setenv("OPENAI_TTS_VOICE", "cedar")
    get_settings.cache_clear()
    assert _speak(client, {"text": "こんにちは"}).status_code == 200
    assert len(calls) == 2


def test_speech_not_configured_is_503_like_transcribe(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    _assert_error(_speak(client, {"text": "こんにちは"}), 503, "OPENAI_NOT_CONFIGURED")
    assert calls == []


@pytest.mark.parametrize(
    ("raises", "returns", "status", "code"),
    [
        (RuntimeError("boom"), None, 502, "TRANSCRIBE_FAILED"),
        (None, b"", 502, "TRANSCRIBE_FAILED"),
        (None, "not bytes", 502, "TRANSCRIBE_FAILED"),
        (TimeoutError(), None, 504, "TRANSCRIBE_TIMEOUT"),
    ],
    ids=["model-error", "empty-audio", "not-bytes", "timeout"],
)
def test_speech_model_failure_uses_the_transcribe_codes_and_caches_nothing(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    raises: BaseException | None,
    returns: Any,
    status: int,
    code: str,
) -> None:
    calls = _patch_seam(monkeypatch, "request_speech", raises=raises, returns=returns)
    _assert_error(_speak(client, {"text": "こんにちは"}), status, code)
    _assert_error(_speak(client, {"text": "こんにちは"}), status, code)
    assert len(calls) == 2  # nothing was cached


def test_speech_slow_model_is_504(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, openai_key: None
) -> None:
    monkeypatch.setattr(_svc(), "OPENAI_TIMEOUT_SECONDS", 0.05)
    _patch_seam(monkeypatch, "request_speech", returns=_MP3, delay=1.0)
    _assert_error(_speak(client, {"text": "こんにちは"}), 504, "TRANSCRIBE_TIMEOUT")


def test_speech_logs_neither_text_nor_audio(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    openai_key: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_text = "秘密の文章ABC123"
    caplog.set_level(logging.DEBUG)
    _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    assert _speak(client, {"text": secret_text}).status_code == 200
    _patch_seam(monkeypatch, "request_speech", raises=RuntimeError(secret_text))
    assert _speak(client, {"text": secret_text + "2"}).status_code == 502
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert secret_text not in logged
    assert "fake-mp3" not in logged


def test_speech_openapi_adds_one_path(client: TestClient) -> None:
    doc = client.get("/api/openapi.json").json()
    op = doc["paths"]["/api/concierge/speech"]["post"]
    assert set(doc["paths"]["/api/concierge/speech"]) == {"post"}
    assert "audio/mpeg" in op["responses"]["200"]["content"]
    schema = op["requestBody"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["text"]
    assert schema["properties"]["text"]["maxLength"] == 600
    assert "security" not in op


# --------------------------------------------------------------------------
# D15: the speech audio from ElevenLabs, chosen by SPEECH_PROVIDER (calls faked)
# --------------------------------------------------------------------------

FAKE_ELEVEN_KEY = "test-only-elevenlabs-key-not-real"
_PIPI = "n7534fCgBXcPEM82JQYu"
_ELEVEN_MP3 = b"ID3\x04\x00eleven-fake-audio"
_FLASH_MP3 = b"ID3\x04\x00flash-fake-audio"
_ELEVEN_URL = f"https://api.elevenlabs.io/v1/text-to-speech/{_PIPI}"


def _eleven_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name.upper(), value)
    get_settings.cache_clear()


@pytest.fixture
def eleven(monkeypatch: pytest.MonkeyPatch) -> None:
    """ElevenLabs chosen with a fake key; every seam first fails, as with `openai_key`."""
    _eleven_env(monkeypatch, SPEECH_PROVIDER="elevenlabs", ELEVENLABS_API_KEY=FAKE_ELEVEN_KEY)
    for name in SEAM_PARAMS:
        _patch_seam(monkeypatch, name, raises=RuntimeError("seam not patched in this test"))


def _patch_models(
    monkeypatch: pytest.MonkeyPatch, **by_model: dict[str, Any]
) -> list[tuple[str, str]]:
    """Fake `request_elevenlabs_speech` per model: {"returns"|"raises"|"delay"}."""
    calls: list[tuple[str, str]] = []

    async def fake(text: str, model: str) -> Any:
        calls.append((model, text))
        spec = by_model[model]
        if spec.get("delay"):
            await asyncio.sleep(spec["delay"])
        if "raises" in spec:
            raise spec["raises"]
        return spec["returns"]

    monkeypatch.setattr("app.services.concierge.request_elevenlabs_speech", fake)
    return calls


def _mock_eleven(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, Callable[[], httpx.Response]]
) -> list[httpx.Request]:
    """Put an `httpx.MockTransport` behind `_elevenlabs_client`, answering per model id."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return answers[json.loads(request.content)["model_id"]]()

    def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(_svc(), "_elevenlabs_client", client)
    # The real seam, not the failing fake the `eleven` fixture put there.
    monkeypatch.setattr(_svc(), "request_elevenlabs_speech", _real_eleven_seam)
    return requests


_real_eleven_seam = importlib.import_module("app.services.concierge").request_elevenlabs_speech


def _ok(audio: bytes) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(200, content=audio, headers={"content-type": "audio/mpeg"})


def _error(status: int, detail: dict[str, Any]) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(status, json={"detail": detail})


def _network_error() -> httpx.Response:
    raise httpx.ConnectError("connection refused")


# --- settings ---


def test_d15_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in D15_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    settings = importlib.import_module("app.core.config").Settings(_env_file=None)
    assert settings.speech_provider == "openai"
    assert settings.elevenlabs_api_key == ""
    assert settings.elevenlabs_voice_id == _PIPI
    assert settings.elevenlabs_tts_model == "eleven_v4"
    assert settings.elevenlabs_tts_fallback_model == "eleven_flash_v2_5"
    assert settings.elevenlabs_primary_timeout_seconds == 2.5


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("openai", "openai"),
        ("OpenAI", "openai"),
        ("ElevenLabs", "elevenlabs"),
        (" elevenlabs ", "elevenlabs"),
    ],
)
def test_d15_provider_is_case_insensitive(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: str
) -> None:
    _eleven_env(monkeypatch, SPEECH_PROVIDER=value)
    assert get_settings().speech_provider == expected


@pytest.mark.parametrize("value", ["eleven", "google", "", "openai,elevenlabs"])
def test_d15_unknown_provider_is_refused_when_settings_load(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _eleven_env(monkeypatch, SPEECH_PROVIDER=value)
    with pytest.raises(ValueError, match="speech_provider"):
        get_settings()


@pytest.mark.parametrize("value", ["0", "-1", "0.0"])
def test_d15_non_positive_primary_timeout_is_refused(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _eleven_env(monkeypatch, ELEVENLABS_PRIMARY_TIMEOUT_SECONDS=value)
    with pytest.raises(ValueError, match="elevenlabs_primary_timeout_seconds"):
        get_settings()


def test_d15_env_example_lists_every_new_setting_and_leaves_the_key_empty() -> None:
    from app.core.config import PROJECT_ROOT

    text = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    values = {
        line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
        for line in text.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert set(D15_SETTINGS) <= set(values)
    assert values["ELEVENLABS_API_KEY"] == ""
    assert values["SPEECH_PROVIDER"] == "openai"


def test_d15_no_key_shaped_string_in_the_repository() -> None:
    """No file may hold a string shaped like a real ElevenLabs key."""
    from app.core.config import PROJECT_ROOT

    shape = re.compile("sk" + "_[0-9a-f]{48}")
    found: list[str] = []
    roots = [PROJECT_ROOT / name for name in ("app", "pipelines", "tests", "supabase")]
    files = [path for root in roots for path in root.rglob("*") if path.is_file()]
    files += [PROJECT_ROOT / ".env.example", PROJECT_ROOT / "README.md"]
    for path in files:
        if "__pycache__" in path.parts or not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if shape.search(text):
            found.append(str(path.relative_to(PROJECT_ROOT)))
    assert found == []


# --- the openai path is today's path ---


@pytest.mark.parametrize("provider", [None, "openai", "OPENAI"])
def test_d15_openai_provider_sends_todays_request(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, provider: str | None
) -> None:
    if provider is not None:
        monkeypatch.setenv("SPEECH_PROVIDER", provider)
    # An ElevenLabs key alone never switches the provider.
    _eleven_env(monkeypatch, OPENAI_API_KEY=FAKE_OPENAI_KEY, ELEVENLABS_API_KEY=FAKE_ELEVEN_KEY)
    eleven_calls = _patch_models(monkeypatch)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(_svc(), "_openai_client", lambda: _FakeSpeechClient(calls))
    response = _speak(client, {"text": "今週末は新村でお祭りがあります。"})
    assert response.status_code == 200, response.text
    assert response.content == _MP3
    assert calls == [
        {
            "model": "gpt-4o-mini-tts-2025-12-15",
            "voice": "coral",
            "input": "今週末は新村でお祭りがあります。",
            "instructions": _SPEECH_INSTRUCTIONS,
            "response_format": "mp3",
        }
    ]
    assert eleven_calls == []


# --- the ElevenLabs request ---


def test_d15_elevenlabs_request_and_response(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    openai_calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    requests = _mock_eleven(monkeypatch, {"eleven_v4": _ok(_ELEVEN_MP3)})
    response = _speak(client, {"text": "  今週末は新村でお祭りがあります。  "})
    assert response.status_code == 200, response.text
    assert response.content == _ELEVEN_MP3
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["cache-control"] == "no-store"
    assert len(requests) == 1
    sent = requests[0]
    assert sent.method == "POST"
    assert str(sent.url).split("?")[0] == _ELEVEN_URL
    assert dict(sent.url.params) == {"output_format": "mp3_44100_128"}
    assert sent.headers["xi-api-key"] == FAKE_ELEVEN_KEY
    assert json.loads(sent.content) == {
        "text": "今週末は新村でお祭りがあります。",
        "model_id": "eleven_v4",
        "language_code": "ja",
    }
    assert openai_calls == []


def test_d15_voice_and_models_come_from_settings(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    _eleven_env(
        monkeypatch,
        ELEVENLABS_VOICE_ID="voice-x",
        ELEVENLABS_TTS_MODEL="eleven_v4_turbo",
        ELEVENLABS_TTS_FALLBACK_MODEL="",
    )
    requests = _mock_eleven(monkeypatch, {"eleven_v4_turbo": _ok(_ELEVEN_MP3)})
    assert _speak(client, {"text": "こんにちは"}).status_code == 200
    assert requests[0].url.path == "/v1/text-to-speech/voice-x"
    assert json.loads(requests[0].content)["model_id"] == "eleven_v4_turbo"


def test_d15_no_key_is_503_and_nothing_is_sent(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    # The OpenAI key does not stand in for the chosen provider's key.
    _eleven_env(monkeypatch, ELEVENLABS_API_KEY="", OPENAI_API_KEY=FAKE_OPENAI_KEY)
    requests = _mock_eleven(monkeypatch, {"eleven_v4": _ok(_ELEVEN_MP3)})
    openai_calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    _assert_error(_speak(client, {"text": "こんにちは"}), 503, "OPENAI_NOT_CONFIGURED")
    assert requests == []
    assert openai_calls == []


# --- two tries ---


def test_d15_first_model_in_time_is_one_call(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    calls = _patch_models(
        monkeypatch, eleven_v4={"returns": _ELEVEN_MP3}, eleven_flash_v2_5={"returns": _FLASH_MP3}
    )
    assert _speak(client, {"text": "こんにちは"}).content == _ELEVEN_MP3
    assert calls == [("eleven_v4", "こんにちは")]


def test_d15_slow_first_model_asks_the_fallback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    _eleven_env(monkeypatch, ELEVENLABS_PRIMARY_TIMEOUT_SECONDS="0.05")
    calls = _patch_models(
        monkeypatch,
        eleven_v4={"returns": _ELEVEN_MP3, "delay": 1.0},
        eleven_flash_v2_5={"returns": _FLASH_MP3},
    )
    response = _speak(client, {"text": "こんにちは"})
    assert response.status_code == 200, response.text
    assert response.content == _FLASH_MP3
    assert [model for model, _ in calls] == ["eleven_v4", "eleven_flash_v2_5"]


@pytest.mark.parametrize(
    "first",
    [
        _error(401, {"status": "invalid_api_key", "message": "x"}),
        _error(429, {"code": "rate_limit_exceeded", "message": "x"}),
        _error(500, {"code": "internal_error"}),
        _network_error,
        _ok(b""),
    ],
    ids=["401", "429", "500", "network-error", "empty-body"],
)
def test_d15_failing_first_model_asks_the_fallback(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    eleven: None,
    first: Callable[[], httpx.Response],
) -> None:
    requests = _mock_eleven(monkeypatch, {"eleven_v4": first, "eleven_flash_v2_5": _ok(_FLASH_MP3)})
    response = _speak(client, {"text": "こんにちは"})
    assert response.status_code == 200, response.text
    assert response.content == _FLASH_MP3
    models = [json.loads(request.content)["model_id"] for request in requests]
    assert models == ["eleven_v4", "eleven_flash_v2_5"]


def test_d15_both_fail_is_502_and_nothing_is_cached(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    requests = _mock_eleven(
        monkeypatch,
        {
            "eleven_v4": _error(500, {"code": "internal_error"}),
            "eleven_flash_v2_5": _error(503, {"status": "system_busy"}),
        },
    )
    _assert_error(_speak(client, {"text": "こんにちは"}), 502, "TRANSCRIBE_FAILED")
    _assert_error(_speak(client, {"text": "こんにちは"}), 502, "TRANSCRIBE_FAILED")
    assert len(requests) == 4  # nothing was cached


@pytest.mark.parametrize("returns", [None, "not bytes", b""], ids=["none", "str", "empty"])
def test_d15_non_bytes_or_empty_results_count_as_failures(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None, returns: Any
) -> None:
    calls = _patch_models(
        monkeypatch, eleven_v4={"returns": returns}, eleven_flash_v2_5={"returns": returns}
    )
    _assert_error(_speak(client, {"text": "こんにちは"}), 502, "TRANSCRIBE_FAILED")
    assert len(calls) == 2


def test_d15_out_of_time_overall_is_504(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    monkeypatch.setattr(_svc(), "OPENAI_TIMEOUT_SECONDS", 0.2)
    _eleven_env(monkeypatch, ELEVENLABS_PRIMARY_TIMEOUT_SECONDS="0.05")
    calls = _patch_models(
        monkeypatch,
        eleven_v4={"returns": _ELEVEN_MP3, "delay": 1.0},
        eleven_flash_v2_5={"returns": _FLASH_MP3, "delay": 1.0},
    )
    started = time.monotonic()
    _assert_error(_speak(client, {"text": "こんにちは"}), 504, "TRANSCRIBE_TIMEOUT")
    assert time.monotonic() - started < 0.9
    assert len(calls) == 2


@pytest.mark.parametrize("fallback", ["", "eleven_v4"], ids=["none", "same-as-first"])
def test_d15_without_a_distinct_fallback_there_is_one_call(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None, fallback: str
) -> None:
    _eleven_env(monkeypatch, ELEVENLABS_TTS_FALLBACK_MODEL=fallback)
    calls = _patch_models(monkeypatch, eleven_v4={"raises": RuntimeError("boom")})
    _assert_error(_speak(client, {"text": "こんにちは"}), 502, "TRANSCRIBE_FAILED")
    assert len(calls) == 1


def test_d15_without_a_fallback_the_first_model_may_use_the_whole_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    _eleven_env(
        monkeypatch, ELEVENLABS_TTS_FALLBACK_MODEL="", ELEVENLABS_PRIMARY_TIMEOUT_SECONDS="0.05"
    )
    calls = _patch_models(monkeypatch, eleven_v4={"returns": _ELEVEN_MP3, "delay": 0.2})
    assert _speak(client, {"text": "こんにちは"}).content == _ELEVEN_MP3
    assert len(calls) == 1


# --- cache ---


def test_d15_cache_same_text_calls_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    calls = _patch_models(monkeypatch, eleven_v4={"returns": _ELEVEN_MP3})
    assert _speak(client, {"text": "こんにちは"}).content == _ELEVEN_MP3
    assert _speak(client, {"text": " こんにちは "}).content == _ELEVEN_MP3
    assert len(calls) == 1


def test_d15_cache_reuses_a_clip_from_the_fallback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    calls = _patch_models(
        monkeypatch,
        eleven_v4={"raises": RuntimeError("boom")},
        eleven_flash_v2_5={"returns": _FLASH_MP3},
    )
    assert _speak(client, {"text": "こんにちは"}).content == _FLASH_MP3
    assert _speak(client, {"text": "こんにちは"}).content == _FLASH_MP3
    assert [model for model, _ in calls] == ["eleven_v4", "eleven_flash_v2_5"]
    key = ("elevenlabs", "eleven_flash_v2_5", _PIPI, "こんにちは")
    assert _svc()._speech_cache_get(key) == _FLASH_MP3
    assert _svc()._speech_cache_get(("elevenlabs", "eleven_v4", _PIPI, "こんにちは")) is None


def test_d15_cache_prefers_the_first_models_clip(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    calls = _patch_models(monkeypatch)
    _svc()._speech_cache_put(("elevenlabs", "eleven_flash_v2_5", _PIPI, "あ"), _FLASH_MP3)
    _svc()._speech_cache_put(("elevenlabs", "eleven_v4", _PIPI, "あ"), _ELEVEN_MP3)
    assert _speak(client, {"text": "あ"}).content == _ELEVEN_MP3
    assert calls == []


def test_d15_cache_never_crosses_providers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    eleven_calls = _patch_models(monkeypatch, eleven_v4={"returns": _ELEVEN_MP3})
    openai_calls = _patch_seam(monkeypatch, "request_speech", returns=_MP3)
    # An OpenAI clip of the same text is not served while the provider is ElevenLabs ...
    _svc()._speech_cache_put(("openai", "gpt-4o-mini-tts-2025-12-15", "coral", "こんにちは"), _MP3)
    assert _speak(client, {"text": "こんにちは"}).content == _ELEVEN_MP3
    assert len(eleven_calls) == 1
    # ... and an ElevenLabs clip is not served after switching back.
    _eleven_env(monkeypatch, SPEECH_PROVIDER="openai", OPENAI_API_KEY=FAKE_OPENAI_KEY)
    _svc().reset_speech_cache()
    _svc()._speech_cache_put(("elevenlabs", "eleven_v4", _PIPI, "こんばんは"), _ELEVEN_MP3)
    assert _speak(client, {"text": "こんばんは"}).content == _MP3
    assert len(openai_calls) == 1
    assert len(eleven_calls) == 1


@pytest.mark.parametrize(
    "change",
    [{"ELEVENLABS_TTS_MODEL": "eleven_v4_turbo"}, {"ELEVENLABS_VOICE_ID": "voice-x"}],
    ids=["model", "voice"],
)
def test_d15_cache_key_includes_model_and_voice(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None, change: dict[str, str]
) -> None:
    calls = _patch_models(
        monkeypatch, eleven_v4={"returns": _ELEVEN_MP3}, eleven_v4_turbo={"returns": _ELEVEN_MP3}
    )
    assert _speak(client, {"text": "こんにちは"}).status_code == 200
    _eleven_env(monkeypatch, **change)
    assert _speak(client, {"text": "こんにちは"}).status_code == 200
    assert len(calls) == 2


def test_d15_cache_still_keeps_64(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    calls = _patch_models(monkeypatch, eleven_v4={"returns": _ELEVEN_MP3})
    for index in range(65):
        _svc().reset_rate_limits()
        assert _speak(client, {"text": f"文 {index}"}).status_code == 200
    assert len(_svc()._speech_cache) == 64
    assert _speak(client, {"text": "文 64"}).status_code == 200
    assert len(calls) == 65
    assert _speak(client, {"text": "文 0"}).status_code == 200
    assert len(calls) == 66


# --- logs and contract ---


def test_d15_logs_hold_no_text_audio_or_key(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    eleven: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "秘密の文章XYZ789"
    caplog.set_level(logging.DEBUG)
    # Success, then fallback after a 401, then both failing, then a network error and
    # an empty body, then a slow first model, then no key.
    _mock_eleven(monkeypatch, {"eleven_v4": _ok(_ELEVEN_MP3)})
    assert _speak(client, {"text": secret}).status_code == 200
    _mock_eleven(
        monkeypatch,
        {
            "eleven_v4": _error(401, {"status": "invalid_api_key", "message": secret}),
            "eleven_flash_v2_5": _ok(_FLASH_MP3),
        },
    )
    assert _speak(client, {"text": secret + "1"}).status_code == 200
    _mock_eleven(
        monkeypatch,
        {
            "eleven_v4": _error(429, {"code": "rate_limit_exceeded", "message": secret}),
            "eleven_flash_v2_5": _error(500, {"code": "internal_error", "message": secret}),
        },
    )
    assert _speak(client, {"text": secret + "2"}).status_code == 502
    _mock_eleven(monkeypatch, {"eleven_v4": _network_error, "eleven_flash_v2_5": _ok(b"")})
    assert _speak(client, {"text": secret + "3"}).status_code == 502
    _eleven_env(monkeypatch, ELEVENLABS_PRIMARY_TIMEOUT_SECONDS="0.05")
    _patch_models(
        monkeypatch,
        eleven_v4={"returns": _ELEVEN_MP3, "delay": 1.0},
        eleven_flash_v2_5={"raises": RuntimeError(secret)},
    )
    assert _speak(client, {"text": secret + "4"}).status_code == 502
    _eleven_env(monkeypatch, ELEVENLABS_API_KEY="")
    assert _speak(client, {"text": secret + "5"}).status_code == 503
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert secret not in logged
    assert "fake-audio" not in logged
    assert FAKE_ELEVEN_KEY not in logged
    # What is logged: the reason for the fallback, with status and the provider's code.
    assert "status=401" in logged and "invalid_api_key" in logged
    assert "rate_limit_exceeded" in logged and "internal_error" in logged
    assert "ConnectError" in logged
    assert "TimeoutError" in logged
    fallback_lines = [r.getMessage() for r in caplog.records if "fallback" in r.getMessage()]
    assert len(fallback_lines) == 4


def test_d15_openapi_is_the_same_for_both_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    create_app = importlib.import_module("app.main").create_app
    openai_doc = create_app().openapi()
    _eleven_env(monkeypatch, SPEECH_PROVIDER="elevenlabs", ELEVENLABS_API_KEY=FAKE_ELEVEN_KEY)
    assert create_app().openapi() == openai_doc


def _not_audio(content_type: str) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(
        200, content=b"<html>captive portal</html>", headers={"content-type": content_type}
    )


@pytest.mark.parametrize(
    "content_type", ["text/html; charset=utf-8", "application/json", "", "audiox/mpeg"]
)
def test_d15_a_200_that_is_not_audio_asks_the_fallback_and_is_not_cached(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    eleven: None,
    caplog: pytest.LogCaptureFixture,
    content_type: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    requests = _mock_eleven(
        monkeypatch, {"eleven_v4": _not_audio(content_type), "eleven_flash_v2_5": _ok(_FLASH_MP3)}
    )
    response = _speak(client, {"text": "こんにちは"})
    assert response.status_code == 200, response.text
    assert response.content == _FLASH_MP3
    assert len(requests) == 2
    assert _svc()._speech_cache_get(("elevenlabs", "eleven_v4", _PIPI, "こんにちは")) is None
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "NotAudio" in logged and "captive" not in logged


def test_d15_a_200_that_is_not_audio_from_both_is_502_and_never_cached(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None
) -> None:
    requests = _mock_eleven(
        monkeypatch,
        {"eleven_v4": _not_audio("text/html"), "eleven_flash_v2_5": _not_audio("text/html")},
    )
    _assert_error(_speak(client, {"text": "こんにちは"}), 502, "TRANSCRIBE_FAILED")
    _assert_error(_speak(client, {"text": "こんにちは"}), 502, "TRANSCRIBE_FAILED")
    assert len(requests) == 4
    assert len(_svc()._speech_cache) == 0


@pytest.mark.parametrize("content_type", ["audio/mpeg", "Audio/MPEG", "audio/mpeg; charset=x"])
def test_d15_audio_content_types_are_accepted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, eleven: None, content_type: str
) -> None:
    ok = lambda: httpx.Response(200, content=_ELEVEN_MP3, headers={"content-type": content_type})  # noqa: E731
    requests = _mock_eleven(monkeypatch, {"eleven_v4": ok})
    assert _speak(client, {"text": "こんにちは"}).content == _ELEVEN_MP3
    assert len(requests) == 1
