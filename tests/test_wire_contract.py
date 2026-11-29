"""D6 wire-contract audit of the integrated app (INV-1..INV-4, SPEC §1-§6, DESIGN §1).

Independent of the D1-D5 test files: own fake Supabase client, own fixtures (`d6_*` in
conftest.py), no network. A test marked `xfail(strict=True)` pins a confirmed defect in
the app; it turns red as soon as the defect is fixed, so the mark has to be removed then.

Frontend parity reads `DigimanTeam3/Frontend` read-only with `git show <branch>:<path>`
(override the checkout with `D6_FRONTEND_REPO`); those tests skip when it is absent.
"""

import ast
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import tomllib
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError
from starlette.routing import Mount, Route

from app.core.config import get_settings
from app.core.mapping import VALID_AREAS, VALID_CATEGORIES
from app.core.time import KST, utcnow
from app.db.supabase import get_supabase
from app.main import create_app
from app.schemas.base import ApiErrorBody
from app.schemas.reward import Badge
from app.services import line_auth
from app.services.events import SORTS
from app.services.storage import MAX_IMAGE_BYTES

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "/api"
REDIRECT_URI = "http://localhost:5173/login"  # same value as D6_REDIRECT_URI in conftest.py
FAKE_SUPABASE_URL = "https://d6-fake-project.supabase.co"
BUCKET = "digiman-media"

CAMEL_RE = re.compile(r"^[a-z][a-zA-Z0-9]*$")
ERROR_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
ERROR_KEYS = frozenset({"code", "message", "field", "detail"})
HTTP_METHODS = ("get", "post", "put", "patch", "delete")

# SPEC §3.1 / DESIGN §1 / Frontend `EventCategory`, `EventArea`, `EventListParams.sort`.
SPEC_CATEGORIES = frozenset({"festival", "exhibition", "performance"})
SPEC_AREAS = frozenset({"jongno-jung", "mapo-seodaemun", "yongsan-yeouido", "gangnam-songpa"})
SPEC_SORTS = frozenset({"date", "distance"})


# ==========================================================================================
# SPEC operation table
# ==========================================================================================

# (method, path, auth) for SPEC §2-§5 (Tier 0/1). "public" is 🔓, "user" is 🔒.
SPEC_TIER01: tuple[tuple[str, str, str], ...] = (
    ("GET", "/api/auth/line/authorize-url", "public"),  # §2.1
    ("POST", "/api/auth/line", "public"),  # §2.2
    ("POST", "/api/auth/demo-login", "public"),  # §2.3
    ("GET", "/api/events", "public"),  # §3.1
    ("GET", "/api/events/map", "public"),  # §3.2
    ("GET", "/api/events/{eventId}", "public"),  # §3.3
    ("GET", "/api/events/{eventId}/companions", "public"),  # §4
    ("POST", "/api/events/{eventId}/companions", "user"),
    ("GET", "/api/companions/{postId}", "user"),
    ("POST", "/api/companions/{postId}/requests", "user"),
    ("DELETE", "/api/companions/{postId}/requests/me", "user"),
    ("POST", "/api/companions/{postId}/requests/{requestId}/accept", "user"),
    ("POST", "/api/companions/{postId}/requests/{requestId}/reject", "user"),
    ("POST", "/api/uploads/images", "user"),  # §5.1
    ("POST", "/api/events/{eventId}/participation", "user"),  # §5.2
    ("GET", "/api/events/{eventId}/participation", "user"),
    ("POST", "/api/participations/{participationId}/verify", "user"),
    ("GET", "/api/events/{eventId}/missions", "public"),  # §5.3
    ("POST", "/api/missions/{missionId}/submissions", "user"),
    ("GET", "/api/me", "user"),  # §5.4: "모두 🔒"
    ("PATCH", "/api/me", "user"),
    ("GET", "/api/me/summary", "user"),
    ("GET", "/api/me/participations", "user"),
    ("GET", "/api/me/companions", "user"),
    ("GET", "/api/me/badges", "user"),
    ("GET", "/api/me/experience-cards", "user"),
    ("GET", "/api/experience-cards/{cardId}", "user"),
    ("PATCH", "/api/experience-cards/{cardId}", "user"),
)

# SPEC §6 (Tier 2/3, D4). Checked only once D4 has mounted them. Path parameter names are
# compared loosely: SPEC says `{id}` where the D4 brief says `{conditionId}`.
SPEC_TIER2: tuple[tuple[str, str, str], ...] = (
    ("POST", "/api/concierge/transcribe", "public"),  # §6.1
    ("POST", "/api/concierge/messages", "public"),  # §6.2
    ("GET", "/api/saved-conditions", "user"),  # §6.3
    ("POST", "/api/saved-conditions", "user"),
    ("DELETE", "/api/saved-conditions/{id}", "user"),
    ("GET", "/api/notifications", "user"),
    ("GET", "/api/notifications/{id}", "user"),
)

# D1 brief: liveness and DB readiness, not part of the frontend contract.
BACKEND_EXTRAS = frozenset({
    ("GET", "/api/health"),
    ("GET", "/api/health/db"),
    ("POST", "/api/concierge/helper"),  # Selected-event assistant extension
    ("POST", "/api/concierge/speech"),  # D12: the concierge reply read aloud (mp3)
})

# D8 (11/26 meeting): companion comments and chat. No frontend screen or SPEC row yet.
D8_COMPANION_EXTRAS = frozenset(
    {
        ("GET", "/api/companions/{postId}/comments"),
        ("POST", "/api/companions/{postId}/comments"),
        ("DELETE", "/api/companions/{postId}/comments/{commentId}"),
        ("PATCH", "/api/companions/{postId}/comments/{commentId}"),  # D17: edit a comment
        ("GET", "/api/companions/{postId}/messages"),
        ("POST", "/api/companions/{postId}/messages"),
    }
)

# D13 (owner, 2026-11-29 11:05): a heart on an event. No SPEC row yet; all three need a user.
D13_FAVORITE_EXTRAS = frozenset(
    {
        ("POST", "/api/events/{eventId}/favorite"),
        ("DELETE", "/api/events/{eventId}/favorite"),
        ("GET", "/api/me/favorites"),
    }
)


def _loose(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


SPEC_PUBLIC = frozenset(
    (method, _loose(path)) for method, path, auth in SPEC_TIER01 + SPEC_TIER2 if auth == "public"
)


# ==========================================================================================
# OpenAPI helpers
# ==========================================================================================

_COLLECT_ENV = {
    "API_PREFIX": PREFIX,
    "SUPABASE_URL": "",
    "SUPABASE_SERVICE_ROLE_KEY": "",
    "SUPABASE_ANON_KEY": "",
    "OPENAI_API_KEY": "",
    "SEOUL_OPEN_API_KEY": "",
    "LINE_CHANNEL_ID": "",
    "LINE_CHANNEL_SECRET": "",
    "JWT_SECRET_KEY": "d6-collection-only-not-a-real-key-0123456789",
}


@cache
def _collected_openapi() -> dict[str, Any]:
    """OpenAPI at collection time (for parametrize ids), under hermetic settings."""
    with pytest.MonkeyPatch.context() as mp:
        for name, value in _COLLECT_ENV.items():
            mp.setenv(name, value)
        get_settings.cache_clear()
        try:
            return create_app().openapi()
        finally:
            get_settings.cache_clear()


def _operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (method.upper(), path, op)
        for path, item in spec["paths"].items()
        for method, op in item.items()
        if method in HTTP_METHODS
    ]


def _op_id(method: str, path: str) -> str:
    return f"{method} {path}"


def _schema_ref_name(schema: dict[str, Any]) -> str | None:
    ref = schema.get("$ref")
    return ref.rsplit("/", 1)[1] if isinstance(ref, str) else None


