"""D6 independent audit: RPC atomicity and idempotency, GPS privacy, demo seed, voice discard.

Invariants covered (AGENTS.md section 4):

* INV-5  Seoul OA-15486 coordinates: swapped pairs are repaired, unusable pairs stored as NULL.
* INV-6  The raw GPS fix sent to `POST /api/participations/{id}/verify` is never written,
         passed to an RPC, used as a DB filter, or logged at INFO or above.
* INV-7  The three atomic RPCs: their SQL (0002), the constraints, RLS, search_path and grants
         around them (0001, 0004, 0005, 0006), the app's wiring to them, and idempotency at
         the HTTP API.
* INV-8  `POST /api/concierge/transcribe` keeps no audio; `POST /api/concierge/messages`
         falls back to a DB keyword search when OpenAI fails (skipped until D4 is merged).
* INV-10 The KOREC Shinchon demo event and its two required missions (Test #25).

Self-contained on purpose: no conftest fixture is used. The Supabase client is an in-memory
fake that records every write, read filter, RPC call and storage call. Its tables, column
defaults, CHECK and UNIQUE constraints are parsed from the migrations, and its three RPCs
mirror `0002_rpc_functions.sql` step for step, each as one transaction that rolls back on
`RAISE EXCEPTION`. An RPC failure arrives the way PostgREST reports it: `APIError` with
code `P0001` and the RAISE text as `message`. Nothing here opens a network connection.
"""

import copy
import functools
import importlib.util
import io
import itertools
import json
import logging
import math
import os
import re
import socket
import tempfile
import wave
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.core.config import Settings, get_settings
from app.core.mapping import map_seoul_area
from app.core.security import create_access_token
from app.db.supabase import get_supabase, reset_supabase_client
from app.main import create_app
from app.services import geo
from app.services.companions import SEATS as APP_SEATS
from app.services.storage import MAX_IMAGE_BYTES
from pipelines import run_seed, seoul_ingest

_ROOT = Path(__file__).resolve().parents[1]
_MIGRATIONS = _ROOT / "supabase" / "migrations"
_KST = timezone(timedelta(hours=9))

_VERIFY = "verify_participation_and_grant_badge"
_SUBMIT = "submit_mission_and_unlock_reward"
_ACCEPT = "accept_companion_request"

# DESIGN section 4: parameter names, in order.
_RPC_PARAMS: dict[str, tuple[str, ...]] = {
    _VERIFY: ("p_participation_id", "p_user_id", "p_method"),
    _SUBMIT: ("p_user_id", "p_mission_id", "p_submission_type", "p_text_content", "p_image_url"),
    _ACCEPT: ("p_post_id", "p_request_id", "p_author_id"),
}

# DESIGN section 4 RAISE codes -> (HTTP status, API error code) (SPEC 4 companions table,
# 5.2, 5.3). The SQL token POST_NOT_FOUND reaches the client as COMPANION_NOT_FOUND.
_SPEC_RPC_ERRORS: dict[str, dict[str, tuple[int, str]]] = {
    _VERIFY: {
        "PARTICIPATION_NOT_FOUND": (404, "PARTICIPATION_NOT_FOUND"),
        "ALREADY_VERIFIED": (409, "ALREADY_VERIFIED"),
    },
    _SUBMIT: {
        "MISSION_NOT_FOUND": (404, "MISSION_NOT_FOUND"),
        "NOT_VERIFIED": (403, "NOT_VERIFIED"),
        "ALREADY_SUBMITTED": (409, "ALREADY_SUBMITTED"),
    },
    _ACCEPT: {
        "POST_NOT_FOUND": (404, "COMPANION_NOT_FOUND"),
        "NOT_AUTHOR": (403, "NOT_AUTHOR"),
        "POST_CLOSED": (409, "POST_CLOSED"),
        "REQUEST_NOT_FOUND": (404, "REQUEST_NOT_FOUND"),
        "REQUEST_NOT_PENDING": (409, "REQUEST_NOT_PENDING"),
        "POST_FULL": (409, "POST_FULL"),
    },
}

# The order in which the fake RPCs below raise. Must equal the RAISE order in 0002.
_FAKE_RAISE_ORDER: dict[str, tuple[str, ...]] = {
    _VERIFY: ("PARTICIPATION_NOT_FOUND", "ALREADY_VERIFIED"),
    _SUBMIT: ("MISSION_NOT_FOUND", "NOT_VERIFIED", "ALREADY_SUBMITTED"),
    _ACCEPT: (
        "POST_NOT_FOUND",
        "NOT_AUTHOR",
        "POST_CLOSED",
        "REQUEST_NOT_FOUND",
        "REQUEST_NOT_PENDING",
        "POST_FULL",
    ),
}

_SEATS = ("1A", "1B", "1C", "1D")
_SPEC_IMAGE_MIME = {
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/heic",
    "image/heif",
}

_FAKE_SUPABASE_URL = "https://d6-audit.supabase.test"
_FAKE_OPENAI_KEY = "d6-audit-openai-key-not-real"
_BUCKET = "digiman-media"

# pydantic-settings also reads the real `.env`, so every credential is overridden with a
# value instead of being deleted.
_HERMETIC_ENV: dict[str, str] = {
    "ENV": "local",
    "API_PREFIX": "/api",
    "SUPABASE_URL": "",
    "SUPABASE_SERVICE_ROLE_KEY": "",
    "SUPABASE_ANON_KEY": "",
    "SUPABASE_STORAGE_BUCKET": _BUCKET,
    "JWT_SECRET_KEY": "d6-test-only-secret-not-real-0123456789",
    "ACCESS_TOKEN_EXPIRE_MINUTES": "60",
    "LINE_CHANNEL_ID": "",
    "LINE_CHANNEL_SECRET": "",
    "OPENAI_API_KEY": "",
    "SEOUL_OPEN_API_KEY": "",
    "DEFAULT_VERIFICATION_RADIUS_M": "300",
    "MAX_LOCATION_ACCURACY_M": "200",
}

_USER_A, _USER_B, _USER_C, _USER_D, _USER_E = 101, 102, 103, 104, 105

# Finals day, inside the demo window 11/26-12/05.
_DEMO_NOW = datetime(2026, 11, 29, 11, 0, tzinfo=_KST)
_EVENT_LAT, _EVENT_LNG = 37.5582, 126.9370

# Distinct from the venue coordinates, so a leaked value can only come from the request.
_GPS_NEAR = {"latitude": 37.559051, "longitude": 126.938123, "accuracy": 23.4567}  # ~137 m
_GPS_FAR = {"latitude": 37.567113, "longitude": 126.950271, "accuracy": 12.3456}  # ~1.5 km
_GPS_LOW_ACCURACY = {"latitude": 37.559051, "longitude": 126.938123, "accuracy": 250.5432}
_GPS_INVALID = {"latitude": 95.123456, "longitude": 126.938123, "accuracy": 23.4567}


# ==========================================================================
# SQL migration parsing (comments stripped; quote- and dollar-quote-aware)
# ==========================================================================

_NO_DEFAULT: Any = object()


@dataclass(frozen=True)
class _Raw:
    """A SQL token that is not a literal, such as `e.id` or `NOW()`."""

    text: str


def _strip_sql_comments(sql: str) -> str:
    out: list[str] = []
    i, n, in_quote = 0, len(sql), False
    while i < n:
        ch = sql[i]
        if in_quote:
            out.append(ch)
            if ch == "'":
                if sql.startswith("''", i):
                    out.append("'")
                    i += 2
                    continue
                in_quote = False
            i += 1
        elif ch == "'":
            in_quote = True
            out.append(ch)
            i += 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end == -1 else end
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _matching_bracket(text: str, open_index: int) -> int:
    depth, in_quote, i = 0, False, open_index
    while i < len(text):
        ch = text[i]
        if in_quote:
            if ch == "'":
                if text.startswith("''", i):
                    i += 2
                    continue
                in_quote = False
        elif ch == "'":
            in_quote = True
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise AssertionError(f"unbalanced bracket in SQL near {text[open_index : open_index + 60]!r}")


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    depth, in_quote, start, i = 0, False, 0, 0
    while i < len(text):
        ch = text[i]
        if in_quote:
            if ch == "'":
                if text.startswith("''", i):
                    i += 2
                    continue
                in_quote = False
        elif ch == "'":
            in_quote = True
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    if text[start:].strip():
        parts.append(text[start:].strip())
    return parts


def _split_statements(sql: str) -> list[str]:
    statements: list[str] = []
    start, i, in_quote, dollar = 0, 0, False, ""
    while i < len(sql):
        if dollar:
            if sql.startswith(dollar, i):
                i += len(dollar)
                dollar = ""
            else:
                i += 1
            continue
        ch = sql[i]
        if in_quote:
            if ch == "'":
                if sql.startswith("''", i):
                    i += 2
                    continue
                in_quote = False
        elif ch == "'":
            in_quote = True
        elif ch == "$" and (tag := re.match(r"\$\w*\$", sql[i:])):
            dollar = tag.group(0)
            i += len(dollar)
            continue
        elif ch == ";":
            if sql[start:i].strip():
                statements.append(sql[start:i].strip())
            start = i + 1
        i += 1
    if sql[start:].strip():
        statements.append(sql[start:].strip())
    return statements


def _squash(text: str) -> str:
    return " ".join(text.split())


def _sql_literal(token: str) -> Any:
    text = token.strip()
    quoted = re.fullmatch(r"'((?:[^']|'')*)'(::\s*\w+)?", text, re.S)
    if quoted:
        value = quoted.group(1).replace("''", "'")
        return json.loads(value) if "json" in (quoted.group(2) or "").lower() else value
    upper = text.upper()
    if upper in ("TRUE", "FALSE"):
        return upper == "TRUE"
    if upper == "NULL":
        return None
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    if re.fullmatch(r"[+-]?(\d+\.\d*|\.\d+)([eE][+-]?\d+)?", text):
        return float(text)
    if upper.startswith("ARRAY[") and text.endswith("]"):
        return [_sql_literal(part) for part in _split_top_level(text[6:-1])]
    return _Raw(text)


def _columns_list(text: str) -> tuple[str, ...]:
    return tuple(part.strip().lower() for part in text.split(",") if part.strip())


@dataclass
class _Column:
    name: str
    sql_type: str
    not_null: bool = False
    serial: bool = False
    default: Any = _NO_DEFAULT
    allowed: tuple[Any, ...] | None = None
    between: tuple[float, float] | None = None


@dataclass
class _Table:
    name: str
    columns: dict[str, _Column] = field(default_factory=dict)
    uniques: list[tuple[str, ...]] = field(default_factory=list)
    partial: dict[frozenset[str], str] = field(default_factory=dict)  # unique index -> WHERE


_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?(\w+)\s*\(", re.I
)
_UNIQUE_INDEX_RE = re.compile(
    r"CREATE\s+UNIQUE\s+INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?\w+\s+ON\s+(?:public\.)?(\w+)\s*"
    r"\(([^)]*)\)(?:\s+WHERE\s+(.+))?$",
    re.I | re.S,
)
# One column per statement, as 0010 writes it: `ALTER TABLE events ADD COLUMN name TYPE ...`.
_ADD_COLUMN_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:public\.)?(\w+)\s+"
    r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(.+)$",
    re.I | re.S,
)
_TABLE_CONSTRAINTS = frozenset({"CONSTRAINT", "UNIQUE", "PRIMARY", "CHECK", "FOREIGN", "EXCLUDE"})


def _apply_check(table: _Table, check: str) -> None:
    members = re.fullmatch(r"\s*(\w+)\s+IN\s*\((.*)\)\s*", check, re.I | re.S)
    if members and members.group(1).lower() in table.columns:
        column = table.columns[members.group(1).lower()]
        column.allowed = tuple(_sql_literal(part) for part in _split_top_level(members.group(2)))
        return
    between = re.fullmatch(r"\s*(\w+)\s+BETWEEN\s+(\S+)\s+AND\s+(\S+)\s*", check, re.I)
    if between and between.group(1).lower() in table.columns:
        column = table.columns[between.group(1).lower()]
        column.between = (float(between.group(2)), float(between.group(3)))


def _parse_table_item(table: _Table, item: str) -> None:
    words = item.split()
    if words[0].upper() in _TABLE_CONSTRAINTS:
        unique = re.search(r"\b(?:UNIQUE|PRIMARY\s+KEY)\s*\(([^)]*)\)", item, re.I)
        if unique:
            table.uniques.append(_columns_list(unique.group(1)))
        check = re.search(r"\bCHECK\s*\(", item, re.I)
        if check:
            close = _matching_bracket(item, check.end() - 1)
            _apply_check(table, item[check.end() : close])
        return
    name = words[0].lower()
    rest = item[len(words[0]) :]
    upper = rest.upper()
    raw_type = " ".join(words[1:3]) if words[1].upper() == "DOUBLE" else words[1]
    column = _Column(name=name, sql_type=re.sub(r"\(.*\)", "", raw_type).upper())
    column.serial = column.sql_type in ("SERIAL", "BIGSERIAL", "SMALLSERIAL")
    column.not_null = "NOT NULL" in upper or "PRIMARY KEY" in upper
    default = re.search(r"\bDEFAULT\s+('(?:[^']|'')*'(?:::\w+)?|[\w.]+(?:\(\))?)", rest, re.I)
    if default:
        column.default = _sql_literal(default.group(1))
    table.columns[name] = column
    if "PRIMARY KEY" in upper or re.search(r"\bUNIQUE\b", upper):
        table.uniques.append((name,))
    check = re.search(r"\bCHECK\s*\(", rest, re.I)
    if check:
        close = _matching_bracket(rest, check.end() - 1)
        _apply_check(table, rest[check.end() : close])


def _parse_schema(sql: str, tables: dict[str, _Table]) -> None:
    for statement in _split_statements(sql):
        create = _CREATE_TABLE_RE.match(statement)
        if create:
            open_index = create.end() - 1
            close = _matching_bracket(statement, open_index)
            table = _Table(create.group(1).lower())
            for item in _split_top_level(statement[open_index + 1 : close]):
                _parse_table_item(table, item)
            tables[table.name] = table
            continue
        added = _ADD_COLUMN_RE.match(statement)
        if added:
            table = tables[added.group(1).lower()]
            name = added.group(2).split()[0].lower()
            if name not in table.columns:  # IF NOT EXISTS: a second run changes nothing
                _parse_table_item(table, added.group(2).strip())
            continue
        index = _UNIQUE_INDEX_RE.match(statement)
        if index:
            table = tables[index.group(1).lower()]
            columns = _columns_list(index.group(2))
            table.uniques.append(columns)
            if index.group(3):
                table.partial[frozenset(columns)] = _squash(index.group(3))