def _deref(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Follow `$ref`, and unwrap `anyOf/oneOf [X, null]` and single-element `allOf`."""
    while True:
        name = _schema_ref_name(schema)
        if name is not None:
            schema = spec["components"]["schemas"][name]
            continue
        variants = schema.get("anyOf") or schema.get("oneOf")
        if variants:
            non_null = [v for v in variants if v.get("type") != "null"]
            if len(non_null) == 1:
                schema = non_null[0]
                continue
        all_of = schema.get("allOf")
        if isinstance(all_of, list) and len(all_of) == 1:
            schema = all_of[0]
            continue
        return schema


def _is_nullable(schema: dict[str, Any]) -> bool:
    variants = schema.get("anyOf") or schema.get("oneOf") or []
    if any(v.get("type") == "null" for v in variants):
        return True
    kind = schema.get("type")
    return kind == "null" or (isinstance(kind, list) and "null" in kind)


def _body_schema(spec: dict[str, Any], method: str, path: str, where: str) -> dict[str, Any]:
    """`where` is "request" or a response status such as "200"."""
    op = spec["paths"][path][method.lower()]
    if where == "request":
        content = op["requestBody"]["content"]
    else:
        content = op["responses"][where]["content"]
    return content["application/json"]["schema"]


def _locate(
    spec: dict[str, Any], method: str, path: str, where: str, pointer: str = ""
) -> dict[str, Any]:
    """Resolved object schema at `pointer` ("items[]", "event", "user"...) of a body."""
    schema = _deref(spec, _body_schema(spec, method, path, where))
    for part in [p for p in pointer.split(".") if p]:
        if part.endswith("[]"):
            schema = _deref(spec, schema["properties"][part[:-2]])
            schema = _deref(spec, schema["items"])
        else:
            schema = _deref(spec, schema["properties"][part])
    return schema


def _property_keys(node: Any, where: str) -> Iterator[tuple[str, str]]:
    """Every `properties` key in a schema tree, with a readable location."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict):
            for key, sub in props.items():
                yield f"{where}.{key}", key
                yield from _property_keys(sub, f"{where}.{key}")
        for key in ("items", "additionalProperties", "not", "contains"):
            if isinstance(node.get(key), dict):
                yield from _property_keys(node[key], f"{where}[{key}]")
        for key in ("anyOf", "allOf", "oneOf", "prefixItems"):
            for index, sub in enumerate(node.get(key) or []):
                yield from _property_keys(sub, f"{where}[{key}{index}]")
        for key in ("$defs", "definitions", "patternProperties"):
            for name, sub in (node.get(key) or {}).items():
                yield from _property_keys(sub, f"{where}[{key}.{name}]")


def _snake_keys(value: Any, where: str = "$") -> list[str]:
    """Runtime JSON: every object key that is not camelCase."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, sub in value.items():
            if not CAMEL_RE.fullmatch(str(key)):
                found.append(f"{where}.{key}")
            found.extend(_snake_keys(sub, f"{where}.{key}"))
    elif isinstance(value, list):
        for index, sub in enumerate(value):
            found.extend(_snake_keys(sub, f"{where}[{index}]"))
    return found


def _fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


_SPEC_OPS = _operations(_collected_openapi())
_SECURED_OPS = [(m, p) for m, p, op in _SPEC_OPS if op.get("security")]
# D8: the comment list takes an optional token (`isMine`), so a missing one is not a 401.
D8_PUBLIC = frozenset({("GET", _loose("/api/companions/{postId}/comments"))})
_PROTECTED_OPS = [(m, p) for m, p in _SECURED_OPS if (m, _loose(p)) not in SPEC_PUBLIC | D8_PUBLIC]
_SCHEMA_NAMES = sorted(_collected_openapi()["components"]["schemas"])


# ==========================================================================================
# Fake Supabase client (only the supabase-py chains used by app/services and app/api)
# ==========================================================================================


class _Result:
    def __init__(self, data: Any, count: int | None = None) -> None:
        self.data = data
        self.count = count


# Column defaults from supabase/migrations/0001_initial_schema.sql that the services rely on.
_NOW_COLUMNS: dict[str, tuple[str, ...]] = {
    "users": ("created_at", "updated_at"),
    "companion_posts": ("created_at", "updated_at"),
    "companion_members": ("joined_at",),
    "companion_requests": ("created_at",),
    "participations": ("created_at",),
    "mission_submissions": ("submitted_at",),
    "badges": ("acquired_at",),
    "experience_cards": ("created_at", "updated_at"),
}
_STATIC_DEFAULTS: dict[str, dict[str, Any]] = {
    "users": {"provider": "demo", "bio": "", "language": "ja", "picture_url": None},
    "companion_requests": {"status": "PENDING", "decided_at": None},
    "participations": {"status": "joined", "verified_at": None},
}


def _column_defaults(table: str) -> dict[str, Any]:
    now = utcnow().isoformat()
    return {
        **{column: now for column in _NOW_COLUMNS.get(table, ())},
        **_STATIC_DEFAULTS.get(table, {}),
    }


def _comparable(value: Any) -> Any:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return value
        return parsed.timestamp() if parsed.tzinfo else value
    if isinstance(value, datetime):
        return value.timestamp()
    return value


def _compare(row_value: Any, value: Any, op: Callable[[Any, Any], bool]) -> bool:
    if row_value is None:
        return False
    left, right = _comparable(row_value), _comparable(value)
    try:
        return op(left, right)
    except TypeError:
        return op(str(row_value), str(value))


class _Query:
    def __init__(self, db: "_FakeSupabase", table: str) -> None:
        self._db = db
        self._table = table
        self._op = "select"
        self._payload: Any = None
        self._filters: list[Callable[[dict[str, Any]], bool]] = []
        self._negate_next = False
        self._count: str | None = None
        self._range: tuple[int, int] | None = None
        self._limit: int | None = None

    # --- operations -----------------------------------------------------------------
    def select(self, _columns: str = "*", count: str | None = None) -> "_Query":
        self._count = count
        return self

    def insert(self, payload: Any) -> "_Query":
        self._op, self._payload = "insert", payload
        return self

    def update(self, payload: dict[str, Any]) -> "_Query":
        self._op, self._payload = "update", payload
        return self

    def delete(self) -> "_Query":
        self._op = "delete"
        return self

    # --- filters --------------------------------------------------------------------
    def _add(self, predicate: Callable[[dict[str, Any]], bool]) -> "_Query":
        if self._negate_next:
            self._negate_next = False
            self._filters.append(lambda row: not predicate(row))
        else:
            self._filters.append(predicate)
        return self

    @property
    def not_(self) -> "_Query":
        self._negate_next = True
        return self

    def eq(self, column: str, value: Any) -> "_Query":
        return self._add(lambda row: row.get(column) == value)

    def in_(self, column: str, values: Any) -> "_Query":
        allowed = list(values)
        return self._add(lambda row: row.get(column) in allowed)

    def is_(self, column: str, value: Any) -> "_Query":
        target = None if value in (None, "null") else value
        return self._add(lambda row: row.get(column) is target)

    def gt(self, column: str, value: Any) -> "_Query":
        return self._add(lambda row: _compare(row.get(column), value, lambda a, b: a > b))

    def gte(self, column: str, value: Any) -> "_Query":
        return self._add(lambda row: _compare(row.get(column), value, lambda a, b: a >= b))

    def lt(self, column: str, value: Any) -> "_Query":
        return self._add(lambda row: _compare(row.get(column), value, lambda a, b: a < b))

    def lte(self, column: str, value: Any) -> "_Query":
        return self._add(lambda row: _compare(row.get(column), value, lambda a, b: a <= b))

    def or_(self, _expression: str) -> "_Query":
        return self  # keyword search is D2's concern; not modelled here

    def order(self, *_args: Any, **_kwargs: Any) -> "_Query":
        return self

    def range(self, start: int, end: int) -> "_Query":
        self._range = (start, end)
        return self

    def limit(self, size: int) -> "_Query":
        self._limit = size
        return self

    # --- execution ------------------------------------------------------------------
    def execute(self) -> _Result:
        rows = self._db.tables.setdefault(self._table, [])
        self._db.calls.append((self._table, self._op))
        if self._op == "insert":
            payload = self._payload if isinstance(self._payload, list) else [self._payload]
            created = []
            for item in payload:
                row = {"id": self._db.next_id(self._table), **_column_defaults(self._table), **item}
                rows.append(row)
                created.append(dict(row))
            return _Result(created)
        matched = [row for row in rows if all(f(row) for f in self._filters)]
        if self._op == "update":
            for row in matched:
                row.update(self._payload)
            return _Result([dict(row) for row in matched])
        if self._op == "delete":
            self._db.tables[self._table] = [row for row in rows if row not in matched]
            return _Result([dict(row) for row in matched])
        total = len(matched)
        if self._range is not None:
            matched = matched[self._range[0] : self._range[1] + 1]
        if self._limit is not None:
            matched = matched[: self._limit]
        return _Result([dict(row) for row in matched], total if self._count else None)


class _Rpc:
    def __init__(self, db: "_FakeSupabase", name: str, params: dict[str, Any]) -> None:
        self._db, self._name, self._params = db, name, params

    def execute(self) -> _Result:
        self._db.rpc_calls.append((self._name, dict(self._params)))
        handler = self._db.rpc_handlers.get(self._name)
        if handler is None:
            raise APIError({"message": "d6 fake: no RPC handler", "code": "P0001"})
        return _Result(handler(self._params))


class _Bucket:
    def __init__(self, db: "_FakeSupabase", name: str) -> None:
        self._db, self._name = db, name

    def upload(self, path: str, data: bytes, options: dict[str, str]) -> dict[str, str]:
        self._db.uploads.append({"bucket": self._name, "path": path, "size": len(data), **options})
        return {"Key": path}

    def get_public_url(self, path: str, _options: Any = None) -> str:
        return f"{FAKE_SUPABASE_URL}/storage/v1/object/public/{self._name}/{path}"


class _Storage:
    def __init__(self, db: "_FakeSupabase") -> None:
        self._db = db

    def from_(self, name: str) -> _Bucket:
        return _Bucket(self._db, name)


class _FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.calls: list[tuple[str, str]] = []
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []
        self.rpc_handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self.uploads: list[dict[str, Any]] = []
        self.storage = _Storage(self)
        self._ids: dict[str, int] = {}

    def next_id(self, table: str) -> int:
        existing = [int(row["id"]) for row in self.tables.get(table, []) if "id" in row]
        self._ids[table] = max([self._ids.get(table, 0), *existing]) + 1
        return self._ids[table]

    def table(self, name: str) -> _Query:
        return _Query(self, name)

    def rpc(self, name: str, params: dict[str, Any]) -> _Rpc:
        return _Rpc(self, name, params)


def _utc_iso(dt: datetime) -> str:
    return dt.isoformat()


def _event_row(event_id: int, **overrides: Any) -> dict[str, Any]:
    now = utcnow().replace(microsecond=0)
    row = {
        "id": event_id,
        "title": f"행사 {event_id}",
        "title_ja": f"イベント{event_id}",
        "category": "festival",
        "area": "mapo-seodaemun",
        "start_date": _utc_iso(now - timedelta(days=1)),
        "end_date": _utc_iso(now + timedelta(days=8)),
        "venue_name": "KOREC 신촌",
        "venue_name_ja": "KOREC新村",
        "lat": 37.5582,
        "lng": 126.9370,
        "image_url": None,
        "is_free": True,
        "address": "서울 서대문구",
        "address_ja": "西大門区",
        "hours": None,
        "hours_ja": None,
        "fee": None,
        "fee_ja": None,
        "reservation_required": False,
        "how_to_join": None,
        "how_to_join_ja": None,
        "description": "데모 행사",
        "description_ja": "デモイベント",
        "verification_radius": 500,
    }
    row.update(overrides)
    return row


@pytest.fixture
def d6_db() -> _FakeSupabase:
    return _FakeSupabase()


@pytest.fixture
def d6_client(d6_env: Callable[[str, str], None], d6_db: _FakeSupabase) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_supabase] = lambda: d6_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def assert_error(
    response: httpx.Response,
    status: int,
    code: str | None = None,
    field: str | None = None,
) -> dict[str, Any]:
    """The `{code, message, field?, detail?}` envelope (SPEC §1, INV-3)."""
    assert response.status_code == status, response.text
    body = response.json()
    assert isinstance(body, dict) and set(body) <= ERROR_KEYS, body
    assert isinstance(body.get("code"), str) and ERROR_CODE_RE.fullmatch(body["code"]), body
    assert isinstance(body.get("message"), str), body
    if code is not None:
        assert body["code"] == code, body
    if field is not None:
        assert body.get("field") == field, body
    return body


# ==========================================================================================
# Frontend sources (read-only)
# ==========================================================================================

FRONTEND_REPO = Path(os.environ.get("D6_FRONTEND_REPO", "/home/pj/dev/Frontend"))
FE_S01 = "origin/feat/s01-login"
FE_S03 = "origin/feat/s03-search-and-filter"
FE_S05 = "origin/feat/s05-event-detail"
FE_S08 = "origin/feat/s08-request-and-matching"
FE_C4 = "origin/feat/c4-api-client-and-mock"
FE_EVENT_TS = "src/shared/types/event.ts"
FE_AUTH_TS = "src/shared/types/auth.ts"
FE_COMPANION_TS = "src/shared/types/companion.ts"
FE_API_TS = "src/shared/types/api.ts"
FE_EVENTS_API = "src/features/events/api.ts"


@cache
def _fe_source(branch: str, path: str) -> str | None:
    if shutil.which("git") is None or not FRONTEND_REPO.exists():
        return None
    result = subprocess.run(
        ["git", "-C", str(FRONTEND_REPO), "show", f"{branch}:{path}"],
        capture_output=True,
        check=False,
    )
    return result.stdout.decode("utf-8") if result.returncode == 0 else None


def _require_fe(branch: str, path: str) -> str:
    source = _fe_source(branch, path)
    if source is None:
        pytest.skip(f"Frontend {branch}:{path} is not available (repo or branch absent)")
    return source


@dataclass(frozen=True)
class TsField:
    name: str
    optional: bool
    type: str

    @property
    def nullable(self) -> bool:
        return re.search(r"(^|\|)\s*null\s*($|\|)", self.type) is not None


_TS_INTERFACE_RE = re.compile(
    r"export interface (\w+)(?:\s+extends\s+([\w\s,<>']+?))?\s*\{(.*?)\n\}", re.S
)
_TS_FIELD_RE = re.compile(r"^(\w+)(\?)?:\s*(.+?);?$")
_TS_UNION_RE = re.compile(r"^export type (\w+)\s*=\s*(.+)$", re.M)
_TS_LITERALS_RE = re.compile(r"^\s*'[^']*'(\s*\|\s*'[^']*')*\s*$")


def _ts_interfaces(source: str) -> dict[str, dict[str, TsField]]:
    """`export interface` declarations of one file, `extends` resolved within the file."""
    raw: dict[str, tuple[list[str], dict[str, TsField]]] = {}
    for name, extends, body in _TS_INTERFACE_RE.findall(source):
        body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
        fields: dict[str, TsField] = {}
        for line in body.splitlines():
            text = line.split("//", 1)[0].strip()
            match = _TS_FIELD_RE.match(text)
            if match:
                fields[match[1]] = TsField(match[1], bool(match[2]), match[3].strip())
        bases = [b.strip() for b in (extends or "").split(",") if b.strip()]
        raw[name] = (bases, fields)

    def resolve(name: str) -> dict[str, TsField]:
        bases, own = raw[name]
        merged: dict[str, TsField] = {}
        for base in bases:
            merged.update(resolve(base))
        merged.update(own)
        return merged

    return {name: resolve(name) for name in raw}


def _ts_literals(type_text: str) -> frozenset[str]:
    """`'a' | 'b'` -> {"a", "b"}; anything else is not a pure string-literal union."""
    text = re.sub(r"\|\s*null\b", "", type_text).strip()
    assert _TS_LITERALS_RE.fullmatch(text), f"not a string-literal union: {type_text}"
    return frozenset(re.findall(r"'([^']*)'", text))


def _ts_union(source: str, name: str) -> frozenset[str]:
    for found, rhs in _TS_UNION_RE.findall(source):
        if found == name:
            return _ts_literals(rhs)
    raise AssertionError(f"type {name} not found in the Frontend source")


def _fe_interface(branch: str, path: str, name: str) -> dict[str, TsField]:
    interfaces = _ts_interfaces(_require_fe(branch, path))
    assert interfaces.get(name), f"{name} not found or has no fields in {branch}:{path}"
    return interfaces[name]


# ==========================================================================================
# 1. Route inventory (INV-3, INV-4)
# ==========================================================================================

# FastAPI's own documentation routes. `/docs/oauth2-redirect` is FastAPI's default
# `swagger_ui_oauth2_redirect_url`, which does not follow `docs_url`.
DOC_ROUTES = frozenset({"/api/openapi.json", "/api/docs", "/api/redoc", "/docs/oauth2-redirect"})
STATIC_MOUNTS = frozenset({"/static", "/api/static"})


def _api_routes(routes: list[Any]) -> Iterator[APIRoute]:
    """Every APIRoute, also inside routers that newer FastAPI keeps as `_IncludedRouter`."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _api_routes(inner.routes)


@pytest.mark.parametrize("path", sorted(_collected_openapi()["paths"]))
def test_openapi_path_is_under_api_prefix(path: str) -> None:
    assert path.startswith(PREFIX + "/")


def test_every_api_route_is_documented_in_openapi(d6_env: Any, d6_openapi: dict) -> None:
    """With every APIRoute in the schema, the prefix check above covers all of them."""
    app = create_app()
    hidden = [route.path for route in _api_routes(app.routes) if not route.include_in_schema]
    pairs = sum(len(route.methods) for route in _api_routes(app.routes))
    assert (hidden, pairs) == ([], len(_operations(d6_openapi)))


def test_top_level_non_api_routes_are_only_docs_and_static(d6_env: Any) -> None:
    app = create_app()
    stray = [
        getattr(route, "path", repr(route))
        for route in app.routes
        if not (isinstance(route, Mount) and route.path in STATIC_MOUNTS)
        and not (isinstance(route, Route) and route.path in DOC_ROUTES)
        and not isinstance(route, APIRoute)
        and getattr(route, "original_router", None) is None
    ]
    assert stray == []


@pytest.mark.parametrize("static_path", sorted(STATIC_MOUNTS))
def test_badge_images_are_served_under_both_static_mounts(
    d6_client: TestClient, static_path: str
) -> None:
    response = d6_client.get(f"{static_path}/badges/badge-participation.svg")
    assert (response.status_code, response.headers["content-type"].split(";")[0]) == (
        200,
        "image/svg+xml",
    )


def _badge_paths_in_migrations() -> list[str]:
    sql = "\n".join(
        path.read_text("utf-8") for path in sorted((ROOT / "supabase" / "migrations").glob("*.sql"))
    )
    return sorted(set(re.findall(r"/static/badges/[A-Za-z0-9._-]+", sql)))


@pytest.mark.parametrize("badge_path", _badge_paths_in_migrations() or ["<none found>"])
def test_badge_image_stored_by_rpc_is_served(d6_client: TestClient, badge_path: str) -> None:
    """`badges.badge_image` comes from the RPC SQL; the file must exist under both mounts."""
    statuses = [d6_client.get(prefix + badge_path).status_code for prefix in ("", PREFIX)]
    assert statuses == [200, 200]


@pytest.mark.parametrize("badge_path", _badge_paths_in_migrations() or ["<none found>"])
def test_badge_image_returned_by_api_loads_through_the_api_proxy(
    d6_client: TestClient, badge_path: str
) -> None:
    """The frontend host proxies only `/api/*`, so the serialized badgeImage must live there."""
    row = {
        "id": 1,
        "event_id": 1,
        "badge_type": "participation",
        "badge_name": "b",
        "badge_name_ja": "b",
        "badge_image": badge_path,
        "acquired_at": "2026-11-27T01:00:00+00:00",
    }
    wire = Badge.from_row(row).model_dump(by_alias=True)["badgeImage"]
    assert wire == f"{PREFIX}{badge_path}"
    response = d6_client.get(wire)
    assert (response.status_code, response.headers["content-type"].split(";")[0]) == (
        200,
        "image/svg+xml",
    )


@pytest.mark.parametrize(
    ("method", "path"),
    [(m, p) for m, p, _ in SPEC_TIER01],
    ids=[_op_id(m, p) for m, p, _ in SPEC_TIER01],
)
def test_spec_tier01_operation_exists(d6_openapi: dict, method: str, path: str) -> None:
    assert method.lower() in d6_openapi["paths"].get(path, {}), f"{method} {path} missing"


def test_no_operation_outside_spec(d6_openapi: dict) -> None:
    known = {(m, _loose(p)) for m, p, _ in SPEC_TIER01 + SPEC_TIER2} | {
        (m, _loose(p)) for m, p in BACKEND_EXTRAS | D8_COMPANION_EXTRAS | D13_FAVORITE_EXTRAS
    }
    extra = sorted(
        _op_id(m, p) for m, p, _ in _operations(d6_openapi) if (m, _loose(p)) not in known
    )
    assert extra == []


@pytest.mark.parametrize(
    ("method", "path"),
    sorted(D8_COMPANION_EXTRAS),
    ids=[_op_id(m, p) for m, p in sorted(D8_COMPANION_EXTRAS)],
)
def test_d8_companion_operation_exists(d6_openapi: dict, method: str, path: str) -> None:
    assert method.lower() in d6_openapi["paths"].get(path, {}), f"{method} {path} missing"


@pytest.mark.parametrize(
    ("method", "path"),
    sorted(D13_FAVORITE_EXTRAS),
    ids=[_op_id(m, p) for m, p in sorted(D13_FAVORITE_EXTRAS)],
)
def test_d13_favorite_operation_exists_and_needs_a_user(
    d6_openapi: dict, method: str, path: str
) -> None:
    operation = d6_openapi["paths"].get(path, {}).get(method.lower())
    assert operation is not None, f"{method} {path} missing"
    assert operation.get("security"), f"{method} {path} must require a token"


def test_operation_ids_are_unique(d6_openapi: dict) -> None:
    ids = [op.get("operationId") for _, _, op in _operations(d6_openapi)]
    assert sorted({i for i in ids if ids.count(i) > 1 or i is None}, key=str) == []


# The one allowed use of the word: the My Page count the frontend reads as
# `recruitmentCount` (owner decision 2026-11-28), under its wire name and its Python field
# name. INV-4 forbids the old `/recruitments` API, and a response field is not that API.
# Only the whole identifier is exempt (any letter case, because the OpenAPI title of the
# field is `Recruitmentcount`): not a longer name that contains it, and not the name as a
# path segment or with a hyphenated suffix.
_ALLOWED_RECRUIT_NAME_RE = re.compile(
    r"(?<![\w/-])(?:recruitmentcount|recruitment_count)(?![\w/-])"
)


def _mentions_recruit(text: str) -> bool:
    """True when `text` uses the word anywhere except as one of the two allowed names."""
    return "recruit" in _ALLOWED_RECRUIT_NAME_RE.sub("", text.lower())


def test_openapi_has_no_recruitment_anything(d6_openapi: dict) -> None:
    assert not _mentions_recruit(json.dumps(d6_openapi))


def test_app_source_has_no_recruitment_path() -> None:
    hits = [
        f"{path.relative_to(ROOT)}:{lineno}"
        for path in sorted((ROOT / "app").rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1
        )
        if _mentions_recruit(line)
    ]
    assert hits == []


@pytest.mark.parametrize(
    "text",
    [
        '"/api/recruitments"',
        '"/api/events/{eventId}/recruitments/{id}"',
        "recruitment",
        "Recruitment",
        "class RecruitmentPost(CamelModel):",
        "recruiter_id: int",
        '"recruitmentId"',
        "recruitment_counts: int",
        '"recruitmentCountTotal"',
        "my_recruitment_count = 0",
        '"myRecruitmentCount"',
        "recruitment_count: int  # recruitment posts",
        "recruitment_count-posts",
        "recruitmentcounté",
        '"/api/recruitment_count"',
        '"/recruitmentCount/{id}"',
        '@router.get("/recruitment_count")',
        '@router.get("/me/recruitmentCount/")',
    ],
)
def test_recruit_check_still_flags_every_other_use_of_the_word(text: str) -> None:
    """The exemption is the two count names and nothing wider."""
    assert _mentions_recruit(text)


@pytest.mark.parametrize(
    "text",
    [
        '"recruitmentCount": {"title": "Recruitmentcount", "type": "integer"}',
        "    recruitment_count: int",
        "        recruitment_count=_count(",
    ],
)
def test_recruit_check_allows_only_the_two_count_names(text: str) -> None:
    assert not _mentions_recruit(text)


def test_openapi_recruit_check_fails_on_a_recruitments_path(d6_openapi: dict) -> None:
    """With the count field present, a `/recruitments` route is still caught."""
    paths = {**d6_openapi["paths"], "/api/events/{eventId}/recruitments": {}}
    assert _mentions_recruit(json.dumps({**d6_openapi, "paths": paths}))


def test_recruit_exemption_in_app_source_is_the_summary_count_only() -> None:
    """Every line of app/ that has the word at all, pinned: the `MySummary` field and the
    one place that fills it. A new use, even of an exempt name, has to be added here."""
    lines = sorted(
        (str(path.relative_to(ROOT)), line.strip())
        for path in (ROOT / "app").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if "recruit" in line.lower()
    )
    assert lines == [
        ("app/api/routes/rewards.py", "recruitment_count=_count("),
        ("app/schemas/reward.py", "recruitment_count: int"),
    ]


def test_recruit_exemption_is_used_by_one_field_only(d6_openapi: dict) -> None:
    """The word appears in the OpenAPI document only as the `MySummary` count."""
    document = json.dumps(d6_openapi)
    summary = json.dumps(d6_openapi["components"]["schemas"]["MySummary"])
    assert document.lower().count("recruit") == summary.lower().count("recruit") > 0


# ==========================================================================================
# 2. camelCase (INV-3)
# ==========================================================================================


@pytest.mark.parametrize("schema_name", _SCHEMA_NAMES)
def test_component_schema_property_keys_are_camel_case(d6_openapi: dict, schema_name: str) -> None:
    """Schema names may carry `_` (FastAPI's generic/module names); property keys may not.

    FastAPI's `HTTPValidationError`/`ValidationError` are not excluded: their keys
    (`detail`, `loc`, `msg`, `type`, `input`, `ctx`) already pass.
    """
    schema = d6_openapi["components"]["schemas"][schema_name]
    bad = [where for where, key in _property_keys(schema, schema_name) if not CAMEL_RE.match(key)]
    assert bad == []


@pytest.mark.parametrize(
    ("method", "path"),
    [(m, p) for m, p, _ in _SPEC_OPS],
    ids=[_op_id(m, p) for m, p, _ in _SPEC_OPS],
)
def test_operation_parameters_and_inline_bodies_are_camel_case(
    d6_openapi: dict, method: str, path: str
) -> None:
    op = d6_openapi["paths"][path][method.lower()]
    names = [f"{p['in']}:{p['name']}" for p in op.get("parameters", [])]
    bad = [n for n in names if not CAMEL_RE.match(n.split(":", 1)[1])]
    for kind, body in [("request", op.get("requestBody", {}))] + [
        (status, resp) for status, resp in op.get("responses", {}).items()
    ]:
        for media, content in (body.get("content") or {}).items():
            for where, key in _property_keys(content.get("schema", {}), f"{kind}:{media}"):
                if not CAMEL_RE.match(key):
                    bad.append(where)
    assert bad == []


def test_demo_login_runtime_json_is_login_response(d6_client: TestClient) -> None:
    response = d6_client.post("/api/auth/demo-login")
    body = response.json()
    shape = (
        response.status_code,
        sorted(body),
        sorted(body.get("user", {})),
        str(body.get("expiresAt", "")).endswith("+09:00"),
    )
    assert shape == (
        201,
        ["accessToken", "expiresAt", "user"],
        ["avatarEmoji", "displayName", "id", "pictureUrl"],
        True,
    )


def test_demo_login_runtime_json_has_no_snake_case(d6_client: TestClient) -> None:
    assert _snake_keys(d6_client.post("/api/auth/demo-login").json()) == []


# SPEC §3.1 example item keys.
SPEC_EVENT_LIST_ITEM_KEYS = frozenset(
    {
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
        "distance",
    }
)
# Keys added after the SPEC examples (FIX3 part C): where an event comes from.
ADDED_EVENT_SUMMARY_KEYS = frozenset({"source", "rawCategory"})
ADDED_EVENT_DETAIL_KEYS = ADDED_EVENT_SUMMARY_KEYS | {"officialUrl", "organizer"}
# D13: the caller's heart, on the list item and the detail only (not on EventSummary).
ADDED_EVENT_FAVORITE_KEYS = frozenset({"isFavorite"})
# D16: the organizer on the list item too, and its Japanese form on both.
ADDED_EVENT_ORGANIZER_KEYS = frozenset({"organizer", "organizerJa"})
# SPEC §3.3 example keys.
SPEC_EVENT_DETAIL_KEYS = (SPEC_EVENT_LIST_ITEM_KEYS - {"distance"}) | {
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


@pytest.fixture
def d6_events(d6_db: _FakeSupabase) -> _FakeSupabase:
    d6_db.tables["events"] = [
        _event_row(1),
        _event_row(2, category="exhibition", area="jongno-jung"),
    ]
    d6_db.tables["missions"] = [
        {"id": 1, "event_id": 1, "is_published": True, "required": True},
        {"id": 2, "event_id": 1, "is_published": True, "required": True},
    ]
    return d6_db


def test_event_list_runtime_envelope(d6_client: TestClient, d6_events: _FakeSupabase) -> None:
    body = d6_client.get("/api/events").json()
    assert (sorted(body), body["page"], body["size"], body["total"], len(body["items"])) == (
        ["items", "page", "size", "total"],
        1,
        20,
        2,
        2,
    )


def test_event_list_runtime_item_keys_match_spec(
    d6_client: TestClient, d6_events: _FakeSupabase
) -> None:
    items = d6_client.get("/api/events?lat=37.5582&lng=126.9370").json()["items"]
    expected = set(
        SPEC_EVENT_LIST_ITEM_KEYS
        | ADDED_EVENT_SUMMARY_KEYS
        | ADDED_EVENT_FAVORITE_KEYS
        | ADDED_EVENT_ORGANIZER_KEYS
    )
    assert [set(item) for item in items] == [expected] * 2


def test_event_list_runtime_json_has_no_snake_case_and_kst(
    d6_client: TestClient, d6_events: _FakeSupabase
) -> None:
    body = d6_client.get("/api/events").json()
    times = [item[key] for item in body["items"] for key in ("startDate", "endDate")]
    assert (_snake_keys(body), all(t.endswith("+09:00") for t in times)) == ([], True)


def test_event_detail_runtime_keys_match_spec(
    d6_client: TestClient, d6_events: _FakeSupabase
) -> None:
    body = d6_client.get("/api/events/1").json()
    assert (set(body), _snake_keys(body), body["missionCount"]) == (
        set(
            SPEC_EVENT_DETAIL_KEYS
            | ADDED_EVENT_DETAIL_KEYS
            | ADDED_EVENT_FAVORITE_KEYS
            | ADDED_EVENT_ORGANIZER_KEYS
        ),
        [],
        2,
    )


def test_event_map_runtime_json_has_no_snake_case(
    d6_client: TestClient, d6_events: _FakeSupabase
) -> None:
    body = d6_client.get("/api/events/map").json()
    assert (sorted(body), len(body["items"]), _snake_keys(body)) == (["items"], 2, [])


_ISO_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def _non_kst_times(value: Any, where: str = "$") -> list[str]:
    """Runtime JSON: every ISO-8601 date-time string that is not `+09:00` (SPEC §1)."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, sub in value.items():
            found.extend(_non_kst_times(sub, f"{where}.{key}"))
    elif isinstance(value, list):
        for index, sub in enumerate(value):
            found.extend(_non_kst_times(sub, f"{where}[{index}]"))
    elif isinstance(value, str) and _ISO_DATETIME_RE.match(value) and not value.endswith("+09:00"):
        found.append(where)
    return found


def _mission_row(mission_id: int, event_id: int = 1) -> dict[str, Any]:
    return {
        "id": mission_id,
        "event_id": event_id,
        "title": f"미션 {mission_id}",
        "title_ja": f"ミッション{mission_id}",
        "description": "",
        "description_ja": None,
        "difficulty": "easy",
        "verification_method": "text",
        "required": True,
        "is_published": True,
        "sort_order": mission_id,
    }


@pytest.fixture
def d6_world(
    d6_client: TestClient, d6_db: _FakeSupabase, d6_bearer: Callable[[int], dict[str, str]]
) -> dict[str, int]:
    """Built through the API as the frontend would: user 1 posts a companion ticket on
    event 1 and joins the event, user 2 asks to join the ticket."""
    d6_db.tables["events"] = [_event_row(1)]
    d6_db.tables["missions"] = [_mission_row(1), _mission_row(2)]
    d6_db.tables["users"] = [
        {
            "id": user,
            "display_name": f"ユーザー{user}",
            "picture_url": None,
            "bio": "",
            "language": "ja",
            # NOT NULL in the schema (0001); `GET /me` returns both.
            "provider": "demo",
            "created_at": utcnow().isoformat(),
        }
        for user in (1, 2, 3)
    ]
    meet_at = (utcnow() + timedelta(days=2)).astimezone(KST).isoformat(timespec="seconds")
    post = d6_client.post(
        "/api/events/1/companions",
        headers=d6_bearer(1),
        json={"meetAt": meet_at, "capacity": 3, "intro": "一緒に回りましょう"},
    )
    assert post.status_code == 201, post.text
    post_id = int(post.json()["id"])
    joined = d6_client.post(f"/api/companions/{post_id}/requests", headers=d6_bearer(2))
    assert joined.status_code == 201, joined.text
    participation = d6_client.post("/api/events/1/participation", headers=d6_bearer(1))
    assert participation.status_code == 201, participation.text
    return {"postId": post_id}


# (id, user or None for anonymous, path template)
RUNTIME_READS: list[tuple[str, int | None, str]] = [
    ("companion-list", None, "/api/events/1/companions"),
    ("companion-detail-author", 1, "/api/companions/{postId}"),
    ("companion-detail-requester", 2, "/api/companions/{postId}"),
    ("participation", 1, "/api/events/1/participation"),
    ("missions", 1, "/api/events/1/missions"),
    ("me", 1, "/api/me"),
    ("me-summary", 1, "/api/me/summary"),
    ("me-companions", 1, "/api/me/companions"),
    ("me-participations", 1, "/api/me/participations"),
    ("me-badges", 1, "/api/me/badges"),
    ("me-experience-cards", 1, "/api/me/experience-cards"),
]


def _read(
    client: TestClient,
    bearer: Callable[[int], dict[str, str]],
    world: dict[str, int],
    user: int | None,
    template: str,
) -> httpx.Response:
    headers = bearer(user) if user is not None else {}
    return client.get(template.format(**world), headers=headers)


@pytest.mark.parametrize(
    ("user", "template"), [r[1:] for r in RUNTIME_READS], ids=[r[0] for r in RUNTIME_READS]
)
def test_runtime_read_is_200_without_snake_case(
    d6_client: TestClient,
    d6_bearer: Callable[[int], dict[str, str]],
    d6_world: dict[str, int],
    user: int | None,
    template: str,
) -> None:
    response = _read(d6_client, d6_bearer, d6_world, user, template)
    assert (response.status_code, _snake_keys(response.json())) == (200, [])


@pytest.mark.parametrize(
    ("user", "template"), [r[1:] for r in RUNTIME_READS], ids=[r[0] for r in RUNTIME_READS]
)
def test_runtime_read_times_are_kst(
    d6_client: TestClient,
    d6_bearer: Callable[[int], dict[str, str]],
    d6_world: dict[str, int],
    user: int | None,
    template: str,
) -> None:
    body = _read(d6_client, d6_bearer, d6_world, user, template).json()
    assert _non_kst_times(body) == []


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/api/auth/demo-login"), ("GET", "/api/events"), ("GET", "/api/events/1")],
)
def test_runtime_event_and_login_times_are_kst(
    d6_client: TestClient, d6_events: _FakeSupabase, method: str, path: str
) -> None:
    body = d6_client.request(method, path).json()
    assert (_non_kst_times(body), bool(re.search(r"\+09:00", json.dumps(body)))) == ([], True)


def test_audit_helpers_detect_violations() -> None:
    """Guards the sweeps themselves: each helper must flag a known-bad sample."""
    fastapi_default = httpx.Response(400, json={"detail": [{"loc": ["body"], "msg": "x"}]})
    try:
        assert_error(fastapi_default, 400)
        envelope_rejected = False
    except AssertionError:
        envelope_rejected = True
    found = (
        _snake_keys({"items": [{"start_date": "x"}]}),
        _non_kst_times({"a": ["2026-11-27T00:00:00+00:00", "2026-11-27T09:00:00+09:00"]}),
        [k for _, k in _property_keys({"properties": {"ok": {}, "bad_key": {}}}, "s")],
        envelope_rejected,
    )
    assert found == (["$.items[0].start_date"], ["$.a[0]"], ["ok", "bad_key"], True)


# ==========================================================================================
# 3. Error envelope (SPEC §1, INV-3)
# ==========================================================================================


def test_unknown_api_route_is_404_envelope(d6_client: TestClient) -> None:
    assert_error(d6_client.get("/api/does-not-exist"), 404, "NOT_FOUND")


def test_unknown_non_api_route_is_404_envelope(d6_client: TestClient) -> None:
    assert_error(d6_client.get("/no-such-page"), 404, "NOT_FOUND")


def test_missing_static_file_is_404_envelope(d6_client: TestClient) -> None:
    assert_error(d6_client.get("/api/static/badges/no-such-badge.svg"), 404, "NOT_FOUND")


def test_wrong_method_is_405_envelope(d6_client: TestClient) -> None:
    assert_error(d6_client.delete("/api/events"), 405, "METHOD_NOT_ALLOWED")


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ("category=concert", "category"),
        ("area=seoul", "area"),
        ("sort=popular", "sort"),
        ("sort=distance", "lat"),
        ("sort=distance&lat=37.5", "lng"),
        ("dateFrom=2026-02-30", "dateFrom"),
        ("dateFrom=2026/11/30", "dateFrom"),
        ("dateTo=20261130", "dateTo"),
        ("dateFrom=2026-12-05&dateTo=2026-11-26", "dateTo"),
        ("lat=abc&lng=126.9", "lat"),
        ("size=101", "size"),
        ("page=0", "page"),
    ],
)
def test_bad_event_query_is_400_invalid_parameter(
    d6_client: TestClient, d6_events: _FakeSupabase, query: str, field: str
) -> None:
    assert_error(d6_client.get(f"/api/events?{query}"), 400, "INVALID_PARAMETER", field)


@pytest.mark.parametrize("field", ["code", "redirectUri", "codeVerifier", "nonce"])
def test_line_login_missing_field_is_400_with_field(
    d6_env: Callable[[str, str], None], d6_client: TestClient, field: str
) -> None:
    """SPEC §2.2 `400 INVALID_REQUEST`; the FE mock answers the same code."""
    d6_env("LINE_CHANNEL_ID", "d6-test-channel")
    d6_env("LINE_CHANNEL_SECRET", "d6-test-channel-secret-not-real")
    body = {"code": "c", "redirectUri": REDIRECT_URI, "codeVerifier": "v" * 43, "nonce": "n"}
    del body[field]
    assert_error(d6_client.post("/api/auth/line", json=body), 400, "INVALID_REQUEST", field)


@pytest.mark.parametrize(
    ("method", "path", "kwargs", "field"),
    [
        (
            "POST",
            "/api/events/1/companions",
            {"json": {"meetAt": "2030-01-01T18:00:00+09:00", "capacity": 9, "intro": "hi"}},
            "capacity",
        ),
        (
            "POST",
            "/api/participations/1/verify",
            {"json": {"latitude": "x", "longitude": 1}},
            "latitude",
        ),
        ("GET", "/api/companions/abc", {}, "postId"),
        ("GET", "/api/me/badges?type=gold", {}, "type"),
        (
            "POST",
            "/api/missions/1/submissions",
            {"json": {"submissionType": "video"}},
            "submissionType",
        ),
    ],
    ids=["body-capacity", "body-latitude", "path-postId", "query-type", "body-submissionType"],
)
def test_validation_error_is_400_envelope_with_camel_field(
    d6_client: TestClient,
    d6_bearer: Callable[[int], dict[str, str]],
    method: str,
    path: str,
    kwargs: dict[str, Any],
    field: str,
) -> None:
    response = d6_client.request(method, path, headers=d6_bearer(1), **kwargs)
    assert_error(response, 400, "VALIDATION_ERROR", field)


def test_malformed_json_body_is_400_envelope(d6_client: TestClient) -> None:
    response = d6_client.post(
        "/api/auth/demo-login", content=b"{not json", headers={"content-type": "application/json"}
    )
    assert_error(response, 400, "VALIDATION_ERROR")


@pytest.mark.parametrize(
    ("method", "path"), _PROTECTED_OPS, ids=[_op_id(m, p) for m, p in _PROTECTED_OPS]
)
def test_protected_operation_without_token_is_401(
    d6_client: TestClient, method: str, path: str
) -> None:
    """Derived: OpenAPI `security` minus the SPEC 🔓 operations (optional-login routes)."""
    assert_error(d6_client.request(method, _fill(path)), 401, "UNAUTHORIZED")


@pytest.mark.parametrize(
    ("method", "path"), _SECURED_OPS, ids=[_op_id(m, p) for m, p in _SECURED_OPS]
)
def test_secured_operation_with_bad_token_is_401(
    d6_client: TestClient, method: str, path: str
) -> None:
    headers = {"Authorization": "Bearer not-a-valid-token"}
    assert_error(d6_client.request(method, _fill(path), headers=headers), 401, "UNAUTHORIZED")


_PUBLIC_IDS = sorted({(m, p) for m, p, a in SPEC_TIER01 + SPEC_TIER2 if a == "public"})


@pytest.mark.parametrize(
    ("method", "path"), _PUBLIC_IDS, ids=[_op_id(m, p) for m, p in _PUBLIC_IDS]
)
def test_spec_public_operation_without_token_is_not_401(
    d6_client: TestClient, d6_openapi: dict, method: str, path: str
) -> None:
    if method.lower() not in d6_openapi["paths"].get(path, {}):
        pytest.skip(f"{method} {path} is not mounted yet")
    assert d6_client.request(method, _fill(path)).status_code != 401


@pytest.mark.parametrize(
    ("method", "path"),
    [(m, p) for m, p, a in SPEC_TIER01 if a == "user"],
    ids=[_op_id(m, p) for m, p, a in SPEC_TIER01 if a == "user"],
)
def test_spec_protected_operation_declares_bearer_security(
    d6_openapi: dict, method: str, path: str
) -> None:
    assert d6_openapi["paths"][path][method.lower()].get("security") == [{"HTTPBearer": []}]


def _spec_lock(spec_text: str, method: str, path: str) -> str | None:
    """🔒/🔓 on the SPEC line that names the operation, else on the nearest heading above."""
    lines = spec_text.splitlines()
    pattern = re.compile(rf"`{method} {re.escape(path)}[`?]")
    index = next((i for i, line in enumerate(lines) if pattern.search(line)), None)
    if index is None:
        return None
    headings = [line for line in reversed(lines[:index]) if line.startswith("#")]
    for candidate in [lines[index], *headings]:
        if "🔒" in candidate:
            return "user"
        if "🔓" in candidate:
            return "public"
    return None


@pytest.mark.parametrize(
    ("method", "path", "auth"),
    SPEC_TIER01 + SPEC_TIER2,
    ids=[_op_id(m, p) for m, p, _ in SPEC_TIER01 + SPEC_TIER2],
)
def test_hardcoded_auth_table_matches_spec_md(method: str, path: str, auth: str) -> None:
    spec_md = ROOT / "docs" / "SPEC.md"
    if not spec_md.is_file():
        pytest.skip("docs/SPEC.md is a local SDD file and is absent in this checkout")
    assert _spec_lock(spec_md.read_text(encoding="utf-8"), method, path) == auth


def _documents_fastapi_validation_body(op: dict[str, Any]) -> bool:
    for response in op.get("responses", {}).values():
        for content in (response.get("content") or {}).values():
            if _schema_ref_name(content.get("schema", {})) == "HTTPValidationError":
                return True
    return False


@pytest.mark.xfail(
    strict=True,
    reason="D1 defect: OpenAPI documents FastAPI's 422 HTTPValidationError {detail:[...]} on "
    "every operation with input, but app/core/exceptions.py answers validation errors with "
    "400 {code,message,field,detail}; ApiErrorBody is not published at all",
)
def test_openapi_documents_the_error_envelope_actually_sent(d6_openapi: dict) -> None:
    """A 422 itself is legitimate (`422 EVENT_ENDED`, SPEC §4); FastAPI's body is not."""
    stale = sorted(
        _op_id(m, p)
        for m, p, op in _operations(d6_openapi)
        if _documents_fastapi_validation_body(op)
    )
    assert (stale, "ApiErrorBody" in d6_openapi["components"]["schemas"]) == ([], True)


def test_unauthorized_answer_carries_bearer_challenge(d6_client: TestClient) -> None:
    assert d6_client.get("/api/me").headers.get("www-authenticate") == "Bearer"


# SPEC 🔓 operations that still list `HTTPBearer` as required, because `OptionalUser`
# depends on the same `HTTPBearer` scheme as `CurrentUser` (app/core/security.py).
_OPTIONAL_LOGIN_LOCKED = (
    "D1 defect: OptionalUser (app/core/security.py) makes OpenAPI list HTTPBearer as required "
    "on SPEC 🔓 routes; optional auth needs security [{}, {HTTPBearer: []}]"
)
_PUBLIC_TIER01 = [(m, p) for m, p, a in SPEC_TIER01 if a == "public"]
_OPTIONAL_LOGIN_OPS = frozenset(
    {
        ("GET", "/api/events/{eventId}"),
        ("GET", "/api/events/{eventId}/companions"),
        ("GET", "/api/events/{eventId}/missions"),
    }
)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        pytest.param(
            m,
            p,
            id=_op_id(m, p),
            marks=[pytest.mark.xfail(strict=True, reason=_OPTIONAL_LOGIN_LOCKED)]
            if (m, p) in _OPTIONAL_LOGIN_OPS
            else [],
        )
        for m, p in _PUBLIC_TIER01
    ],
)
def test_spec_public_operation_allows_anonymous_in_openapi(
    d6_openapi: dict, method: str, path: str
) -> None:
    security = d6_openapi["paths"][path][method.lower()].get("security")
    assert security is None or {} in security


# ==========================================================================================
# 4. Enums vs SPEC and Frontend (INV-4, DESIGN §1)
# ==========================================================================================


@pytest.mark.parametrize("category", sorted(SPEC_CATEGORIES))
def test_each_spec_category_is_accepted(
    d6_client: TestClient, d6_events: _FakeSupabase, category: str
) -> None:
    assert d6_client.get(f"/api/events?category={category}").status_code == 200


@pytest.mark.parametrize("area", sorted(SPEC_AREAS))
def test_each_spec_area_is_accepted(
    d6_client: TestClient, d6_events: _FakeSupabase, area: str
) -> None:
    assert d6_client.get(f"/api/events?area={area}").status_code == 200


@pytest.mark.parametrize("sort", sorted(SPEC_SORTS))
def test_each_spec_sort_is_accepted(
    d6_client: TestClient, d6_events: _FakeSupabase, sort: str
) -> None:
    assert d6_client.get(f"/api/events?sort={sort}&lat=37.55&lng=126.93").status_code == 200


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("category", "concert"),
        ("category", "Festival"),
        ("category", "festivals"),
        ("category", "sports"),
        ("category", ""),
        ("area", "seoul"),
        ("area", "jongno"),
        ("area", "jongno_jung"),
        ("area", "Gangnam-Songpa"),
        ("area", "mapo"),
        ("sort", "Date"),
        ("sort", "distance-asc"),
        ("sort", "popular"),
    ],
)
def test_neighbour_enum_values_are_rejected(
    d6_client: TestClient, d6_events: _FakeSupabase, name: str, value: str
) -> None:
    response = d6_client.get(f"/api/events?{name}={value}&lat=37.55&lng=126.93")
    assert_error(response, 400, "INVALID_PARAMETER", name)