@dataclass
class _Param:
    name: str
    sql_type: str
    has_default: bool
    default: Any


@dataclass
class _Function:
    name: str
    params: list[_Param]
    returns: str
    language: str
    header: str
    body: str


_FUNCTION_RE = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+(?:public\.)?(\w+)\s*\(", re.I)
_TYPE_ALIASES = {
    "INT": "INTEGER",
    "INT4": "INTEGER",
    "INT8": "BIGINT",
    "CHARACTER VARYING": "VARCHAR",
    "BOOL": "BOOLEAN",
    "TIMESTAMPTZ": "TIMESTAMP WITH TIME ZONE",
    "FLOAT8": "DOUBLE PRECISION",
    "FLOAT4": "REAL",
}
_TYPE_WORDS = frozenset(
    {
        "BIGINT",
        "INTEGER",
        "INT",
        "INT4",
        "INT8",
        "SMALLINT",
        "VARCHAR",
        "TEXT",
        "CHARACTER",
        "BOOLEAN",
        "BOOL",
        "TIMESTAMPTZ",
        "TIMESTAMP",
        "DATE",
        "DOUBLE",
        "REAL",
        "NUMERIC",
        "JSONB",
        "JSON",
        "UUID",
    }
)
_FLOAT_TYPES = frozenset(
    {"DOUBLE PRECISION", "REAL", "FLOAT", "NUMERIC", "DECIMAL", "POINT", "GEOGRAPHY", "GEOMETRY"}
)


def _norm_type(text: str) -> str:
    words = re.sub(r"\([^)]*\)", "", text).upper().split()
    if words and words[0] in ("IN", "OUT", "INOUT", "VARIADIC"):
        words = words[1:]
    if len(words) > 1 and words[0] not in _TYPE_WORDS:
        words = words[1:]  # an argument name written before the type
    joined = " ".join(words)
    return _TYPE_ALIASES.get(joined, joined)


def _parse_param(text: str) -> _Param:
    match = re.fullmatch(r"(\w+)\s+(.+?)(?:\s+(?:DEFAULT|=)\s+(.+))?", text.strip(), re.I | re.S)
    assert match, f"cannot parse RPC parameter {text!r}"
    has_default = match.group(3) is not None
    return _Param(
        name=match.group(1).lower(),
        sql_type=_norm_type(match.group(2)),
        has_default=has_default,
        default=_sql_literal(match.group(3)) if has_default else None,
    )


def _parse_functions(sql: str, functions: dict[str, _Function]) -> None:
    for match in _FUNCTION_RE.finditer(sql):
        open_index = match.end() - 1
        close = _matching_bracket(sql, open_index)
        body_start = re.compile(r"\bAS\s+(\$\w*\$)", re.I).search(sql, close)
        assert body_start, f"no dollar-quoted body for {match.group(1)}"
        tag = body_start.group(1)
        body_end = sql.index(tag, body_start.end())
        trailer_end = sql.find(";", body_end + len(tag))
        meta = sql[close + 1 : body_start.start()] + " " + sql[body_end + len(tag) : trailer_end]
        returns = re.search(r"\bRETURNS\s+(\w+)", meta, re.I)
        language = re.search(r"\bLANGUAGE\s+(\w+)", meta, re.I)
        name = match.group(1).lower()
        functions[name] = _Function(
            name=name,
            params=[_parse_param(p) for p in _split_top_level(sql[open_index + 1 : close])],
            returns=returns.group(1).upper() if returns else "",
            language=language.group(1).lower() if language else "",
            header=_squash(meta),
            body=sql[body_start.end() : body_end],
        )


@dataclass
class _Insert:
    table: str
    columns: list[str]
    values: list[Any]
    tail: str  # what follows the VALUES list or the SELECT list, whitespace squashed


def _parse_insert(statement: str) -> _Insert:
    head = re.match(r"\s*INSERT\s+INTO\s+((?:\w+\.)?\w+)\s*\(", statement, re.I)
    assert head, f"not an INSERT: {statement[:80]!r}"
    close = _matching_bracket(statement, head.end() - 1)
    columns = [c.lower() for c in _split_top_level(statement[head.end() : close])]
    table = head.group(1).lower().removeprefix("public.")
    rest = statement[close + 1 :]
    values_kw = re.match(r"\s*VALUES\s*\(", rest, re.I)
    if values_kw:
        values_close = _matching_bracket(rest, values_kw.end() - 1)
        values = [_sql_literal(v) for v in _split_top_level(rest[values_kw.end() : values_close])]
        return _Insert(table, columns, values, _squash(rest[values_close + 1 :]))
    select = re.match(r"\s*SELECT\s+(.*?)\s+FROM\b(.*)$", rest, re.I | re.S)
    assert select, f"INSERT without VALUES or SELECT: {statement[:80]!r}"
    values = [_sql_literal(v) for v in _split_top_level(select.group(1))]
    return _Insert(table, columns, values, _squash("FROM" + select.group(2)))


def _insert_row(insert: _Insert) -> dict[str, Any]:
    return dict(zip(insert.columns, insert.values, strict=True))


@dataclass
class _SignatureRef:
    verb: str
    name: str
    arg_types: tuple[str, ...]
    statement: str


def _signature_refs(sql: str) -> list[_SignatureRef]:
    """`ALTER FUNCTION f(...)`, `REVOKE ... ON FUNCTION f(...)`, `GRANT ... ON FUNCTION f(...)`."""
    refs: list[_SignatureRef] = []
    for statement in _split_statements(sql):
        if re.match(r"\s*CREATE\b", statement, re.I):
            continue
        match = re.search(r"\bFUNCTION\s+(?:public\.)?(\w+)\s*\(", statement, re.I)
        if not match:
            continue
        close = _matching_bracket(statement, match.end() - 1)
        args = _split_top_level(statement[match.end() : close])
        refs.append(
            _SignatureRef(
                verb=statement.split()[0].upper(),
                name=match.group(1).lower(),
                arg_types=tuple(_norm_type(arg) for arg in args),
                statement=_squash(statement),
            )
        )
    return refs


def _migration_files() -> list[Path]:
    return sorted(_MIGRATIONS.glob("*.sql"))


@functools.cache
def _migration(prefix: str) -> str:
    matches = [path for path in _migration_files() if path.name.startswith(f"{prefix}_")]
    assert len(matches) == 1, f"expected one {prefix}_*.sql, found {[p.name for p in matches]}"
    return _strip_sql_comments(matches[0].read_text(encoding="utf-8"))


@functools.cache
def _all_migrations() -> tuple[tuple[str, str], ...]:
    return tuple(
        (path.name, _strip_sql_comments(path.read_text(encoding="utf-8")))
        for path in _migration_files()
    )


@functools.cache
def _schema() -> dict[str, _Table]:
    """Every table created by any migration, in migration order."""
    tables: dict[str, _Table] = {}
    for _name, sql in _all_migrations():
        _parse_schema(sql, tables)
    return tables


@functools.cache
def _functions() -> dict[str, _Function]:
    """The effective definition of each function (a later migration replaces an earlier one)."""
    functions: dict[str, _Function] = {}
    for _name, sql in _all_migrations():
        _parse_functions(sql, functions)
    return functions


def _arg_types(rpc: str) -> tuple[str, ...]:
    return tuple(param.sql_type for param in _functions()[rpc].params)


def _raise_codes(function: _Function) -> list[str]:
    return re.findall(r"RAISE\s+EXCEPTION\s+'([A-Z0-9_]+)'", function.body, re.I)


def _body_statements(function: _Function, pattern: str) -> list[str]:
    """Statements of a function body that contain `pattern`, starting at the match."""
    found: list[str] = []
    for fragment in _split_statements(function.body):
        match = re.search(pattern, fragment, re.I | re.S)
        if match:
            found.append(_squash(fragment[match.start() :]))
    return found


@functools.cache
def _sql_seats() -> tuple[str, ...]:
    match = re.search(r"ARRAY\s*\[([^\]]*)\]", _functions()[_ACCEPT].body, re.I)
    assert match, f"{_ACCEPT} has no seat array"
    return tuple(_sql_literal(part) for part in _split_top_level(match.group(1)))


# ==========================================================================
# Recording in-memory Supabase fake
# ==========================================================================


def _pg_error(code: str, message: str, details: str | None = None) -> APIError:
    return APIError({"code": code, "message": message, "details": details, "hint": None})


def _raise_exception(code: str) -> APIError:
    """What PostgREST sends back for `RAISE EXCEPTION '<code>'` (SQLSTATE P0001)."""
    return _pg_error("P0001", code)


_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


def _key(value: Any) -> tuple[int, Any]:
    """How a value compares, roughly as PostgREST compares a typed column with a filter."""
    if isinstance(value, bool):
        return (0, value)
    if isinstance(value, int | float):
        return (1, float(value))
    if isinstance(value, datetime):
        return (2, value if value.tzinfo else value.replace(tzinfo=UTC))
    text = str(value)
    if text.lower() in ("true", "false"):
        return (0, text.lower() == "true")
    if _TS_RE.match(text):
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            return (2, moment if moment.tzinfo else moment.replace(tzinfo=UTC))
    try:
        return (1, float(text))
    except ValueError:
        return (3, text)


def _eq(a: Any, b: Any) -> bool:
    ka, kb = _key(a), _key(b)
    return ka == kb if ka[0] == kb[0] else str(a) == str(b)


def _compare(a: Any, b: Any) -> int:
    ka, kb = _key(a), _key(b)
    if ka[0] != kb[0]:
        ka, kb = (3, str(a)), (3, str(b))
    return (ka > kb) - (ka < kb)


def _like(value: Any, pattern: Any, *, insensitive: bool) -> bool:
    regex = "".join(
        ".*" if ch in "%*" else "." if ch == "_" else re.escape(ch) for ch in str(pattern)
    )
    return re.fullmatch(regex, str(value), re.S | (re.I if insensitive else 0)) is not None


_Filter = tuple[str, str | None, Any, bool]  # (operator, column, value, negated)


def _apply(op: str, cell: Any, value: Any) -> bool | None:
    if op == "is":
        text = "null" if value is None else str(value).lower()
        if text == "null":
            return cell is None
        if text in ("true", "false"):
            return cell is (text == "true")
        raise NotImplementedError(f"is.{text}")
    if cell is None:
        return None  # SQL: comparing with NULL is unknown
    if op == "eq":
        return _eq(cell, value)
    if op == "neq":
        return not _eq(cell, value)
    if op in ("gt", "gte", "lt", "lte"):
        order = _compare(cell, value)
        return {"gt": order > 0, "gte": order >= 0, "lt": order < 0, "lte": order <= 0}[op]
    if op in ("like", "ilike"):
        return _like(cell, value, insensitive=op == "ilike")
    if op == "in":
        if isinstance(value, list | tuple | set):
            values = list(value)
        else:
            values = _split_top_level(str(value).strip("()"))
        return any(_eq(cell, item) for item in values)
    raise NotImplementedError(f"fake Supabase has no filter operator {op!r}")


def _row_matches(row: dict[str, Any], flt: _Filter) -> bool:
    op, column, value, negated = flt
    if op == "or":
        result: bool | None = any(_row_matches(row, sub) for sub in value)
    else:
        result = _apply(op, row.get(column or ""), value)
    if result is None:
        return False
    return not result if negated else result


def _parse_or(text: str) -> list[_Filter]:
    filters: list[_Filter] = []
    for part in _split_top_level(text):
        column, op, value = part.split(".", 2)
        negated = op == "not"
        if negated:
            op, value = value.split(".", 1)
        parsed: Any = _split_top_level(value.strip("()")) if op == "in" else value
        filters.append((op, column, parsed, negated))
    return filters


def _loggable(filters: list[_Filter]) -> list[dict[str, Any]]:
    """Filters as `{column: value}` so the privacy scan sees column names as keys."""
    logged: list[dict[str, Any]] = []
    for op, column, value, negated in filters:
        if op == "or":
            logged.append({"op": "or", "negated": negated, "on": _loggable(value)})
        else:
            logged.append({"op": op, "negated": negated, "on": {column: copy.deepcopy(value)}})
    return logged


def _row_order_key(column: str) -> Any:
    return functools.cmp_to_key(lambda a, b: _compare(a[column], b[column]))


def _ordered(rows: list[dict[str, Any]], orders: list[tuple[str, bool, bool | None]]) -> list:
    result = list(rows)
    for column, desc, nullsfirst in reversed(orders):
        present = [row for row in result if row.get(column) is not None]
        missing = [row for row in result if row.get(column) is None]
        present.sort(key=_row_order_key(column), reverse=desc)
        nulls_first = desc if nullsfirst is None else nullsfirst
        result = missing + present if nulls_first else present + missing
    return result


def _as_rows(payload: Any) -> list[dict[str, Any]]:
    return list(payload) if isinstance(payload, list) else [payload]


@dataclass
class _Response:
    data: Any
    count: int | None = None


class _Query:
    """The part of the supabase-py query builder the services use; anything else raises."""

    def __init__(self, db: "_FakeSupabase", table: str) -> None:
        self._db = db
        self._table = table
        self._verb = "select"
        self._columns = "*"
        self._count: str | None = None
        self._payload: Any = None
        self._minimal = False
        self._on_conflict: str | None = None
        self._filters: list[_Filter] = []
        self._orders: list[tuple[str, bool, bool | None]] = []
        self._limit: int | None = None
        self._offset = 0
        self._negate = False
        self._single = False
        self._maybe_single = False

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        raise NotImplementedError(f"the fake Supabase query builder has no .{name}()")

    # verbs
    def select(self, *columns: str, count: str | None = None, head: bool | None = None) -> Any:
        self._columns = ",".join(columns) if columns else "*"
        self._count = count
        return self

    def insert(
        self,
        payload: Any,
        *,
        count: Any = None,
        returning: Any = None,
        upsert: bool = False,
        default_to_null: bool = True,
    ) -> Any:
        return self._write("upsert" if upsert else "insert", payload, returning)

    def upsert(
        self,
        payload: Any,
        *,
        count: Any = None,
        returning: Any = None,
        ignore_duplicates: bool = False,
        on_conflict: str = "",
        default_to_null: bool = True,
    ) -> Any:
        self._on_conflict = on_conflict or None
        return self._write("upsert", payload, returning)

    def update(self, payload: Any, *, count: Any = None, returning: Any = None) -> Any:
        return self._write("update", payload, returning)

    def delete(self, *, count: Any = None, returning: Any = None) -> Any:
        return self._write("delete", None, returning)

    def _write(self, verb: str, payload: Any, returning: Any) -> Any:
        self._verb = verb
        self._payload = payload
        self._minimal = getattr(returning, "value", returning) == "minimal"
        return self

    # filters
    @property
    def not_(self) -> Any:
        self._negate = True
        return self

    def _filter(self, op: str, column: str, value: Any) -> Any:
        self._filters.append((op, column, value, self._negate))
        self._negate = False
        return self

    def eq(self, column: str, value: Any) -> Any:
        return self._filter("eq", column, value)

    def neq(self, column: str, value: Any) -> Any:
        return self._filter("neq", column, value)

    def gt(self, column: str, value: Any) -> Any:
        return self._filter("gt", column, value)

    def gte(self, column: str, value: Any) -> Any:
        return self._filter("gte", column, value)

    def lt(self, column: str, value: Any) -> Any:
        return self._filter("lt", column, value)

    def lte(self, column: str, value: Any) -> Any:
        return self._filter("lte", column, value)

    def like(self, column: str, pattern: str) -> Any:
        return self._filter("like", column, pattern)

    def ilike(self, column: str, pattern: str) -> Any:
        return self._filter("ilike", column, pattern)

    def is_(self, column: str, value: Any) -> Any:
        return self._filter("is", column, value)

    def in_(self, column: str, values: Any) -> Any:
        return self._filter("in", column, list(values))

    def match(self, query: dict[str, Any]) -> Any:
        for column, value in query.items():
            self.eq(column, value)
        return self

    def filter(self, column: str, operator: str, criteria: Any) -> Any:
        if operator.startswith("not."):
            self._negate = True
            operator = operator[4:]
        return self._filter(operator, column, criteria)

    def or_(self, filters: str, reference_table: str | None = None) -> Any:
        self._filters.append(("or", None, _parse_or(filters), self._negate))
        self._negate = False
        return self

    # modifiers
    def order(
        self,
        column: str,
        *,
        desc: bool = False,
        nullsfirst: bool | None = None,
        foreign_table: str | None = None,
    ) -> Any:
        self._orders.append((column, desc, nullsfirst))
        return self

    def limit(self, size: int, *, foreign_table: str | None = None) -> Any:
        self._limit = size
        return self

    def offset(self, size: int) -> Any:
        self._offset = size
        return self

    def range(self, start: int, end: int, foreign_table: str | None = None) -> Any:
        self._offset, self._limit = start, end - start + 1
        return self

    def single(self) -> Any:
        self._single = True
        return self

    def maybe_single(self) -> Any:
        self._maybe_single = True
        return self

    def execute(self) -> _Response:
        return self._db._execute(self)


class _RpcCall:
    def __init__(self, db: "_FakeSupabase", name: str, params: dict[str, Any]) -> None:
        self._db = db
        self._name = name
        self._params = params

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        raise NotImplementedError(f"the fake rpc() builder has no .{name}()")

    def execute(self) -> _Response:
        return self._db._call_rpc(self._name, self._params)


class _FakeBucket:
    def __init__(self, db: "_FakeSupabase", bucket: str) -> None:
        self._db = db
        self._bucket = bucket

    def get_public_url(self, path: str, options: Any = None) -> str:
        """Pure string building, like storage3's."""
        return f"{_FAKE_SUPABASE_URL}/storage/v1/object/public/{self._bucket}/{path}"

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        def _record(*args: Any, **kwargs: Any) -> Any:
            self._db.storage_ops.append(
                {"bucket": self._bucket, "op": name, "args": args, "kwargs": kwargs}
            )
            return {"path": args[0] if args else None}

        return _record


class _FakeStorage:
    def __init__(self, db: "_FakeSupabase") -> None:
        self._db = db

    def from_(self, bucket: str) -> _FakeBucket:
        return _FakeBucket(self._db, bucket)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)

        def _record(*args: Any, **kwargs: Any) -> Any:
            self._db.storage_ops.append({"op": name, "args": args, "kwargs": kwargs})
            return None

        return _record