@pytest.mark.parametrize(
    ("name", "values"),
    [("category", SPEC_CATEGORIES), ("area", SPEC_AREAS), ("sort", SPEC_SORTS)],
)
@pytest.mark.xfail(
    strict=True,
    reason="D2 defect: GET /api/events declares category/area/sort as plain strings "
    "(app/api/routes/events.py), so OpenAPI publishes none of the SPEC §3.1 enums",
)
def test_event_list_query_enum_is_published_in_openapi(
    d6_openapi: dict, name: str, values: frozenset[str]
) -> None:
    params = d6_openapi["paths"]["/api/events"]["get"]["parameters"]
    schema = _deref(d6_openapi, next(p for p in params if p["name"] == name)["schema"])
    assert frozenset(schema.get("enum", [])) == values


def test_backend_enum_constants_equal_spec() -> None:
    assert (frozenset(VALID_CATEGORIES), frozenset(VALID_AREAS), frozenset(SORTS)) == (
        SPEC_CATEGORIES,
        SPEC_AREAS,
        SPEC_SORTS,
    )


@pytest.mark.parametrize(
    ("column", "values"), [("category", SPEC_CATEGORIES), ("area", SPEC_AREAS)]
)
def test_database_check_constraint_equals_spec_enum(column: str, values: frozenset[str]) -> None:
    sql = (ROOT / "supabase" / "migrations" / "0001_initial_schema.sql").read_text("utf-8")
    match = re.search(rf"CHECK \({column} IN \(([^)]*)\)\)", sql)
    assert match and frozenset(re.findall(r"'([^']*)'", match[1])) == values