class _FakeSupabase:
    """In-memory stand-in for `supabase.Client` with the migrations' constraints and RPCs."""

    def __init__(self) -> None:
        self.schema = _schema()
        self.functions = _functions()
        self.tables: dict[str, list[dict[str, Any]]] = {name: [] for name in self.schema}
        self._sequences = dict.fromkeys(self.schema, 0)
        self.writes: list[dict[str, Any]] = []  # app writes through table()
        self.reads: list[dict[str, Any]] = []
        self.rpc_calls: list[dict[str, Any]] = []
        self.storage_ops: list[dict[str, Any]] = []
        self.storage = _FakeStorage(self)
        self._rpc_failures: dict[str, APIError] = {}
        self._rpcs: dict[str, Callable[..., dict[str, Any]]] = {
            _VERIFY: self._rpc_verify,
            _SUBMIT: self._rpc_submit,
            _ACCEPT: self._rpc_accept,
        }

    # ---- client surface -------------------------------------------------
    def table(self, name: str) -> _Query:
        if name not in self.schema:
            raise _pg_error("42P01", f'relation "public.{name}" does not exist')
        return _Query(self, name)

    def rpc(self, name: str, params: dict[str, Any] | None = None, **_options: Any) -> _RpcCall:
        return _RpcCall(self, name, dict(params or {}))

    # ---- test helpers (not recorded) ------------------------------------
    def seed(self, table: str, **values: Any) -> dict[str, Any]:
        return dict(self._insert(table, [values])[0])

    def rows(self, table: str, **where: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in self._find(table, **where)]

    def fail_next_rpc(self, name: str, error: APIError) -> None:
        self._rpc_failures[name] = error

    # ---- storage engine -------------------------------------------------
    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    def _find(self, table: str, **where: Any) -> list[dict[str, Any]]:
        return [
            row
            for row in self.tables[table]
            if all(_eq(row.get(column), value) for column, value in where.items())
        ]

    def _unknown_columns(self, table: str, names: Any) -> None:
        unknown = sorted(set(names) - set(self.schema[table].columns))
        if unknown:
            raise _pg_error(
                "PGRST204", f"Could not find the '{unknown[0]}' column of '{table}' in the schema"
            )

    def _prepare(self, table: str, values: dict[str, Any]) -> dict[str, Any]:
        self._unknown_columns(table, values)
        row: dict[str, Any] = {}
        for name, column in self.schema[table].columns.items():
            if name in values:
                row[name] = copy.deepcopy(values[name])
            elif column.serial:
                self._sequences[table] += 1
                row[name] = self._sequences[table]
            elif isinstance(column.default, _Raw):
                is_now = column.default.text.upper().startswith(("NOW", "CURRENT_TIMESTAMP"))
                row[name] = self._now() if is_now else None
            elif column.default is not _NO_DEFAULT:
                row[name] = copy.deepcopy(column.default)
            else:
                row[name] = None
            if column.serial and isinstance(row[name], int):
                self._sequences[table] = max(self._sequences[table], row[name])
        return row

    def _check(
        self,
        table: str,
        row: dict[str, Any],
        *,
        ignore: Any = None,
        pending: list[dict[str, Any]] | None = None,
    ) -> None:
        spec = self.schema[table]
        for name, column in spec.columns.items():
            value = row.get(name)
            if value is None:
                if column.not_null:
                    raise _pg_error("23502", f'null value in column "{name}" of relation "{table}"')
                continue
            if column.allowed is not None and value not in column.allowed:
                raise _pg_error("23514", f'"{table}" violates check constraint on "{name}"')
            if column.between is not None and not (
                column.between[0] <= float(value) <= column.between[1]
            ):
                raise _pg_error("23514", f'"{table}" violates check constraint on "{name}"')
        for columns in spec.uniques:
            key = [row.get(column) for column in columns]
            if any(value is None for value in key):
                continue  # NULLs never conflict; this also covers the partial index
            for other in [*self.tables[table], *(pending or [])]:
                if other is ignore or other is row:
                    continue
                if all(_eq(other.get(c), v) for c, v in zip(columns, key, strict=True)):
                    raise _pg_error(
                        "23505",
                        f"duplicate key value violates unique constraint on {table}"
                        f" ({', '.join(columns)})",
                        f"Key ({', '.join(columns)}) already exists.",
                    )

    def _insert(self, table: str, values: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in values:
            row = self._prepare(table, item)
            self._check(table, row, pending=rows)
            rows.append(row)
        self.tables[table].extend(rows)
        return rows

    def _insert_unless_conflict(
        self, table: str, values: dict[str, Any], target: tuple[str, ...]
    ) -> None:
        """`INSERT ... ON CONFLICT (target) DO NOTHING`."""
        if self._find(table, **{column: values[column] for column in target}):
            return
        self._insert(table, [values])

    def _update(self, table: str, row: dict[str, Any], changes: dict[str, Any]) -> None:
        self._unknown_columns(table, changes)
        candidate = {**row, **copy.deepcopy(changes)}
        self._check(table, candidate, ignore=row)
        row.update(candidate)

    def _check_filter_columns(self, table: str, filters: list[_Filter]) -> None:
        for op, column, value, _negated in filters:
            if op == "or":
                self._check_filter_columns(table, value)
            elif column not in self.schema[table].columns:
                raise _pg_error("42703", f"column {table}.{column} does not exist")

    def _project(self, table: str, row: dict[str, Any], columns: str) -> dict[str, Any]:
        if columns.strip() in ("", "*"):
            return dict(row)
        projected: dict[str, Any] = {}
        for name in (part.strip() for part in columns.split(",")):
            if "(" in name or ":" in name:
                raise NotImplementedError(f"embedded or aliased select {name!r}")
            if name not in self.schema[table].columns:
                raise _pg_error("42703", f"column {table}.{name} does not exist")
            projected[name] = row.get(name)
        return projected

    def _matching(self, table: str, filters: list[_Filter]) -> list[dict[str, Any]]:
        return [row for row in self.tables[table] if all(_row_matches(row, f) for f in filters)]

    def _execute(self, query: _Query) -> _Response:
        table = query._table
        self._check_filter_columns(table, query._filters)
        logged = _loggable(query._filters)
        if query._verb == "select":
            self.reads.append({"table": table, "filters": logged})
            matched = self._matching(table, query._filters)
            ordered = _ordered(matched, query._orders)[query._offset :]
            if query._limit is not None:
                ordered = ordered[: query._limit]
            data: Any = [self._project(table, row, query._columns) for row in ordered]
            if query._single or query._maybe_single:
                if len(data) > 1 or (query._single and not data):
                    raise _pg_error("PGRST116", "JSON object requested, multiple (or no) rows")
                data = data[0] if data else None
            return _Response(data, len(matched) if query._count else None)

        self.writes.append(
            {
                "table": table,
                "op": query._verb,
                "payload": copy.deepcopy(query._payload),
                "filters": logged,
            }
        )
        if query._verb == "insert":
            changed = self._insert(table, _as_rows(query._payload))
        elif query._verb == "upsert":
            changed = []
            target = _columns_list(query._on_conflict or "id")
            for item in _as_rows(query._payload):
                existing = [
                    row
                    for row in self.tables[table]
                    if all(c in item and _eq(row.get(c), item[c]) for c in target)
                ]
                if existing:
                    self._update(table, existing[0], item)
                    changed.append(existing[0])
                else:
                    changed.extend(self._insert(table, [item]))
        elif query._verb == "update":
            changed = self._matching(table, query._filters)
            for row in changed:
                self._update(table, row, query._payload)
        else:
            changed = self._matching(table, query._filters)
            self.tables[table] = [
                row for row in self.tables[table] if not any(row is c for c in changed)
            ]
        return _Response([] if query._minimal else [dict(row) for row in changed])

    # ---- RPCs: each mirrors 0002 and runs as one transaction ------------
    def _call_rpc(self, name: str, params: dict[str, Any]) -> _Response:
        self.rpc_calls.append({"name": name, "params": copy.deepcopy(params)})
        function = self.functions.get(name)
        names = {p.name for p in function.params} if function else set()
        required = {p.name for p in function.params if not p.has_default} if function else set()
        if function is None or set(params) - names or required - set(params):
            raise _pg_error(
                "PGRST202",
                f"Could not find the function public.{name}({', '.join(sorted(params))})",
            )
        failure = self._rpc_failures.pop(name, None)
        if failure is not None:
            raise failure
        args = {p.name: params[p.name] if p.name in params else p.default for p in function.params}
        snapshot = copy.deepcopy(self.tables)
        try:
            return _Response(self._rpcs[name](**args))
        except Exception:
            self.tables = snapshot  # a RAISE rolls the whole function back
            raise

    def _rpc_verify(self, p_participation_id: Any, p_user_id: Any, p_method: Any) -> dict:
        found = self._find("participations", id=p_participation_id, user_id=p_user_id)
        if not found:
            raise _raise_exception("PARTICIPATION_NOT_FOUND")
        participation = found[0]
        if participation["status"] in ("verified", "completed"):
            raise _raise_exception("ALREADY_VERIFIED")
        self._update(
            "participations",
            participation,
            {"status": "verified", "verification_method": p_method, "verified_at": self._now()},
        )
        event_id = participation["event_id"]
        self._insert_unless_conflict(
            "badges",
            {
                "user_id": p_user_id,
                "event_id": event_id,
                "badge_type": "participation",
                "badge_name": "참여 뱃지",
                "badge_name_ja": "参加バッジ",
                "badge_image": "/static/badges/badge-participation.svg",
            },
            ("user_id", "event_id", "badge_type"),
        )
        badge = self._find(
            "badges", user_id=p_user_id, event_id=event_id, badge_type="participation"
        )[0]
        return {
            "participation_id": p_participation_id,
            "event_id": event_id,
            "status": "verified",
            "participation_badge_id": badge["id"],
        }

    def _rpc_submit(
        self,
        p_user_id: Any,
        p_mission_id: Any,
        p_submission_type: Any,
        p_text_content: Any,
        p_image_url: Any,
    ) -> dict:
        missions = [m for m in self._find("missions", id=p_mission_id) if m["is_published"]]
        if not missions:
            raise _raise_exception("MISSION_NOT_FOUND")
        event_id = missions[0]["event_id"]
        participations = self._find("participations", user_id=p_user_id, event_id=event_id)
        status = participations[0]["status"] if participations else None
        if status not in ("verified", "completed"):
            raise _raise_exception("NOT_VERIFIED")
        if self._find("mission_submissions", user_id=p_user_id, mission_id=p_mission_id):
            raise _raise_exception("ALREADY_SUBMITTED")
        submission = self._insert(
            "mission_submissions",
            [
                {
                    "mission_id": p_mission_id,
                    "user_id": p_user_id,
                    "submission_type": p_submission_type,
                    "text_content": p_text_content,
                    "image_url": p_image_url,
                    "verification_status": "approved",
                }
            ],
        )[0]
        by_id = {m["id"]: m for m in self.tables["missions"]}
        required = {
            m["id"]
            for m in self.tables["missions"]
            if _eq(m["event_id"], event_id) and m["required"] is True and m["is_published"] is True
        }
        mine = self._find("mission_submissions", user_id=p_user_id)
        completed = sum(
            1
            for s in mine
            if s["mission_id"] in required and s["verification_status"] == "approved"
        )
        result: dict[str, Any] = {
            "submission_id": submission["id"],
            "event_id": event_id,
            "completed_required": completed,
            "total_required": len(required),
            "is_all_completed": False,
            "complete_badge_id": None,
            "experience_card_id": None,
        }
        if required and completed >= len(required):
            result["is_all_completed"] = True
            for participation in participations:
                self._update("participations", participation, {"status": "completed"})
            self._insert_unless_conflict(
                "badges",
                {
                    "user_id": p_user_id,
                    "event_id": event_id,
                    "badge_type": "complete",
                    "badge_name": "완전 정복 뱃지",
                    "badge_name_ja": "完全制覇バッジ",
                    "badge_image": "/static/badges/badge-complete.svg",
                },
                ("user_id", "event_id", "badge_type"),
            )
            complete = self._find(
                "badges", user_id=p_user_id, event_id=event_id, badge_type="complete"
            )[0]
            first = self._find(
                "badges", user_id=p_user_id, event_id=event_id, badge_type="participation"
            )
            event = self._find("events", id=event_id)[0]
            photos = sorted(
                (
                    s
                    for s in mine
                    if _eq(by_id[s["mission_id"]]["event_id"], event_id)
                    and s["image_url"] is not None
                ),
                key=lambda s: _key(s["submitted_at"]),
            )
            self._insert_unless_conflict(
                "experience_cards",
                {
                    "user_id": p_user_id,
                    "event_id": event_id,
                    "participation_badge_id": first[0]["id"] if first else None,
                    "complete_badge_id": complete["id"],
                    "event_image": event.get("image_url"),
                    "user_image": photos[0]["image_url"] if photos else None,
                    "event_date": event.get("start_date"),
                    "venue": event.get("venue_name"),
                    "venue_ja": event.get("venue_name_ja"),
                },
                ("user_id", "event_id"),
            )
            card = self._find("experience_cards", user_id=p_user_id, event_id=event_id)[0]
            result["complete_badge_id"] = complete["id"]
            result["experience_card_id"] = card["id"]
        return result

    def _rpc_accept(self, p_post_id: Any, p_request_id: Any, p_author_id: Any) -> dict:
        posts = self._find("companion_posts", id=p_post_id)
        if not posts:
            raise _raise_exception("POST_NOT_FOUND")
        post = posts[0]
        if not _eq(post["author_id"], p_author_id):
            raise _raise_exception("NOT_AUTHOR")
        if _compare(post["meet_at"], self._now()) <= 0:
            raise _raise_exception("POST_CLOSED")
        requests = self._find("companion_requests", id=p_request_id, post_id=p_post_id)
        if not requests:
            raise _raise_exception("REQUEST_NOT_FOUND")
        request = requests[0]
        if request["status"] != "PENDING":
            raise _raise_exception("REQUEST_NOT_PENDING")
        count = len(self._find("companion_members", post_id=p_post_id))
        if count >= post["capacity"]:
            raise _raise_exception("POST_FULL")
        seats = _sql_seats()
        seat = seats[count] if count < len(seats) else None  # v_seats[count + 1], 1-based
        self._insert(
            "companion_members",
            [{"post_id": p_post_id, "user_id": request["user_id"], "seat": seat}],
        )
        now = self._now()
        self._update("companion_requests", request, {"status": "ACCEPTED", "decided_at": now})
        if count + 1 >= post["capacity"]:
            for other in self._find("companion_requests", post_id=p_post_id, status="PENDING"):
                self._update("companion_requests", other, {"status": "REJECTED", "decided_at": now})
        return {
            "post_id": p_post_id,
            "request_id": p_request_id,
            "assigned_seat": seat,
            "member_count": count + 1,
        }


# ==========================================================================
# Assertion helpers
# ==========================================================================

_CODE_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*$")
_GPS_KEY_RE = re.compile(
    r"(?:^|_)(?:lat|lng|lon|latitude|longitude|accuracy|coords?|coordinates|geom|geog|location)"
    r"(?:_|$)"
)
_COORD_COLUMN_RE = re.compile(
    r"(?:^|_)(?:lat|lng|lon|latitude|longitude|accuracy|coords?|coordinates|geom|geog|location"
    r"|gps)(?:_|$)"
)


def _error_body(response: httpx.Response) -> dict[str, Any]:
    """The `{code, message, field?, detail?}` envelope of SPEC 1, and nothing else."""
    body = response.json()
    assert isinstance(body, dict), body
    assert set(body) <= {"code", "message", "field", "detail"}, body
    assert isinstance(body.get("code"), str) and _CODE_RE.match(body["code"]), body
    assert isinstance(body.get("message"), str) and body["message"], body
    assert "field" not in body or isinstance(body["field"], str), body
    return body


def _assert_error(response: httpx.Response, status: int, code: str | None = None) -> dict:
    assert response.status_code == status, response.text
    body = _error_body(response)
    if code is not None:
        assert body["code"] == code, body
    return body


def _snake(key: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", key).lower()


def _walk(value: Any, key: str | None = None) -> Iterator[tuple[str | None, Any]]:
    yield key, value
    if isinstance(value, dict):
        for child_key, child in value.items():
            yield from _walk(child, str(child_key))
    elif isinstance(value, list | tuple | set | frozenset):
        for item in value:
            yield from _walk(item, key)


def _raw_gps_hits(haystack: Any, raw: tuple[float, ...]) -> list[str]:
    """Every place a GPS-like key or one of the submitted numbers shows up."""
    hits: list[str] = []
    needles = [repr(number) for number in raw]
    for key, value in _walk(haystack):
        if key is not None and _GPS_KEY_RE.search(_snake(key)):
            hits.append(f"key {key!r}")
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, int | float):
            if any(math.isclose(float(value), n, rel_tol=0.0, abs_tol=1e-9) for n in raw):
                hits.append(f"value {value!r} under {key!r}")
        elif isinstance(value, str | bytes):
            text = value.decode("latin-1") if isinstance(value, bytes) else value
            hits.extend(f"text {needle!r} under {key!r}" for needle in needles if needle in text)
    return hits


def _sent_to_db(fake: _FakeSupabase) -> dict[str, Any]:
    """Everything the app handed to the database or Storage."""
    return {
        "writes": fake.writes,
        "rpc_params": [call["params"] for call in fake.rpc_calls],
        "read_filters": [read["filters"] for read in fake.reads],
        "storage": fake.storage_ops,
    }


def _log_hits(records: list[logging.LogRecord], needles: list[str]) -> list[str]:
    """Needles found in records at INFO or above (message and formatted traceback)."""
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    hits: list[str] = []
    for record in records:
        if record.levelno < logging.INFO:
            continue
        if record.name.startswith(("httpx", "httpcore")):
            continue
        text = formatter.format(record)
        hits.extend(f"{record.name}: {needle!r}" for needle in needles if needle in text)
    return hits


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6_371_000.0 * math.asin(math.sqrt(a))


_RPC_OWNED_TABLES = ("badges", "experience_cards", "companion_members", "mission_submissions")
_RPC_OWNED_COLUMNS = {
    "participations": {"status", "verified_at", "verification_method"},
    "companion_requests": {"status", "decided_at"},
}


def _direct_rpc_owned_writes(fake: _FakeSupabase) -> list[dict[str, Any]]:
    """App table writes that belong inside an RPC transaction (INV-7)."""
    bad: list[dict[str, Any]] = []
    for write in fake.writes:
        if write["table"] in _RPC_OWNED_TABLES:
            bad.append(write)
            continue
        owned = _RPC_OWNED_COLUMNS.get(write["table"])
        if owned and write["op"] != "delete":
            keys = {key for row in _as_rows(write["payload"]) for key in row}
            if keys & owned:
                bad.append(write)
    return bad


def _assert_rpc_call(fake: _FakeSupabase, rpc: str, expected: dict[str, Any]) -> None:
    calls = [call for call in fake.rpc_calls if call["name"] == rpc]
    assert len(calls) == 1, fake.rpc_calls
    params = calls[0]["params"]
    sql_names = {param.name for param in _functions()[rpc].params}
    assert set(params) == sql_names, f"app sends {sorted(params)}, 0002 takes {sorted(sql_names)}"
    assert params == expected


def _assert_seats_valid(fake: _FakeSupabase, post_id: int, capacity: int) -> None:
    members = fake.rows("companion_members", post_id=post_id)
    seats = [member["seat"] for member in members]
    assert len(seats) == len(set(seats)) <= capacity, seats
    assert set(seats) <= set(_SEATS), seats
    assert len({member["user_id"] for member in members}) == len(members), members


def _code_for_auto_rejected_request() -> str:
    """A REJECTED request on a full post fails on whichever check 0002 runs first."""
    order = _raise_codes(_functions()[_ACCEPT])
    return min(("REQUEST_NOT_PENDING", "POST_FULL"), key=order.index)


# ==========================================================================
# Fixtures and arrangement helpers
# ==========================================================================

_CLIENT_NUMBERS = itertools.count(1)


@pytest.fixture(autouse=True)
def _hermetic_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in _HERMETIC_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)  # read by the OpenAI SDK itself
    get_settings.cache_clear()
    reset_supabase_client()
    yield
    get_settings.cache_clear()
    reset_supabase_client()