def test_frontend_category_union_equals_backend() -> None:
    fe = _ts_union(_require_fe(FE_S03, FE_EVENT_TS), "EventCategory")
    assert fe == frozenset(VALID_CATEGORIES) == SPEC_CATEGORIES


def test_frontend_area_union_equals_backend() -> None:
    fe = _ts_union(_require_fe(FE_S03, FE_EVENT_TS), "EventArea")
    assert fe == frozenset(VALID_AREAS) == SPEC_AREAS


def test_frontend_sort_union_equals_backend() -> None:
    params = _ts_interfaces(_require_fe(FE_S03, FE_EVENTS_API))["EventListParams"]
    assert _ts_literals(params["sort"].type) == frozenset(SORTS) == SPEC_SORTS


def test_frontend_event_list_params_are_backend_query_names(d6_openapi: dict) -> None:
    params = _ts_interfaces(_require_fe(FE_S03, FE_EVENTS_API))["EventListParams"]
    backend = {p["name"] for p in d6_openapi["paths"]["/api/events"]["get"]["parameters"]}
    assert sorted(set(params) - backend) == []


def test_frontend_companion_list_filter_equals_backend_query_enum(d6_openapi: dict) -> None:
    fe = _ts_union(_require_fe(FE_S08, FE_COMPANION_TS), "CompanionListFilter")
    params = d6_openapi["paths"]["/api/events/{eventId}/companions"]["get"]["parameters"]
    status = next(p for p in params if p["name"] == "status")
    assert fe == frozenset(_deref(d6_openapi, status["schema"])["enum"])


# ==========================================================================================
# 5. Frontend type parity (field names, required/optional, enums)
# ==========================================================================================