@pytest.fixture
def rpc_fake() -> _FakeSupabase:
    return _FakeSupabase()


@pytest.fixture
def rpc_api(rpc_fake: _FakeSupabase) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_supabase] = lambda: rpc_fake
    number = next(_CLIENT_NUMBERS)
    # A client address of its own, so no in-process per-ip rate limit is shared between tests.
    address = (f"10.66.{number // 250}.{number % 250 + 1}", 50000)
    return TestClient(app, raise_server_exceptions=False, client=address)


@dataclass
class _Clock:
    now: datetime = _DEMO_NOW

    def set(self, iso: str) -> None:
        self.now = datetime.fromisoformat(iso)


@pytest.fixture
def rpc_clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Freeze the documented clock seam of the verify service."""
    clock = _Clock()
    monkeypatch.setattr("app.services.participations.current_time", lambda: clock.now)
    return clock


def _bearer(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)[0]}"}


def _iso_in(*, days: float = 0, hours: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(days=days, hours=hours)).isoformat()


def _seed_users(fake: _FakeSupabase, *user_ids: int) -> None:
    for user_id in user_ids:
        if not fake.rows("users", id=user_id):
            fake.seed("users", id=user_id, display_name=f"user-{user_id}")


def _seed_event(fake: _FakeSupabase, **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "title": "신촌 한일 컬처 데모 페스타",
        "title_ja": "新村・日韓カルチャー体験フェスタ",
        "category": "festival",
        "area": "mapo-seodaemun",
        "region": "서대문구",
        "start_date": "2026-11-26T00:00:00+09:00",
        "end_date": "2026-12-05T23:59:00+09:00",
        "venue_name": "KOREC 신촌",
        "venue_name_ja": "KOREC 新村",
        "lat": _EVENT_LAT,
        "lng": _EVENT_LNG,
        "verification_radius": 500,
    }
    values.update(overrides)
    return fake.seed("events", **values)


def _participation_world(
    fake: _FakeSupabase, status: str = "joined"
) -> tuple[dict[str, Any], dict[str, Any]]:
    _seed_users(fake, _USER_A)
    event = _seed_event(fake)
    verified = status != "joined"
    participation = fake.seed(
        "participations",
        user_id=_USER_A,
        event_id=event["id"],
        status=status,
        verification_method="gps" if verified else None,
        verified_at="2026-11-29T01:00:00+00:00" if verified else None,
    )
    return event, participation


def _seed_mission(
    fake: _FakeSupabase,
    event_id: int,
    method: str,
    *,
    sort_order: int,
    required: bool = True,
    published: bool = True,
) -> dict[str, Any]:
    return fake.seed(
        "missions",
        event_id=event_id,
        title=f"mission-{sort_order}",
        verification_method=method,
        required=required,
        is_published=published,
        sort_order=sort_order,
    )


def _photo_url(user_id: int, name: str) -> str:
    return f"{_FAKE_SUPABASE_URL}/storage/v1/object/public/{_BUCKET}/uploads/{user_id}/{name}.jpg"


def _companion_world(
    fake: _FakeSupabase,
    *,
    capacity: int = 2,
    requesters: tuple[int, ...] = (_USER_B, _USER_C),
    meet_at: str | None = None,
    seated: tuple[tuple[int, str], ...] = (),
) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    _seed_users(fake, _USER_A, *requesters, *(user for user, _seat in seated))
    event = _seed_event(fake)
    post = fake.seed(
        "companion_posts",
        event_id=event["id"],
        author_id=_USER_A,
        intro="一緒に行きましょう",
        meet_at=meet_at or _iso_in(days=2),
        capacity=capacity,
    )
    fake.seed("companion_members", post_id=post["id"], user_id=_USER_A, seat="1A")
    for user, seat in seated:
        fake.seed("companion_members", post_id=post["id"], user_id=user, seat=seat)
    requests = {
        user: fake.seed("companion_requests", post_id=post["id"], user_id=user)
        for user in requesters
    }
    return post, requests


def _accept_url(post: dict[str, Any], request: dict[str, Any]) -> str:
    return f"/api/companions/{post['id']}/requests/{request['id']}/accept"


def _arrange_rpc_route(fake: _FakeSupabase, rpc: str) -> tuple[str, dict[str, Any] | None]:
    """Valid preconditions so the route reaches its RPC; returns `(url, json body)`."""
    if rpc == _VERIFY:
        _event, participation = _participation_world(fake)
        return f"/api/participations/{participation['id']}/verify", _GPS_NEAR
    if rpc == _SUBMIT:
        event, _participation = _participation_world(fake, status="verified")
        mission = _seed_mission(fake, event["id"], "text", sort_order=1)
        return f"/api/missions/{mission['id']}/submissions", {
            "submissionType": "text",
            "text": "楽しい",
        }
    post, requests = _companion_world(fake)
    return _accept_url(post, requests[_USER_B]), None


# ==========================================================================
# 1. INV-6: the user's raw GPS fix is never persisted
# ==========================================================================

_GPS_SCENARIOS = [
    pytest.param("joined", None, _GPS_NEAR, None, 200, None, id="success"),
    pytest.param("joined", None, _GPS_FAR, None, 400, "OUT_OF_RANGE", id="out-of-range"),
    pytest.param("joined", None, _GPS_LOW_ACCURACY, None, 400, "LOW_ACCURACY", id="low-accuracy"),
    pytest.param(
        "joined",
        "2026-11-20T12:00:00+09:00",
        _GPS_NEAR,
        None,
        400,
        "EVENT_NOT_STARTED",
        id="event-not-started",
    ),
    pytest.param(
        "joined", "2026-12-07T12:00:00+09:00", _GPS_NEAR, None, 400, "EVENT_ENDED", id="event-ended"
    ),
    pytest.param("verified", None, _GPS_NEAR, None, 409, "ALREADY_VERIFIED", id="already-verified"),
    pytest.param(
        "joined",
        None,
        _GPS_NEAR,
        _raise_exception("ALREADY_VERIFIED"),
        409,
        "ALREADY_VERIFIED",
        id="already-verified-inside-rpc",
    ),
    pytest.param(
        "joined",
        None,
        _GPS_NEAR,
        _pg_error("XX000", "simulated database failure"),
        500,
        "INTERNAL_ERROR",
        id="rpc-unexpected-db-error",
    ),
    pytest.param(
        "joined", None, _GPS_INVALID, None, 400, "VALIDATION_ERROR", id="invalid-latitude"
    ),
]


@pytest.mark.parametrize(("status", "now", "gps", "rpc_error", "http", "code"), _GPS_SCENARIOS)
def test_verify_never_persists_or_logs_raw_gps(
    rpc_fake: _FakeSupabase,
    rpc_api: TestClient,
    rpc_clock: _Clock,
    caplog: pytest.LogCaptureFixture,
    status: str,
    now: str | None,
    gps: dict[str, float],
    rpc_error: APIError | None,
    http: int,
    code: str | None,
) -> None:
    """INV-6, SPEC 5.2: the fix lives in memory only, on success and on every failure path."""
    caplog.set_level(logging.DEBUG)
    _event, participation = _participation_world(rpc_fake, status=status)
    if now is not None:
        rpc_clock.set(now)
    if rpc_error is not None:
        rpc_fake.fail_next_rpc(_VERIFY, rpc_error)

    response = rpc_api.post(
        f"/api/participations/{participation['id']}/verify", json=gps, headers=_bearer(_USER_A)
    )

    raw = (gps["latitude"], gps["longitude"], gps["accuracy"])
    if code is None:
        assert response.status_code == http, response.text
        body = response.json()
        assert set(body) == {
            "participationId",
            "eventId",
            "status",
            "distanceMeters",
            "verifiedAt",
            "participationBadge",
        }
        assert body["status"] == "verified"
        expected = _haversine_m(raw[0], raw[1], _EVENT_LAT, _EVENT_LNG)
        assert isinstance(body["distanceMeters"], int)
        assert abs(body["distanceMeters"] - expected) <= 1
    else:
        body = _assert_error(response, http, code)
        if code == "OUT_OF_RANGE":
            assert set(body["detail"]) == {"distanceMeters", "radiusMeters"}
            assert body["detail"]["radiusMeters"] == 500
    assert _raw_gps_hits(_sent_to_db(rpc_fake), raw) == []
    assert _raw_gps_hits(body, raw) == [], "the response echoes the raw fix"
    assert _log_hits(caplog.records, [repr(number) for number in raw]) == []


def test_event_distance_sort_keeps_the_users_location_out_of_the_database(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """The same rule for `GET /api/events?sort=distance&lat&lng`: distance is computed in memory."""
    caplog.set_level(logging.DEBUG)
    _seed_event(rpc_fake, start_date=_iso_in(days=-1), end_date=_iso_in(days=30))
    user = (37.556123, 126.936456)

    response = rpc_api.get(
        "/api/events", params={"sort": "distance", "lat": user[0], "lng": user[1]}
    )

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 1 and isinstance(items[0]["distance"], int)
    assert rpc_fake.writes == []
    assert _raw_gps_hits(_sent_to_db(rpc_fake), user) == []
    assert _log_hits(caplog.records, [repr(number) for number in user]) == []


def test_no_table_besides_events_can_hold_coordinates() -> None:
    """0001: `participations` has no coordinate or accuracy column; only `events` has lat/lng."""
    tables = _schema()
    participations = tables["participations"]
    assert [name for name in participations.columns if _COORD_COLUMN_RE.search(name)] == []
    assert [c.name for c in participations.columns.values() if c.sql_type in _FLOAT_TYPES] == []
    holders = {
        (table.name, column)
        for table in tables.values()
        for column in table.columns
        if _COORD_COLUMN_RE.search(column)
    }
    assert holders == {("events", "lat"), ("events", "lng")}
    for name, sql in _all_migrations():
        added = re.findall(r"ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", sql, re.I)
        assert [column for column in added if _COORD_COLUMN_RE.search(column.lower())] == [], name


@pytest.mark.parametrize("rpc", list(_RPC_PARAMS))
def test_rpc_signatures_take_no_coordinates(rpc: str) -> None:
    params = _functions()[rpc].params
    assert [p.name for p in params if _COORD_COLUMN_RE.search(p.name)] == []
    assert [p.name for p in params if p.sql_type in _FLOAT_TYPES] == []


# ==========================================================================
# 2. INV-7: the RPC definitions and the SQL around them
# ==========================================================================


@pytest.mark.parametrize("rpc", list(_RPC_PARAMS))
def test_rpc_signature_matches_design(rpc: str) -> None:
    """DESIGN 4: parameter names and order, `RETURNS JSONB`, `LANGUAGE plpgsql`, BIGINT ids."""
    defined: dict[str, _Function] = {}
    _parse_functions(_migration("0002"), defined)
    assert rpc in defined, f"{rpc} is not defined in 0002"
    function = defined[rpc]
    assert tuple(param.name for param in function.params) == _RPC_PARAMS[rpc]
    assert function.returns == "JSONB"
    assert function.language == "plpgsql"
    ids = [param for param in function.params if param.name.endswith("_id")]
    assert ids and {param.sql_type for param in ids} == {"BIGINT"}
    assert _functions()[rpc] == function, "a later migration redefines the RPC"


@pytest.mark.parametrize("rpc", list(_RPC_PARAMS))
def test_rpc_raise_codes_match_design_spec_and_the_fake(rpc: str) -> None:
    codes = _raise_codes(_functions()[rpc])
    assert set(_SPEC_RPC_ERRORS[rpc]) - set(codes) == set(), "a DESIGN RAISE code is missing"
    assert set(codes) - set(_SPEC_RPC_ERRORS[rpc]) == set(), "a RAISE code has no SPEC'd error"
    assert tuple(codes) == _FAKE_RAISE_ORDER[rpc], (
        "the fake RPC in this file no longer mirrors 0002"
    )


@pytest.mark.parametrize(
    ("rpc", "table", "decision"),
    [
        pytest.param(_VERIFY, "participations", "ALREADY_VERIFIED", id="verify-participation"),
        pytest.param(_ACCEPT, "companion_posts", "POST_FULL", id="accept-post"),
        pytest.param(_ACCEPT, "companion_requests", "REQUEST_NOT_PENDING", id="accept-request"),
    ],
)
def test_rpc_locks_the_row_before_deciding(rpc: str, table: str, decision: str) -> None:
    """DESIGN 4.1/4.3: `SELECT ... FOR UPDATE` serializes concurrent calls on the same row."""
    body = _squash(_functions()[rpc].body)
    lock = re.search(rf"\bFROM\s+{table}\b[^;]*?\bFOR\s+UPDATE\b", body, re.I)
    assert lock, f"{rpc} does not lock {table} with SELECT ... FOR UPDATE"
    decided_at = body.find(f"RAISE EXCEPTION '{decision}'")
    assert 0 <= lock.start() < decided_at


def test_verify_rpc_only_touches_the_callers_participation() -> None:
    selects = _body_statements(_functions()[_VERIFY], r"\bSELECT\b[^;]*\bFROM\s+participations\b")
    assert selects and re.search(r"\buser_id\s*=\s*p_user_id\b", selects[0], re.I), selects


@pytest.mark.parametrize(
    ("rpc", "writes"),
    [
        pytest.param(_VERIFY, {("UPDATE", "participations"), ("INSERT", "badges")}, id="verify"),
        pytest.param(
            _SUBMIT,
            {
                ("INSERT", "mission_submissions"),
                ("UPDATE", "participations"),
                ("INSERT", "badges"),
                ("INSERT", "experience_cards"),
            },
            id="submit",
        ),
        pytest.param(
            _ACCEPT,
            {("INSERT", "companion_members"), ("UPDATE", "companion_requests")},
            id="accept",
        ),
    ],
)
def test_rpc_owns_every_write_of_its_flow(rpc: str, writes: set[tuple[str, str]]) -> None:
    """INV-7: status changes and reward rows are written inside the one RPC transaction."""
    body = _squash(_functions()[rpc].body)
    found = {
        ("INSERT" if verb.upper().startswith("INSERT") else "UPDATE", table.lower())
        for verb, table in re.findall(r"\b(INSERT\s+INTO|(?<!FOR\s)UPDATE)\s+(\w+)", body, re.I)
    }
    assert writes <= found, f"missing from {rpc}: {sorted(writes - found)}"


@pytest.mark.parametrize(
    ("rpc", "table", "badge_type"),
    [
        pytest.param(_VERIFY, "badges", "participation", id="verify-participation-badge"),
        pytest.param(_SUBMIT, "badges", "complete", id="submit-complete-badge"),
        pytest.param(_SUBMIT, "experience_cards", None, id="submit-experience-card"),
    ],
)
def test_reward_insert_ignores_duplicates_on_its_unique_key(
    rpc: str, table: str, badge_type: str | None
) -> None:
    """DESIGN 4: `ON CONFLICT (...) DO NOTHING` on a real, non-partial UNIQUE of 0001."""
    statements = _body_statements(_functions()[rpc], rf"\bINSERT\s+INTO\s+{table}\b")
    assert len(statements) == 1, statements
    insert = _parse_insert(statements[0])
    conflict = re.fullmatch(r"ON\s+CONFLICT\s*\(([^)]*)\)\s*DO\s+NOTHING", insert.tail, re.I)
    assert conflict, f"{rpc}: INSERT INTO {table} must end with ON CONFLICT (...) DO NOTHING"
    target = frozenset(_columns_list(conflict.group(1)))
    assert target in {frozenset(u) for u in _schema()[table].uniques}, target
    assert target not in _schema()[table].partial, "the conflict target must not be partial"
    if badge_type is not None:
        row = _insert_row(insert)
        assert row["badge_type"] == badge_type
        image = row.get("badge_image")
        assert isinstance(image, str) and (_ROOT / "app" / image.lstrip("/")).is_file(), image


@pytest.mark.parametrize(
    ("rpc", "table"), [(_SUBMIT, "mission_submissions"), (_ACCEPT, "companion_members")]
)
def test_rpc_primary_insert_does_not_swallow_duplicates(rpc: str, table: str) -> None:
    """A swallowed duplicate would turn a second submission or seat into a silent success."""
    statements = _body_statements(_functions()[rpc], rf"\bINSERT\s+INTO\s+{table}\b")
    assert len(statements) == 1, statements
    assert "ON CONFLICT" not in statements[0].upper()


def test_submit_rpc_completion_counts_published_required_missions() -> None:
    body = _squash(_functions()[_SUBMIT].body)
    total = re.search(r"COUNT\(\*\)\s+INTO\s+(\w+)\s+FROM\s+missions\s+WHERE\s+([^;]*)", body, re.I)
    done = re.search(
        r"COUNT\(\*\)\s+INTO\s+(\w+)\s+FROM\s+mission_submissions\b([^;]*)", body, re.I
    )
    assert total and done, "the RPC must count required and completed missions"
    for clause in (total.group(2), done.group(2)):
        assert re.search(r"\brequired\s*=\s*TRUE\b", clause, re.I), clause
        assert re.search(r"\bis_published\s*=\s*TRUE\b", clause, re.I), clause
    assert re.search(r"verification_status\s*=\s*'approved'", done.group(2), re.I)
    gate = rf"IF\s+{total.group(1)}\s*>\s*0\s+AND\s+{done.group(1)}\s*>=\s*{total.group(1)}\s+THEN"
    assert re.search(gate, body, re.I), "completion needs >= 1 required mission, all of them done"


def test_accept_rpc_checks_capacity_before_seating_and_auto_rejects_when_full() -> None:
    """DESIGN 4.3: count -> POST_FULL -> seat insert -> ACCEPTED -> remaining PENDING REJECTED."""
    body = _squash(_functions()[_ACCEPT].body)
    count = re.search(
        r"COUNT\(\*\)\s+INTO\s+(\w+)\s+FROM\s+companion_members\s+WHERE\s+post_id\s*=\s*p_post_id",
        body,
        re.I,
    )
    assert count, "the RPC must count the post's members"
    counter = count.group(1)
    full = re.search(rf"IF\s+{counter}\s*>=\s*(\w+)\s+THEN\s+RAISE\s+EXCEPTION\s+'POST_FULL'", body)
    assert full, "POST_FULL must be raised when the member count reaches the capacity"
    capacity = full.group(1)
    assert re.search(
        rf"SELECT[^;]*\bcapacity\b[^;]*\bINTO\b[^;]*\b{capacity}\b[^;]*\bFROM\s+companion_posts\b",
        body,
        re.I,
    ), "the capacity compared with must be the post's capacity"
    seat = re.search(r"INSERT\s+INTO\s+companion_members\b", body, re.I)
    accepted = re.search(
        r"UPDATE\s+companion_requests\s+SET\s+status\s*=\s*'ACCEPTED'[^;]*WHERE\s+id\s*=\s*p_request_id",
        body,
        re.I,
    )
    rejected = re.search(
        r"IF\s+([^;]*?)\s+THEN\s+UPDATE\s+companion_requests\s+SET\s+status\s*=\s*'REJECTED'"
        r"[^;]*?WHERE\s+([^;]*)",
        body,
        re.I,
    )
    assert seat and accepted and rejected
    assert count.start() < full.start() < seat.start() < accepted.start() < rejected.start()
    condition, where = rejected.group(1), rejected.group(2)
    assert counter in condition and capacity in condition, condition
    assert re.search(r"\bpost_id\s*=\s*p_post_id\b", where, re.I), where
    assert re.search(r"\bstatus\s*=\s*'PENDING'", where, re.I), where


def test_seat_labels_agree_across_sql_and_app() -> None:
    assert _sql_seats() == _SEATS
    assert set(_schema()["companion_members"].columns["seat"].allowed or ()) == set(_SEATS)
    assert tuple(APP_SEATS) == _SEATS


@pytest.mark.parametrize(
    ("table", "columns"),
    [
        ("participations", ("user_id", "event_id")),
        ("mission_submissions", ("user_id", "mission_id")),
        ("badges", ("user_id", "event_id", "badge_type")),
        ("experience_cards", ("user_id", "event_id")),
        ("companion_members", ("post_id", "user_id")),
        ("companion_members", ("post_id", "seat")),
        ("companion_requests", ("post_id", "user_id")),
    ],
)
def test_idempotency_is_backed_by_a_unique_constraint(table: str, columns: tuple[str, ...]) -> None:
    spec = _schema()[table]
    target = frozenset(columns)
    assert target in {frozenset(unique) for unique in spec.uniques}, spec.uniques
    assert target not in spec.partial, "a partial unique does not guarantee idempotency"


def test_check_constraints_bound_seats_capacity_and_statuses() -> None:
    tables = _schema()
    assert tables["companion_posts"].columns["capacity"].between == (2.0, 4.0)
    allowed = {
        ("companion_members", "seat"): set(_SEATS),
        ("companion_requests", "status"): {"PENDING", "ACCEPTED", "REJECTED"},
        ("participations", "status"): {"joined", "verified", "completed"},
        ("badges", "badge_type"): {"participation", "complete"},
    }
    for (table, column), values in allowed.items():
        assert set(tables[table].columns[column].allowed or ()) == values, (table, column)


def test_rls_is_enabled_on_every_table_created_in_0001() -> None:
    created: dict[str, _Table] = {}
    _parse_schema(_migration("0001"), created)
    assert created, "0001 creates no tables"
    enabled = {
        name.lower()
        for name in re.findall(
            r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:public\.)?(\w+)\s+ENABLE\s+ROW\s+"
            r"LEVEL\s+SECURITY",
            _migration("0004"),
            re.I,
        )
    }
    assert set(created) - enabled == set()
    # A table added later enables RLS in its own migration (0007 does).
    enabled_anywhere = {
        name.lower()
        for _, sql in _all_migrations()
        for name in re.findall(
            r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:public\.)?(\w+)\s+ENABLE\s+ROW\s+"
            r"LEVEL\s+SECURITY",
            sql,
            re.I,
        )
    }
    assert set(_schema()) - enabled_anywhere == set(), "a table created after 0001 has no RLS"
    for name, sql in _all_migrations():
        assert not re.search(r"DISABLE\s+ROW\s+LEVEL\s+SECURITY", sql, re.I), name


@pytest.mark.parametrize("rpc", list(_RPC_PARAMS))
def test_rpc_execute_is_revoked_from_browser_roles(rpc: str) -> None:
    """0004: the RPCs trust `p_*_id`, so anon/authenticated must not call them directly."""
    refs = [ref for ref in _signature_refs(_migration("0004")) if ref.name == rpc]
    assert refs, f"0004 does not mention {rpc}"
    for ref in refs:
        assert ref.arg_types == _arg_types(rpc), f"signature differs from 0002: {ref.statement}"
    revoked: set[str] = set()
    for ref in refs:
        if ref.verb == "REVOKE":
            roles = re.search(r"\bFROM\s+(.+)$", ref.statement, re.I)
            assert roles, ref.statement
            revoked |= {role.strip().lower() for role in roles.group(1).split(",")}
    assert {"public", "anon", "authenticated"} <= revoked, revoked
    assert any(ref.verb == "GRANT" and "service_role" in ref.statement for ref in refs)


@pytest.mark.parametrize("rpc", list(_RPC_PARAMS))
def test_rpc_search_path_is_pinned_with_the_0002_signature(rpc: str) -> None:
    inline = re.search(r"\bSET\s+search_path\b", _functions()[rpc].header, re.I)
    alters = [r for r in _signature_refs(_migration("0005")) if r.verb == "ALTER" and r.name == rpc]
    assert inline or alters, f"{rpc} has a mutable search_path"
    for ref in alters:
        assert ref.arg_types == _arg_types(rpc), f"ALTER FUNCTION would fail: {ref.statement}"
        pinned = re.search(r"\bSET\s+search_path\s*(?:=|TO)\s*(.+)$", ref.statement, re.I)
        assert pinned and pinned.group(1).strip(), ref.statement


def test_storage_bucket_is_idempotent_and_matches_the_upload_contract() -> None:
    """0006 vs SPEC 5.1: bucket `digiman-media`, public URLs, <= 10 MB, jpeg..heif."""
    statements = [
        statement
        for statement in _split_statements(_migration("0006"))
        if re.match(r"INSERT\s+INTO\s+storage\.buckets\b", statement, re.I)
    ]
    assert len(statements) == 1, statements
    insert = _parse_insert(statements[0])
    row = _insert_row(insert)
    assert row["id"] == _BUCKET and row.get("name", _BUCKET) == _BUCKET
    assert re.match(r"ON\s+CONFLICT\s*\(\s*id\s*\)\s*DO\s+(NOTHING|UPDATE)\b", insert.tail, re.I)
    assert row.get("public") is True
    if "file_size_limit" in row:
        assert row["file_size_limit"] == 10 * 1024 * 1024 == MAX_IMAGE_BYTES
    if "allowed_mime_types" in row:
        assert set(row["allowed_mime_types"]) == _SPEC_IMAGE_MIME
    assert Settings.model_fields["supabase_storage_bucket"].default == _BUCKET


# ==========================================================================
# 3. INV-7: the routes call the RPCs with the SQL parameter names
# ==========================================================================


def test_verify_route_calls_its_rpc_with_the_sql_parameters(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, rpc_clock: _Clock
) -> None:
    _event, participation = _participation_world(rpc_fake)
    response = rpc_api.post(
        f"/api/participations/{participation['id']}/verify",
        json=_GPS_NEAR,
        headers=_bearer(_USER_A),
    )
    assert response.status_code == 200, response.text
    _assert_rpc_call(
        rpc_fake,
        _VERIFY,
        {"p_participation_id": participation["id"], "p_user_id": _USER_A, "p_method": "gps"},
    )
    assert _direct_rpc_owned_writes(rpc_fake) == []


@pytest.mark.parametrize("kind", ["text", "photo"])
def test_submit_route_calls_its_rpc_with_the_sql_parameters(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, kind: str
) -> None:
    event, _participation = _participation_world(rpc_fake, status="verified")
    mission = _seed_mission(rpc_fake, event["id"], kind, sort_order=1)
    url = _photo_url(_USER_A, "wiring")
    payload = (
        {"submissionType": "text", "text": "  提灯がとても綺麗でした！  "}
        if kind == "text"
        else {"submissionType": "photo", "imageUrl": url}
    )
    response = rpc_api.post(
        f"/api/missions/{mission['id']}/submissions", json=payload, headers=_bearer(_USER_A)
    )
    assert response.status_code == 201, response.text
    _assert_rpc_call(
        rpc_fake,
        _SUBMIT,
        {
            "p_user_id": _USER_A,
            "p_mission_id": mission["id"],
            "p_submission_type": kind,
            "p_text_content": "提灯がとても綺麗でした！" if kind == "text" else None,
            "p_image_url": url if kind == "photo" else None,
        },
    )
    assert _direct_rpc_owned_writes(rpc_fake) == []


def test_accept_route_calls_its_rpc_with_the_sql_parameters(
    rpc_fake: _FakeSupabase, rpc_api: TestClient
) -> None:
    post, requests = _companion_world(rpc_fake)
    response = rpc_api.post(_accept_url(post, requests[_USER_B]), headers=_bearer(_USER_A))
    assert response.status_code == 200, response.text
    _assert_rpc_call(
        rpc_fake,
        _ACCEPT,
        {"p_post_id": post["id"], "p_request_id": requests[_USER_B]["id"], "p_author_id": _USER_A},
    )
    assert _direct_rpc_owned_writes(rpc_fake) == []


# ==========================================================================
# 4. INV-7: idempotency and RPC error mapping at the HTTP API
# ==========================================================================


def test_verify_twice_grants_exactly_one_participation_badge(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, rpc_clock: _Clock
) -> None:
    event, participation = _participation_world(rpc_fake)
    url = f"/api/participations/{participation['id']}/verify"

    first = rpc_api.post(url, json=_GPS_NEAR, headers=_bearer(_USER_A))
    second = rpc_api.post(url, json=_GPS_NEAR, headers=_bearer(_USER_A))

    assert first.status_code == 200, first.text
    _assert_error(second, 409, "ALREADY_VERIFIED")
    badges = rpc_fake.rows(
        "badges", user_id=_USER_A, event_id=event["id"], badge_type="participation"
    )
    assert len(badges) == 1
    assert first.json()["participationBadge"]["id"] == badges[0]["id"]
    assert rpc_fake.rows("participations", id=participation["id"])[0]["status"] == "verified"


def test_last_required_mission_twice_unlocks_rewards_exactly_once(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, rpc_clock: _Clock
) -> None:
    event, participation = _participation_world(rpc_fake)
    headers = _bearer(_USER_A)
    verified = rpc_api.post(
        f"/api/participations/{participation['id']}/verify", json=_GPS_NEAR, headers=headers
    )
    assert verified.status_code == 200, verified.text
    photo = _seed_mission(rpc_fake, event["id"], "photo", sort_order=1)
    text = _seed_mission(rpc_fake, event["id"], "text", sort_order=2)
    optional = _seed_mission(rpc_fake, event["id"], "text", sort_order=3, required=False)
    photo_url = _photo_url(_USER_A, "photozone")

    def submit(mission: dict[str, Any], payload: dict[str, Any]) -> httpx.Response:
        return rpc_api.post(
            f"/api/missions/{mission['id']}/submissions", json=payload, headers=headers
        )

    first = submit(photo, {"submissionType": "photo", "imageUrl": photo_url})
    assert first.status_code == 201, first.text
    assert first.json()["progress"] == {
        "completedRequired": 1,
        "totalRequired": 2,
        "isAllCompleted": False,
    }
    assert first.json()["completeBadge"] is None and first.json()["experienceCard"] is None

    last = submit(text, {"submissionType": "text", "text": "提灯がとても綺麗でした！"})
    assert last.status_code == 201, last.text
    body = last.json()
    assert body["progress"] == {"completedRequired": 2, "totalRequired": 2, "isAllCompleted": True}
    assert body["completeBadge"]["badgeType"] == "complete"
    assert body["experienceCard"]["userImage"] == photo_url

    again = submit(text, {"submissionType": "text", "text": "もう一回"})
    _assert_error(again, 409, "ALREADY_SUBMITTED")
    extra = submit(optional, {"submissionType": "text", "text": "おまけ"})
    assert extra.status_code == 201, extra.text

    owner = {"user_id": _USER_A, "event_id": event["id"]}
    assert len(rpc_fake.rows("badges", badge_type="complete", **owner)) == 1
    assert len(rpc_fake.rows("badges", badge_type="participation", **owner)) == 1
    cards = rpc_fake.rows("experience_cards", **owner)
    assert len(cards) == 1 and cards[0]["id"] == body["experienceCard"]["id"]
    assert len(rpc_fake.rows("mission_submissions", user_id=_USER_A)) == 3
    assert rpc_fake.rows("participations", id=participation["id"])[0]["status"] == "completed"


def test_accept_fills_capacity_once_and_auto_rejects_the_rest(
    rpc_fake: _FakeSupabase, rpc_api: TestClient
) -> None:
    post, requests = _companion_world(rpc_fake, capacity=2)
    headers = _bearer(_USER_A)

    first = rpc_api.post(_accept_url(post, requests[_USER_B]), headers=headers)

    assert first.status_code == 200, first.text
    body = first.json()
    assert [(m["user"]["id"], m["seat"]) for m in body["members"]] == [
        (_USER_A, "1A"),
        (_USER_B, "1B"),
    ]
    assert body["memberCount"] == 2 and body["status"] == "FULL"
    by_user = {r["user_id"]: r for r in rpc_fake.rows("companion_requests", post_id=post["id"])}
    assert by_user[_USER_B]["status"] == "ACCEPTED"
    assert by_user[_USER_C]["status"] == "REJECTED" and by_user[_USER_C]["decided_at"]

    late = rpc_api.post(_accept_url(post, requests[_USER_C]), headers=headers)
    _assert_error(late, 409, _code_for_auto_rejected_request())
    repeat = rpc_api.post(_accept_url(post, requests[_USER_B]), headers=headers)
    _assert_error(repeat, 409, "REQUEST_NOT_PENDING")
    _assert_seats_valid(rpc_fake, post["id"], capacity=2)
    assert len(rpc_fake.rows("companion_members", post_id=post["id"])) == 2


def test_accept_assigns_seats_in_order_up_to_1d(
    rpc_fake: _FakeSupabase, rpc_api: TestClient
) -> None:
    requesters = (_USER_B, _USER_C, _USER_D, _USER_E)
    post, requests = _companion_world(rpc_fake, capacity=4, requesters=requesters)
    headers = _bearer(_USER_A)
    seats: list[str] = []
    for user in (_USER_B, _USER_C, _USER_D):
        response = rpc_api.post(_accept_url(post, requests[user]), headers=headers)
        assert response.status_code == 200, response.text
        seats.append(next(m["seat"] for m in response.json()["members"] if m["user"]["id"] == user))

    assert seats == ["1B", "1C", "1D"]
    assert (
        rpc_fake.rows("companion_requests", id=requests[_USER_E]["id"])[0]["status"] == "REJECTED"
    )
    late = rpc_api.post(_accept_url(post, requests[_USER_E]), headers=headers)
    _assert_error(late, 409, _code_for_auto_rejected_request())
    _assert_seats_valid(rpc_fake, post["id"], capacity=4)


def test_accept_on_a_full_post_with_a_leftover_pending_request_is_post_full(
    rpc_fake: _FakeSupabase, rpc_api: TestClient
) -> None:
    """A PENDING request that raced the last accept: the capacity check stops it."""
    post, requests = _companion_world(
        rpc_fake, capacity=2, requesters=(_USER_C,), seated=((_USER_B, "1B"),)
    )
    response = rpc_api.post(_accept_url(post, requests[_USER_C]), headers=_bearer(_USER_A))
    _assert_error(response, 409, "POST_FULL")
    assert len(rpc_fake.rows("companion_members", post_id=post["id"])) == 2
    assert rpc_fake.rows("companion_requests", id=requests[_USER_C]["id"])[0]["status"] == "PENDING"


_RPC_ERROR_CASES = [
    pytest.param(rpc, token, status, code, id=f"{rpc.split('_')[0]}-{token}")
    for rpc, tokens in _SPEC_RPC_ERRORS.items()
    for token, (status, code) in tokens.items()
]


@pytest.mark.parametrize(("rpc", "token", "status", "code"), _RPC_ERROR_CASES)
def test_every_rpc_raise_code_maps_to_its_spec_error(
    rpc_fake: _FakeSupabase,
    rpc_api: TestClient,
    rpc_clock: _Clock,
    rpc: str,
    token: str,
    status: int,
    code: str,
) -> None:
    url, payload = _arrange_rpc_route(rpc_fake, rpc)
    rpc_fake.fail_next_rpc(rpc, _raise_exception(token))
    response = rpc_api.post(url, json=payload, headers=_bearer(_USER_A))
    _assert_error(response, status, code)
    if token != code:
        assert token not in response.text, "the SQL token leaked to the client"
    assert [call["name"] for call in rpc_fake.rpc_calls] == [rpc]


@pytest.mark.parametrize("rpc", list(_RPC_PARAMS))
def test_unknown_rpc_failure_is_an_opaque_500(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, rpc_clock: _Clock, rpc: str
) -> None:
    url, payload = _arrange_rpc_route(rpc_fake, rpc)
    rpc_fake.fail_next_rpc(rpc, _pg_error("XX000", "d6-internal-detail must not leak"))
    response = rpc_api.post(url, json=payload, headers=_bearer(_USER_A))
    _assert_error(response, 500, "INTERNAL_ERROR")
    assert "d6-internal-detail" not in response.text


def test_concurrent_duplicate_submission_hits_the_unique_key_and_is_409(
    rpc_fake: _FakeSupabase, rpc_api: TestClient
) -> None:
    """Two submissions pass the RPC's EXISTS check at once; the second hits the UNIQUE (23505)."""
    url, payload = _arrange_rpc_route(rpc_fake, _SUBMIT)
    rpc_fake.fail_next_rpc(
        _SUBMIT, _pg_error("23505", 'duplicate key value violates "uq_submission_user_mission"')
    )
    response = rpc_api.post(url, json=payload, headers=_bearer(_USER_A))
    _assert_error(response, 409, "ALREADY_SUBMITTED")