# (id, FE branch, FE file, FE interface, (method, path, where, pointer) in the OpenAPI)
FE_RESPONSE_TYPES: list[tuple[str, str, str, str, tuple[str, str, str, str]]] = [
    (
        "EventSummary",
        FE_S05,
        FE_EVENT_TS,
        "EventSummary",
        ("GET", "/api/events/map", "200", "items[]"),
    ),
    (
        "EventListItem",
        FE_S03,
        FE_EVENT_TS,
        "EventListItem",
        ("GET", "/api/events", "200", "items[]"),
    ),
    (
        "EventListResponse",
        FE_S03,
        FE_EVENT_TS,
        "EventListResponse",
        ("GET", "/api/events", "200", ""),
    ),
    (
        "EventDetail",
        FE_S05,
        FE_EVENT_TS,
        "EventDetail",
        ("GET", "/api/events/{eventId}", "200", ""),
    ),
    ("LoginResponse", FE_S01, FE_AUTH_TS, "LoginResponse", ("POST", "/api/auth/line", "200", "")),
    ("AuthUser", FE_S01, FE_AUTH_TS, "AuthUser", ("POST", "/api/auth/line", "200", "user")),
    (
        "CompanionListResponse",
        FE_S08,
        FE_COMPANION_TS,
        "CompanionListResponse",
        ("GET", "/api/events/{eventId}/companions", "200", ""),
    ),
    (
        "CompanionEventSummary",
        FE_S08,
        FE_COMPANION_TS,
        "EventSummary",
        ("GET", "/api/events/{eventId}/companions", "200", "event"),
    ),
    (
        "CompanionPostSummary",
        FE_S08,
        FE_COMPANION_TS,
        "CompanionPostSummary",
        ("GET", "/api/events/{eventId}/companions", "200", "items[]"),
    ),
    (
        "CompanionPostDetail",
        FE_S08,
        FE_COMPANION_TS,
        "CompanionPostDetail",
        ("GET", "/api/companions/{postId}", "200", ""),
    ),
    (
        "CompanionMember",
        FE_S08,
        FE_COMPANION_TS,
        "CompanionMember",
        ("GET", "/api/companions/{postId}", "200", "members[]"),
    ),
    (
        "CompanionRequest",
        FE_S08,
        FE_COMPANION_TS,
        "CompanionRequest",
        ("GET", "/api/companions/{postId}", "200", "requests[]"),
    ),
    (
        "UserSummary",
        FE_S08,
        FE_COMPANION_TS,
        "UserSummary",
        ("GET", "/api/companions/{postId}", "200", "author"),
    ),
]
FE_REQUEST_TYPES: list[tuple[str, str, str, str, tuple[str, str, str, str]]] = [
    (
        "LineLoginRequest",
        FE_S01,
        FE_AUTH_TS,
        "LineLoginRequest",
        ("POST", "/api/auth/line", "request", ""),
    ),
    (
        "CreateCompanionBody",
        FE_S08,
        FE_COMPANION_TS,
        "CreateCompanionBody",
        ("POST", "/api/events/{eventId}/companions", "request", ""),
    ),
]

# FE says non-null, backend may send null, and SPEC sides with the backend: events
# without valid coordinates are stored with NULL lat/lng (INV-5) and only the map
# leaves them out (SPEC §3.2). This is a Frontend type gap to relay, not a backend defect.
SPEC_NULLABLE_OVERRIDES = frozenset(
    {
        ("EventSummary", "lat"),
        ("EventSummary", "lng"),
        ("EventListItem", "lat"),
        ("EventListItem", "lng"),
        ("EventDetail", "lat"),
        ("EventDetail", "lng"),
    }
)

# Backend response schemas that leave an always-sent field out of `required`, because
# pydantic marks a field with a default as optional in the serialization schema.
_OPENAPI_REQUIRED_GAP = (
    "D1 defect: CamelModel lacks json_schema_serialization_defaults_required, so OpenAPI "
    "marks always-sent fields with defaults (titleJa, lat, companionCount...) as optional"
)
FE_REQUIRED_GAP_IDS = frozenset({"EventSummary", "EventListItem", "EventDetail", "AuthUser"})


def _resolve(spec: dict[str, Any], locator: tuple[str, str, str, str]) -> dict[str, Any]:
    return _locate(spec, *locator)


@pytest.mark.parametrize(
    ("branch", "ts_path", "name", "locator"),
    [row[1:] for row in FE_RESPONSE_TYPES + FE_REQUEST_TYPES],
    ids=[row[0] for row in FE_RESPONSE_TYPES + FE_REQUEST_TYPES],
)
def test_frontend_fields_exist_in_backend_schema(
    d6_openapi: dict, branch: str, ts_path: str, name: str, locator: tuple
) -> None:
    fe = _fe_interface(branch, ts_path, name)
    backend = set(_resolve(d6_openapi, locator).get("properties", {}))
    assert sorted(set(fe) - backend) == []


@pytest.mark.parametrize(
    ("branch", "ts_path", "name", "locator"),
    [
        pytest.param(
            *row[1:],
            id=row[0],
            marks=[pytest.mark.xfail(strict=True, reason=_OPENAPI_REQUIRED_GAP)]
            if row[0] in FE_REQUIRED_GAP_IDS
            else [],
        )
        for row in FE_RESPONSE_TYPES
    ],
)
def test_frontend_required_response_fields_are_required_in_openapi(
    d6_openapi: dict, branch: str, ts_path: str, name: str, locator: tuple
) -> None:
    fe = _fe_interface(branch, ts_path, name)
    required = set(_resolve(d6_openapi, locator).get("required", []))
    assert sorted(k for k, f in fe.items() if not f.optional and k not in required) == []


@pytest.mark.parametrize(
    ("label", "branch", "ts_path", "name", "locator"),
    FE_RESPONSE_TYPES,
    ids=[row[0] for row in FE_RESPONSE_TYPES],
)
def test_frontend_non_null_response_fields_are_non_nullable(
    d6_openapi: dict, label: str, branch: str, ts_path: str, name: str, locator: tuple
) -> None:
    fe = _fe_interface(branch, ts_path, name)
    props = _resolve(d6_openapi, locator).get("properties", {})
    gaps = sorted(
        key
        for key, f in fe.items()
        if key in props
        and not f.nullable
        and _is_nullable(props[key])
        and (label, key) not in SPEC_NULLABLE_OVERRIDES
    )
    assert gaps == []


@pytest.mark.parametrize(
    ("branch", "ts_path", "name", "locator"),
    [row[1:] for row in FE_REQUEST_TYPES],
    ids=[row[0] for row in FE_REQUEST_TYPES],
)
def test_backend_required_request_fields_are_sent_by_frontend(
    d6_openapi: dict, branch: str, ts_path: str, name: str, locator: tuple
) -> None:
    fe = _fe_interface(branch, ts_path, name)
    required = set(_resolve(d6_openapi, locator).get("required", []))
    assert sorted(k for k in required if k not in fe or fe[k].optional) == []


def test_frontend_my_request_is_companion_request_without_user(d6_openapi: dict) -> None:
    """`myRequest: Omit<CompanionRequest, 'user'> | null`."""
    fe = _fe_interface(FE_S08, FE_COMPANION_TS, "CompanionRequest")
    backend = _locate(d6_openapi, "GET", "/api/companions/{postId}", "200", "myRequest")
    assert set(backend["properties"]) == set(fe) - {"user"}


@pytest.mark.parametrize(
    ("fe_source", "union", "locator", "prop"),
    [
        pytest.param(
            (FE_S03, FE_EVENT_TS),
            "EventCategory",
            ("GET", "/api/events", "200", "items[]"),
            "category",
            marks=pytest.mark.xfail(
                strict=True,
                reason="D2 defect: EventSummary.category is a plain str (app/schemas/event.py), "
                "so OpenAPI publishes no festival|exhibition|performance enum",
            ),
            id="EventSummary.category",
        ),
        pytest.param(
            (FE_S08, FE_COMPANION_TS),
            "CompanionStatus",
            ("GET", "/api/companions/{postId}", "200", ""),
            "status",
            id="CompanionPostDetail.status",
        ),
        pytest.param(
            (FE_S08, FE_COMPANION_TS),
            "CompanionRequestStatus",
            ("GET", "/api/companions/{postId}", "200", ""),
            "myRequestStatus",
            id="CompanionPostDetail.myRequestStatus",
        ),
        pytest.param(
            (FE_S08, FE_COMPANION_TS),
            "CompanionRequestStatus",
            ("GET", "/api/companions/{postId}", "200", "requests[]"),
            "status",
            id="CompanionRequest.status",
        ),
    ],
)
def test_frontend_literal_union_fields_have_the_same_backend_enum(
    d6_openapi: dict, fe_source: tuple[str, str], union: str, locator: tuple, prop: str
) -> None:
    fe = _ts_union(_require_fe(*fe_source), union)
    schema = _deref(d6_openapi, _locate(d6_openapi, *locator)["properties"][prop])
    assert frozenset(schema.get("enum", [])) == fe


def test_frontend_error_body_matches_backend_error_model() -> None:
    fe = _fe_interface(FE_C4, FE_API_TS, "ApiErrorBody")
    schema = ApiErrorBody.model_json_schema(by_alias=True)
    fe_shape = ({k for k, f in fe.items() if not f.optional}, set(fe))
    backend_shape = (set(schema.get("required", [])), set(schema["properties"]))
    assert fe_shape == backend_shape


@pytest.mark.parametrize(
    ("label", "url", "method", "pointer"),
    [
        ("LoginResponse", "/api/auth/demo-login", "POST", ""),
        ("AuthUser", "/api/auth/demo-login", "POST", "user"),
        ("EventListResponse", "/api/events", "GET", ""),
        ("EventListItem", "/api/events", "GET", "items[]"),
        ("EventSummary", "/api/events/map", "GET", "items[]"),
        ("EventDetail", "/api/events/1", "GET", ""),
    ],
)
def test_runtime_json_carries_every_frontend_field(
    d6_client: TestClient,
    d6_events: _FakeSupabase,
    label: str,
    url: str,
    method: str,
    pointer: str,
) -> None:
    """FE fields without `?` must be present in the real body (null is fine when FE allows)."""
    branch, ts_path, name = next(row[1:4] for row in FE_RESPONSE_TYPES if row[0] == label)
    fe = _fe_interface(branch, ts_path, name)
    body: Any = d6_client.request(method, url).json()
    for part in [p for p in pointer.split(".") if p]:
        body = body[part[:-2]][0] if part.endswith("[]") else body[part]
    assert sorted(k for k, f in fe.items() if not f.optional and k not in body) == []


@pytest.mark.parametrize(
    ("label", "user", "template", "pointer"),
    [
        ("CompanionListResponse", None, "/api/events/1/companions", ""),
        ("CompanionEventSummary", None, "/api/events/1/companions", "event"),
        ("CompanionPostSummary", None, "/api/events/1/companions", "items[]"),
        ("CompanionPostDetail", 1, "/api/companions/{postId}", ""),
        ("CompanionMember", 1, "/api/companions/{postId}", "members[]"),
        ("CompanionRequest", 1, "/api/companions/{postId}", "requests[]"),
        ("UserSummary", 2, "/api/companions/{postId}", "author"),
    ],
)
def test_runtime_companion_json_carries_every_frontend_field(
    d6_client: TestClient,
    d6_bearer: Callable[[int], dict[str, str]],
    d6_world: dict[str, int],
    label: str,
    user: int | None,
    template: str,
    pointer: str,
) -> None:
    branch, ts_path, name = next(row[1:4] for row in FE_RESPONSE_TYPES if row[0] == label)
    fe = _fe_interface(branch, ts_path, name)
    body: Any = _read(d6_client, d6_bearer, d6_world, user, template).json()
    for part in [p for p in pointer.split(".") if p]:
        body = body[part[:-2]][0] if part.endswith("[]") else body[part]
    assert sorted(k for k, f in fe.items() if not f.optional and k not in body) == []


def test_runtime_companion_detail_my_request_matches_frontend(
    d6_client: TestClient, d6_bearer: Callable[[int], dict[str, str]], d6_world: dict[str, int]
) -> None:
    """`myRequest: Omit<CompanionRequest, 'user'> | null`, seen by the requester."""
    fe = _fe_interface(FE_S08, FE_COMPANION_TS, "CompanionRequest")
    body = _read(d6_client, d6_bearer, d6_world, 2, "/api/companions/{postId}").json()
    assert (set(body["myRequest"]), body["myRequest"]["status"]) == (set(fe) - {"user"}, "PENDING")


def test_runtime_companion_author_seat_is_1a(
    d6_client: TestClient, d6_bearer: Callable[[int], dict[str, str]], d6_world: dict[str, int]
) -> None:
    """SPEC §4 seat rule: the author holds `1A`; the pending requester has no seat yet."""
    body = _read(d6_client, d6_bearer, d6_world, 1, "/api/companions/{postId}").json()
    assert [(m["seat"], m["user"]["id"]) for m in body["members"]] == [("1A", 1)]


# ==========================================================================================
# 6. LINE login with PKCE (SPEC §2, INV-4)
# ==========================================================================================


@pytest.mark.xfail(
    strict=True,
    reason="D2 defect: LineLoginRequest declares code/redirectUri/codeVerifier/nonce optional "
    "and the body itself optional (app/schemas/auth.py, app/api/routes/auth.py), so OpenAPI "
    "does not publish the PKCE fields that SPEC §2.2 and the FE LineLoginRequest require",
)
def test_line_login_request_schema_requires_pkce_fields(d6_openapi: dict) -> None:
    body = d6_openapi["paths"]["/api/auth/line"]["post"]["requestBody"]
    schema = _locate(d6_openapi, "POST", "/api/auth/line", "request")
    assert (body.get("required"), set(schema.get("required", []))) == (
        True,
        {"code", "redirectUri", "codeVerifier", "nonce"},
    )


def test_authorize_url_without_redirect_uri_is_400(
    d6_env: Callable[[str, str], None], d6_client: TestClient
) -> None:
    """SPEC §2.1: `redirectUri` is required and whitelisted."""
    d6_env("LINE_CHANNEL_ID", "d6-test-channel")
    response = d6_client.get("/api/auth/line/authorize-url")
    assert_error(response, 400, "INVALID_REQUEST", "redirectUri")


@pytest.mark.xfail(
    strict=True,
    reason="D2 defect: GET /api/auth/line/authorize-url declares redirectUri optional "
    "(app/api/routes/auth.py), while SPEC §2.1 makes it required",
)
def test_authorize_url_redirect_uri_is_required_in_openapi(d6_openapi: dict) -> None:
    params = d6_openapi["paths"]["/api/auth/line/authorize-url"]["get"]["parameters"]
    assert next(p for p in params if p["name"] == "redirectUri").get("required") is True


def test_line_login_request_schema_has_the_four_frontend_fields(d6_openapi: dict) -> None:
    schema = _locate(d6_openapi, "POST", "/api/auth/line", "request")
    assert set(schema["properties"]) == {"code", "redirectUri", "codeVerifier", "nonce"}


def test_demo_login_201_and_line_login_200_share_login_response(d6_openapi: dict) -> None:
    line = _body_schema(d6_openapi, "POST", "/api/auth/line", "200")
    demo = _body_schema(d6_openapi, "POST", "/api/auth/demo-login", "201")
    assert (_schema_ref_name(line), _schema_ref_name(demo)) == ("LoginResponse", "LoginResponse")


VERIFIER = "d6-pkce-verifier-" + "x" * 40  # RFC 7636: 43-128 characters
LINE_CHANNEL = "d6-test-channel"