@pytest.mark.parametrize(
    ("case", "status", "code"),
    [
        ("no-participation", 403, "NOT_VERIFIED"),
        ("joined-not-verified", 403, "NOT_VERIFIED"),
        ("unpublished-mission", 404, "MISSION_NOT_FOUND"),
        ("unknown-mission", 404, "MISSION_NOT_FOUND"),
    ],
)
def test_submit_rpc_errors_from_real_state(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, case: str, status: int, code: str
) -> None:
    _seed_users(rpc_fake, _USER_A)
    event = _seed_event(rpc_fake)
    if case != "no-participation":
        participation_status = "joined" if case == "joined-not-verified" else "verified"
        rpc_fake.seed(
            "participations", user_id=_USER_A, event_id=event["id"], status=participation_status
        )
    mission = _seed_mission(
        rpc_fake, event["id"], "text", sort_order=1, published=case != "unpublished-mission"
    )
    mission_id = mission["id"] + 1000 if case == "unknown-mission" else mission["id"]

    response = rpc_api.post(
        f"/api/missions/{mission_id}/submissions",
        json={"submissionType": "text", "text": "楽しい"},
        headers=_bearer(_USER_A),
    )

    _assert_error(response, status, code)
    assert rpc_fake.rows("mission_submissions") == [] and rpc_fake.rows("badges") == []