@pytest.fixture
def d6_line(
    d6_env: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch
) -> list[httpx.Request]:
    """Fake LINE endpoints on an `httpx.MockTransport`; returns the recorded requests."""
    d6_env("LINE_CHANNEL_ID", LINE_CHANNEL)
    d6_env("LINE_CHANNEL_SECRET", "d6-test-channel-secret-not-real")
    d6_env("LINE_REDIRECT_URIS", REDIRECT_URI)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        url = str(request.url.copy_with(query=None))
        form = {k: v[-1] for k, v in parse_qs(request.content.decode()).items()}
        if url == line_auth.TOKEN_URL:
            return httpx.Response(
                200, json={"id_token": "d6.fake.id-token", "token_type": "Bearer"}
            )
        if url == line_auth.VERIFY_URL:
            claims = {
                "iss": line_auth.LINE_ISSUER,
                "aud": LINE_CHANNEL,
                "sub": "U-d6-line-user",
                "nonce": form.get("nonce"),
                "name": "D6",
            }
            return httpx.Response(200, json=claims)
        return httpx.Response(404, json={"error": "unexpected"})

    monkeypatch.setattr(
        line_auth,
        "_http_client",
        lambda *_a, **_k: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return sent


def _line_login(client: TestClient) -> httpx.Response:
    return client.post(
        "/api/auth/line",
        json={
            "code": "d6-auth-code",
            "redirectUri": REDIRECT_URI,
            "codeVerifier": VERIFIER,
            "nonce": "d6-nonce",
        },
    )


@pytest.mark.parametrize(
    ("form_key", "expected"),
    [
        ("code_verifier", VERIFIER),
        ("grant_type", "authorization_code"),
        ("code", "d6-auth-code"),
        ("redirect_uri", REDIRECT_URI),
        ("client_id", LINE_CHANNEL),
    ],
)
def test_line_token_exchange_carries_pkce_form(
    d6_line: list[httpx.Request], d6_client: TestClient, form_key: str, expected: str
) -> None:
    assert _line_login(d6_client).status_code == 200
    token_calls = [r for r in d6_line if str(r.url) == line_auth.TOKEN_URL]
    forms = [{k: v[-1] for k, v in parse_qs(r.content.decode()).items()} for r in token_calls]
    assert [form.get(form_key) for form in forms] == [expected]


def test_line_login_returns_login_response_and_calls_only_line(
    d6_line: list[httpx.Request], d6_client: TestClient
) -> None:
    response = _line_login(d6_client)
    assert (response.status_code, sorted(response.json()), {r.url.host for r in d6_line}) == (
        200,
        ["accessToken", "expiresAt", "user"],
        {"api.line.me"},
    )


# ==========================================================================================
# 7. Uploads (SPEC §5.1)
# ==========================================================================================


def _tiny_png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


HEIC_BYTES = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 32
PUBLIC_PREFIX = f"{FAKE_SUPABASE_URL}/storage/v1/object/public/{BUCKET}/uploads/1/"


def _upload(
    client: TestClient, headers: dict[str, str], name: str, data: bytes, content_type: str
) -> httpx.Response:
    return client.post(
        "/api/uploads/images", headers=headers, files={"file": (name, data, content_type)}
    )


@pytest.mark.parametrize(
    ("name", "content_type", "data"),
    [
        ("tiny.png", "image/png", _tiny_png()),
        ("photo.heic", "image/heic", HEIC_BYTES),
        ("photo.heif", "image/heif", HEIC_BYTES),
        ("photo.heic", "application/octet-stream", HEIC_BYTES),
    ],
    ids=["png", "heic", "heif", "heic-as-octet-stream"],
)
def test_upload_accepted_image_is_201_url_only(
    d6_client: TestClient,
    d6_bearer: Callable[[int], dict[str, str]],
    name: str,
    content_type: str,
    data: bytes,
) -> None:
    response = _upload(d6_client, d6_bearer(1), name, data, content_type)
    body = response.json()
    assert (response.status_code, sorted(body), body["url"].startswith(PUBLIC_PREFIX)) == (
        201,
        ["url"],
        True,
    )


def test_upload_exactly_10_mb_is_accepted(
    d6_client: TestClient, d6_bearer: Callable[[int], dict[str, str]]
) -> None:
    data = _tiny_png().ljust(MAX_IMAGE_BYTES, b"\x00")
    assert _upload(d6_client, d6_bearer(1), "big.png", data, "image/png").status_code == 201


@pytest.mark.parametrize(
    ("name", "content_type", "size", "status", "code"),
    [
        ("notes.txt", "text/plain", 16, 400, "UNSUPPORTED_IMAGE_TYPE"),
        ("doc.pdf", "application/pdf", 16, 400, "UNSUPPORTED_IMAGE_TYPE"),
        ("x.svg", "image/svg+xml", 16, 400, "UNSUPPORTED_IMAGE_TYPE"),
        ("x.svg", "application/octet-stream", 16, 400, "UNSUPPORTED_IMAGE_TYPE"),
        ("big.png", "image/png", MAX_IMAGE_BYTES + 1, 413, "FILE_TOO_LARGE"),
        ("huge.png", "image/png", MAX_IMAGE_BYTES + 256 * 1024, 413, "FILE_TOO_LARGE"),
    ],
    ids=["text-plain", "pdf", "svg", "svg-as-octet-stream", "10MB-plus-1", "over-body-cap"],
)
def test_upload_rejection_envelope(
    d6_client: TestClient,
    d6_bearer: Callable[[int], dict[str, str]],
    name: str,
    content_type: str,
    size: int,
    status: int,
    code: str,
) -> None:
    data = _tiny_png().ljust(size, b"\x00")
    assert_error(_upload(d6_client, d6_bearer(1), name, data, content_type), status, code)


@pytest.mark.parametrize(
    ("name", "content_type", "size"),
    [("notes.txt", "text/plain", 16), ("big.png", "image/png", MAX_IMAGE_BYTES + 1)],
    ids=["text-plain", "10MB-plus-1"],
)
def test_rejected_upload_never_reaches_storage(
    d6_client: TestClient,
    d6_db: _FakeSupabase,
    d6_bearer: Callable[[int], dict[str, str]],
    name: str,
    content_type: str,
    size: int,
) -> None:
    _upload(d6_client, d6_bearer(1), name, _tiny_png().ljust(size, b"\x00"), content_type)
    assert d6_db.uploads == []


def test_upload_response_schema_is_url_only(d6_openapi: dict) -> None:
    schema = _locate(d6_openapi, "POST", "/api/uploads/images", "201")
    assert (set(schema["properties"]), schema.get("required")) == ({"url"}, ["url"])


# ==========================================================================================
# 8. Missions (SPEC §5.3)
# ==========================================================================================


def _submit(client: TestClient, headers: dict[str, str], body: dict[str, Any]) -> httpx.Response:
    return client.post("/api/missions/1/submissions", headers=headers, json=body)


@pytest.mark.parametrize(
    "text",
    ["x" * 201, "", "   ", None, "あ" * 201],
    ids=["201-chars", "empty", "blank", "missing", "201-japanese-chars"],
)
def test_mission_text_out_of_range_is_400_on_text(
    d6_client: TestClient, d6_bearer: Callable[[int], dict[str, str]], text: str | None
) -> None:
    body: dict[str, Any] = {"submissionType": "text"}
    if text is not None:
        body["text"] = text
    assert_error(_submit(d6_client, d6_bearer(1), body), 400, "VALIDATION_ERROR", "text")


@pytest.mark.parametrize("text", ["x" * 200, "あ" * 200, "y"], ids=["200", "200-japanese", "1"])
def test_mission_text_in_range_passes_validation_and_reaches_rpc(
    d6_client: TestClient,
    d6_db: _FakeSupabase,
    d6_bearer: Callable[[int], dict[str, str]],
    text: str,
) -> None:
    def not_found(_params: dict[str, Any]) -> Any:
        raise APIError({"message": "MISSION_NOT_FOUND", "code": "P0001"})

    d6_db.rpc_handlers["submit_mission_and_unlock_reward"] = not_found
    response = _submit(d6_client, d6_bearer(1), {"submissionType": "text", "text": text})
    sent = [p.get("p_text_content") for n, p in d6_db.rpc_calls]
    assert (response.status_code, sent) == (404, [text])


def test_mission_submission_response_schema(d6_openapi: dict) -> None:
    schema = _locate(d6_openapi, "POST", "/api/missions/{missionId}/submissions", "201")
    progress = _locate(
        d6_openapi, "POST", "/api/missions/{missionId}/submissions", "201", "progress"
    )
    assert (set(schema["properties"]), set(progress["properties"]), set(progress["required"])) == (
        {"submission", "progress", "completeBadge", "experienceCard"},
        {"completedRequired", "totalRequired", "isAllCompleted"},
        {"completedRequired", "totalRequired", "isAllCompleted"},
    )


@pytest.fixture
def d6_completed_submission(d6_db: _FakeSupabase) -> _FakeSupabase:
    """RPC result for the last required mission, plus the rows the RPC would have written."""
    now = utcnow().replace(microsecond=0).isoformat()
    d6_db.tables["events"] = [_event_row(1)]
    d6_db.tables["mission_submissions"] = [
        {
            "id": 21,
            "mission_id": 1,
            "user_id": 1,
            "submission_type": "text",
            "text_content": "提灯がとても綺麗でした！",
            "image_url": None,
            "verification_status": "approved",
            "submitted_at": now,
        }
    ]
    badge = {"event_id": 1, "user_id": 1, "badge_image": None, "acquired_at": now}
    d6_db.tables["badges"] = [
        {
            **badge,
            "id": 5,
            "badge_type": "participation",
            "badge_name": "참여",
            "badge_name_ja": "参加",
        },
        {
            **badge,
            "id": 6,
            "badge_type": "complete",
            "badge_name": "완주",
            "badge_name_ja": "完全制覇",
        },
    ]
    d6_db.tables["experience_cards"] = [
        {
            "id": 2,
            "event_id": 1,
            "user_id": 1,
            "event_image": None,
            "user_image": None,
            "event_date": now,
            "venue": "KOREC 신촌",
            "venue_ja": "KOREC新村",
            "memo": "",
            "participation_badge_id": 5,
            "complete_badge_id": 6,
            "created_at": now,
            "updated_at": now,
        }
    ]
    d6_db.rpc_handlers["submit_mission_and_unlock_reward"] = lambda _params: {
        "submission_id": 21,
        "completed_required": 2,
        "total_required": 2,
        "is_all_completed": True,
        "complete_badge_id": 6,
        "experience_card_id": 2,
    }
    return d6_db


def test_mission_submission_runtime_json_is_camel_case_contract(
    d6_client: TestClient,
    d6_completed_submission: _FakeSupabase,
    d6_bearer: Callable[[int], dict[str, str]],
) -> None:
    response = _submit(d6_client, d6_bearer(1), {"submissionType": "text", "text": "綺麗"})
    body = response.json()
    assert (response.status_code, sorted(body), body["progress"], _snake_keys(body)) == (
        201,
        ["completeBadge", "experienceCard", "progress", "submission"],
        {"completedRequired": 2, "totalRequired": 2, "isAllCompleted": True},
        [],
    )


# ==========================================================================================
# 9. AI concierge (SPEC §6, D4; skipped until D4 is merged)
# ==========================================================================================


def _require_concierge() -> None:
    if importlib.util.find_spec("app.api.routes.concierge") is None:
        pytest.skip("D4 concierge not merged yet")


def test_concierge_messages_contract(d6_openapi: dict) -> None:
    _require_concierge()
    request = _locate(d6_openapi, "POST", "/api/concierge/messages", "request")
    response = _locate(d6_openapi, "POST", "/api/concierge/messages", "200")
    assert (
        {"text", "history"} <= set(request["properties"]),
        "text" in request.get("required", []),
        {"state", "reply", "filters", "events", "suggestTicket"} <= set(response["properties"]),
    ) == (True, True, True)


def test_concierge_messages_filters_and_events_contract(d6_openapi: dict) -> None:
    _require_concierge()
    path = "/api/concierge/messages"
    filters = _locate(d6_openapi, "POST", path, "200", "filters")
    event = _locate(d6_openapi, "POST", path, "200", "events[]")
    assert (
        {"dateFrom", "dateTo", "area", "category", "companion", "keywords"}
        <= set(filters["properties"]),
        {"event", "reasonJa"} <= set(event["properties"]),
    ) == (True, True)


def test_concierge_transcribe_contract(d6_openapi: dict) -> None:
    _require_concierge()
    op = d6_openapi["paths"]["/api/concierge/transcribe"]["post"]
    form = _deref(d6_openapi, op["requestBody"]["content"]["multipart/form-data"]["schema"])
    response = _locate(d6_openapi, "POST", "/api/concierge/transcribe", "200")
    assert ("audio" in form["properties"], "text" in response["properties"]) == (True, True)


# ==========================================================================================
# 10. Forbidden stack (INV-1)
# ==========================================================================================

FORBIDDEN_MODULES = frozenset(
    {
        "alembic",
        "sqlalchemy",
        "sqlmodel",
        "cloudinary",
        "kafka",
        "confluent_kafka",
        "aiokafka",
        "airflow",
    }
)


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _is_forbidden_package(name: str) -> bool:
    norm = _normalize(name)
    return (
        norm in {"alembic", "sqlalchemy", "sqlmodel", "cloudinary", "flask-sqlalchemy"}
        or norm.startswith("sqlalchemy-")
        or "kafka" in norm
        or "airflow" in norm
    )


def _requirement_name(requirement: str) -> str:
    match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
    assert match, requirement
    return match[1]


def test_pyproject_declares_no_forbidden_dependency() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
    project = data.get("project", {})
    requirements = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        requirements.extend(group)
    for group in data.get("dependency-groups", {}).values():
        requirements.extend(r for r in group if isinstance(r, str))
    requirements.extend(data.get("tool", {}).get("uv", {}).get("dev-dependencies", []))
    names = [_requirement_name(r) for r in requirements]
    assert (len(names) > 0, [n for n in names if _is_forbidden_package(n)]) == (True, [])


def test_uv_lock_resolves_no_forbidden_package() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
    names = [package["name"] for package in lock.get("package", [])]
    assert (len(names) > 0, [n for n in names if _is_forbidden_package(n)]) == (True, [])


def _python_files() -> list[Path]:
    return sorted(
        path
        for base in ("app", "pipelines")
        for path in (ROOT / base).rglob("*.py")
        if "__pycache__" not in path.parts
    )


def test_app_and_pipelines_import_no_forbidden_module() -> None:
    hits: list[str] = []
    for path in _python_files():
        tree = ast.parse(path.read_text("utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                modules = [node.module]
            elif isinstance(node, ast.Call) and node.args:
                func = node.func
                called = getattr(func, "attr", None) or getattr(func, "id", None)
                first = node.args[0]
                if called in {"import_module", "__import__"} and isinstance(first, ast.Constant):
                    modules = [str(first.value)]
            for module in modules:
                if module.split(".")[0] in FORBIDDEN_MODULES:
                    hits.append(f"{path.relative_to(ROOT)}:{node.lineno} {module}")
    assert (len(_python_files()) > 0, hits) == (True, [])


def test_no_alembic_artifacts_tracked(d6_tracked_files: list[str]) -> None:
    hits = [
        p
        for p in d6_tracked_files
        if Path(p).name in {"alembic.ini", "env.py"} or p.startswith(("alembic/", "migrations/"))
    ]
    assert hits == []


# ==========================================================================================
# 11. Secrets (INV-2)
# ==========================================================================================

# Prefixes are split so that this file never matches its own patterns.
SECRET_PATTERNS: dict[str, re.Pattern[str]] = {
    "openai-api-key": re.compile(
        r"(?<![A-Za-z0-9_-])" + "s" + r"k-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}"
    ),
    "slack-token": re.compile(r"(?<![A-Za-z0-9])" + "xo" + r"x[abposre]-[A-Za-z0-9-]{10,}"),
    "jwt": re.compile("ey" + r"JhbGci[A-Za-z0-9_-]*\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    "supabase-api-key": re.compile("sb" + r"_(?:secret|publishable)_[A-Za-z0-9_-]{20,}"),
    "private-key": re.compile("-----BEGIN " + r"(?:[A-Z]+ )?PRIVATE KEY-----"),
    "aws-access-key": re.compile("AK" + r"IA[0-9A-Z]{16}"),
    "elevenlabs-api-key": re.compile(r"(?<![A-Za-z0-9_-])" + "s" + r"k_[0-9a-f]{48}(?![0-9a-f])"),
}
MAX_SCAN_BYTES = 5 * 1024 * 1024


def test_secret_patterns_detect_synthetic_samples() -> None:
    """Guards the scan itself: each pattern must match a synthetic, non-working sample."""
    samples = {
        "openai-api-key": "s" + "k-proj-" + "A1b2C3d4" * 6,
        "slack-token": "xo" + "xb-" + "1234567890-abcdefghij",
        "jwt": "ey" + "JhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxIn0." + "c2lnbmF0dXJlLWZha2U",
        "supabase-api-key": "sb" + "_secret_" + "Zz9" * 8,
        "private-key": "-----BEGIN " + "RSA PRIVATE KEY-----",
        "aws-access-key": "AK" + "IA" + "ABCDEFGHIJKLMNOP",
        "elevenlabs-api-key": "s" + "k_" + "0123456789abcdef" * 3,
    }
    assert {name: bool(SECRET_PATTERNS[name].search(text)) for name, text in samples.items()} == {
        name: True for name in samples
    }


def test_no_secret_in_tracked_or_addable_files(d6_candidate_files: list[str]) -> None:
    hits: list[str] = []
    scanned: set[str] = set()
    for rel in d6_candidate_files:
        path = ROOT / rel
        if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_SCAN_BYTES:
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary
        scanned.add(rel)
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pattern in SECRET_PATTERNS.items():
                if pattern.search(line):
                    hits.append(f"{rel}:{lineno} {name}")  # never the matched text
    # The untracked D6 files and the tracked app code must both have been read.
    covered = {"tests/test_wire_contract.py", "tests/conftest.py", "app/main.py"} <= scanned
    assert (covered, hits) == (True, [])


def test_dotenv_is_not_tracked(d6_tracked_files: list[str]) -> None:
    env_files = [p for p in d6_tracked_files if re.search(r"(^|/)\.env(\.[^/]+)?$", p)]
    assert env_files == [".env.example"]


def _env_example() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env.example").read_text("utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


@pytest.mark.parametrize(
    "key",
    [
        "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_ANON_KEY",
        "OPENAI_API_KEY",
        "SEOUL_OPEN_API_KEY",
        "LINE_CHANNEL_SECRET",
        "LINE_CHANNEL_ID",
        "ELEVENLABS_API_KEY",
    ],
)
def test_env_example_leaves_credential_empty(key: str) -> None:
    values = _env_example()
    assert (key in values, values.get(key) == "") == (True, True), key


@pytest.mark.parametrize(
    ("key", "placeholder"),
    [("SUPABASE_URL", "your-project-ref"), ("JWT_SECRET_KEY", "change-me")],
)
def test_env_example_non_empty_values_are_placeholders(key: str, placeholder: str) -> None:
    assert placeholder in _env_example().get(key, ""), key


# ==========================================================================================
# 12. SDD git hygiene (AGENTS.md §2.4)
# ==========================================================================================

SDD_PATHS = (
    "AGENTS.md",
    "CLAUDE.md",
    "MEMORY.md",
    "SDD_INDEX.md",
    "docs/ARCHITECTURE.md",
    "docs/DESIGN.md",
    "docs/REQUIREMENTS.md",
    "docs/SPEC.md",
    "docs/TASKS.md",
    "docs/domains/",
    ".claude/",
    "scripts/wt.sh",
    ".omc/",
    ".env",
)


def _is_under(tracked: str, entry: str) -> bool:
    return tracked == entry or (entry.endswith("/") and tracked.startswith(entry))


@pytest.mark.parametrize("entry", SDD_PATHS)
def test_sdd_path_is_not_tracked(d6_tracked_files: list[str], entry: str) -> None:
    assert [p for p in d6_tracked_files if _is_under(p, entry)] == []


def _ignore_probe(entry: str) -> str:
    """A path to ask `git check-ignore` about. Git refuses paths beyond a symlink, so a
    symlinked directory (the worktree helper links `docs/domains` and `.claude`) is probed
    as itself; a real or absent directory is probed through a file inside it."""
    if not entry.endswith("/"):
        return entry
    directory = entry.rstrip("/")
    return directory if (ROOT / directory).is_symlink() else f"{directory}/d6-probe.txt"


def _check_ignore(probe: str, *git_options: str) -> int:
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    return subprocess.run(
        ["git", *git_options, "-C", str(ROOT), "check-ignore", "-q", probe],
        capture_output=True,
        check=False,
    ).returncode


@pytest.mark.parametrize("entry", SDD_PATHS)
def test_sdd_path_is_ignored_on_this_host(entry: str) -> None:
    assert _check_ignore(_ignore_probe(entry)) == 0


@pytest.mark.parametrize("entry", SDD_PATHS)
def test_sdd_path_is_ignored_by_repository_rules_alone(entry: str) -> None:
    """Without the user's global excludesfile, as on a fresh clone on another host."""
    assert _check_ignore(_ignore_probe(entry), "-c", f"core.excludesFile={os.devnull}") == 0


def test_service_plan_stays_tracked(d6_tracked_files: list[str]) -> None:
    """The SDD ignore rules must not be so broad that they drop the legitimate doc."""
    assert "docs/SERVICE_PLAN.md" in d6_tracked_files


def test_user_summary_schema_only_gains_nullable_keys_in_order() -> None:
    """D18: `pictureUrl`, `avatarEmoji`, `bio` follow `id`, `nickname`; none is required."""
    from app.schemas.companion import UserSummary

    schema = UserSummary.model_json_schema(by_alias=True)
    assert list(schema["properties"]) == ["id", "nickname", "pictureUrl", "avatarEmoji", "bio"]
    assert schema["required"] == ["id", "nickname"]
    assert UserSummary(id=1, nickname="n").model_dump(by_alias=True) == {
        "id": 1,
        "nickname": "n",
        "pictureUrl": None,
        "avatarEmoji": None,
        "bio": None,
    }