@pytest.mark.parametrize(
    ("case", "status", "code"),
    [
        ("not-author", 403, "NOT_AUTHOR"),
        ("meeting-passed", 409, "POST_CLOSED"),
        ("request-of-another-post", 404, "REQUEST_NOT_FOUND"),
        ("unknown-post", 404, "COMPANION_NOT_FOUND"),
    ],
)
def test_accept_rpc_errors_from_real_state(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, case: str, status: int, code: str
) -> None:
    meet_at = _iso_in(hours=-1) if case == "meeting-passed" else None
    post, requests = _companion_world(rpc_fake, meet_at=meet_at)
    post_id, request_id, caller = post["id"], requests[_USER_B]["id"], _USER_A
    if case == "not-author":
        caller = _USER_C
    elif case == "request-of-another-post":
        _seed_users(rpc_fake, _USER_D)
        other = rpc_fake.seed(
            "companion_posts",
            event_id=post["event_id"],
            author_id=_USER_A,
            intro="別の投稿",
            meet_at=_iso_in(days=3),
            capacity=2,
        )
        request_id = rpc_fake.seed("companion_requests", post_id=other["id"], user_id=_USER_D)["id"]
    elif case == "unknown-post":
        post_id += 1000
    members_before = rpc_fake.rows("companion_members")
    requests_before = rpc_fake.rows("companion_requests")

    response = rpc_api.post(
        f"/api/companions/{post_id}/requests/{request_id}/accept", headers=_bearer(caller)
    )

    _assert_error(response, status, code)
    assert rpc_fake.rows("companion_members") == members_before
    assert rpc_fake.rows("companion_requests") == requests_before


# ==========================================================================
# 5. INV-5: Seoul OA-15486 coordinate repair
# ==========================================================================


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        pytest.param(37.5665, 126.9780, (37.5665, 126.978), id="seoul-pair-unchanged"),
        pytest.param(126.97, 37.56, (37.56, 126.97), id="swapped-pair-repaired"),
        pytest.param(0, 0, (None, None), id="zero-zero"),
        pytest.param(0.0, 0.0, (None, None), id="zero-zero-float"),
        pytest.param(37.56, 0, (None, None), id="zero-longitude"),
        pytest.param(35.1796, 129.0756, (None, None), id="busan-outside-seoul"),
        pytest.param(37.35, 126.70, (37.35, 126.70), id="south-west-corner-inclusive"),
        pytest.param(37.75, 127.25, (37.75, 127.25), id="north-east-corner-inclusive"),
        pytest.param(126.70, 37.75, (37.75, 126.70), id="swapped-corner-inclusive"),
        pytest.param(37.3499, 126.9, (None, None), id="just-south"),
        pytest.param(37.7501, 126.9, (None, None), id="just-north"),
        pytest.param(37.5, 126.6999, (None, None), id="just-west"),
        pytest.param(37.5, 127.2501, (None, None), id="just-east"),
        pytest.param("37.5665", "126.9780", (37.5665, 126.978), id="numeric-strings"),
        pytest.param(" 126.9780 ", " 37.5665 ", (37.5665, 126.978), id="padded-swapped-strings"),
        pytest.param(None, 126.97, (None, None), id="none"),
        pytest.param("", "", (None, None), id="empty-strings"),
        pytest.param("abc", "126.97", (None, None), id="garbage"),
        pytest.param("NaN", "NaN", (None, None), id="nan"),
        pytest.param("inf", "126.97", (None, None), id="infinity"),
        pytest.param(True, 126.97, (None, None), id="boolean"),
    ],
)
def test_normalize_coords(first: Any, second: Any, expected: tuple[Any, Any]) -> None:
    assert seoul_ingest.normalize_coords(first, second) == expected


@pytest.mark.parametrize(
    ("lat", "lot", "expected"),
    [
        pytest.param("37.5692", "126.9784", (37.5692, 126.9784), id="normal"),
        pytest.param("126.97", "37.56", (37.56, 126.97), id="swapped"),
        pytest.param("0", "0", (None, None), id="zero"),
        pytest.param("", "", (None, None), id="empty"),
        pytest.param(None, None, (None, None), id="null"),
        pytest.param("37.9", "128.5", (None, None), id="outside-seoul"),
    ],
)
def test_parse_coords_reads_the_lat_and_lot_columns(
    lat: Any, lot: Any, expected: tuple[Any, Any]
) -> None:
    assert seoul_ingest._parse_coords({"LAT": lat, "LOT": lot}) == expected
    assert seoul_ingest._parse_coords({}) == (None, None)


_INGEST_NOW = datetime(2026, 11, 27, 12, 0, tzinfo=_KST)


def _seoul_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "TITLE": "서울빛초롱축제",
        "CODENAME": "축제-문화/예술",
        "GUNAME": "종로구",
        "PLACE": "청계천 광장",
        "STRTDATE": "2026-11-01 00:00:00.0",
        "END_DATE": "2026-11-30 00:00:00.0",
        "LAT": "37.5692",
        "LOT": "126.9784",
        "IS_FREE": "무료",
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    ("lat", "lot", "expected"),
    [
        pytest.param("126.9784", "37.5692", (37.5692, 126.9784), id="swapped"),
        pytest.param("0", "0", (None, None), id="zero"),
        pytest.param("35.1796", "129.0756", (None, None), id="outside-seoul"),
        pytest.param("N/A", "126.9784", (None, None), id="garbage"),
    ],
)
def test_parse_row_stores_repaired_or_null_coordinates(
    lat: str, lot: str, expected: tuple[Any, Any]
) -> None:
    event = seoul_ingest.parse_row(_seoul_row(LAT=lat, LOT=lot), now=_INGEST_NOW)
    assert event is not None, "a row with unusable coordinates is kept with NULLs, not dropped"
    assert (event["lat"], event["lng"]) == expected
    assert event["title"] == "서울빛초롱축제" and event["source"] == "seoul_culture"


def test_transform_rows_keeps_rows_without_coordinates() -> None:
    no_columns = {
        k: v for k, v in _seoul_row(TITLE="좌표 칼럼 없음").items() if k not in ("LAT", "LOT")
    }
    rows = [
        _seoul_row(),
        _seoul_row(TITLE="좌표 없음", LAT="0", LOT="0"),
        _seoul_row(TITLE="좌표 뒤바뀜", LAT="126.9784", LOT="37.5692"),
        no_columns,
    ]
    events, stats = seoul_ingest.transform_rows(rows, now=_INGEST_NOW, include_ended=True)
    assert stats["dropped"] == 0 and stats["without_coords"] == 2 and len(events) == 4
    swapped = next(event for event in events if event["title"] == "좌표 뒤바뀜")
    assert (swapped["lat"], swapped["lng"]) == (37.5692, 126.9784)


def test_seoul_box_is_the_same_in_the_pipeline_and_the_app() -> None:
    assert seoul_ingest.SEOUL_LAT_RANGE == (geo.SEOUL_LAT_MIN, geo.SEOUL_LAT_MAX) == (37.35, 37.75)
    assert (
        seoul_ingest.SEOUL_LNG_RANGE == (geo.SEOUL_LNG_MIN, geo.SEOUL_LNG_MAX) == (126.70, 127.25)
    )


# ==========================================================================
# 6. INV-10: KOREC Shinchon demo seed (Test #25)
# ==========================================================================


def _sql_seed() -> tuple[_Insert, list[_Insert]]:
    statements = _split_statements(_migration("0003"))
    events = [
        _parse_insert(s) for s in statements if re.match(r"INSERT\s+INTO\s+events\b", s, re.I)
    ]
    missions = [
        _parse_insert(s) for s in statements if re.match(r"INSERT\s+INTO\s+missions\b", s, re.I)
    ]
    assert len(events) == 1, "0003 must insert exactly one event"
    return events[0], missions


def test_korec_sql_seed_event_matches_design() -> None:
    event = _insert_row(_sql_seed()[0])
    assert event["external_id"] == "demo-korec-shinchon-2026" and event["source"] == "seed"
    assert (event["lat"], event["lng"]) == (37.558514, 126.939060)
    assert event["verification_radius"] == 500
    assert event["category"] == "festival" and event["area"] == "mapo-seodaemun"
    assert map_seoul_area(event["region"]) == event["area"]
    assert "KOREC" in event["venue_name"]
    assert event["start_date"].endswith("+09:00") and event["end_date"].endswith("+09:00")
    start = datetime.fromisoformat(event["start_date"])
    end = datetime.fromisoformat(event["end_date"])
    assert start.date() == date(2026, 11, 26) and end.date() == date(2026, 12, 5)
    assert start.time() == time(0, 0) and end.time() >= time(23, 0), "the window covers whole days"


def test_korec_sql_seed_has_exactly_two_required_published_missions() -> None:
    _event, missions = _sql_seed()
    assert len(missions) == 2
    rows = [_insert_row(mission) for mission in missions]
    assert sorted(row["verification_method"] for row in rows) == ["photo", "text"]
    assert len({row["sort_order"] for row in rows}) == 2
    for insert, row in zip(missions, rows, strict=True):
        assert row["required"] is True and row["is_published"] is True, row
        assert isinstance(row["event_id"], _Raw) and row["event_id"].text.endswith(".id")
        assert re.search(r"external_id\s*=\s*'demo-korec-shinchon-2026'", insert.tail)
        assert re.search(r"source\s*=\s*'seed'", insert.tail)


def test_korec_sql_seed_is_idempotent() -> None:
    event_insert, missions = _sql_seed()
    conflict = re.match(
        r"ON\s+CONFLICT\s*\(([^)]*)\)\s*(?:WHERE\s+(.*?)\s+)?DO\s+(NOTHING|UPDATE\s+SET\s+(.*))$",
        event_insert.tail,
        re.I | re.S,
    )
    assert conflict, "the demo event insert needs ON CONFLICT"
    target = frozenset(_columns_list(conflict.group(1)))
    events = _schema()["events"]
    assert target in {frozenset(unique) for unique in events.uniques}
    predicate = events.partial.get(target)
    if predicate is not None:
        assert conflict.group(2), "a partial unique index needs the same WHERE in ON CONFLICT"
        assert _squash(conflict.group(2)).lower() == predicate.lower()
    if conflict.group(4):
        refreshed = {
            assignment.split("=")[0].strip().lower()
            for assignment in _split_top_level(conflict.group(4))
        }
        assert {"lat", "lng", "verification_radius", "start_date", "end_date"} <= refreshed
        assert refreshed - {"updated_at"} == set(run_seed.DEMO_EVENT_REFRESH_COLUMNS)
    for insert in missions:
        sort_order = _insert_row(insert)["sort_order"]
        guard = re.search(
            r"NOT\s+EXISTS\s*\(\s*SELECT\s+1\s+FROM\s+missions\s+(\w+)\s+WHERE\s+(.*)\)",
            insert.tail,
            re.I | re.S,
        )
        assert guard, "each demo mission insert needs a NOT EXISTS guard"
        alias, condition = guard.group(1), guard.group(2)
        assert re.search(rf"\b{alias}\.event_id\s*=\s*\w+\.id\b", condition), condition
        assert re.search(rf"\b{alias}\.sort_order\s*=\s*{sort_order}\b", condition), condition


def test_python_demo_seed_matches_the_sql_seed() -> None:
    event_insert, missions = _sql_seed()
    assert run_seed.DEMO_SOURCE == "seed"
    assert run_seed.DEMO_EXTERNAL_ID == "demo-korec-shinchon-2026"
    assert run_seed.DEMO_EVENT == _insert_row(event_insert)
    sql_missions = sorted(
        ({k: v for k, v in _insert_row(m).items() if k != "event_id"} for m in missions),
        key=lambda mission: mission["sort_order"],
    )
    assert sorted(run_seed.DEMO_MISSIONS, key=lambda m: m["sort_order"]) == sql_missions


def test_seed_demo_twice_creates_no_duplicates(rpc_fake: _FakeSupabase) -> None:
    first = run_seed.seed_demo(rpc_fake, now=_DEMO_NOW)
    second = run_seed.seed_demo(rpc_fake, now=_DEMO_NOW)

    assert (first["event_inserted"], first["missions_inserted"]) == (1, 2)
    assert (second["event_inserted"], second["event_updated"], second["missions_inserted"]) == (
        0,
        1,
        0,
    )
    events = rpc_fake.rows("events", source="seed", external_id=run_seed.DEMO_EXTERNAL_ID)
    assert len(events) == 1
    missions = rpc_fake.rows("missions", event_id=events[0]["id"])
    assert sorted(mission["sort_order"] for mission in missions) == [1, 2]
    assert all(m["required"] is True and m["is_published"] is True for m in missions)


def test_seed_demo_restores_drifted_demo_values(rpc_fake: _FakeSupabase) -> None:
    drifted = rpc_fake.seed(
        "events",
        **{
            **run_seed.DEMO_EVENT,
            "lat": 37.0,
            "lng": 127.0,
            "verification_radius": 100,
            "end_date": "2026-11-27T00:00:00+09:00",
        },
    )
    run_seed.seed_demo(rpc_fake, now=_DEMO_NOW)
    row = rpc_fake.rows("events", id=drifted["id"])[0]
    assert (row["lat"], row["lng"], row["verification_radius"]) == (37.558514, 126.939060, 500)
    assert row["end_date"] == run_seed.DEMO_EVENT["end_date"]
    assert len(rpc_fake.rows("events")) == 1


def test_korec_demo_indoor_check_in_end_to_end(
    rpc_fake: _FakeSupabase, rpc_api: TestClient, rpc_clock: _Clock
) -> None:
    """Test #25: 400 m off indoors (outside 300 m, inside the demo's 500 m), both missions done."""
    _seed_users(rpc_fake, _USER_A)
    run_seed.seed_demo(rpc_fake, now=_DEMO_NOW)
    event = rpc_fake.rows("events", external_id=run_seed.DEMO_EXTERNAL_ID)[0]
    headers = _bearer(_USER_A)

    joined = rpc_api.post(f"/api/events/{event['id']}/participation", headers=headers)
    assert joined.status_code == 201, joined.text
    gps = {"latitude": event["lat"] + 0.0036, "longitude": event["lng"], "accuracy": 150.0}
    distance = _haversine_m(gps["latitude"], gps["longitude"], event["lat"], event["lng"])
    assert 300 < distance < 500
    verified = rpc_api.post(
        f"/api/participations/{joined.json()['id']}/verify", json=gps, headers=headers
    )
    assert verified.status_code == 200, verified.text
    assert abs(verified.json()["distanceMeters"] - distance) <= 1

    listing = rpc_api.get(f"/api/events/{event['id']}/missions", headers=headers)
    assert listing.status_code == 200, listing.text
    assert listing.json()["canSubmit"] is True
    assert listing.json()["progress"] == {"completedRequired": 0, "totalRequired": 2}
    by_method = {item["verificationMethod"]: item for item in listing.json()["items"]}
    assert set(by_method) == {"photo", "text"}

    photo_url = _photo_url(_USER_A, "korec-photozone")
    photo = rpc_api.post(
        f"/api/missions/{by_method['photo']['id']}/submissions",
        json={"submissionType": "photo", "imageUrl": photo_url},
        headers=headers,
    )
    assert photo.status_code == 201, photo.text
    text = rpc_api.post(
        f"/api/missions/{by_method['text']['id']}/submissions",
        json={"submissionType": "text", "text": "新村のイベント、楽しかった！"},
        headers=headers,
    )
    assert text.status_code == 201, text.text
    body = text.json()
    assert body["progress"]["isAllCompleted"] is True
    assert body["completeBadge"]["badgeType"] == "complete"
    assert body["experienceCard"]["eventId"] == event["id"]
    assert body["experienceCard"]["userImage"] == photo_url


# ==========================================================================
# 7. INV-8: concierge voice discard and DB-grounded fallback (D4)
# ==========================================================================

_CONCIERGE_MISSING = importlib.util.find_spec("app.api.routes.concierge") is None
_needs_concierge = pytest.mark.skipif(_CONCIERGE_MISSING, reason="D4 concierge not merged yet")

_TRANSCRIPT = "今週末、一人でも行けるイベントある？"
_AUDIO_MARKER = b"D6-VOICE-MARKER-7f3a9c"
_AUDIO_SUFFIXES = {".webm", ".wav", ".m4a", ".mp4", ".ogg", ".oga", ".mp3", ".weba"}
_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
    ".omc",
}


def _wav_bytes(seconds: float, *, rate: int = 8000, channels: int = 1) -> bytes:
    """A valid PCM WAV whose samples carry the marker, so any copy of it can be found."""
    size = int(rate * seconds) * channels * 2
    pcm = (_AUDIO_MARKER * (size // len(_AUDIO_MARKER) + 1))[:size]
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)
    return buffer.getvalue()


class _FakeOpenAI:
    """Answers OpenAI at the httpx transport; any other host is refused and recorded."""

    def __init__(self) -> None:
        self.chat_mode = "error"
        self.calls: list[tuple[str, bytes]] = []
        self.refused: list[str] = []

    def transcriptions(self) -> list[bytes]:
        return [body for path, body in self.calls if path.endswith("/audio/transcriptions")]

    def respond(self, request: Any, body: bytes, http_mod: Any = httpx) -> Any:
        if request.url.host != "api.openai.com":
            self.refused.append(request.url.host)
            raise httpx.ConnectError("network access is blocked in this test", request=request)
        path = request.url.path
        self.calls.append((path, body))
        if path.endswith("/audio/transcriptions"):
            if re.search(rb'name="response_format"\r\n\r\ntext\r\n', body):
                return http_mod.Response(200, text=_TRANSCRIPT, request=request)
            return http_mod.Response(200, json={"text": _TRANSCRIPT}, request=request)
        if self.chat_mode == "timeout":
            raise http_mod.ReadTimeout("simulated OpenAI timeout", request=request)
        return http_mod.Response(
            400,
            json={"error": {"message": "simulated failure", "type": "invalid_request_error"}},
            request=request,
        )


@pytest.fixture
def fake_openai(monkeypatch: pytest.MonkeyPatch) -> _FakeOpenAI:
    """Route every real httpx transport to the fake and refuse raw TCP connections."""
    fake = _FakeOpenAI()

    def _sync_send(_transport: Any, request: httpx.Request) -> httpx.Response:
        return fake.respond(request, request.read())

    async def _async_send(_transport: Any, request: httpx.Request) -> httpx.Response:
        return fake.respond(request, await request.aread())

    original_connect = socket.socket.connect

    def _guarded_connect(sock: socket.socket, address: Any) -> Any:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            fake.refused.append(f"socket:{sock.family.name}")
            raise OSError("network access is blocked in this test")
        return original_connect(sock, address)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _sync_send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _async_send)
    try:
        import httpx2  # type: ignore[import-not-found]
    except ImportError:
        httpx2 = None
    if httpx2 is not None:

        def _sync_send_v2(_transport: Any, request: Any) -> Any:
            return fake.respond(request, request.read(), httpx2)

        async def _async_send_v2(_transport: Any, request: Any) -> Any:
            return fake.respond(request, await request.aread(), httpx2)

        monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", _sync_send_v2)
        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _async_send_v2)
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    return fake


def _repo_roots() -> list[Path]:
    roots = [_ROOT]
    dot_git = _ROOT / ".git"
    if dot_git.is_file():  # a worktree: also watch the main checkout
        match = re.match(r"gitdir:\s*(\S+)", dot_git.read_text(encoding="utf-8"))
        if match:
            main = Path(match.group(1)).resolve().parents[1].parent
            if main.is_dir() and main != _ROOT:
                roots.append(main)
    return roots


def _repo_files() -> set[Path]:
    files: set[Path] = set()
    for root in _repo_roots():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [name for name in dirnames if name not in _SKIP_DIRS]
            files.update(Path(dirpath, name) for name in filenames)
    return files


def _holds_audio(path: Path) -> bool:
    if path.suffix.lower() in _AUDIO_SUFFIXES:
        return True
    try:
        if path.is_file() and path.stat().st_size <= 32 * 1024 * 1024:
            return _AUDIO_MARKER in path.read_bytes()
    except OSError:
        return False
    return False


@dataclass
class _TempWatch:
    private: Path
    system: Path
    system_before: set[str]
    repo_before: set[Path]

    def leftovers(self) -> list[str]:
        """Any file in the private temp dir, plus new audio-bearing files elsewhere."""
        found = [str(path) for path in self.private.rglob("*")]
        for name in set(os.listdir(self.system)) - self.system_before:
            if _holds_audio(self.system / name):
                found.append(str(self.system / name))
        found.extend(str(p) for p in _repo_files() - self.repo_before if _holds_audio(p))
        return found


@pytest.fixture
def temp_watch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _TempWatch:
    system = Path(tempfile.gettempdir())
    private = tmp_path / "private-tmp"
    private.mkdir()
    watch = _TempWatch(private, system, set(os.listdir(system)), _repo_files())
    monkeypatch.setattr(tempfile, "tempdir", str(private))
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(private))
    return watch


def _use_openai_key(monkeypatch: pytest.MonkeyPatch, key: str = _FAKE_OPENAI_KEY) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", key)
    get_settings.cache_clear()


@_needs_concierge
def test_transcribe_returns_text_and_keeps_no_audio(
    rpc_fake: _FakeSupabase,
    rpc_api: TestClient,
    fake_openai: _FakeOpenAI,
    temp_watch: _TempWatch,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-8, SPEC 6.1: the clip goes to OpenAI from memory and nowhere else."""
    caplog.set_level(logging.DEBUG)
    _use_openai_key(monkeypatch)

    response = rpc_api.post(
        "/api/concierge/transcribe", files={"audio": ("voice.wav", _wav_bytes(0.5), "audio/wav")}
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"text": _TRANSCRIPT}
    sent = fake_openai.transcriptions()
    assert len(sent) == 1 and _AUDIO_MARKER in sent[0]
    assert fake_openai.refused == []
    assert temp_watch.leftovers() == []
    assert rpc_fake.writes == [] and rpc_fake.rpc_calls == [] and rpc_fake.storage_ops == []
    assert _log_hits(caplog.records, [_AUDIO_MARKER.decode()]) == []


@_needs_concierge
def test_transcribe_rejects_audio_over_1mb_before_calling_openai(
    rpc_api: TestClient,
    fake_openai: _FakeOpenAI,
    temp_watch: _TempWatch,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_openai_key(monkeypatch)
    audio = _wav_bytes(6.0, rate=48000, channels=2)  # about 1.15 MB, well under 15 s
    assert len(audio) > 1024 * 1024

    response = rpc_api.post(
        "/api/concierge/transcribe", files={"audio": ("voice.wav", audio, "audio/wav")}
    )

    body = _error_body(response)
    allowed = {(413, "AUDIO_TOO_LARGE"), (413, "FILE_TOO_LARGE"), (400, "AUDIO_TOO_LARGE")}
    assert (response.status_code, body["code"]) in allowed, response.text
    assert fake_openai.transcriptions() == []
    assert temp_watch.leftovers() == []


@_needs_concierge
def test_transcribe_rejects_an_unsupported_type_before_calling_openai(
    rpc_api: TestClient, fake_openai: _FakeOpenAI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_openai_key(monkeypatch)
    response = rpc_api.post(
        "/api/concierge/transcribe",
        files={"audio": ("notes.txt", b"plain text, not audio", "text/plain")},
    )
    _assert_error(response, 400)
    assert fake_openai.transcriptions() == []


@_needs_concierge
@pytest.mark.parametrize("mode", ["openai-http-error", "openai-timeout", "openai-not-configured"])
def test_concierge_fallback_answers_only_from_the_database(
    rpc_fake: _FakeSupabase,
    rpc_api: TestClient,
    fake_openai: _FakeOpenAI,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """INV-8, SPEC 6.2 step 5: an OpenAI failure becomes a keyword search of real rows."""
    _use_openai_key(monkeypatch, "" if mode == "openai-not-configured" else _FAKE_OPENAI_KEY)
    fake_openai.chat_mode = "timeout" if mode == "openai-timeout" else "error"
    window = {"start_date": _iso_in(days=-1), "end_date": _iso_in(days=10)}
    lantern = _seed_event(
        rpc_fake,
        title="서울빛초롱축제",
        title_ja="ソウル光の提灯祭り",
        area="jongno-jung",
        region="종로구",
        venue_name="청계천 광장",
        venue_name_ja="清渓川広場",
        lat=37.5692,
        lng=126.9784,
        **window,
    )
    _seed_event(rpc_fake, **window)
    _seed_event(
        rpc_fake,
        title="국립현대미술관 특별전",
        title_ja="国立現代美術館 特別展",
        category="exhibition",
        area="jongno-jung",
        region="종로구",
        venue_name="국립현대미술관",
        **window,
    )

    response = rpc_api.post("/api/concierge/messages", json={"text": "提灯", "history": []})

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "state",
        "reply",
        "filters",
        "events",
        "suggestTicket",
        "kind",
        "recommendations",
        "suggestions",
        "conditions",
    }
    assert body["state"] in {"speaking", "not_found", "clarifying"}
    assert isinstance(body["reply"], str) and body["reply"]
    assert isinstance(body["suggestTicket"], bool)
    assert {"dateFrom", "dateTo", "area", "category", "companion", "keywords"} <= set(
        body["filters"]
    )
    known = {row["id"] for row in rpc_fake.rows("events")}
    returned = [item["event"]["id"] for item in body["events"]]
    assert set(returned) <= known, "an event that is not in the database was returned"
    assert lantern["id"] in returned, "the keyword fallback did not find the matching event"
    assert all({"event", "reasonJa"} <= set(item) for item in body["events"])
    assert any(read["table"] == "events" for read in rpc_fake.reads)
    assert fake_openai.refused == []
    if mode == "openai-not-configured":
        assert fake_openai.calls == []
