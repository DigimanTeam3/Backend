"""D3 contract tests: uploads, participations and GPS check-in, missions, rewards and My Page.

Written from the domain brief and the D3 contract note, not from the implementation.
Every test goes through `TestClient(app.main.app)` at the real `/api` paths. Supabase is
replaced by a strict in-memory fake:

- table and column names come from `supabase/migrations/0001_initial_schema.sql`;
- RPC names and parameter names come from `supabase/migrations/0002_rpc_functions.sql`,
  and the two D3 RPC bodies are ported to Python with the same checks, writes and keys;
- the query builder offers only the supabase-py subset the contract allows (L4);
- every payload the application sends is recorded, so INV-6 is checked on what the
  database would have received.

No network, no real Supabase, no sleeping.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import inspect
import logging
import math
import re
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError
from storage3.exceptions import StorageApiError

from app.core.config import get_settings
from app.core.security import create_access_token
from app.core.time import to_kst_iso
from app.db.supabase import get_supabase
from app.schemas.reward import Badge
from app.services.missions import build_experience_cards

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "supabase" / "migrations"
SCHEMA_SQL = (MIGRATIONS / "0001_initial_schema.sql").read_text(encoding="utf-8")
RPC_SQL = (MIGRATIONS / "0002_rpc_functions.sql").read_text(encoding="utf-8")
SEED_SQL = (MIGRATIONS / "0003_seed_korec_demo.sql").read_text(encoding="utf-8")
BUCKET_SQL = (MIGRATIONS / "0006_storage_bucket.sql").read_text(encoding="utf-8")


# ==========================================================================
# Parsing the migrations
# ==========================================================================

_NOW = object()  # sentinel for DEFAULT NOW()
_NO_DEFAULT = object()


def _strip_sql_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


@dataclass(frozen=True)
class ColumnDef:
    name: str
    sql_type: str  # BIGSERIAL, BIGINT, INTEGER, VARCHAR, TEXT, BOOLEAN, TIMESTAMPTZ, ...
    length: int | None
    not_null: bool
    default: Any
    references: str | None


@dataclass
class TableDef:
    name: str
    columns: dict[str, ColumnDef]
    uniques: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    checks: dict[str, tuple[str, ...]] = field(default_factory=dict)


_COLUMN_RE = re.compile(
    r"^([a-z_]+)\s+(BIGSERIAL|BIGINT|INTEGER|INT|VARCHAR\((\d+)\)|TEXT|BOOLEAN|TIMESTAMPTZ"
    r"|DOUBLE PRECISION|JSONB|DATE)(?=[\s,]|$)"
)
_DEFAULT_RE = re.compile(r"DEFAULT\s+('(?:[^']*)'(?:::\w+)?|NOW\(\)|TRUE|FALSE|-?\d+)")


def _parse_default(raw: str | None) -> Any:
    if raw is None:
        return _NO_DEFAULT
    if raw == "NOW()":
        return _NOW
    if raw in ("TRUE", "FALSE"):
        return raw == "TRUE"
    if raw.startswith("'"):
        literal, _, cast = raw[1:].partition("'")
        if cast == "::jsonb":
            return [] if literal == "[]" else literal
        return literal
    return int(raw)


def parse_schema(sql: str) -> dict[str, TableDef]:
    sql = _strip_sql_comments(sql)
    tables: dict[str, TableDef] = {}
    for match in re.finditer(
        r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", sql, flags=re.DOTALL
    ):
        name, body = match.group(1), match.group(2)
        columns: dict[str, ColumnDef] = {}
        uniques: list[tuple[str, tuple[str, ...]]] = [(f"{name}_pkey", ("id",))]
        for line in body.splitlines():
            line = line.strip()
            col = _COLUMN_RE.match(line)
            if not col:
                continue
            sql_type = col.group(2)
            length = int(col.group(3)) if col.group(3) else None
            if sql_type.startswith("VARCHAR"):
                sql_type = "VARCHAR"
            if sql_type == "INT":
                sql_type = "INTEGER"
            default = _DEFAULT_RE.search(line)
            ref = re.search(r"REFERENCES (\w+)\(id\)", line)
            columns[col.group(1)] = ColumnDef(
                name=col.group(1),
                sql_type=sql_type,
                length=length,
                not_null="NOT NULL" in line or "PRIMARY KEY" in line,
                default=_parse_default(default.group(1) if default else None),
                references=ref.group(1) if ref else None,
            )
            if re.search(r"\bUNIQUE\b", line):
                uniques.append((f"{name}_{col.group(1)}_key", (col.group(1),)))
        for cons in re.finditer(r"CONSTRAINT (\w+) UNIQUE \(([^)]*)\)", body):
            cols = tuple(c.strip() for c in cons.group(2).split(","))
            uniques.append((cons.group(1), cols))
        checks: dict[str, tuple[str, ...]] = {}
        for chk in re.finditer(r"CHECK \((\w+) IN \(([^)]*)\)\)", body):
            checks[chk.group(1)] = tuple(v.strip().strip("'") for v in chk.group(2).split(","))
        tables[name] = TableDef(name=name, columns=columns, uniques=uniques, checks=checks)
    for idx in re.finditer(r"CREATE UNIQUE INDEX IF NOT EXISTS (\w+)\s+ON (\w+) \(([^)]*)\)", sql):
        cols = tuple(c.strip() for c in idx.group(3).split(","))
        tables[idx.group(2)].uniques.append((idx.group(1), cols))
    return tables


@dataclass(frozen=True)
class RpcParam:
    name: str
    sql_type: str
    has_default: bool
    default: Any


def parse_rpc_signatures(sql: str) -> dict[str, list[RpcParam]]:
    sql = _strip_sql_comments(sql)
    functions: dict[str, list[RpcParam]] = {}
    for match in re.finditer(
        r"CREATE OR REPLACE FUNCTION (\w+)\((.*?)\)\s*RETURNS", sql, flags=re.DOTALL
    ):
        params: list[RpcParam] = []
        for raw in match.group(2).split(","):
            raw = raw.strip()
            if not raw:
                continue
            param = re.match(r"(\w+)\s+(\w+)(?:\s+DEFAULT\s+(.+))?$", raw)
            assert param, f"cannot parse RPC parameter {raw!r}"
            default_raw = param.group(3)
            default: Any = None
            if default_raw is not None and default_raw.upper() != "NULL":
                default = default_raw.strip("'")
            params.append(
                RpcParam(
                    name=param.group(1),
                    sql_type=param.group(2).upper(),
                    has_default=default_raw is not None,
                    default=default,
                )
            )
        functions[match.group(1)] = params
    return functions


def parse_bucket() -> tuple[int, tuple[str, ...]]:
    limit = int(re.search(r"TRUE,\s*(\d+),", BUCKET_SQL).group(1))
    mimes = tuple(re.findall(r"'(image/[a-z]+)'", BUCKET_SQL))
    return limit, mimes


SCHEMA = parse_schema(SCHEMA_SQL)


def add_later_columns(schema: dict[str, TableDef]) -> None:
    """Columns that later migrations add with `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`."""
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if path.name.startswith("0001"):
            continue
        sql = _strip_sql_comments(path.read_text(encoding="utf-8"))
        for table, line in re.findall(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS ([^;]+);", sql):
            col = _COLUMN_RE.match(line.strip())
            assert col and table in schema, f"{path.name}: cannot parse {line!r}"
            sql_type = col.group(2)
            schema[table].columns[col.group(1)] = ColumnDef(
                name=col.group(1),
                sql_type="VARCHAR" if sql_type.startswith("VARCHAR") else sql_type,
                length=int(col.group(3)) if col.group(3) else None,
                not_null="NOT NULL" in line,
                default=_parse_default(None),
                references=None,
            )


add_later_columns(SCHEMA)
RPC_SIGNATURES = parse_rpc_signatures(RPC_SQL)
BUCKET_LIMIT, BUCKET_MIME_TYPES = parse_bucket()
BUCKET = "digiman-media"
PUBLIC_PREFIX = f"https://fake-ref.supabase.co/storage/v1/object/public/{BUCKET}/"

_TABLE_ID_BASE = {
    "users": 1,
    "events": 1001,
    "companion_posts": 2001,
    "companion_members": 3001,
    "companion_requests": 4001,
    "participations": 5001,
    "missions": 6001,
    "mission_submissions": 7001,
    "badges": 8001,
    "experience_cards": 9001,
}


# ==========================================================================
# The strict in-memory Supabase fake
# ==========================================================================


def pg_error(code: str, message: str, details: str | None = None) -> APIError:
    return APIError({"message": message, "code": code, "details": details, "hint": None})


def raise_p0001(message: str) -> None:
    raise pg_error("P0001", message)


def _norm(value: Any) -> Any:
    """How PostgREST compares a filter value with a column: as text."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _to_utc_iso(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        dt = datetime.fromisoformat(value)
    else:
        raise AssertionError(f"TIMESTAMPTZ expects a str or datetime, got {type(value).__name__}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


class FakeResponse:
    def __init__(self, data: Any, count: int | None = None) -> None:
        self.data = data
        self.count = count


class _WriteBuilder:
    """What `insert(...)` and `upsert(...)` return: only `execute()`."""

    def __init__(self, run: Callable[[], list[dict[str, Any]]]) -> None:
        self._run = run

    def execute(self) -> FakeResponse:
        return FakeResponse(self._run())


class _FilterBuilder:
    """Filters shared by select and update builders (`eq`, `in_`)."""

    def __init__(self, db: FakeSupabase, table: str) -> None:
        self._db = db
        self._table = table
        self._filters: list[tuple[str, str, Any]] = []

    def eq(self, column: str, value: Any) -> _FilterBuilder:
        self._db._check_column(self._table, column, "eq")
        assert value is not None, (
            f"eq({column!r}, None) on {self._table}: PostgREST sends 'eq.None'; nulls need is_()"
        )
        self._db.log.append(
            {"op": "filter", "table": self._table, "kind": "eq", "column": column, "value": value}
        )
        self._filters.append(("eq", column, value))
        return self

    def in_(self, column: str, values: Any) -> _FilterBuilder:
        self._db._check_column(self._table, column, "in_")
        values = list(values)
        self._db.log.append(
            {"op": "filter", "table": self._table, "kind": "in", "column": column, "value": values}
        )
        self._filters.append(("in", column, values))
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        for kind, column, value in self._filters:
            if kind == "eq" and _norm(row[column]) != _norm(value):
                return False
            if kind == "in" and _norm(row[column]) not in {_norm(v) for v in value}:
                return False
        return True


class _SelectBuilder(_FilterBuilder):
    def __init__(self, db: FakeSupabase, table: str, columns: list[str], count_method: Any) -> None:
        super().__init__(db, table)
        self._columns = columns
        self._count = count_method
        self._orders: list[tuple[str, bool, bool | None]] = []
        self._offset = 0
        self._limit: int | None = None

    def order(
        self,
        column: str,
        *,
        desc: bool = False,
        nullsfirst: bool | None = None,
        foreign_table: str | None = None,
    ) -> _SelectBuilder:
        assert foreign_table is None, "order(foreign_table=...) is outside the L4 subset"
        self._db._check_column(self._table, column, "order")
        self._db.log.append({"op": "order", "table": self._table, "column": column, "desc": desc})
        self._orders.append((column, desc, nullsfirst))
        return self

    def limit(self, size: int) -> _SelectBuilder:
        assert isinstance(size, int) and size >= 0
        self._limit = size
        return self

    def range(self, start: int, end: int) -> _SelectBuilder:
        assert isinstance(start, int) and isinstance(end, int) and end >= start - 1
        self._offset = start
        self._limit = end - start + 1  # the end is inclusive
        return self

    def execute(self) -> FakeResponse:
        # Postgres gives no order without ORDER BY; reverse id order exposes a missing one.
        rows = [r for r in reversed(self._db.tables[self._table]) if self._matches(r)]
        total = len(rows)
        if self._count is not None and self._offset > 0 and self._offset >= total:
            # PostgREST answers 416 when a counted range starts past the end (R19, E67a);
            # without a count it returns [] (E67b).
            error = pg_error(
                "PGRST103",
                "Requested range not satisfiable",
                f"An offset of {self._offset} was requested, but there are only {total} rows.",
            )
            self._db.raised.append(error)
            raise error
        for column, desc, nullsfirst in reversed(self._orders):
            nulls_first = desc if nullsfirst is None else nullsfirst
            present = [r for r in rows if r[column] is not None]
            nulls = [r for r in rows if r[column] is None]
            present.sort(key=lambda r, c=column: r[c], reverse=desc)
            rows = nulls + present if nulls_first else present + nulls
        rows = rows[self._offset :]
        if self._limit is not None:
            rows = rows[: self._limit]
        data = [
            {
                k: copy.deepcopy(v)
                for k, v in r.items()
                if self._columns == ["*"] or k in self._columns
            }
            for r in rows
        ]
        return FakeResponse(data, total if self._count is not None else None)


class _UpdateBuilder(_FilterBuilder):
    def __init__(self, db: FakeSupabase, table: str, values: dict[str, Any]) -> None:
        super().__init__(db, table)
        self._values = values

    def execute(self) -> FakeResponse:
        assert self._filters, f"update on {self._table} without a filter would touch every row"
        updated = self._db._update_where(self._table, self._matches, self._values)
        return FakeResponse([copy.deepcopy(r) for r in updated])


class FakeTable:
    """What `client.table(name)` returns."""

    def __init__(self, db: FakeSupabase, name: str) -> None:
        self._db = db
        self._name = name

    def select(self, *columns: str, count: Any = None, head: bool | None = None) -> _SelectBuilder:
        assert count is None or count == "exact", f"count={count!r}: only 'exact' is allowed"
        assert not head, "select(head=True) is outside what D3 needs"
        names: list[str] = []
        for chunk in columns or ("*",):
            for part in chunk.split(","):
                part = part.strip()
                if part == "*":
                    names = ["*"]
                    continue
                self._db._check_column(self._name, part, "select")
                if names != ["*"]:
                    names.append(part)
        self._db.reads.append({"table": self._name, "columns": list(names), "count": count})
        return _SelectBuilder(self._db, self._name, names, count)

    def insert(
        self,
        json: dict[str, Any] | list[dict[str, Any]],
        *,
        count: Any = None,
        returning: Any = None,
        upsert: bool = False,
        default_to_null: bool = True,
    ) -> _WriteBuilder:
        assert not upsert, "insert(upsert=True): use upsert()"
        rows = [json] if isinstance(json, dict) else list(json)
        for row in rows:
            for column in row:
                self._db._check_column(self._name, column, "insert")
        self._db.log.append({"op": "insert", "table": self._name, "rows": copy.deepcopy(rows)})

        def run() -> list[dict[str, Any]]:
            hook = self._db.before_insert.pop(self._name, None)
            if hook:
                hook(self._db)
            return [copy.deepcopy(self._db._insert(self._name, row)) for row in rows]

        return _WriteBuilder(run)

    def upsert(
        self,
        json: dict[str, Any] | list[dict[str, Any]],
        *,
        count: Any = None,
        returning: Any = None,
        ignore_duplicates: bool = False,
        on_conflict: str = "",
        default_to_null: bool = True,
    ) -> _WriteBuilder:
        rows = [json] if isinstance(json, dict) else list(json)
        conflict_cols = tuple(c.strip() for c in on_conflict.split(",") if c.strip()) or ("id",)
        for column in conflict_cols:
            self._db._check_column(self._name, column, "upsert(on_conflict)")
        assert conflict_cols in [cols for _, cols in SCHEMA[self._name].uniques], (
            f"42P10: no unique constraint on {self._name} matches ON CONFLICT {conflict_cols}"
        )
        for row in rows:
            for column in row:
                self._db._check_column(self._name, column, "upsert")
        self._db.log.append(
            {
                "op": "upsert",
                "table": self._name,
                "rows": copy.deepcopy(rows),
                "on_conflict": list(conflict_cols),
                "ignore_duplicates": ignore_duplicates,
            }
        )

        def run() -> list[dict[str, Any]]:
            written = []
            for row in rows:
                key = tuple(_norm(row.get(c)) for c in conflict_cols)
                existing = next(
                    (
                        r
                        for r in self._db.tables[self._name]
                        if tuple(_norm(r[c]) for c in conflict_cols) == key
                    ),
                    None,
                )
                if existing is None:
                    written.append(self._db._insert(self._name, row))
                elif not ignore_duplicates:
                    target_id = existing["id"]
                    written.extend(
                        self._db._update_where(self._name, lambda r, t=target_id: r["id"] == t, row)
                    )
            return [copy.deepcopy(r) for r in written]

        return _WriteBuilder(run)

    def update(
        self, json: dict[str, Any], *, count: Any = None, returning: Any = None
    ) -> _UpdateBuilder:
        assert isinstance(json, dict) and json, "update() needs a non-empty dict"
        for column in json:
            self._db._check_column(self._name, column, "update")
        self._db.log.append({"op": "update", "table": self._name, "values": copy.deepcopy(json)})
        return _UpdateBuilder(self._db, self._name, dict(json))


class _RpcBuilder:
    def __init__(self, db: FakeSupabase, name: str, params: dict[str, Any]) -> None:
        self._db = db
        self._name = name
        self._params = params

    def execute(self) -> FakeResponse:
        return FakeResponse(self._db._run_rpc(self._name, self._params))


class _FakeBucket:
    def __init__(self, db: FakeSupabase, bucket_id: str) -> None:
        self._db = db
        self._id = bucket_id

    def upload(self, path: str, file: Any, file_options: dict[str, Any] | None = None) -> Any:
        options = dict(file_options or {})
        size = len(file) if isinstance(file, bytes | bytearray) else None
        self._db.log.append(
            {
                "op": "storage.upload",
                "bucket": self._id,
                "path": path,
                "size": size,
                "options": copy.deepcopy(options),
            }
        )
        assert self._id == BUCKET, f"upload to bucket {self._id!r}, expected {BUCKET!r}"
        assert type(file) is bytes, f"upload() must receive bytes, got {type(file).__name__}"
        mime = options.get("content-type")
        assert mime in BUCKET_MIME_TYPES, (
            f"file_options['content-type']={mime!r} is not one of the bucket types "
            f"{BUCKET_MIME_TYPES}"
        )
        assert len(file) <= BUCKET_LIMIT, f"{len(file)} bytes exceeds the bucket limit"
        assert ".." not in path.split("/") and "." not in path.split("/")
        if self._db.storage_error is not None:
            raise self._db.storage_error
        self._db.objects[(self._id, path)] = {
            "content_type": mime,
            "size": len(file),
            "sha256": hashlib.sha256(file).hexdigest(),
        }
        return SimpleNamespace(path=path, full_path=f"{self._id}/{path}")

    def get_public_url(self, path: str, options: dict[str, Any] | None = None) -> str:
        assert options is None or not options, "get_public_url options are outside D3"
        self._db.log.append({"op": "storage.public_url", "bucket": self._id, "path": path})
        return f"https://fake-ref.supabase.co/storage/v1/object/public/{self._id}/{path}"


class _FakeStorage:
    def __init__(self, db: FakeSupabase) -> None:
        self._db = db

    def from_(self, id: str) -> _FakeBucket:
        return _FakeBucket(self._db, id)


class FakeSupabase:
    """In-memory stand-in for `supabase.Client`, strict about names and shapes."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {name: [] for name in SCHEMA}
        self.log: list[dict[str, Any]] = []  # every payload the application sent
        self.reads: list[dict[str, Any]] = []  # select() column lists (venue lat/lng are fine)
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.storage = _FakeStorage(self)
        self.storage_error: BaseException | None = None
        self.before_rpc: dict[str, Callable[[FakeSupabase, dict[str, Any]], None]] = {}
        self.before_insert: dict[str, Callable[[FakeSupabase], None]] = {}
        self.rpc_errors: dict[str, BaseException] = {}
        self.raised: list[APIError] = []  # PostgREST errors the fake raised on its own
        self._clock = datetime(2026, 11, 29, 5, 0, 0, tzinfo=UTC)
        self._txn_now: str | None = None

    # ---- public client surface -------------------------------------------------

    def table(self, name: str) -> FakeTable:
        assert name in SCHEMA, f"unknown table {name!r} (not in 0001_initial_schema.sql)"
        return FakeTable(self, name)

    def rpc(
        self,
        fn: str,
        params: dict[str, Any] | None = None,
        count: Any = None,
        head: bool = False,
        get: bool = False,
    ) -> _RpcBuilder:
        assert fn in RPC_SIGNATURES, f"unknown RPC function {fn!r} (not in 0002_rpc_functions.sql)"
        assert not get and not head and count is None, "rpc() must be a plain POST"
        params = dict(params or {})
        signature = {p.name: p for p in RPC_SIGNATURES[fn]}
        unknown = sorted(set(params) - set(signature))
        assert not unknown, f"RPC {fn}: unknown parameter(s) {unknown}; allowed {list(signature)}"
        missing = sorted(n for n, p in signature.items() if not p.has_default and n not in params)
        assert not missing, f"RPC {fn}: missing required parameter(s) {missing}"
        for name, value in params.items():
            sql_type = signature[name].sql_type
            if sql_type == "BIGINT":
                assert type(value) is int, f"RPC {fn}: {name} must be an int, got {value!r}"
            elif value is not None:
                assert isinstance(value, str), f"RPC {fn}: {name} must be a str, got {value!r}"
        self.log.append({"op": "rpc", "name": fn, "params": copy.deepcopy(params)})
        return _RpcBuilder(self, fn, params)

    # ---- test helpers (not recorded) -------------------------------------------

    def seed(self, table: str, **values: Any) -> dict[str, Any]:
        for column in values:
            self._check_column(table, column, "seed")
        return self._insert(table, values)

    def rows(self, table: str, **where: Any) -> list[dict[str, Any]]:
        return [
            r for r in self.tables[table] if all(_norm(r[k]) == _norm(v) for k, v in where.items())
        ]

    def one(self, table: str, **where: Any) -> dict[str, Any]:
        found = self.rows(table, **where)
        assert len(found) == 1, f"expected one {table} row for {where}, found {len(found)}"
        return found[0]

    def entries(self, op: str, table: str | None = None) -> list[dict[str, Any]]:
        return [e for e in self.log if e["op"] == op and (table is None or e.get("table") == table)]

    def rpc_calls(self) -> list[dict[str, Any]]:
        return [{"name": e["name"], "params": e["params"]} for e in self.entries("rpc")]

    def writes(self) -> list[dict[str, Any]]:
        return [e for e in self.log if e["op"] in ("insert", "update", "upsert")]

    # ---- internals ---------------------------------------------------------------

    def _now(self) -> str:
        if self._txn_now is not None:
            return self._txn_now
        self._clock += timedelta(seconds=1)
        return self._clock.isoformat(timespec="microseconds")

    def _check_column(self, table: str, column: str, where: str) -> None:
        assert table in SCHEMA, f"unknown table {table!r}"
        assert column in SCHEMA[table].columns, (
            f"{where}: unknown column {column!r} on table {table!r}; "
            f"columns are {sorted(SCHEMA[table].columns)}"
        )

    def _coerce(self, table: str, column: str, value: Any) -> Any:
        col = SCHEMA[table].columns[column]
        if value is None:
            return None
        if col.sql_type in ("BIGSERIAL", "BIGINT", "INTEGER"):
            assert type(value) is int, f"{table}.{column} ({col.sql_type}) got {value!r}"
        elif col.sql_type == "BOOLEAN":
            assert type(value) is bool, f"{table}.{column} (BOOLEAN) got {value!r}"
        elif col.sql_type == "DOUBLE PRECISION":
            assert isinstance(value, int | float) and not isinstance(value, bool)
        elif col.sql_type == "TIMESTAMPTZ":
            return _to_utc_iso(value)
        elif col.sql_type in ("VARCHAR", "TEXT"):
            assert isinstance(value, str), f"{table}.{column} ({col.sql_type}) got {value!r}"
        return copy.deepcopy(value)

    def _validate(self, table: str, row: dict[str, Any], *, skip_id: int | None = None) -> None:
        tdef = SCHEMA[table]
        for name, col in tdef.columns.items():
            value = row.get(name)
            if value is None and col.not_null:
                raise pg_error(
                    "23502",
                    f'null value in column "{name}" of relation "{table}" violates '
                    "not-null constraint",
                )
            if col.length is not None and isinstance(value, str) and len(value) > col.length:
                raise pg_error("22001", f"value too long for type character varying({col.length})")
            if name in tdef.checks and value is not None and value not in tdef.checks[name]:
                raise pg_error("23514", f'new row for relation "{table}" violates check constraint')
            if col.references and value is not None:
                if not any(r["id"] == value for r in self.tables[col.references]):
                    raise pg_error(
                        "23503",
                        f'insert or update on table "{table}" violates foreign key constraint',
                    )
        for cname, cols in tdef.uniques:
            key = tuple(row.get(c) for c in cols)
            if any(v is None for v in key):
                continue
            if cname == "uq_events_source_external" and row.get("external_id") is None:
                continue
            for other in self.tables[table]:
                if skip_id is not None and other["id"] == skip_id:
                    continue
                if tuple(other.get(c) for c in cols) == key:
                    raise pg_error(
                        "23505",
                        f'duplicate key value violates unique constraint "{cname}"',
                        f"Key ({', '.join(cols)})=({', '.join(map(str, key))}) already exists.",
                    )

    def _next_id(self, table: str) -> int:
        existing = [r["id"] for r in self.tables[table]]
        return max([_TABLE_ID_BASE.get(table, 50001) - 1, *existing]) + 1

    def _insert(
        self,
        table: str,
        values: dict[str, Any],
        *,
        on_conflict_do_nothing: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        tdef = SCHEMA[table]
        row: dict[str, Any] = {}
        for name, col in tdef.columns.items():
            if name in values:
                row[name] = self._coerce(table, name, values[name])
            elif col.sql_type == "BIGSERIAL":
                row[name] = self._next_id(table)
            elif col.default is _NOW:
                row[name] = self._now()
            elif col.default is not _NO_DEFAULT:
                row[name] = copy.deepcopy(col.default)
            else:
                row[name] = None
        if on_conflict_do_nothing is not None:
            key = tuple(row[c] for c in on_conflict_do_nothing)
            if any(tuple(r[c] for c in on_conflict_do_nothing) == key for r in self.tables[table]):
                return None
        self._validate(table, row)
        self.tables[table].append(row)
        return row

    def _update_where(
        self, table: str, predicate: Callable[[dict[str, Any]], bool], values: dict[str, Any]
    ) -> list[dict[str, Any]]:
        patch = {k: self._coerce(table, k, v) for k, v in values.items()}
        targets = [r for r in self.tables[table] if predicate(r)]
        for row in targets:
            self._validate(table, {**row, **patch}, skip_id=row["id"])
        for row in targets:
            row.update(copy.deepcopy(patch))
        return targets

    def _run_rpc(self, name: str, params: dict[str, Any]) -> dict[str, Any]:
        hook = self.before_rpc.pop(name, None)
        if hook:
            hook(self, params)
        injected = self.rpc_errors.pop(name, None)
        if injected is not None:
            raise injected
        full = {p.name: params.get(p.name, p.default) for p in RPC_SIGNATURES[name]}
        body = {
            "verify_participation_and_grant_badge": self._rpc_verify,
            "submit_mission_and_unlock_reward": self._rpc_submit,
        }.get(name)
        assert body is not None, f"RPC {name} is not ported in this fake (not a D3 RPC)"
        snapshot = copy.deepcopy(self.tables)
        self._clock += timedelta(seconds=1)
        self._txn_now = self._clock.isoformat(timespec="microseconds")  # NOW() is per transaction
        try:
            return body(**full)
        except BaseException:
            self.tables = snapshot
            raise
        finally:
            self._txn_now = None

    # ---- Python ports of 0002_rpc_functions.sql -----------------------------

    def _rpc_verify(
        self, p_participation_id: int, p_user_id: int, p_method: str | None
    ) -> dict[str, Any]:
        part = next(
            (
                r
                for r in self.tables["participations"]
                if r["id"] == p_participation_id and r["user_id"] == p_user_id
            ),
            None,
        )
        if part is None:
            raise_p0001("PARTICIPATION_NOT_FOUND")
        if part["status"] in ("verified", "completed"):
            raise_p0001("ALREADY_VERIFIED")
        event_id = part["event_id"]
        self._update_where(
            "participations",
            lambda r: r["id"] == p_participation_id,
            {"status": "verified", "verification_method": p_method, "verified_at": self._now()},
        )
        self._insert(
            "badges",
            {
                "user_id": p_user_id,
                "event_id": event_id,
                "badge_type": "participation",
                "badge_name": "참여 뱃지",
                "badge_name_ja": "参加バッジ",
                "badge_image": "/static/badges/badge-participation.svg",
            },
            on_conflict_do_nothing=("user_id", "event_id", "badge_type"),
        )
        badge = next(
            (
                b
                for b in self.tables["badges"]
                if b["user_id"] == p_user_id
                and b["event_id"] == event_id
                and b["badge_type"] == "participation"
            ),
            None,
        )
        return {
            "participation_id": p_participation_id,
            "event_id": event_id,
            "status": "verified",
            "participation_badge_id": badge["id"] if badge else None,
        }

    def _rpc_submit(
        self,
        p_user_id: int,
        p_mission_id: int,
        p_submission_type: str,
        p_text_content: str | None,
        p_image_url: str | None,
    ) -> dict[str, Any]:
        mission = next(
            (
                m
                for m in self.tables["missions"]
                if m["id"] == p_mission_id and m["is_published"] is True
            ),
            None,
        )
        if mission is None:
            raise_p0001("MISSION_NOT_FOUND")
        event_id = mission["event_id"]
        part = next(
            (
                p
                for p in self.tables["participations"]
                if p["user_id"] == p_user_id and p["event_id"] == event_id
            ),
            None,
        )
        if part is None or part["status"] not in ("verified", "completed"):
            raise_p0001("NOT_VERIFIED")
        if any(
            s["user_id"] == p_user_id and s["mission_id"] == p_mission_id
            for s in self.tables["mission_submissions"]
        ):
            raise_p0001("ALREADY_SUBMITTED")
        submission = self._insert(
            "mission_submissions",
            {
                "mission_id": p_mission_id,
                "user_id": p_user_id,
                "submission_type": p_submission_type,
                "text_content": p_text_content,
                "image_url": p_image_url,
                "verification_status": "approved",
            },
        )
        missions_by_id = {m["id"]: m for m in self.tables["missions"]}
        total_required = sum(
            1
            for m in self.tables["missions"]
            if m["event_id"] == event_id and m["required"] is True and m["is_published"] is True
        )
        completed_required = 0
        for s in self.tables["mission_submissions"]:
            m = missions_by_id[s["mission_id"]]
            if (
                s["user_id"] == p_user_id
                and m["event_id"] == event_id
                and m["required"] is True
                and m["is_published"] is True
                and s["verification_status"] == "approved"
            ):
                completed_required += 1
        is_all_completed = False
        comp_badge_id = None
        card_id = None
        if total_required > 0 and completed_required >= total_required:
            is_all_completed = True
            self._update_where(
                "participations",
                lambda r: r["user_id"] == p_user_id and r["event_id"] == event_id,
                {"status": "completed"},
            )
            self._insert(
                "badges",
                {
                    "user_id": p_user_id,
                    "event_id": event_id,
                    "badge_type": "complete",
                    "badge_name": "완전 정복 뱃지",
                    "badge_name_ja": "完全制覇バッジ",
                    "badge_image": "/static/badges/badge-complete.svg",
                },
                on_conflict_do_nothing=("user_id", "event_id", "badge_type"),
            )

            def badge_id(kind: str) -> int | None:
                return next(
                    (
                        b["id"]
                        for b in self.tables["badges"]
                        if b["user_id"] == p_user_id
                        and b["event_id"] == event_id
                        and b["badge_type"] == kind
                    ),
                    None,
                )

            comp_badge_id = badge_id("complete")
            part_badge_id = badge_id("participation")
            event = next(e for e in self.tables["events"] if e["id"] == event_id)
            photos = sorted(
                (
                    s
                    for s in self.tables["mission_submissions"]
                    if s["user_id"] == p_user_id
                    and missions_by_id[s["mission_id"]]["event_id"] == event_id
                    and s["image_url"] is not None
                ),
                key=lambda s: s["submitted_at"],
            )
            self._insert(
                "experience_cards",
                {
                    "user_id": p_user_id,
                    "event_id": event_id,
                    "participation_badge_id": part_badge_id,
                    "complete_badge_id": comp_badge_id,
                    "event_image": event["image_url"],
                    "user_image": photos[0]["image_url"] if photos else None,
                    "event_date": event["start_date"],
                    "venue": event["venue_name"],
                    "venue_ja": event["venue_name_ja"],
                },
                on_conflict_do_nothing=("user_id", "event_id"),
            )
            card_id = next(
                c["id"]
                for c in self.tables["experience_cards"]
                if c["user_id"] == p_user_id and c["event_id"] == event_id
            )
        return {
            "submission_id": submission["id"],
            "event_id": event_id,
            "completed_required": completed_required,
            "total_required": total_required,
            "is_all_completed": is_all_completed,
            "complete_badge_id": comp_badge_id,
            "experience_card_id": card_id,
        }


# ==========================================================================
# Wire shapes (camelCase key sets from the contract note, sections A, E and H)
# ==========================================================================

PARTICIPATION_KEYS = {"id", "eventId", "status", "verifiedAt"}
VERIFY_KEYS = {
    "participationId",
    "eventId",
    "status",
    "distanceMeters",
    "verifiedAt",
    "participationBadge",
}
BADGE_KEYS = {
    "id",
    "eventId",
    "badgeType",
    "badgeName",
    "badgeNameJa",
    "badgeImage",
    "acquiredAt",
    "event",
}
SUBMISSION_KEYS = {
    "id",
    "missionId",
    "submissionType",
    "text",
    "imageUrl",
    "verificationStatus",
    "submittedAt",
    "image",
}
SUBMISSION_RESPONSE_KEYS = {"submission", "progress", "completeBadge", "experienceCard"}
SUBMISSION_PROGRESS_KEYS = {"completedRequired", "totalRequired", "isAllCompleted"}
MISSION_LIST_KEYS = {"eventId", "canSubmit", "progress", "items"}
MISSION_PROGRESS_KEYS = {"completedRequired", "totalRequired"}
MISSION_ITEM_KEYS = {
    "id",
    "eventId",
    "title",
    "titleJa",
    "description",
    "descriptionJa",
    "difficulty",
    "verificationMethod",
    "required",
    "sortOrder",
    "mySubmission",
}
CARD_KEYS = {
    "id",
    "eventId",
    "eventTitle",
    "eventTitleJa",
    "eventImage",
    "userImage",
    "eventDate",
    "venue",
    "venueJa",
    "memo",
    "stickerPlacements",
    "participationBadge",
    "completeBadge",
    "createdAt",
    "updatedAt",
    "event",
}
PROFILE_KEYS = {
    "id",
    "displayName",
    "pictureUrl",
    "bio",
    "language",
    "nickname",
    "profileImage",
    "provider",
    "createdAt",
    "avatarEmoji",
}
SUMMARY_KEYS = {
    "participatedCount",
    "verifiedCount",
    "badgeCount",
    "cardCount",
    "companionCount",
    "participatedEventCount",
    "verifiedEventCount",
    "experienceCardCount",
    "participationBadgeCount",
    "completeBadgeCount",
    "recruitmentCount",
}
PAGE_KEYS = {"items", "page", "size", "total"}
EVENT_BRIEF_KEYS = {
    "id",
    "title",
    "titleJa",
    "venueName",
    "venueNameJa",
    "imageUrl",
    "startDate",
    "endDate",
}
MY_PARTICIPATION_KEYS = {
    "id",
    "eventId",
    "status",
    "verifiedAt",
    "createdAt",
    "event",
    "participation",
}
MY_COMPANION_KEYS = {
    "id",
    "eventId",
    "intro",
    "meetAt",
    "capacity",
    "memberCount",
    "status",
    "seat",
    "isAuthor",
    "event",
    "isMine",
}
ERROR_KEYS = {"code", "message", "field", "detail"}
KST_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+09:00$")
UUID4_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
HARD_BODY_CAP = MAX_IMAGE_BYTES + 64 * 1024

_NO_FIELD = object()


def assert_error(
    response: httpx.Response, status: int, code: str, field: Any = _NO_FIELD
) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) <= ERROR_KEYS, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    if field is _NO_FIELD:
        assert "field" not in body, body
    else:
        assert body.get("field") == field, body
    return body


def assert_kst(value: Any) -> None:
    assert isinstance(value, str) and KST_RE.match(value), f"not a KST timestamp: {value!r}"


def wire_badge_image(stored: str | None) -> str | None:
    """The badge image the API returns: a root-relative path not yet under `/api` gains it."""
    if stored and stored.startswith("/") and not stored.startswith(("//", "/api/")):
        return f"/api{stored}"
    return stored


def badge_json(row: dict[str, Any], fake: FakeSupabase) -> dict[str, Any]:
    events = fake.rows("events", id=row["event_id"])
    return {
        "id": row["id"],
        "eventId": row["event_id"],
        "badgeType": row["badge_type"],
        "badgeName": row["badge_name"],
        "badgeNameJa": row["badge_name_ja"],
        "badgeImage": wire_badge_image(row["badge_image"]),
        "acquiredAt": to_kst_iso(row["acquired_at"]),
        "event": event_brief_json(events[0]) if events else None,
    }


def submission_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "missionId": row["mission_id"],
        "submissionType": row["submission_type"],
        "text": row["text_content"],
        "imageUrl": row["image_url"],
        "verificationStatus": row["verification_status"],
        "submittedAt": to_kst_iso(row["submitted_at"]),
        "image": row["image_url"],
    }


def card_json(fake: FakeSupabase, row: dict[str, Any]) -> dict[str, Any]:
    event = fake.one("events", id=row["event_id"])
    pb = row["participation_badge_id"]
    cb = row["complete_badge_id"]
    return {
        "id": row["id"],
        "eventId": row["event_id"],
        "eventTitle": event["title"],
        "eventTitleJa": event["title_ja"],
        "eventImage": row["event_image"],
        "userImage": row["user_image"],
        "eventDate": to_kst_iso(row["event_date"]),
        "venue": row["venue"],
        "venueJa": row["venue_ja"],
        "memo": row["memo"],
        "stickerPlacements": row["sticker_placements"],
        "participationBadge": badge_json(fake.one("badges", id=pb), fake) if pb else None,
        "completeBadge": badge_json(fake.one("badges", id=cb), fake) if cb else None,
        "createdAt": to_kst_iso(row["created_at"]),
        "updatedAt": to_kst_iso(row["updated_at"]),
        "event": event_brief_json(event),
    }


def event_brief_json(row: dict[str, Any]) -> dict[str, Any]:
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


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def auth(user_id: int) -> dict[str, str]:
    token, _ = create_access_token(user_id)
    return {"Authorization": f"Bearer {token}"}


def storage_url(path: str) -> str:
    return PUBLIC_PREFIX + path


# ==========================================================================
# Seed data
# ==========================================================================

_seed_values = re.search(r"VALUES \((.*?)\n\)\nON CONFLICT", SEED_SQL, flags=re.DOTALL)
assert _seed_values, "cannot find the KOREC VALUES block in 0003_seed_korec_demo.sql"
_seed_dates = re.findall(r"'(\d{4}-\d{2}-\d{2}T[0-9:]+\+09:00)'", _seed_values.group(1))
KOREC_START, KOREC_END = _seed_dates[0], _seed_dates[1]
KOREC_LAT, KOREC_LNG, KOREC_RADIUS = 37.558514, 126.939060, 500
KOREC_TITLE = "신촌 한일 컬처 데모 페스타"
KOREC_TITLE_JA = "新村・日韓カルチャー体験フェスタ"
KOREC_VENUE = "KOREC 신촌"
KOREC_VENUE_JA = "KOREC 新村"
DEMO_NOW = "2026-11-29T14:00:00+09:00"

USER_ME, USER_OTHER, USER_THIRD, USER_MISSING = 1, 2, 3, 404


def seed_users(fake: FakeSupabase) -> None:
    fake.seed(
        "users",
        id=USER_ME,
        provider="demo",
        display_name="Hana",
        picture_url="https://profile.line-scdn.net/hana",
        bio="안녕하세요",
        language="ja",
    )
    fake.seed("users", id=USER_OTHER, provider="demo", display_name="Min", language="ko")
    fake.seed("users", id=USER_THIRD, provider="demo", display_name="Third")


def seed_korec(fake: FakeSupabase) -> dict[str, Any]:
    return fake.seed(
        "events",
        source="seed",
        external_id="demo-korec-shinchon-2026",
        title=KOREC_TITLE,
        title_ja=KOREC_TITLE_JA,
        category="festival",
        raw_category="한일교류",
        area="mapo-seodaemun",
        region="서대문구",
        start_date=KOREC_START,
        end_date=KOREC_END,
        venue_name=KOREC_VENUE,
        venue_name_ja=KOREC_VENUE_JA,
        lat=KOREC_LAT,
        lng=KOREC_LNG,
        verification_radius=KOREC_RADIUS,
        organizer="KOREC / DigiMan Team 3",
    )


def add_event(fake: FakeSupabase, **overrides: Any) -> dict[str, Any]:
    values = {
        "title": "경복궁 야간 개장",
        "title_ja": "景福宮 夜間開場",
        "start_date": "2026-11-20T10:00:00+09:00",
        "end_date": "2026-12-20T18:00:00+09:00",
        "venue_name": "경복궁",
        "venue_name_ja": "景福宮",
        "lat": 37.5796,
        "lng": 126.9770,
        "verification_radius": 300,
        "image_url": "https://example.org/gyeongbokgung.jpg",
    }
    values.update(overrides)
    return fake.seed("events", **values)


def add_mission(fake: FakeSupabase, event_id: int, **overrides: Any) -> dict[str, Any]:
    values = {
        "event_id": event_id,
        "title": "미션",
        "title_ja": "ミッション",
        "description": "설명",
        "description_ja": "説明",
        "difficulty": "easy",
        "verification_method": "text",
        "required": True,
        "is_published": True,
        "sort_order": 1,
    }
    values.update(overrides)
    return fake.seed("missions", **values)


def make_verified(
    fake: FakeSupabase, user_id: int, event_id: int, status: str = "verified"
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A participation that went through the verify RPC: status, timestamp and badge."""
    part = fake.seed(
        "participations",
        user_id=user_id,
        event_id=event_id,
        status=status,
        verification_method="gps",
        verified_at="2026-11-29T04:30:00+00:00",
    )
    badge = fake.seed(
        "badges",
        user_id=user_id,
        event_id=event_id,
        badge_type="participation",
        badge_name="참여 뱃지",
        badge_name_ja="参加バッジ",
        badge_image="/static/badges/badge-participation.svg",
    )
    return part, badge


@dataclass
class World:
    korec: dict[str, Any]
    photo: dict[str, Any]
    text: dict[str, Any]
    optional: dict[str, Any]
    hidden: dict[str, Any]


def seed_world(fake: FakeSupabase) -> World:
    seed_users(fake)
    korec = seed_korec(fake)
    photo = add_mission(
        fake,
        korec["id"],
        title="행사장 포토존 인증샷",
        title_ja="会場のフォトスポットを撮ろう",
        description="행사장 분위기를 담은 사진 1장을 올려주세요.",
        description_ja="会場の雰囲気が伝わる写真を1枚アップしよう！",
        verification_method="photo",
        sort_order=1,
    )
    text = add_mission(
        fake,
        korec["id"],
        title="오늘의 한 줄 소감 남기기",
        title_ja="今日のひとこと感想を書こう",
        description="행사에 참여한 소감을 200자 이내로 남겨주세요.",
        description_ja="参加した感想を200文字以内で残そう！",
        verification_method="text",
        sort_order=2,
    )
    optional = add_mission(
        fake,
        korec["id"],
        title="보너스: 친구에게 추천",
        title_ja=None,
        description_ja=None,
        difficulty="normal",
        verification_method="text",
        required=False,
        sort_order=2,
    )
    hidden = add_mission(
        fake,
        korec["id"],
        title="AI 후보 미션",
        verification_method="photo",
        required=True,
        is_published=False,
        sort_order=0,
    )
    return World(korec=korec, photo=photo, text=text, optional=optional, hidden=hidden)


# ==========================================================================
# Fixtures
# ==========================================================================


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (
        "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_STORAGE_BUCKET",
        "MAX_LOCATION_ACCURACY_M",
        "DEFAULT_VERIFICATION_RADIUS_M",
        "OPENAI_API_KEY",
        "SEOUL_OPEN_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JWT_SECRET_KEY", "test-only-secret-not-real-0123456789abcdef")
    # Pinned so the expected `/api/static/...` badge paths do not depend on a local `.env`.
    monkeypatch.setenv("API_PREFIX", "/api")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class Clock:
    def __init__(self) -> None:
        self.now = datetime.fromisoformat(DEMO_NOW).astimezone(UTC)

    def set(self, iso: str) -> None:
        self.now = datetime.fromisoformat(iso).astimezone(UTC)


@pytest.fixture
def fake() -> FakeSupabase:
    return FakeSupabase()


@pytest.fixture
def world(fake: FakeSupabase) -> World:
    return seed_world(fake)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Freeze the L5 clock seam `app.services.participations.current_time`."""
    frozen = Clock()
    monkeypatch.setattr("app.services.participations.current_time", lambda: frozen.now)
    return frozen


@pytest.fixture
def api(fake: FakeSupabase, clock: Clock) -> Iterator[TestClient]:
    app = importlib.import_module("app.main").app
    app.dependency_overrides[get_supabase] = lambda: fake
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.pop(get_supabase, None)


@pytest.fixture
def rollover_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    original = tempfile.SpooledTemporaryFile.rollover

    def recording(self: Any) -> None:
        calls.append(self)
        original(self)

    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "rollover", recording)
    return calls


def verify(
    api: TestClient,
    participation_id: int,
    lat: float,
    lng: float,
    accuracy: float | None = None,
    user: int = USER_ME,
) -> httpx.Response:
    body: dict[str, Any] = {"latitude": lat, "longitude": lng}
    if accuracy is not None:
        body["accuracy"] = accuracy
    return api.post(f"/api/participations/{participation_id}/verify", json=body, headers=auth(user))


def submit(api: TestClient, mission_id: int, body: dict[str, Any], user: int = USER_ME):
    return api.post(f"/api/missions/{mission_id}/submissions", json=body, headers=auth(user))


def upload(
    api: TestClient, data: bytes, filename: str, content_type: str, user: int = USER_ME
) -> httpx.Response:
    return api.post(
        "/api/uploads/images",
        files={"file": (filename, data, content_type)},
        headers=auth(user),
    )


# A point about 160 m northwest of the KOREC venue and an unusual accuracy (INV-6 markers).
NEAR_LAT, NEAR_LNG, NEAR_ACC = 37.559281, 126.937513, 17.83
FAR_LAT, FAR_LNG = 37.571946, 126.961377  # about 2.5 km away
LOW_ACC = 231.77


# ==========================================================================
# Tests of the fake itself (select with -k fake)
# ==========================================================================


def test_fake_rpc_signatures_equal_the_sql_headers() -> None:
    headers = re.findall(r"CREATE OR REPLACE FUNCTION (\w+)\(", RPC_SQL)
    assert set(RPC_SIGNATURES) == set(headers)
    summary = {
        name: [(p.name, p.has_default) for p in params] for name, params in RPC_SIGNATURES.items()
    }
    assert summary == {
        "verify_participation_and_grant_badge": [
            ("p_participation_id", False),
            ("p_user_id", False),
            ("p_method", True),
        ],
        "submit_mission_and_unlock_reward": [
            ("p_user_id", False),
            ("p_mission_id", False),
            ("p_submission_type", False),
            ("p_text_content", True),
            ("p_image_url", True),
        ],
        "accept_companion_request": [
            ("p_post_id", False),
            ("p_request_id", False),
            ("p_author_id", False),
        ],
    }
    assert RPC_SIGNATURES["verify_participation_and_grant_badge"][2].default == "gps"


def test_fake_rpc_rejects_unknown_parameter_name(fake: FakeSupabase) -> None:
    with pytest.raises(AssertionError, match="unknown parameter"):
        fake.rpc(
            "verify_participation_and_grant_badge",
            {"p_participation_id": 1, "p_user_id": 1, "p_latitude": 37.5},
        )
    with pytest.raises(AssertionError, match="unknown parameter"):
        fake.rpc(
            "submit_mission_and_unlock_reward",
            {"p_user_id": 1, "p_mission_id": 1, "p_submission_type": "text", "p_text": "x"},
        )


def test_fake_rpc_rejects_missing_required_parameter(fake: FakeSupabase) -> None:
    with pytest.raises(AssertionError, match="missing required"):
        fake.rpc("verify_participation_and_grant_badge", {"p_participation_id": 1})
    with pytest.raises(AssertionError, match="missing required"):
        fake.rpc("submit_mission_and_unlock_reward", {"p_user_id": 1, "p_mission_id": 1})


def test_fake_rpc_rejects_unknown_function_and_wrong_types(fake: FakeSupabase) -> None:
    with pytest.raises(AssertionError, match="unknown RPC"):
        fake.rpc("verify_participation", {"p_participation_id": 1, "p_user_id": 1})
    with pytest.raises(AssertionError, match="must be an int"):
        fake.rpc(
            "verify_participation_and_grant_badge", {"p_participation_id": "1", "p_user_id": 1}
        )


@pytest.mark.parametrize(
    "call",
    [
        lambda db: db.table("participations").insert({"user_id": 1, "latitude": 1.0}),
        lambda db: db.table("participations").update({"lat": 1.0}),
        lambda db: db.table("participations").upsert({"user_id": 1, "gps": "x"}),
        lambda db: db.table("participations").select("id,distance"),
        lambda db: db.table("participations").select("*").eq("eventId", 1),
        lambda db: db.table("participations").select("*").in_("userId", [1]),
        lambda db: db.table("participations").select("*").order("createdAt", desc=True),
        lambda db: db.table("experience_cards").select("*, events(*)"),
    ],
    ids=["insert", "update", "upsert", "select", "eq", "in", "order", "embed"],
)
def test_fake_rejects_unknown_column(fake: FakeSupabase, call: Callable[[Any], Any]) -> None:
    with pytest.raises(AssertionError, match="unknown column"):
        call(fake)


def test_fake_rejects_unknown_table_and_methods_outside_l4(fake: FakeSupabase) -> None:
    with pytest.raises(AssertionError, match="unknown table"):
        fake.table("participation")
    select = fake.table("participations").select("*")
    for name in ("single", "maybe_single", "neq", "is_", "gte", "like", "filter", "not_"):
        with pytest.raises(AttributeError):
            getattr(select, name)
    for name in ("delete", "eq", "rpc"):
        with pytest.raises(AttributeError):
            getattr(fake.table("participations"), name)
    for name in ("from_", "postgrest", "auth"):
        with pytest.raises(AttributeError):
            getattr(fake, name)
    with pytest.raises(AttributeError):
        fake.table("participations").update({"status": "joined"}).order("id")


def test_fake_schema_columns_defaults_and_uniques(fake: FakeSupabase) -> None:
    assert set(SCHEMA["participations"].columns) == {
        "id",
        "user_id",
        "event_id",
        "status",
        "verification_method",
        "verified_at",
        "created_at",
    }
    assert ("uq_participations_user_event", ("user_id", "event_id")) in SCHEMA[
        "participations"
    ].uniques
    assert SCHEMA["mission_submissions"].columns["text_content"].length == 200
    assert BUCKET_LIMIT == 10485760
    assert set(BUCKET_MIME_TYPES) == {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "image/heic",
        "image/heif",
    }
    seed_users(fake)
    event = add_event(fake)
    row = (
        fake.table("participations")
        .insert({"user_id": USER_ME, "event_id": event["id"]})
        .execute()
        .data[0]
    )
    assert row["status"] == "joined" and row["verified_at"] is None
    assert row["created_at"].endswith("+00:00")
    with pytest.raises(APIError) as info:
        fake.table("participations").insert({"user_id": USER_ME, "event_id": event["id"]}).execute()
    assert info.value.code == "23505"
    assert "uq_participations_user_event" in info.value.message
    card = fake.seed("experience_cards", user_id=USER_ME, event_id=event["id"])
    assert card["memo"] == "" and card["venue"] == ""
    with pytest.raises(APIError) as info:
        fake.table("experience_cards").update({"memo": None}).eq("id", card["id"]).execute()
    assert info.value.code == "23502"


def test_fake_select_count_range_and_order(fake: FakeSupabase) -> None:
    seed_users(fake)
    for i in range(5):
        add_event(fake, title=f"e{i}", verification_radius=100 + i)
    result = (
        fake.table("events")
        .select("id,title", count="exact")
        .order("verification_radius", desc=True)
        .range(1, 2)
        .execute()
    )
    assert result.count == 5
    assert [r["title"] for r in result.data] == ["e3", "e2"]
    assert set(result.data[0]) == {"id", "title"}
    assert fake.table("events").select("id").execute().count is None


def test_fake_counted_range_past_the_end_raises_pgrst103_r19(fake: FakeSupabase) -> None:
    seed_users(fake)
    for i in range(3):
        add_event(fake, title=f"e{i}")

    def counted(start: int, end: int) -> FakeResponse:
        return fake.table("events").select("*", count="exact").range(start, end).execute()

    for start, end in ((3, 3), (5, 9), (3, 22)):
        with pytest.raises(APIError) as info:
            counted(start, end)
        assert info.value.json() == {
            "code": "PGRST103",
            "message": "Requested range not satisfiable",
            "details": f"An offset of {start} was requested, but there are only 3 rows.",
            "hint": None,
        }
    assert [e.code for e in fake.raised] == ["PGRST103"] * 3
    last = counted(2, 9)  # the last row is still inside
    assert (len(last.data), last.count) == (1, 3)
    # Without a count PostgREST returns [] instead.
    uncounted = fake.table("events").select("*").range(3, 3).execute()
    assert (uncounted.data, uncounted.count) == ([], None)
    # Offset 0 never raises, even with no matching row.
    empty = fake.table("events").select("id", count="exact").eq("id", 1).range(0, 19).execute()
    assert (empty.data, empty.count) == ([], 0)
    with pytest.raises(APIError) as info:
        fake.table("events").select("id", count="exact").eq("id", 1).range(20, 39).execute()
    assert info.value.details == "An offset of 20 was requested, but there are only 0 rows."
    assert len(fake.raised) == 4


# ---- the RPC contract derived from 0002_rpc_functions.sql -------------------


def _rpc_bodies(sql: str) -> dict[str, str]:
    sql = _strip_sql_comments(sql)
    return {
        m.group(1): m.group(2)
        for m in re.finditer(
            r"CREATE OR REPLACE FUNCTION (\w+)\(.*?AS \$\$(.*?)\$\$;", sql, flags=re.DOTALL
        )
    }


def parse_rpc_contract(sql: str) -> dict[str, dict[str, set[str]]]:
    """Per function: the keys of `RETURN jsonb_build_object(...)` and every RAISE message."""
    contract: dict[str, dict[str, set[str]]] = {}
    for name, body in _rpc_bodies(sql).items():
        returns = re.findall(r"RETURN jsonb_build_object\((.*?)\);", body, flags=re.DOTALL)
        assert len(returns) == 1, f"{name}: expected one RETURN jsonb_build_object"
        args = [a.strip() for a in returns[0].split(",")]
        assert len(args) % 2 == 0, f"{name}: odd jsonb_build_object argument list {args}"
        keys = set()
        for key in args[::2]:
            assert re.fullmatch(r"'\w+'", key), f"{name}: key {key!r} is not a literal"
            keys.add(key.strip("'"))
        raises = set(re.findall(r"RAISE EXCEPTION '([^']+)'", body))
        assert len(re.findall(r"RAISE EXCEPTION", body)) == len(
            re.findall(r"RAISE EXCEPTION '[^']+'", body)
        ), f"{name}: a RAISE without a plain message literal"
        contract[name] = {"keys": keys, "raises": raises}
    return contract


RPC_CONTRACT = parse_rpc_contract(RPC_SQL)

# What the API must answer for each RAISE of the two D3 functions (C4). A new RAISE in the SQL
# fails test_rpc_error_table_covers_every_sql_raise until it is added here and tested.
D3_RPC_ERRORS: dict[str, dict[str, tuple[int, str]]] = {
    "verify_participation_and_grant_badge": {
        "PARTICIPATION_NOT_FOUND": (404, "PARTICIPATION_NOT_FOUND"),
        "ALREADY_VERIFIED": (409, "ALREADY_VERIFIED"),
    },
    "submit_mission_and_unlock_reward": {
        "MISSION_NOT_FOUND": (404, "MISSION_NOT_FOUND"),
        "NOT_VERIFIED": (403, "NOT_VERIFIED"),
        "ALREADY_SUBMITTED": (409, "ALREADY_SUBMITTED"),
    },
}
_FAKE_PORTS = {
    "verify_participation_and_grant_badge": "_rpc_verify",
    "submit_mission_and_unlock_reward": "_rpc_submit",
}


def test_fake_rpc_contract_parser_reads_the_sql() -> None:
    assert set(RPC_CONTRACT) == set(RPC_SIGNATURES)
    assert RPC_CONTRACT["accept_companion_request"]["raises"] == {
        "POST_NOT_FOUND",
        "NOT_AUTHOR",
        "POST_CLOSED",
        "REQUEST_NOT_FOUND",
        "REQUEST_NOT_PENDING",
        "POST_FULL",
    }
    assert RPC_CONTRACT["verify_participation_and_grant_badge"]["keys"] == {
        "participation_id",
        "event_id",
        "status",
        "participation_badge_id",
    }


def test_rpc_error_table_covers_every_sql_raise() -> None:
    assert set(D3_RPC_ERRORS) == set(_FAKE_PORTS)
    for name, table in D3_RPC_ERRORS.items():
        assert set(table) == RPC_CONTRACT[name]["raises"], name


def test_fake_rpc_ports_raise_exactly_the_sql_messages(fake: FakeSupabase) -> None:
    # Statically: the messages the port's source can raise.
    for name, method in _FAKE_PORTS.items():
        source = inspect.getsource(getattr(FakeSupabase, method))
        assert set(re.findall(r'raise_p0001\("(\w+)"\)', source)) == RPC_CONTRACT[name]["raises"]
    # Dynamically: every message is reachable through the port.
    w = seed_world(fake)
    joined = fake.seed("participations", user_id=USER_ME, event_id=w.korec["id"])
    done, _ = make_verified(fake, USER_OTHER, w.korec["id"])
    fake.seed(
        "mission_submissions",
        mission_id=w.text["id"],
        user_id=USER_OTHER,
        submission_type="text",
        text_content="x",
    )
    verify_fn, submit_fn = list(_FAKE_PORTS)
    scenarios = {
        (verify_fn, "PARTICIPATION_NOT_FOUND"): {
            "p_participation_id": joined["id"],
            "p_user_id": USER_OTHER,
        },
        (verify_fn, "ALREADY_VERIFIED"): {
            "p_participation_id": done["id"],
            "p_user_id": USER_OTHER,
        },
        (submit_fn, "MISSION_NOT_FOUND"): {
            "p_user_id": USER_OTHER,
            "p_mission_id": w.hidden["id"],
            "p_submission_type": "text",
        },
        (submit_fn, "NOT_VERIFIED"): {
            "p_user_id": USER_ME,
            "p_mission_id": w.text["id"],
            "p_submission_type": "text",
        },
        (submit_fn, "ALREADY_SUBMITTED"): {
            "p_user_id": USER_OTHER,
            "p_mission_id": w.text["id"],
            "p_submission_type": "text",
        },
    }
    assert {k for k in scenarios} == {
        (name, msg) for name in _FAKE_PORTS for msg in RPC_CONTRACT[name]["raises"]
    }
    for (name, message), params in scenarios.items():
        with pytest.raises(APIError) as info:
            fake.rpc(name, params).execute()
        assert info.value.json() == {
            "message": message,
            "code": "P0001",
            "details": None,
            "hint": None,
        }


def test_fake_rpc_ports_return_exactly_the_sql_keys(fake: FakeSupabase) -> None:
    w = seed_world(fake)
    part = fake.seed("participations", user_id=USER_ME, event_id=w.korec["id"])
    verify_fn, submit_fn = list(_FAKE_PORTS)
    data = fake.rpc(verify_fn, {"p_participation_id": part["id"], "p_user_id": USER_ME}).execute()
    assert set(data.data) == RPC_CONTRACT[verify_fn]["keys"]

    def call(mission: dict[str, Any], **extra: Any) -> dict[str, Any]:
        params = {"p_user_id": USER_ME, "p_mission_id": mission["id"], **extra}
        return fake.rpc(submit_fn, params).execute().data

    partial = call(w.photo, p_submission_type="photo", p_image_url=storage_url("uploads/1/a.jpg"))
    assert partial["is_all_completed"] is False
    complete = call(w.text, p_submission_type="text", p_text_content="done")
    assert complete["is_all_completed"] is True
    for result in (partial, complete):
        assert set(result) == RPC_CONTRACT[submit_fn]["keys"]


def test_fake_rpc_ports_raise_and_return_like_the_sql(fake: FakeSupabase) -> None:
    w = seed_world(fake)
    part = fake.seed("participations", user_id=USER_ME, event_id=w.korec["id"])
    with pytest.raises(APIError) as info:
        fake.rpc(
            "verify_participation_and_grant_badge",
            {"p_participation_id": part["id"], "p_user_id": USER_OTHER},
        ).execute()
    assert (info.value.code, info.value.message) == ("P0001", "PARTICIPATION_NOT_FOUND")
    data = (
        fake.rpc(
            "verify_participation_and_grant_badge",
            {"p_participation_id": part["id"], "p_user_id": USER_ME},
        )
        .execute()
        .data
    )
    assert isinstance(data, dict)
    badge = fake.one("badges", user_id=USER_ME, badge_type="participation")
    assert data == {
        "participation_id": part["id"],
        "event_id": w.korec["id"],
        "status": "verified",
        "participation_badge_id": badge["id"],
    }
    assert (badge["badge_name"], badge["badge_name_ja"], badge["badge_image"]) == (
        "참여 뱃지",
        "参加バッジ",
        "/static/badges/badge-participation.svg",
    )
    assert fake.one("participations", id=part["id"])["verification_method"] == "gps"
    with pytest.raises(APIError) as info:
        fake.rpc(
            "verify_participation_and_grant_badge",
            {"p_participation_id": part["id"], "p_user_id": USER_ME, "p_method": "gps"},
        ).execute()
    assert info.value.message == "ALREADY_VERIFIED"

    def call(mission: dict[str, Any], **extra: Any) -> dict[str, Any]:
        params = {"p_user_id": USER_ME, "p_mission_id": mission["id"], **extra}
        return fake.rpc("submit_mission_and_unlock_reward", params).execute().data

    first = call(w.photo, p_submission_type="photo", p_image_url=storage_url("uploads/1/a.jpg"))
    assert first["is_all_completed"] is False and first["experience_card_id"] is None
    assert (first["completed_required"], first["total_required"]) == (1, 2)
    with pytest.raises(APIError) as info:
        call(w.photo, p_submission_type="photo", p_image_url=storage_url("uploads/1/b.jpg"))
    assert info.value.message == "ALREADY_SUBMITTED"
    with pytest.raises(APIError) as info:
        call(w.hidden, p_submission_type="photo")
    assert info.value.message == "MISSION_NOT_FOUND"
    with pytest.raises(APIError) as info:
        call(w.text, p_submission_type="text", p_text_content="x" * 201)
    assert info.value.code == "22001"
    second = call(w.text, p_submission_type="text", p_text_content="좋았다")
    assert set(second) == {
        "submission_id",
        "event_id",
        "completed_required",
        "total_required",
        "is_all_completed",
        "complete_badge_id",
        "experience_card_id",
    }
    assert second["is_all_completed"] is True
    card = fake.one("experience_cards", id=second["experience_card_id"])
    assert card["user_image"] == storage_url("uploads/1/a.jpg")
    assert card["participation_badge_id"] == badge["id"]
    assert fake.one("participations", id=part["id"])["status"] == "completed"
    third = call(w.optional, p_submission_type="text", p_text_content="추천")
    assert third["experience_card_id"] == card["id"]
    assert third["complete_badge_id"] == second["complete_badge_id"]
    assert len(fake.rows("experience_cards")) == 1


def test_fake_storage_is_strict(fake: FakeSupabase) -> None:
    bucket = fake.storage.from_(BUCKET)
    with pytest.raises(AssertionError, match="bytes"):
        bucket.upload("uploads/1/a.png", bytearray(b"x"), {"content-type": "image/png"})
    with pytest.raises(AssertionError, match="content-type"):
        bucket.upload("uploads/1/a.png", b"x", None)
    with pytest.raises(AssertionError, match="content-type"):
        bucket.upload("uploads/1/a.png", b"x", {"content-type": "text/plain;charset=UTF-8"})
    with pytest.raises(AssertionError, match="bucket"):
        fake.storage.from_("other").upload("uploads/1/a.png", b"x", {"content-type": "image/png"})
    bucket.upload("uploads/1/a.png", b"x", {"content-type": "image/png"})
    assert bucket.get_public_url("uploads/1/a.png") == storage_url("uploads/1/a.png")
    sizes = [e["size"] for e in fake.entries("storage.upload")]
    assert sizes == [1, 1, 1, 1, 1]


def test_fake_seed_matches_the_korec_migration() -> None:
    assert (KOREC_START, KOREC_END) == ("2026-11-26T00:00:00+09:00", "2026-12-05T23:59:00+09:00")
    block = _seed_values.group(1)
    for literal in (KOREC_TITLE, KOREC_TITLE_JA, KOREC_VENUE, KOREC_VENUE_JA):
        assert f"'{literal}'" in block
    assert re.search(r"\b37\.558514,\s*126\.939060,\s*500,", block)


# ==========================================================================
# Authentication on every protected route
# ==========================================================================

PROTECTED = [
    ("post", "/api/uploads/images", {"files": {"file": ("a.png", b"\x89PNG", "image/png")}}),
    ("post", "/api/events/1001/participation", {}),
    ("get", "/api/events/1001/participation", {}),
    ("post", "/api/participations/5001/verify", {"json": {"latitude": 37.5, "longitude": 127.0}}),
    ("post", "/api/missions/6001/submissions", {"json": {"submissionType": "text", "text": "a"}}),
    ("get", "/api/me", {}),
    ("patch", "/api/me", {"json": {"bio": "x"}}),
    ("get", "/api/me/summary", {}),
    ("get", "/api/me/participations", {}),
    ("get", "/api/me/companions", {}),
    ("get", "/api/me/badges", {}),
    ("get", "/api/me/experience-cards", {}),
    ("get", "/api/experience-cards/9001", {}),
    ("patch", "/api/experience-cards/9001", {"json": {"memo": "x"}}),
]


@pytest.mark.parametrize(
    ("method", "path", "kwargs"), PROTECTED, ids=[f"{m} {p}" for m, p, _ in PROTECTED]
)
def test_protected_routes_answer_401_without_token(
    api: TestClient, fake: FakeSupabase, world: World, method: str, path: str, kwargs: dict
) -> None:
    response = api.request(method.upper(), path, **kwargs)
    assert_error(response, 401, "UNAUTHORIZED")
    bad = api.request(method.upper(), path, headers={"Authorization": "Bearer nope"}, **kwargs)
    assert_error(bad, 401, "UNAUTHORIZED")
    assert fake.writes() == [] and fake.entries("rpc") == [] and fake.objects == {}


def test_missions_list_with_invalid_token_is_401(api: TestClient, world: World) -> None:
    response = api.get(
        f"/api/events/{world.korec['id']}/missions", headers={"Authorization": "Bearer nope"}
    )
    assert_error(response, 401, "UNAUTHORIZED")


D3_PATH_ROUTES = [
    ("post", "/api/events/{}/participation", {}, "eventId"),
    ("get", "/api/events/{}/participation", {}, "eventId"),
    ("get", "/api/events/{}/missions", {}, "eventId"),
    (
        "post",
        "/api/participations/{}/verify",
        {"json": {"latitude": 37.5, "longitude": 127}},
        "participationId",
    ),
    (
        "post",
        "/api/missions/{}/submissions",
        {"json": {"submissionType": "text", "text": "a"}},
        "missionId",
    ),
    ("get", "/api/experience-cards/{}", {}, "cardId"),
    ("patch", "/api/experience-cards/{}", {"json": {"memo": "x"}}, "cardId"),
]
D3_PATH_ROUTE_IDS = ["create", "get", "missions", "verify", "submit", "card", "card-patch"]
BIGINT_MAX = 2**63 - 1


@pytest.mark.parametrize(
    ("method", "template", "kwargs", "field"), D3_PATH_ROUTES, ids=D3_PATH_ROUTE_IDS
)
def test_non_integer_path_ids_are_400(
    api: TestClient, world: World, method: str, template: str, kwargs: dict, field: str
) -> None:
    response = api.request(method.upper(), template.format("abc"), headers=auth(USER_ME), **kwargs)
    assert_error(response, 400, "VALIDATION_ERROR", field=field)


@pytest.mark.parametrize(
    "bad_id",
    ["99999999999999999999", "0", str(BIGINT_MAX + 1)],
    ids=["20-digits", "zero", "bigint-max-plus-1"],
)
@pytest.mark.parametrize(
    ("method", "template", "kwargs", "field"), D3_PATH_ROUTES, ids=D3_PATH_ROUTE_IDS
)
def test_path_ids_outside_bigint_range_are_400_r20(
    api: TestClient,
    fake: FakeSupabase,
    world: World,
    method: str,
    template: str,
    kwargs: dict,
    field: str,
    bad_id: str,
) -> None:
    response = api.request(method.upper(), template.format(bad_id), headers=auth(USER_ME), **kwargs)
    assert_error(response, 400, "VALIDATION_ERROR", field=field)
    assert fake.writes() == [] and fake.entries("rpc") == []


@pytest.mark.parametrize(
    ("method", "template", "kwargs", "field"), D3_PATH_ROUTES, ids=D3_PATH_ROUTE_IDS
)
def test_path_id_at_bigint_max_is_not_a_validation_error_r20(
    api: TestClient,
    fake: FakeSupabase,
    world: World,
    method: str,
    template: str,
    kwargs: dict,
    field: str,
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    response = api.request(
        method.upper(), template.format(BIGINT_MAX), headers=auth(USER_ME), **kwargs
    )
    assert response.status_code == 404, response.text
    assert response.json()["code"] != "VALIDATION_ERROR"


# ==========================================================================
# A2 / A3 participations
# ==========================================================================


def test_participation_create_is_201_then_200_with_same_id(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    first = api.post(f"/api/events/{eid}/participation", headers=auth(USER_ME))
    assert first.status_code == 201, first.text
    body = first.json()
    assert set(body) == PARTICIPATION_KEYS
    row = fake.one("participations", user_id=USER_ME, event_id=eid)
    assert body == {"id": row["id"], "eventId": eid, "status": "joined", "verifiedAt": None}

    second = api.post(f"/api/events/{eid}/participation", headers=auth(USER_ME))
    assert second.status_code == 200, second.text
    assert second.json() == body
    inserts = fake.entries("insert", "participations")
    assert len(inserts) == 1
    assert inserts[0]["rows"] == [{"user_id": USER_ME, "event_id": eid}]
    assert len(fake.rows("participations")) == 1


def test_participation_create_for_verified_row_returns_it(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part, _ = make_verified(fake, USER_ME, world.korec["id"])
    response = api.post(f"/api/events/{world.korec['id']}/participation", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": part["id"],
        "eventId": world.korec["id"],
        "status": "verified",
        "verifiedAt": to_kst_iso(part["verified_at"]),
    }
    assert_kst(response.json()["verifiedAt"])
    assert fake.writes() == []


def test_participation_create_unknown_event_is_404(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    response = api.post("/api/events/999999/participation", headers=auth(USER_ME))
    assert_error(response, 404, "EVENT_NOT_FOUND")
    assert fake.writes() == []


def test_participation_create_for_deleted_user_is_401_r21(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    assert fake.rows("users", id=USER_MISSING) == []
    response = api.post(
        f"/api/events/{world.korec['id']}/participation", headers=auth(USER_MISSING)
    )
    assert_error(response, 401, "UNAUTHORIZED")
    assert fake.rows("participations") == []
    # Whatever was attempted, no update or upsert follows, and no second insert.
    assert [w["op"] for w in fake.writes()] in ([], ["insert"])


def test_participation_create_when_event_vanishes_before_insert_is_404_r21(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    event = add_event(fake)

    def event_deleted_meanwhile(db: FakeSupabase) -> None:
        db.tables["events"] = [e for e in db.tables["events"] if e["id"] != event["id"]]

    fake.before_insert["participations"] = event_deleted_meanwhile
    response = api.post(f"/api/events/{event['id']}/participation", headers=auth(USER_ME))
    assert_error(response, 404, "EVENT_NOT_FOUND")
    assert fake.rows("participations") == []


def test_participation_create_race_on_unique_returns_200(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    concurrent: dict[str, Any] = {}

    def other_request_wins(db: FakeSupabase) -> None:
        concurrent.update(db.seed("participations", user_id=USER_ME, event_id=eid))

    fake.before_insert["participations"] = other_request_wins
    response = api.post(f"/api/events/{eid}/participation", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": concurrent["id"],
        "eventId": eid,
        "status": "joined",
        "verifiedAt": None,
    }
    assert len(fake.rows("participations")) == 1


def test_participation_get(api: TestClient, fake: FakeSupabase, world: World) -> None:
    eid = world.korec["id"]
    missing = api.get(f"/api/events/{eid}/participation", headers=auth(USER_ME))
    assert_error(missing, 404, "PARTICIPATION_NOT_FOUND")
    no_event = api.get("/api/events/999999/participation", headers=auth(USER_ME))
    assert_error(no_event, 404, "PARTICIPATION_NOT_FOUND")

    fake.seed("participations", user_id=USER_OTHER, event_id=eid)
    others_only = api.get(f"/api/events/{eid}/participation", headers=auth(USER_ME))
    assert_error(others_only, 404, "PARTICIPATION_NOT_FOUND")

    part, _ = make_verified(fake, USER_ME, eid)
    found = api.get(f"/api/events/{eid}/participation", headers=auth(USER_ME))
    assert found.status_code == 200, found.text
    assert found.json() == {
        "id": part["id"],
        "eventId": eid,
        "status": "verified",
        "verifiedAt": to_kst_iso(part["verified_at"]),
    }
    assert fake.writes() == []


# ==========================================================================
# A4 GPS verification
# ==========================================================================


def test_korec_shinchon_demo_verify_success_test25(
    api: TestClient, fake: FakeSupabase, world: World, clock: Clock
) -> None:
    clock.set(DEMO_NOW)
    eid = world.korec["id"]
    created = api.post(f"/api/events/{eid}/participation", headers=auth(USER_ME))
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    fake.log.clear()

    response = verify(api, pid, NEAR_LAT, NEAR_LNG, NEAR_ACC)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == VERIFY_KEYS
    distance = haversine_m(NEAR_LAT, NEAR_LNG, KOREC_LAT, KOREC_LNG)
    assert 100 < distance < 500
    row = fake.one("participations", id=pid)
    assert (row["status"], row["verification_method"]) == ("verified", "gps")
    badge = fake.one("badges", user_id=USER_ME, event_id=eid, badge_type="participation")
    assert body == {
        "participationId": pid,
        "eventId": eid,
        "status": "verified",
        "distanceMeters": round(distance),
        "verifiedAt": to_kst_iso(row["verified_at"]),
        "participationBadge": {
            "id": badge["id"],
            "eventId": eid,
            "badgeType": "participation",
            "badgeName": "참여 뱃지",
            "badgeNameJa": "参加バッジ",
            "badgeImage": "/api/static/badges/badge-participation.svg",
            "acquiredAt": to_kst_iso(badge["acquired_at"]),
            "event": event_brief_json(world.korec),
        },
    }
    assert type(body["distanceMeters"]) is int
    assert_kst(body["verifiedAt"])
    assert_kst(body["participationBadge"]["acquiredAt"])
    assert set(body["participationBadge"]) == BADGE_KEYS
    assert fake.rpc_calls() == [
        {
            "name": "verify_participation_and_grant_badge",
            "params": {"p_participation_id": pid, "p_user_id": USER_ME, "p_method": "gps"},
        }
    ]
    assert fake.writes() == []  # the RPC is the only write path

    again = verify(api, pid, NEAR_LAT, NEAR_LNG, NEAR_ACC)
    assert_error(again, 409, "ALREADY_VERIFIED")


def test_verify_without_accuracy_succeeds(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    mine = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    response = verify(api, mine["id"], NEAR_LAT, NEAR_LNG)
    assert response.status_code == 200, response.text
    theirs = fake.seed("participations", user_id=USER_OTHER, event_id=world.korec["id"])
    explicit_null = api.post(
        f"/api/participations/{theirs['id']}/verify",
        json={"latitude": NEAR_LAT, "longitude": NEAR_LNG, "accuracy": None},
        headers=auth(USER_OTHER),
    )
    assert explicit_null.status_code == 200, explicit_null.text


def test_verify_participation_not_found_is_404(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    assert_error(verify(api, 999999, NEAR_LAT, NEAR_LNG, NEAR_ACC), 404, "PARTICIPATION_NOT_FOUND")
    assert fake.entries("rpc") == []
    assert fake.writes() == []


def test_verify_other_users_participation_is_403(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part = fake.seed("participations", user_id=USER_OTHER, event_id=world.korec["id"])
    assert_error(verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC), 403, "FORBIDDEN")
    assert fake.entries("rpc") == []
    assert fake.writes() == []
    assert fake.one("participations", id=part["id"])["status"] == "joined"


@pytest.mark.parametrize("status", ["verified", "completed"])
def test_verify_already_verified_is_409(
    api: TestClient, fake: FakeSupabase, world: World, status: str
) -> None:
    part, _ = make_verified(fake, USER_ME, world.korec["id"], status=status)
    assert_error(verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC), 409, "ALREADY_VERIFIED")
    assert fake.entries("rpc") == []
    assert fake.writes() == []


@pytest.mark.parametrize(
    ("lat", "lng"), [(None, None), (None, 126.937), (37.5582, None)], ids=["both", "lat", "lng"]
)
def test_verify_event_location_unavailable_is_400(
    api: TestClient, fake: FakeSupabase, world: World, lat: float | None, lng: float | None
) -> None:
    event = add_event(fake, lat=lat, lng=lng)
    part = fake.seed("participations", user_id=USER_ME, event_id=event["id"])
    response = verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC)
    assert_error(response, 400, "EVENT_LOCATION_UNAVAILABLE")
    assert fake.entries("rpc") == []
    assert fake.writes() == []


def test_verify_event_not_started_is_400(
    api: TestClient, fake: FakeSupabase, world: World, clock: Clock
) -> None:
    clock.set("2026-11-25T23:59:59+09:00")
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    assert_error(verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC), 400, "EVENT_NOT_STARTED")
    assert fake.entries("rpc") == []
    assert fake.writes() == []


def test_verify_event_ended_is_400(
    api: TestClient, fake: FakeSupabase, world: World, clock: Clock
) -> None:
    clock.set("2026-12-05T23:59:01+09:00")
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    assert_error(verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC), 400, "EVENT_ENDED")
    assert fake.entries("rpc") == []
    assert fake.writes() == []


def test_verify_low_accuracy_is_400(api: TestClient, fake: FakeSupabase, world: World) -> None:
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    assert_error(verify(api, part["id"], NEAR_LAT, NEAR_LNG, 200.01), 400, "LOW_ACCURACY")
    assert fake.entries("rpc") == []
    assert fake.writes() == []
    ok = verify(api, part["id"], NEAR_LAT, NEAR_LNG, 200)  # the limit itself passes
    assert ok.status_code == 200, ok.text


def test_verify_out_of_range_is_400_with_detail(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    body = assert_error(verify(api, part["id"], FAR_LAT, FAR_LNG, NEAR_ACC), 400, "OUT_OF_RANGE")
    expected = round(haversine_m(FAR_LAT, FAR_LNG, KOREC_LAT, KOREC_LNG))
    assert body["detail"] == {"distanceMeters": expected, "radiusMeters": 500}
    assert type(body["detail"]["distanceMeters"]) is int
    assert fake.entries("rpc") == []
    assert fake.writes() == []
    assert fake.one("participations", id=part["id"])["status"] == "joined"


def test_verify_out_of_range_uses_unrounded_distance(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    just_outside = KOREC_LAT + math.degrees(500.4 / 6371000.0)
    just_inside = KOREC_LAT + math.degrees(499.6 / 6371000.0)
    part = fake.seed("participations", user_id=USER_ME, event_id=eid)
    body = assert_error(verify(api, part["id"], just_outside, KOREC_LNG), 400, "OUT_OF_RANGE")
    assert body["detail"] == {"distanceMeters": 500, "radiusMeters": 500}
    assert fake.entries("rpc") == [] and fake.writes() == []
    ok = verify(api, part["id"], just_inside, KOREC_LNG)
    assert ok.status_code == 200, ok.text
    assert ok.json()["distanceMeters"] == 500


def test_verify_uses_event_radius_not_default(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    event = add_event(fake, verification_radius=50)
    part = fake.seed("participations", user_id=USER_ME, event_id=event["id"])
    lat = 37.5796 + math.degrees(80 / 6371000.0)  # 80 m away: inside 300, outside 50
    body = assert_error(verify(api, part["id"], lat, 126.9770), 400, "OUT_OF_RANGE")
    assert body["detail"] == {"distanceMeters": 80, "radiusMeters": 50}
    assert fake.entries("rpc") == [] and fake.writes() == []


@pytest.mark.parametrize(
    ("setup", "kwargs", "status", "code"),
    [
        ("verified", {"lat": FAR_LAT, "lng": FAR_LNG}, 409, "ALREADY_VERIFIED"),
        ("other", {"lat": FAR_LAT, "lng": FAR_LNG, "accuracy": LOW_ACC}, 403, "FORBIDDEN"),
        ("other_verified", {"lat": FAR_LAT, "lng": FAR_LNG}, 403, "FORBIDDEN"),
        ("no_location_future", {"lat": FAR_LAT, "lng": FAR_LNG}, 400, "EVENT_LOCATION_UNAVAILABLE"),
        ("future", {"lat": FAR_LAT, "lng": FAR_LNG, "accuracy": LOW_ACC}, 400, "EVENT_NOT_STARTED"),
        ("ended", {"lat": FAR_LAT, "lng": FAR_LNG, "accuracy": LOW_ACC}, 400, "EVENT_ENDED"),
        ("joined", {"lat": FAR_LAT, "lng": FAR_LNG, "accuracy": LOW_ACC}, 400, "LOW_ACCURACY"),
        ("verified_no_location", {"lat": FAR_LAT, "lng": FAR_LNG}, 409, "ALREADY_VERIFIED"),
        ("verified_ended", {"lat": FAR_LAT, "lng": FAR_LNG}, 409, "ALREADY_VERIFIED"),
        ("verified_future", {"lat": FAR_LAT, "lng": FAR_LNG}, 409, "ALREADY_VERIFIED"),
        (
            "verified",
            {"lat": NEAR_LAT, "lng": NEAR_LNG, "accuracy": LOW_ACC},
            409,
            "ALREADY_VERIFIED",
        ),
        ("other_no_location", {"lat": FAR_LAT, "lng": FAR_LNG}, 403, "FORBIDDEN"),
        ("other_ended", {"lat": FAR_LAT, "lng": FAR_LNG}, 403, "FORBIDDEN"),
    ],
    ids=[
        "verified+out-of-range",
        "forbidden+low-accuracy",
        "forbidden+verified",
        "no-location+not-started",
        "not-started+low-accuracy",
        "ended+low-accuracy",
        "low-accuracy+out-of-range",
        "verified+no-location",
        "verified+ended",
        "verified+not-started",
        "verified+low-accuracy",
        "forbidden+no-location",
        "forbidden+ended",
    ],
)
def test_verify_check_order_when_two_conditions_hold(
    api: TestClient,
    fake: FakeSupabase,
    world: World,
    setup: str,
    kwargs: dict[str, Any],
    status: int,
    code: str,
) -> None:
    # setup -> (owner, already verified, event), where the event is the KOREC demo or one
    # that fails a later check (no location, not started, ended).
    owner, verified, kind = {
        "verified": (USER_ME, True, "korec"),
        "other": (USER_OTHER, False, "korec"),
        "other_verified": (USER_OTHER, True, "korec"),
        "no_location_future": (USER_ME, False, "no_location_future"),
        "future": (USER_ME, False, "future"),
        "ended": (USER_ME, False, "ended"),
        "joined": (USER_ME, False, "korec"),
        "verified_no_location": (USER_ME, True, "no_location"),
        "verified_ended": (USER_ME, True, "ended"),
        "verified_future": (USER_ME, True, "future"),
        "other_no_location": (USER_OTHER, False, "no_location"),
        "other_ended": (USER_OTHER, False, "ended"),
    }[setup]
    future, past = "2027-01-01T00:00:00+09:00", "2026-10-01T00:00:00+09:00"
    if kind == "korec":
        eid = world.korec["id"]
    elif kind == "no_location":
        eid = add_event(fake, lat=None, lng=None)["id"]
    elif kind == "no_location_future":
        eid = add_event(fake, lat=None, lng=None, start_date=future)["id"]
    elif kind == "future":
        eid = add_event(fake, start_date=future)["id"]
    else:
        eid = add_event(fake, start_date=past, end_date="2026-10-31T18:00:00+09:00")["id"]
    if verified:
        part, _ = make_verified(fake, owner, eid)
    else:
        part = fake.seed("participations", user_id=owner, event_id=eid)
    response = verify(api, part["id"], **kwargs)
    body = assert_error(response, status, code)
    assert "detail" not in body
    assert fake.entries("rpc") == []
    assert fake.writes() == []


@pytest.mark.parametrize(
    ("end_date", "now", "expect"),
    [
        ("2026-12-05T00:00:00+09:00", "2026-12-05T23:59:59+09:00", 200),
        ("2026-12-05T00:00:00+09:00", "2026-12-06T00:00:00+09:00", "EVENT_ENDED"),
        ("2026-12-05T23:59:00+09:00", "2026-12-05T23:59:00+09:00", 200),
        ("2026-12-05T23:59:00+09:00", "2026-12-05T23:59:01+09:00", "EVENT_ENDED"),
        ("2026-12-04T15:00:00+00:00", "2026-12-05T12:00:00+09:00", 200),
    ],
    ids=[
        "midnight-end-last-second",
        "midnight-end-next-day",
        "exact-end",
        "after-end",
        "midnight-kst-stored-as-utc",
    ],
)
def test_verify_time_window_l6_boundaries(
    api: TestClient,
    fake: FakeSupabase,
    world: World,
    clock: Clock,
    end_date: str,
    now: str,
    expect: int | str,
) -> None:
    event = add_event(fake, start_date="2026-11-26T00:00:00+09:00", end_date=end_date)
    part = fake.seed("participations", user_id=USER_ME, event_id=event["id"])
    clock.set(now)
    near = 37.5796 + math.degrees(40 / 6371000.0)
    response = verify(api, part["id"], near, 126.9770)
    if expect == 200:
        assert response.status_code == 200, response.text
    else:
        assert_error(response, 400, str(expect))


def test_verify_start_boundary_passes(
    api: TestClient, fake: FakeSupabase, world: World, clock: Clock
) -> None:
    clock.set(KOREC_START)
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    response = verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"longitude": 126.9}, "latitude"),
        ({"latitude": 37.5}, "longitude"),
        ({"latitude": 91, "longitude": 126.9}, "latitude"),
        ({"latitude": -90.5, "longitude": 126.9}, "latitude"),
        ({"latitude": 37.5, "longitude": 180.5}, "longitude"),
        ({"latitude": 37.5, "longitude": 126.9, "accuracy": -1}, "accuracy"),
        ({"latitude": "north", "longitude": 126.9}, "latitude"),
    ],
    ids=["no-lat", "no-lng", "lat-91", "lat-low", "lng-high", "neg-accuracy", "lat-text"],
)
def test_verify_request_validation(
    api: TestClient, fake: FakeSupabase, world: World, body: dict[str, Any], field: str
) -> None:
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    response = api.post(
        f"/api/participations/{part['id']}/verify", json=body, headers=auth(USER_ME)
    )
    assert_error(response, 400, "VALIDATION_ERROR", field=field)
    assert fake.entries("rpc") == []
    assert fake.writes() == []


def test_verify_rejects_nan_coordinates(api: TestClient, fake: FakeSupabase, world: World) -> None:
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    response = api.post(
        f"/api/participations/{part['id']}/verify",
        content=b'{"latitude": NaN, "longitude": 126.937}',
        headers={**auth(USER_ME), "Content-Type": "application/json"},
    )
    assert_error(response, 400, "VALIDATION_ERROR", field="latitude")
    assert fake.entries("rpc") == []
    assert fake.writes() == []


def test_verify_rpc_race_participation_not_found_is_404(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])

    def deleted_meanwhile(db: FakeSupabase, params: dict[str, Any]) -> None:
        db.tables["participations"] = [
            r for r in db.tables["participations"] if r["id"] != part["id"]
        ]

    fake.before_rpc["verify_participation_and_grant_badge"] = deleted_meanwhile
    response = verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC)
    assert_error(response, 404, "PARTICIPATION_NOT_FOUND")
    assert len(fake.entries("rpc")) == 1
    assert fake.writes() == []


def test_verify_rpc_race_already_verified_is_409(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])

    def verified_meanwhile(db: FakeSupabase, params: dict[str, Any]) -> None:
        db.one("participations", id=part["id"])["status"] = "verified"

    fake.before_rpc["verify_participation_and_grant_badge"] = verified_meanwhile
    response = verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC)
    assert_error(response, 409, "ALREADY_VERIFIED")
    assert len(fake.entries("rpc")) == 1
    assert fake.writes() == []


@pytest.mark.parametrize(
    ("rpc", "message"),
    [(name, message) for name, table in D3_RPC_ERRORS.items() for message in table],
    ids=[message for table in D3_RPC_ERRORS.values() for message in table],
)
def test_every_sql_raise_maps_to_its_api_answer(
    api: TestClient, fake: FakeSupabase, world: World, rpc: str, message: str
) -> None:
    """Every pre-check passes, then the RPC raises: the answer comes from D3_RPC_ERRORS."""
    status, code = D3_RPC_ERRORS[rpc][message]
    fake.rpc_errors[rpc] = pg_error("P0001", message)
    if rpc == "verify_participation_and_grant_badge":
        part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
        response = verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC)
    else:
        make_verified(fake, USER_ME, world.korec["id"])
        response = submit(api, world.text["id"], {"submissionType": "text", "text": "race"})
    assert_error(response, status, code)
    assert [c["name"] for c in fake.rpc_calls()] == [rpc]
    assert fake.writes() == []


def test_verify_unknown_rpc_error_is_500_without_leaking(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part = fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    fake.rpc_errors["verify_participation_and_grant_badge"] = pg_error(
        "XX000", "internal relation leak SECRET-7731", "row detail SECRET-7731"
    )
    response = verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC)
    assert response.status_code == 500
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "Internal server error"}
    assert "SECRET-7731" not in response.text
    assert fake.writes() == []


# ==========================================================================
# INV-6: raw user GPS never reaches the database
# ==========================================================================

_FORBIDDEN_KEYS = {"latitude", "longitude", "lat", "lng", "accuracy"}


def _walk(obj: Any, path: str = "") -> Iterator[tuple[str, Any, str]]:
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield "key", key, path
            yield from _walk(value, f"{path}.{key}")
    elif isinstance(obj, list | tuple | set):
        for i, value in enumerate(obj):
            yield from _walk(value, f"{path}[{i}]")
    else:
        yield "value", obj, path


def _gps_tokens(device_values: list[float]) -> set[str]:
    tokens: set[str] = set()
    for v in device_values:
        tokens.update({repr(v), str(v), f"{v:.4f}", f"{v:.6f}".rstrip("0")})
    return tokens


def assert_no_user_gps(log: list[dict[str, Any]], device_values: list[float]) -> None:
    tokens = _gps_tokens(device_values)
    for entry in log:
        for kind, item, where in _walk(entry):
            if kind == "key":
                assert item not in _FORBIDDEN_KEYS, f"GPS key {item!r} sent at {where}: {entry}"
                continue
            if isinstance(item, bool) or item is None:
                continue
            if isinstance(item, int | float):
                assert not any(math.isclose(item, v, abs_tol=1e-9) for v in device_values), (
                    f"device GPS value {item!r} sent at {where}: {entry}"
                )
            if isinstance(item, str):
                assert item not in _FORBIDDEN_KEYS, f"GPS name {item!r} sent at {where}: {entry}"
                hit = [t for t in tokens if t in item]
                assert not hit, f"device GPS value {hit} inside string at {where}: {entry}"
            if isinstance(item, bytes):
                text = item.decode("latin-1")
                assert not [t for t in tokens if t in text], f"GPS value in bytes at {where}"


def test_inv6_no_user_gps_reaches_any_payload(
    api: TestClient,
    fake: FakeSupabase,
    world: World,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)  # same as caplog.at_level for the whole test
    clock.set(DEMO_NOW)
    eid = world.korec["id"]
    device = [NEAR_LAT, NEAR_LNG, NEAR_ACC, FAR_LAT, FAR_LNG, LOW_ACC]
    venue_values = {v for e in fake.rows("events") for v in (e["lat"], e["lng"]) if v is not None}
    assert not venue_values & set(device)

    def run(pid: int, lat: float, lng: float, acc: float, status: int, code: str | None) -> None:
        response = verify(api, pid, lat, lng, acc)
        if code is None:
            assert response.status_code == status, response.text
        else:
            assert_error(response, status, code)

    run(999999, NEAR_LAT, NEAR_LNG, NEAR_ACC, 404, "PARTICIPATION_NOT_FOUND")
    other = fake.seed("participations", user_id=USER_OTHER, event_id=eid)
    run(other["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC, 403, "FORBIDDEN")
    done, _ = make_verified(fake, USER_THIRD, eid)
    run(done["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC, 403, "FORBIDDEN")
    mine_done_event = add_event(fake)
    mine_done, _ = make_verified(fake, USER_ME, mine_done_event["id"])
    run(mine_done["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC, 409, "ALREADY_VERIFIED")
    nowhere = add_event(fake, lat=None, lng=None)
    p = fake.seed("participations", user_id=USER_ME, event_id=nowhere["id"])
    run(p["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC, 400, "EVENT_LOCATION_UNAVAILABLE")
    future = add_event(fake, start_date="2027-01-01T00:00:00+09:00")
    p = fake.seed("participations", user_id=USER_ME, event_id=future["id"])
    run(p["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC, 400, "EVENT_NOT_STARTED")
    past = add_event(
        fake, start_date="2026-10-01T00:00:00+09:00", end_date="2026-10-31T18:00:00+09:00"
    )
    p = fake.seed("participations", user_id=USER_ME, event_id=past["id"])
    run(p["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC, 400, "EVENT_ENDED")

    korec_part = api.post(f"/api/events/{eid}/participation", headers=auth(USER_ME))
    assert korec_part.status_code == 201, korec_part.text
    pid = korec_part.json()["id"]
    run(pid, NEAR_LAT, NEAR_LNG, LOW_ACC, 400, "LOW_ACCURACY")
    run(pid, FAR_LAT, FAR_LNG, NEAR_ACC, 400, "OUT_OF_RANGE")

    race_event = add_event(fake, lat=KOREC_LAT, lng=KOREC_LNG, verification_radius=500)
    race = fake.seed("participations", user_id=USER_ME, event_id=race_event["id"])

    def verified_meanwhile(db: FakeSupabase, params: dict[str, Any]) -> None:
        db.one("participations", id=race["id"])["status"] = "verified"

    fake.before_rpc["verify_participation_and_grant_badge"] = verified_meanwhile
    run(race["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC, 409, "ALREADY_VERIFIED")

    run(pid, NEAR_LAT, NEAR_LNG, NEAR_ACC, 200, None)

    assert len(fake.entries("rpc")) == 2  # the race and the success both reached the RPC
    assert fake.entries("insert", "participations")  # the create payload is in the log too
    assert_no_user_gps(fake.log, device)
    # No table row anywhere holds the device values either (venue seeds excepted by value).
    stored = [
        {k: v for k, v in r.items() if not (t == "events" and k in ("lat", "lng"))}
        for t, rows in fake.tables.items()
        for r in rows
    ]
    assert_no_user_gps(stored, device)

    # Structure, not only values: the create insert is the only table write, every RPC call
    # carries exactly the three verify parameters, and nothing touches Storage.
    assert fake.writes() == [
        {"op": "insert", "table": "participations", "rows": [{"user_id": USER_ME, "event_id": eid}]}
    ]
    assert fake.rpc_calls() == [
        {
            "name": "verify_participation_and_grant_badge",
            "params": {"p_participation_id": p, "p_user_id": USER_ME, "p_method": "gps"},
        }
        for p in (race["id"], pid)
    ]
    for entry in fake.entries("rpc"):
        assert set(entry["params"]) == {"p_participation_id", "p_user_id", "p_method"}
    assert fake.entries("storage.upload") == [] and fake.objects == {}

    # Nor does any log line, at any level.
    leaked = [t for t in _gps_tokens(device) if t in caplog.text]
    assert not leaked, f"device GPS tokens {leaked} in the log"


def test_inv6_scanner_detects_a_leak() -> None:
    with pytest.raises(AssertionError, match="GPS key"):
        assert_no_user_gps([{"op": "insert", "rows": [{"lat": 1}]}], [NEAR_LAT])
    with pytest.raises(AssertionError, match="device GPS value"):
        assert_no_user_gps([{"op": "rpc", "params": {"p_x": NEAR_LAT}}], [NEAR_LAT])
    with pytest.raises(AssertionError, match="inside string"):
        assert_no_user_gps([{"op": "update", "values": {"memo": f"at {NEAR_LNG:.4f}"}}], [NEAR_LNG])
    with pytest.raises(AssertionError, match="GPS name"):
        assert_no_user_gps([{"op": "filter", "column": "accuracy", "value": 3}], [NEAR_ACC])


# ==========================================================================
# A5 missions list
# ==========================================================================


def _mission_item(row: dict[str, Any], my: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": row["id"],
        "eventId": row["event_id"],
        "title": row["title"],
        "titleJa": row["title_ja"],
        "description": row["description"],
        "descriptionJa": row["description_ja"],
        "difficulty": row["difficulty"],
        "verificationMethod": row["verification_method"],
        "required": row["required"],
        "sortOrder": row["sort_order"],
        "mySubmission": submission_json(my) if my else None,
    }


def test_missions_list_anonymous(api: TestClient, fake: FakeSupabase, world: World) -> None:
    response = api.get(f"/api/events/{world.korec['id']}/missions")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == MISSION_LIST_KEYS
    assert body == {
        "eventId": world.korec["id"],
        "canSubmit": False,
        "progress": {"completedRequired": 0, "totalRequired": 2},
        "items": [
            _mission_item(world.photo),
            _mission_item(world.text),
            _mission_item(world.optional),
        ],
    }
    for item in body["items"]:
        assert set(item) == MISSION_ITEM_KEYS
    assert fake.writes() == []


def test_missions_list_unknown_event_is_404(api: TestClient, world: World) -> None:
    assert_error(api.get("/api/events/999999/missions"), 404, "EVENT_NOT_FOUND")


@pytest.mark.parametrize("status", [None, "joined"], ids=["no-participation", "joined"])
def test_missions_list_logged_in_not_verified(
    api: TestClient, fake: FakeSupabase, world: World, status: str | None
) -> None:
    if status:
        fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"], status=status)
    response = api.get(f"/api/events/{world.korec['id']}/missions", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["canSubmit"] is False
    assert body["progress"] == {"completedRequired": 0, "totalRequired": 2}
    assert [i["mySubmission"] for i in body["items"]] == [None, None, None]


@pytest.mark.parametrize("status", ["verified", "completed"])
def test_missions_list_verified_caller_with_my_submission(
    api: TestClient, fake: FakeSupabase, world: World, status: str
) -> None:
    eid = world.korec["id"]
    make_verified(fake, USER_ME, eid, status=status)
    photo_sub = fake.seed(
        "mission_submissions",
        mission_id=world.photo["id"],
        user_id=USER_ME,
        submission_type="photo",
        image_url=storage_url("uploads/1/p.jpg"),
    )
    pending = fake.seed(
        "mission_submissions",
        mission_id=world.text["id"],
        user_id=USER_ME,
        submission_type="text",
        text_content="검수 중",
        verification_status="pending",
    )
    optional_sub = fake.seed(
        "mission_submissions",
        mission_id=world.optional["id"],
        user_id=USER_ME,
        submission_type="text",
        text_content="추천",
    )
    fake.seed(
        "mission_submissions",
        mission_id=world.text["id"],
        user_id=USER_OTHER,
        submission_type="text",
        text_content="남의 것",
    )
    response = api.get(f"/api/events/{eid}/missions", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "eventId": eid,
        "canSubmit": True,
        "progress": {"completedRequired": 1, "totalRequired": 2},
        "items": [
            _mission_item(world.photo, photo_sub),
            _mission_item(world.text, pending),
            _mission_item(world.optional, optional_sub),
        ],
    }
    assert set(body["progress"]) == MISSION_PROGRESS_KEYS
    for item in body["items"]:
        assert set(item["mySubmission"]) == SUBMISSION_KEYS
        assert_kst(item["mySubmission"]["submittedAt"])


# ==========================================================================
# A6 mission submissions
# ==========================================================================


def test_submission_not_verified_is_403(api: TestClient, fake: FakeSupabase, world: World) -> None:
    fake.seed("participations", user_id=USER_ME, event_id=world.korec["id"])
    response = submit(api, world.text["id"], {"submissionType": "text", "text": "좋아요"})
    assert_error(response, 403, "NOT_VERIFIED")
    assert fake.rows("mission_submissions") == []


def test_submission_without_participation_is_403(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    response = submit(api, world.text["id"], {"submissionType": "text", "text": "좋아요"})
    assert_error(response, 403, "NOT_VERIFIED")


def test_submission_text_of_201_chars_is_400(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    response = submit(api, world.text["id"], {"submissionType": "text", "text": "가" * 201})
    assert_error(response, 400, "VALIDATION_ERROR", field="text")
    assert fake.entries("rpc") == []


@pytest.mark.parametrize(
    "body",
    [
        {"submissionType": "text"},
        {"submissionType": "text", "text": None},
        {"submissionType": "text", "text": ""},
        {"submissionType": "text", "text": "   \n\t "},
        {"submissionType": "text", "text": "  " + "a" * 201 + "  "},
    ],
    ids=["missing", "null", "empty", "blank", "201-after-strip"],
)
def test_submission_text_validation(
    api: TestClient, fake: FakeSupabase, world: World, body: dict[str, Any]
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    assert_error(submit(api, world.text["id"], body), 400, "VALIDATION_ERROR", field="text")
    assert fake.entries("rpc") == []


def test_submission_text_is_stripped_and_200_chars_pass(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    text = "  " + "나" * 200 + "  "
    response = submit(api, world.text["id"], {"submissionType": "text", "text": text})
    assert response.status_code == 201, response.text
    assert fake.rpc_calls() == [
        {
            "name": "submit_mission_and_unlock_reward",
            "params": {
                "p_user_id": USER_ME,
                "p_mission_id": world.text["id"],
                "p_submission_type": "text",
                "p_text_content": "나" * 200,
                "p_image_url": None,
            },
        }
    ]
    assert response.json()["submission"]["text"] == "나" * 200


@pytest.mark.parametrize(
    "body",
    [
        {"submissionType": "photo"},
        {"submissionType": "photo", "imageUrl": None},
        {"submissionType": "photo", "imageUrl": "   "},
    ],
    ids=["missing", "null", "blank"],
)
def test_submission_photo_requires_image_url(
    api: TestClient, fake: FakeSupabase, world: World, body: dict[str, Any]
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    assert_error(submit(api, world.photo["id"], body), 400, "IMAGE_REQUIRED", field="imageUrl")
    assert fake.entries("rpc") == []


# URLs that start with our public uploads/ prefix but do not name one plain object in it.
TRICK_STORAGE_URLS = [
    storage_url("uploads/../../other-bucket/uploads/1/a.jpg"),
    storage_url("uploads/%2e%2e/%2e%2e/other-bucket/uploads/1/a.jpg"),
    storage_url("uploads/1/a.jpg?download=evil.html"),
    storage_url("uploads/1/a.jpg#fragment"),
    storage_url("uploads/1//a.jpg"),
    storage_url("uploads/"),
]
TRICK_STORAGE_URL_IDS = [
    "dot-segments",
    "encoded-dots",
    "query",
    "fragment",
    "double-slash",
    "bare",
]


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/uploads/1/a.jpg",
        "https://fake-ref.supabase.co/storage/v1/object/public/other-bucket/uploads/1/a.jpg",
        "https://fake-ref.supabase.co/storage/v1/object/public/digiman-media/avatars/a.jpg",
        "http://fake-ref.supabase.co/storage/v1/object/public/digiman-media/uploads/1/a.jpg",
        "uploads/1/a.jpg",
        *TRICK_STORAGE_URLS,
    ],
    ids=["other-host", "other-bucket", "not-uploads", "http", "relative", *TRICK_STORAGE_URL_IDS],
)
def test_submission_photo_url_outside_bucket_is_400_r1(
    api: TestClient, fake: FakeSupabase, world: World, url: str
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    response = submit(api, world.photo["id"], {"submissionType": "photo", "imageUrl": url})
    assert_error(response, 400, "IMAGE_REQUIRED", field="imageUrl")
    assert fake.entries("rpc") == []


@pytest.mark.parametrize(
    "body",
    [{"submissionType": "video", "text": "x"}, {"text": "x"}, {"submissionType": None}],
    ids=["video", "missing", "null"],
)
def test_submission_type_validation(
    api: TestClient, fake: FakeSupabase, world: World, body: dict[str, Any]
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    response = submit(api, world.text["id"], body)
    assert_error(response, 400, "VALIDATION_ERROR", field="submissionType")
    assert fake.entries("rpc") == []


@pytest.mark.parametrize("which", ["missing", "unpublished"])
def test_submission_mission_not_found_is_404(
    api: TestClient, fake: FakeSupabase, world: World, which: str
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    mission_id = 999999 if which == "missing" else world.hidden["id"]
    body = {"submissionType": "photo", "imageUrl": storage_url("uploads/1/a.jpg")}
    assert_error(submit(api, mission_id, body), 404, "MISSION_NOT_FOUND")


def test_submission_twice_is_409(api: TestClient, fake: FakeSupabase, world: World) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    body = {"submissionType": "text", "text": "첫 번째"}
    assert submit(api, world.text["id"], body).status_code == 201
    assert_error(submit(api, world.text["id"], body), 409, "ALREADY_SUBMITTED")
    assert len(fake.rows("mission_submissions")) == 1


def test_submission_unique_violation_in_rpc_is_409(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    fake.rpc_errors["submit_mission_and_unlock_reward"] = pg_error(
        "23505",
        'duplicate key value violates unique constraint "uq_submission_user_mission"',
        "Key (user_id, mission_id)=(1, 6002) already exists.",
    )
    response = submit(api, world.text["id"], {"submissionType": "text", "text": "동시"})
    assert_error(response, 409, "ALREADY_SUBMITTED")
    assert "Key (user_id" not in response.text
    assert "uq_submission_user_mission" not in response.text


def test_submission_unknown_rpc_error_is_500_without_leaking(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    fake.rpc_errors["submit_mission_and_unlock_reward"] = pg_error("P0001", "SOMETHING_ELSE_9931")
    response = submit(api, world.text["id"], {"submissionType": "text", "text": "x"})
    assert response.status_code == 500
    assert response.json() == {"code": "INTERNAL_ERROR", "message": "Internal server error"}
    assert "9931" not in response.text


def test_submission_one_of_two_required_has_no_card(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    make_verified(fake, USER_ME, eid)
    url = storage_url("uploads/1/0b5e6a52-3f56-4c47-9a39-2d6f9d1a7c11.jpg")
    response = submit(api, world.photo["id"], {"submissionType": "photo", "imageUrl": url})
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == SUBMISSION_RESPONSE_KEYS
    row = fake.one("mission_submissions", user_id=USER_ME, mission_id=world.photo["id"])
    assert body == {
        "submission": submission_json(row),
        "progress": {"completedRequired": 1, "totalRequired": 2, "isAllCompleted": False},
        "completeBadge": None,
        "experienceCard": None,
    }
    assert body["submission"]["text"] is None and body["submission"]["imageUrl"] == url
    assert body["submission"]["verificationStatus"] == "approved"
    assert set(body["submission"]) == SUBMISSION_KEYS
    assert set(body["progress"]) == SUBMISSION_PROGRESS_KEYS
    assert_kst(body["submission"]["submittedAt"])
    assert fake.rpc_calls()[-1]["params"] == {
        "p_user_id": USER_ME,
        "p_mission_id": world.photo["id"],
        "p_submission_type": "photo",
        "p_text_content": None,
        "p_image_url": url,
    }
    assert fake.rows("experience_cards") == []
    assert fake.rows("badges", badge_type="complete") == []
    assert fake.writes() == []


def test_submission_two_of_two_required_unlocks_badge_and_card(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    part, part_badge = make_verified(fake, USER_ME, eid)
    url = storage_url("uploads/1/0b5e6a52-3f56-4c47-9a39-2d6f9d1a7c11.jpg")
    assert (
        submit(api, world.photo["id"], {"submissionType": "photo", "imageUrl": url}).status_code
        == 201
    )
    response = submit(api, world.text["id"], {"submissionType": "text", "text": "최고의 하루"})
    assert response.status_code == 201, response.text
    body = response.json()
    complete = fake.one("badges", user_id=USER_ME, event_id=eid, badge_type="complete")
    card = fake.one("experience_cards", user_id=USER_ME, event_id=eid)
    assert body["progress"] == {"completedRequired": 2, "totalRequired": 2, "isAllCompleted": True}
    assert body["completeBadge"] == {
        "id": complete["id"],
        "eventId": eid,
        "badgeType": "complete",
        "badgeName": "완전 정복 뱃지",
        "badgeNameJa": "完全制覇バッジ",
        "badgeImage": "/api/static/badges/badge-complete.svg",
        "acquiredAt": to_kst_iso(complete["acquired_at"]),
        "event": event_brief_json(world.korec),
    }
    assert set(body["experienceCard"]) == CARD_KEYS
    assert body["experienceCard"] == card_json(fake, card)
    assert body["experienceCard"]["participationBadge"]["id"] == part_badge["id"]
    assert body["experienceCard"]["completeBadge"] == body["completeBadge"]
    assert body["experienceCard"]["userImage"] == url
    assert body["experienceCard"]["eventDate"] == "2026-11-26T00:00:00+09:00"
    assert body["experienceCard"]["eventTitle"] == KOREC_TITLE
    assert body["experienceCard"]["eventTitleJa"] == KOREC_TITLE_JA
    assert (body["experienceCard"]["venue"], body["experienceCard"]["venueJa"]) == (
        KOREC_VENUE,
        KOREC_VENUE_JA,
    )
    assert body["experienceCard"]["memo"] == ""
    for key in ("createdAt", "updatedAt", "eventDate"):
        assert_kst(body["experienceCard"][key])
    assert body["submission"]["text"] == "최고의 하루"
    assert fake.one("participations", id=part["id"])["status"] == "completed"
    # INV-7: the RPC is the only writer, called once per submission with exact params.
    assert fake.writes() == []
    assert fake.rpc_calls() == [
        {
            "name": "submit_mission_and_unlock_reward",
            "params": {
                "p_user_id": USER_ME,
                "p_mission_id": world.photo["id"],
                "p_submission_type": "photo",
                "p_text_content": None,
                "p_image_url": url,
            },
        },
        {
            "name": "submit_mission_and_unlock_reward",
            "params": {
                "p_user_id": USER_ME,
                "p_mission_id": world.text["id"],
                "p_submission_type": "text",
                "p_text_content": "최고의 하루",
                "p_image_url": None,
            },
        },
    ]


def test_submission_after_completion_repeats_rewards_r3(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    make_verified(fake, USER_ME, eid)
    url = storage_url("uploads/1/a.jpg")
    submit(api, world.photo["id"], {"submissionType": "photo", "imageUrl": url})
    unlocking = submit(api, world.text["id"], {"submissionType": "text", "text": "끝"}).json()
    later = submit(api, world.optional["id"], {"submissionType": "text", "text": "보너스"})
    assert later.status_code == 201, later.text
    body = later.json()
    assert body["progress"] == {"completedRequired": 2, "totalRequired": 2, "isAllCompleted": True}
    assert body["completeBadge"] == unlocking["completeBadge"]
    assert body["experienceCard"]["id"] == unlocking["experienceCard"]["id"]
    assert len(fake.rows("experience_cards")) == 1
    assert fake.writes() == []

    def call(mission: dict[str, Any], kind: str, text: str | None, image: str | None):
        return {
            "name": "submit_mission_and_unlock_reward",
            "params": {
                "p_user_id": USER_ME,
                "p_mission_id": mission["id"],
                "p_submission_type": kind,
                "p_text_content": text,
                "p_image_url": image,
            },
        }

    assert fake.rpc_calls() == [
        call(world.photo, "photo", None, url),
        call(world.text, "text", "끝", None),
        call(world.optional, "text", "보너스", None),
    ]


def test_korec_full_demo_flow(
    api: TestClient, fake: FakeSupabase, world: World, clock: Clock
) -> None:
    clock.set(DEMO_NOW)
    eid = world.korec["id"]
    pid = api.post(f"/api/events/{eid}/participation", headers=auth(USER_ME)).json()["id"]
    assert verify(api, pid, NEAR_LAT, NEAR_LNG, NEAR_ACC).status_code == 200
    listing = api.get(f"/api/events/{eid}/missions", headers=auth(USER_ME)).json()
    assert listing["canSubmit"] is True
    image = upload(api, b"\xff\xd8\xff" + b"0" * 2048, "korec.jpg", "image/jpeg")
    assert image.status_code == 201, image.text
    url = image.json()["url"]
    first = submit(api, world.photo["id"], {"submissionType": "photo", "imageUrl": url})
    assert first.status_code == 201, first.text
    second = submit(api, world.text["id"], {"submissionType": "text", "text": "楽しかった！"})
    assert second.status_code == 201, second.text
    card = second.json()["experienceCard"]
    assert card["userImage"] == url
    fetched = api.get(f"/api/experience-cards/{card['id']}", headers=auth(USER_ME))
    assert fetched.status_code == 200, fetched.text
    assert fetched.json() == card
    summary = api.get("/api/me/summary", headers=auth(USER_ME)).json()
    assert summary == {
        "participatedCount": 1,
        "verifiedCount": 1,
        "badgeCount": 2,
        "cardCount": 1,
        "companionCount": 0,
        "participatedEventCount": 1,
        "verifiedEventCount": 1,
        "experienceCardCount": 1,
        "participationBadgeCount": 1,
        "completeBadgeCount": 1,
        "recruitmentCount": 0,
    }
    # INV-7: besides the RPCs, the only table write of the whole flow is the create insert.
    assert fake.writes() == [
        {"op": "insert", "table": "participations", "rows": [{"user_id": USER_ME, "event_id": eid}]}
    ]


# ==========================================================================
# A1 uploads
# ==========================================================================


@pytest.mark.parametrize(
    ("filename", "content_type", "mime", "ext"),
    [
        ("a.jpg", "image/jpeg", "image/jpeg", "jpg"),
        ("a.png", "image/png", "image/png", "png"),
        ("a.gif", "image/gif", "image/gif", "gif"),
        ("a.webp", "image/webp", "image/webp", "webp"),
        ("IMG_0001.HEIC", "image/heic", "image/heic", "heic"),
        ("IMG_0002.heif", "image/heif", "image/heif", "heif"),
        ("IMG_0003.HEIC", "application/octet-stream", "image/heic", "heic"),
        ("photo.jpeg", "application/octet-stream", "image/jpeg", "jpg"),
        ("IMG_0004.heif", "application/octet-stream", "image/heif", "heif"),
        ("shot.dat", "IMAGE/PNG", "image/png", "png"),
        ("shot.bin", "image/webp; charset=binary", "image/webp", "webp"),
    ],
    ids=[
        "jpeg",
        "png",
        "gif",
        "webp",
        "heic",
        "heif",
        "heic-octet",
        "jpeg-octet",
        "heif-octet",
        "upper-mime",
        "mime-params",
    ],
)
def test_upload_accepted_types(
    api: TestClient,
    fake: FakeSupabase,
    world: World,
    filename: str,
    content_type: str,
    mime: str,
    ext: str,
) -> None:
    data = b"\x00\x01image-bytes" * 64
    response = upload(api, data, filename, content_type)
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"url"}
    (entry,) = fake.entries("storage.upload")
    assert entry["bucket"] == BUCKET
    assert re.fullmatch(rf"uploads/{USER_ME}/{UUID4_RE}\.{ext}", entry["path"]), entry["path"]
    assert entry["options"]["content-type"] == mime
    assert entry["size"] == len(data)
    assert body["url"] == storage_url(entry["path"])
    stored = fake.objects[(BUCKET, entry["path"])]
    assert stored["sha256"] == hashlib.sha256(data).hexdigest()


def test_upload_paths_are_unique_per_upload(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    a = upload(api, b"x" * 10, "a.png", "image/png").json()["url"]
    b = upload(api, b"x" * 10, "a.png", "image/png", user=USER_OTHER).json()["url"]
    c = upload(api, b"x" * 10, "a.png", "image/png").json()["url"]
    assert len({a, b, c}) == 3
    assert f"/uploads/{USER_OTHER}/" in b


@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("a.txt", "text/plain"),
        ("a.svg", "image/svg+xml"),
        ("a.pdf", "application/pdf"),
        ("a.exe", "application/octet-stream"),
        ("noext", "application/octet-stream"),
        ("a.jpg", "image/jpg"),
        ("a.png", "image/bmp"),
    ],
    ids=["text", "svg", "pdf", "exe-octet", "noext-octet", "image-jpg", "bmp-named-png"],
)
def test_upload_unsupported_type_is_400(
    api: TestClient, fake: FakeSupabase, world: World, filename: str, content_type: str
) -> None:
    response = upload(api, b"not an image", filename, content_type)
    assert_error(response, 400, "UNSUPPORTED_IMAGE_TYPE", field="file")
    assert fake.entries("storage.upload") == []


def test_upload_exactly_10mb_is_accepted_in_memory(
    api: TestClient, fake: FakeSupabase, world: World, rollover_calls: list[Any]
) -> None:
    data = b"\x89PNG" + b"\x00" * (MAX_IMAGE_BYTES - 4)
    assert len(data) == 10485760
    response = upload(api, data, "big.png", "image/png")
    assert response.status_code == 201, response.text
    (entry,) = fake.entries("storage.upload")
    assert entry["size"] == 10485760
    assert rollover_calls == []


def test_upload_over_10mb_is_413(
    api: TestClient, fake: FakeSupabase, world: World, rollover_calls: list[Any]
) -> None:
    response = upload(api, b"\x00" * (MAX_IMAGE_BYTES + 1), "big.heic", "image/heic")
    assert_error(response, 413, "FILE_TOO_LARGE")
    assert fake.entries("storage.upload") == []
    assert rollover_calls == []


def test_upload_body_past_hard_cap_is_413_whatever_the_type(
    api: TestClient, fake: FakeSupabase, world: World, rollover_calls: list[Any]
) -> None:
    response = upload(api, b"a" * (HARD_BODY_CAP + 1024), "notes.txt", "text/plain")
    assert_error(response, 413, "FILE_TOO_LARGE")
    assert fake.entries("storage.upload") == []
    assert rollover_calls == []


_CHUNK_BOUNDARY = "d3chunkedboundary"


def _multipart_chunks(data_size: int, filename: str, content_type: str) -> Iterator[bytes]:
    """A multipart body with one `file` part, produced lazily so httpx sends it chunked."""
    yield (
        f"--{_CHUNK_BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode()
    chunk = 64 * 1024
    sent = 0
    while sent < data_size:
        n = min(chunk, data_size - sent)
        yield b"\x00" * n
        sent += n
    yield f"\r\n--{_CHUNK_BOUNDARY}--\r\n".encode()


def _post_chunked(api: TestClient, body: Iterator[bytes], content_type: str) -> httpx.Response:
    response = api.post(
        "/api/uploads/images",
        content=body,
        headers={**auth(USER_ME), "Content-Type": content_type},
    )
    sent = response.request.headers
    assert "content-length" not in sent, "the request must reach the server without Content-Length"
    assert sent.get("transfer-encoding") == "chunked"
    return response


def test_upload_chunked_multipart_under_the_cap_is_accepted(
    api: TestClient, fake: FakeSupabase, world: World, rollover_calls: list[Any]
) -> None:
    body = _multipart_chunks(4096, "small.png", "image/png")
    response = _post_chunked(api, body, f"multipart/form-data; boundary={_CHUNK_BOUNDARY}")
    assert response.status_code == 201, response.text
    (entry,) = fake.entries("storage.upload")
    assert entry["size"] == 4096
    assert rollover_calls == []


def test_upload_chunked_multipart_past_the_hard_cap_is_413_r23(
    api: TestClient, fake: FakeSupabase, world: World, rollover_calls: list[Any]
) -> None:
    body = _multipart_chunks(HARD_BODY_CAP + 64 * 1024, "big.png", "image/png")
    response = _post_chunked(api, body, f"multipart/form-data; boundary={_CHUNK_BOUNDARY}")
    assert_error(response, 413, "FILE_TOO_LARGE")
    assert fake.entries("storage.upload") == [] and fake.objects == {}
    assert rollover_calls == []


def test_upload_chunked_non_multipart_past_the_cap_is_400_r23(
    api: TestClient, fake: FakeSupabase, world: World, rollover_calls: list[Any]
) -> None:
    def raw() -> Iterator[bytes]:
        for _ in range((HARD_BODY_CAP + 128 * 1024) // (64 * 1024)):
            yield b"\x00" * (64 * 1024)

    response = _post_chunked(api, raw(), "application/octet-stream")
    assert_error(response, 400, "VALIDATION_ERROR", field="file")
    assert fake.entries("storage.upload") == [] and fake.objects == {}
    assert rollover_calls == []


def test_upload_type_is_checked_before_size(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    response = upload(api, b"a" * (MAX_IMAGE_BYTES + 1), "notes.txt", "text/plain")
    assert_error(response, 400, "UNSUPPORTED_IMAGE_TYPE", field="file")
    assert fake.entries("storage.upload") == []


def test_upload_empty_file_is_400_before_type(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    assert_error(upload(api, b"", "a.png", "image/png"), 400, "VALIDATION_ERROR", field="file")
    assert_error(upload(api, b"", "a.txt", "text/plain"), 400, "VALIDATION_ERROR", field="file")
    assert fake.entries("storage.upload") == []


@pytest.mark.parametrize("variant", ["other-part", "fields-only", "json", "malformed", "no-body"])
def test_upload_without_a_file_part_is_400(
    api: TestClient, fake: FakeSupabase, world: World, variant: str
) -> None:
    headers = auth(USER_ME)
    url = "/api/uploads/images"
    if variant == "other-part":
        response = api.post(url, files={"image": ("a.png", b"x", "image/png")}, headers=headers)
    elif variant == "fields-only":
        response = api.post(
            url,
            data={"file": "not-a-file"},
            files={"x": ("a.png", b"x", "image/png")},
            headers=headers,
        )
    elif variant == "json":
        response = api.post(url, json={"file": "abc"}, headers=headers)
    elif variant == "malformed":
        response = api.post(
            url,
            content=b"--zzz\r\nContent-Disposition: form-data\r\n\r\nbroken",
            headers={**headers, "Content-Type": "multipart/form-data; boundary=zzz"},
        )
    else:
        response = api.post(url, headers=headers)
    assert_error(response, 400, "VALIDATION_ERROR", field="file")
    assert fake.entries("storage.upload") == []


@pytest.mark.parametrize(
    "error",
    [
        StorageApiError("bucket exploded SECRET-4410", "InternalError", 500),
        httpx.ConnectError("dns failure SECRET-4410"),
    ],
    ids=["storage-api-error", "httpx-error"],
)
def test_upload_storage_failure_is_502_r8(
    api: TestClient,
    fake: FakeSupabase,
    world: World,
    error: BaseException,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake.storage_error = error
    response = upload(api, b"\x89PNG data", "a.png", "image/png")
    body = assert_error(response, 502, "UPLOAD_FAILED")
    assert body["message"] == "Image storage is unavailable"
    assert "SECRET-4410" not in response.text
    assert len(fake.entries("storage.upload")) == 1
    # R8: log the exception class and status only, never its message.
    assert "SECRET-4410" not in caplog.text


# ==========================================================================
# A7 / A8 profile
# ==========================================================================


def test_get_me(api: TestClient, fake: FakeSupabase, world: World) -> None:
    response = api.get("/api/me", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": USER_ME,
        "displayName": "Hana",
        "pictureUrl": "https://profile.line-scdn.net/hana",
        "bio": "안녕하세요",
        "language": "ja",
        "nickname": "Hana",
        "profileImage": "https://profile.line-scdn.net/hana",
        "provider": "demo",
        "createdAt": to_kst_iso(fake.one("users", id=USER_ME)["created_at"]),
        "avatarEmoji": None,
    }
    assert set(response.json()) == PROFILE_KEYS
    # R21 replaces R13: a valid token whose user row is gone is 401, not 404 USER_NOT_FOUND.
    assert_error(api.get("/api/me", headers=auth(USER_MISSING)), 401, "UNAUTHORIZED")
    assert fake.writes() == []


def test_patch_me_updates_only_sent_keys(api: TestClient, fake: FakeSupabase, world: World) -> None:
    before = copy.deepcopy(fake.one("users", id=USER_ME))
    response = api.patch(
        "/api/me", json={"displayName": "하나", "language": "ko"}, headers=auth(USER_ME)
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": USER_ME,
        "displayName": "하나",
        "pictureUrl": before["picture_url"],
        "bio": before["bio"],
        "language": "ko",
        "nickname": "하나",
        "profileImage": before["picture_url"],
        "provider": before["provider"],
        "createdAt": to_kst_iso(before["created_at"]),
        "avatarEmoji": None,
    }
    (entry,) = fake.entries("update", "users")
    assert set(entry["values"]) == {"display_name", "language", "updated_at"}
    assert entry["values"]["updated_at"].endswith("+09:00")
    after = fake.one("users", id=USER_ME)
    assert after["updated_at"] != before["updated_at"]
    assert after["bio"] == before["bio"]


def test_patch_me_picture_url_rules(api: TestClient, fake: FakeSupabase, world: World) -> None:
    cleared = api.patch("/api/me", json={"pictureUrl": None}, headers=auth(USER_ME))
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["pictureUrl"] is None
    assert fake.one("users", id=USER_ME)["picture_url"] is None
    ok = api.patch(
        "/api/me", json={"pictureUrl": "https://profile.line-scdn.net/new"}, headers=auth(USER_ME)
    )
    assert ok.status_code == 200 and ok.json()["pictureUrl"] == "https://profile.line-scdn.net/new"
    for bad in ("http://profile.line-scdn.net/x", "javascript:alert(1)", "profile.png"):
        response = api.patch("/api/me", json={"pictureUrl": bad}, headers=auth(USER_ME))
        assert_error(response, 400, "VALIDATION_ERROR", field="pictureUrl")


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"displayName": None}, "displayName"),
        ({"bio": None}, "bio"),
        ({"language": None}, "language"),
        ({"displayName": ""}, "displayName"),
        ({"displayName": "가" * 51}, "displayName"),
        ({"bio": "가" * 301}, "bio"),
        ({"language": "en"}, "language"),
    ],
    ids=["null-name", "null-bio", "null-language", "empty-name", "long-name", "long-bio", "en"],
)
def test_patch_me_validation(
    api: TestClient, fake: FakeSupabase, world: World, body: dict[str, Any], field: str
) -> None:
    response = api.patch("/api/me", json=body, headers=auth(USER_ME))
    assert_error(response, 400, "VALIDATION_ERROR", field=field)
    assert fake.writes() == []


def test_patch_me_empty_body_and_missing_user(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    before = copy.deepcopy(fake.one("users", id=USER_ME))
    response = api.patch("/api/me", json={}, headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert response.json()["displayName"] == "Hana"
    # R22: an empty body writes nothing, not even updated_at, and returns the current row.
    assert response.json() == {
        "id": USER_ME,
        "displayName": before["display_name"],
        "pictureUrl": before["picture_url"],
        "bio": before["bio"],
        "language": before["language"],
        "nickname": before["display_name"],
        "profileImage": before["picture_url"],
        "provider": before["provider"],
        "createdAt": to_kst_iso(before["created_at"]),
        "avatarEmoji": None,
    }
    assert fake.writes() == []
    assert fake.one("users", id=USER_ME) == before
    # R21 replaces R13: a valid token whose user row is gone is 401, not 404 USER_NOT_FOUND.
    missing = api.patch("/api/me", json={"bio": "x"}, headers=auth(USER_MISSING))
    assert_error(missing, 401, "UNAUTHORIZED")
    empty_missing = api.patch("/api/me", json={}, headers=auth(USER_MISSING))
    assert_error(empty_missing, 401, "UNAUTHORIZED")
    assert fake.writes() == []
    null_first = api.patch("/api/me", json={"displayName": None}, headers=auth(USER_MISSING))
    assert_error(null_first, 400, "VALIDATION_ERROR", field="displayName")


# --- D18 emoji avatar ------------------------------------------------------

PROFILE_ORDER = [
    "id",
    "displayName",
    "pictureUrl",
    "bio",
    "language",
    "nickname",
    "profileImage",
    "provider",
    "createdAt",
    "avatarEmoji",
]
FAMILY = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"
ENGLAND = "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f"


def test_avatar_emoji_column_comes_from_migration_0011() -> None:
    column = SCHEMA["users"].columns["avatar_emoji"]
    assert column.sql_type == "VARCHAR" and column.length == 16
    assert not column.not_null


def test_avatar_emoji_is_the_last_profile_key_and_null_by_default(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    got = api.get("/api/me", headers=auth(USER_ME))
    assert got.status_code == 200, got.text
    assert list(got.json()) == PROFILE_ORDER
    assert got.json()["avatarEmoji"] is None
    patched = api.patch("/api/me", json={"avatarEmoji": "\U0001f600"}, headers=auth(USER_ME))
    assert patched.status_code == 200, patched.text
    assert list(patched.json()) == PROFILE_ORDER
    assert patched.json()["avatarEmoji"] == "\U0001f600"
    assert list(api.get("/api/me", headers=auth(USER_ME)).json()) == PROFILE_ORDER


@pytest.mark.parametrize(
    "emoji",
    ["\U0001f600", "\U0001f44d\U0001f3fd", FAMILY, "\U0001f1f0\U0001f1f7", "\u2764\ufe0f", ENGLAND],
    ids=["face", "skin-tone", "zwj-family", "flag", "heart-vs16", "tag-flag"],
)
def test_patch_me_stores_a_valid_avatar_emoji(
    api: TestClient, fake: FakeSupabase, world: World, emoji: str
) -> None:
    before = copy.deepcopy(fake.one("users", id=USER_ME))
    response = api.patch("/api/me", json={"avatarEmoji": emoji}, headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert response.json()["avatarEmoji"] == emoji
    after = fake.one("users", id=USER_ME)
    assert after["avatar_emoji"] == emoji
    (entry,) = fake.entries("update", "users")
    assert set(entry["values"]) == {"avatar_emoji", "updated_at"}
    # The picture stays: the server stores both and clears neither.
    assert after["picture_url"] == before["picture_url"] == "https://profile.line-scdn.net/hana"
    assert response.json()["pictureUrl"] == response.json()["profileImage"] == before["picture_url"]


def test_patch_me_trims_the_avatar_emoji(api: TestClient, fake: FakeSupabase, world: World) -> None:
    response = api.patch("/api/me", json={"avatarEmoji": "  \U0001f600\n"}, headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert response.json()["avatarEmoji"] == "\U0001f600"
    assert fake.one("users", id=USER_ME)["avatar_emoji"] == "\U0001f600"


@pytest.mark.parametrize(
    "bad",
    [
        "a",
        "\U0001f600a",
        "\U0001f600 \U0001f600",
        "",
        "   ",
        "\u200d",
        "\ufe0f",
        "\U0001f600" * 17,
        "1\ufe0f\u20e3",
        "\U0001f3fd",
        "\U0001f1f0",
        "\uac00",
        "\U0001f600\u3000\U0001f600",
        "<b>",
    ],
    ids=[
        "ascii",
        "emoji-ascii",
        "inner-space",
        "empty",
        "blank",
        "lone-zwj",
        "lone-vs16",
        "17-code-points",
        "keycap",
        "lone-skin-tone",
        "lone-regional-indicator",
        "hangul",
        "ideographic-space",
        "markup",
    ],
)
def test_patch_me_rejects_an_invalid_avatar_emoji(
    api: TestClient, fake: FakeSupabase, world: World, bad: str
) -> None:
    response = api.patch("/api/me", json={"avatarEmoji": bad}, headers=auth(USER_ME))
    assert_error(response, 400, "VALIDATION_ERROR", field="avatarEmoji")
    assert fake.writes() == []


def test_patch_me_rejects_a_non_string_avatar_emoji(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    response = api.patch("/api/me", json={"avatarEmoji": 7}, headers=auth(USER_ME))
    assert_error(response, 400, "VALIDATION_ERROR", field="avatarEmoji")
    assert fake.writes() == []


def test_patch_me_avatar_emoji_null_removes_and_missing_key_keeps(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    headers = auth(USER_ME)
    cat = api.patch("/api/me", json={"avatarEmoji": "\U0001f431"}, headers=headers)
    assert cat.status_code == 200, cat.text
    # Another field, no avatarEmoji key: the emoji stays.
    kept = api.patch("/api/me", json={"bio": "new bio"}, headers=headers)
    assert kept.status_code == 200, kept.text
    assert kept.json()["avatarEmoji"] == "\U0001f431"
    assert fake.one("users", id=USER_ME)["avatar_emoji"] == "\U0001f431"
    assert api.patch("/api/me", json={}, headers=headers).json()["avatarEmoji"] == "\U0001f431"
    # Setting or clearing the picture does not touch the emoji either.
    no_picture = api.patch("/api/me", json={"pictureUrl": None}, headers=headers)
    assert no_picture.json()["avatarEmoji"] == "\U0001f431"
    removed = api.patch("/api/me", json={"avatarEmoji": None}, headers=headers)
    assert removed.status_code == 200, removed.text
    assert removed.json()["avatarEmoji"] is None
    assert fake.one("users", id=USER_ME)["avatar_emoji"] is None


# ==========================================================================
# A9 to A13 My Page lists and summary
# ==========================================================================


def seed_companions(fake: FakeSupabase, event_id: int) -> dict[str, dict[str, Any]]:
    future, past = "2099-01-01T12:00:00+09:00", "2020-01-01T12:00:00+09:00"
    full = fake.seed(
        "companion_posts",
        event_id=event_id,
        author_id=USER_ME,
        intro="같이 가요",
        meet_at=future,
        capacity=2,
    )
    fake.seed(
        "companion_members",
        post_id=full["id"],
        user_id=USER_ME,
        seat="1A",
        joined_at="2026-11-20T10:00:00+09:00",
    )
    fake.seed(
        "companion_members",
        post_id=full["id"],
        user_id=USER_OTHER,
        seat="1B",
        joined_at="2026-11-20T11:00:00+09:00",
    )
    open_ = fake.seed(
        "companion_posts",
        event_id=event_id,
        author_id=USER_OTHER,
        intro="一緒に",
        meet_at=future,
        capacity=4,
    )
    fake.seed(
        "companion_members",
        post_id=open_["id"],
        user_id=USER_OTHER,
        seat="1A",
        joined_at="2026-11-21T09:00:00+09:00",
    )
    fake.seed(
        "companion_members",
        post_id=open_["id"],
        user_id=USER_ME,
        seat="1B",
        joined_at="2026-11-21T10:00:00+09:00",
    )
    closed = fake.seed(
        "companion_posts",
        event_id=event_id,
        author_id=USER_OTHER,
        intro="지난 모임",
        meet_at=past,
        capacity=3,
    )
    fake.seed(
        "companion_members",
        post_id=closed["id"],
        user_id=USER_OTHER,
        seat="1A",
        joined_at="2026-11-22T09:00:00+09:00",
    )
    fake.seed(
        "companion_members",
        post_id=closed["id"],
        user_id=USER_ME,
        seat="1B",
        joined_at="2026-11-22T10:00:00+09:00",
    )
    pending = fake.seed(
        "companion_posts",
        event_id=event_id,
        author_id=USER_THIRD,
        intro="대기",
        meet_at=future,
        capacity=2,
    )
    fake.seed(
        "companion_members",
        post_id=pending["id"],
        user_id=USER_THIRD,
        seat="1A",
        joined_at="2026-11-23T09:00:00+09:00",
    )
    fake.seed("companion_requests", post_id=pending["id"], user_id=USER_ME, status="PENDING")
    return {"full": full, "open": open_, "closed": closed, "pending": pending}


def test_me_summary_counts(api: TestClient, fake: FakeSupabase, world: World) -> None:
    eid = world.korec["id"]
    e2, e3 = add_event(fake), add_event(fake, title="세 번째")
    fake.seed("participations", user_id=USER_ME, event_id=eid)
    make_verified(fake, USER_ME, e2["id"])
    _, pb = make_verified(fake, USER_ME, e3["id"], status="completed")
    cb = fake.seed("badges", user_id=USER_ME, event_id=e3["id"], badge_type="complete")
    fake.seed(
        "experience_cards",
        user_id=USER_ME,
        event_id=e3["id"],
        participation_badge_id=pb["id"],
        complete_badge_id=cb["id"],
    )
    make_verified(fake, USER_OTHER, eid)
    fake.seed("experience_cards", user_id=USER_OTHER, event_id=eid)
    seed_companions(fake, eid)
    response = api.get("/api/me/summary", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "participatedCount": 3,
        "verifiedCount": 2,
        "badgeCount": 3,
        "cardCount": 1,
        "companionCount": 3,
        "participatedEventCount": 3,
        "verifiedEventCount": 2,
        "experienceCardCount": 1,
        "participationBadgeCount": 2,
        "completeBadgeCount": 1,
        "recruitmentCount": 1,
    }
    assert set(response.json()) == SUMMARY_KEYS
    empty = api.get("/api/me/summary", headers=auth(USER_THIRD)).json()
    assert empty == {
        "participatedCount": 0,
        "verifiedCount": 0,
        "badgeCount": 0,
        "cardCount": 0,
        "companionCount": 1,
        "participatedEventCount": 0,
        "verifiedEventCount": 0,
        "experienceCardCount": 0,
        "participationBadgeCount": 0,
        "completeBadgeCount": 0,
        "recruitmentCount": 1,
    }


def test_me_participations_list(api: TestClient, fake: FakeSupabase, world: World) -> None:
    e2, e3 = add_event(fake), add_event(fake, title="세 번째", image_url=None, title_ja=None)
    p1 = fake.seed(
        "participations",
        user_id=USER_ME,
        event_id=world.korec["id"],
        created_at="2026-11-20T10:00:00+09:00",
    )
    p2 = fake.seed(
        "participations",
        user_id=USER_ME,
        event_id=e2["id"],
        status="verified",
        verified_at="2026-11-22T03:00:00+00:00",
        created_at="2026-11-22T10:00:00+09:00",
    )
    p3 = fake.seed(
        "participations",
        user_id=USER_ME,
        event_id=e3["id"],
        status="completed",
        verified_at="2026-11-21T03:00:00+00:00",
        created_at="2026-11-21T10:00:00+09:00",
    )
    fake.seed("participations", user_id=USER_OTHER, event_id=e2["id"])
    response = api.get("/api/me/participations", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == PAGE_KEYS
    assert (body["page"], body["size"], body["total"]) == (1, 20, 3)

    def item(p: dict[str, Any], e: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": p["id"],
            "eventId": e["id"],
            "status": p["status"],
            "verifiedAt": to_kst_iso(p["verified_at"]),
            "createdAt": to_kst_iso(p["created_at"]),
            "event": event_brief_json(e),
            "participation": {
                "id": p["id"],
                "eventId": p["event_id"],
                "userId": p["user_id"],
                "status": p["status"],
                "verificationMethod": p["verification_method"],
                "verifiedAt": to_kst_iso(p["verified_at"]),
                "createdAt": to_kst_iso(p["created_at"]),
            },
        }

    assert body["items"] == [item(p2, e2), item(p3, e3), item(p1, world.korec)]
    for it in body["items"]:
        assert set(it) == MY_PARTICIPATION_KEYS
        assert set(it["event"]) == EVENT_BRIEF_KEYS
        assert_kst(it["createdAt"])
        assert_kst(it["event"]["startDate"])
    page2 = api.get("/api/me/participations?page=2&size=1", headers=auth(USER_ME)).json()
    assert page2 == {"items": [item(p3, e3)], "page": 2, "size": 1, "total": 3}
    fake.raised.clear()
    beyond = api.get("/api/me/participations?page=5&size=1", headers=auth(USER_ME))
    assert beyond.status_code == 200, beyond.text
    assert beyond.json() == {"items": [], "page": 5, "size": 1, "total": 3}
    # R19: the counted range past the end really raised PGRST103 and was handled.
    assert "PGRST103" in [e.code for e in fake.raised]


@pytest.mark.parametrize(
    "path",
    ["/api/me/participations", "/api/me/companions", "/api/me/badges", "/api/me/experience-cards"],
)
@pytest.mark.parametrize(
    ("query", "field"),
    [
        ("page=0", "page"),
        ("size=0", "size"),
        ("size=101", "size"),
        ("page=x", "page"),
        ("page=1000001", "page"),
    ],
    ids=["page-0", "size-0", "size-101", "page-text", "page-1000001"],
)
def test_me_lists_paging_validation(
    api: TestClient, world: World, path: str, query: str, field: str
) -> None:
    response = api.get(f"{path}?{query}", headers=auth(USER_ME))
    assert_error(response, 400, "VALIDATION_ERROR", field=field)


def _seed_me_list_rows(fake: FakeSupabase, world: World, path: str) -> int:
    """Rows of USER_ME for one /me list; returns how many the list holds."""
    eid = world.korec["id"]
    if path == "/api/me/participations":
        fake.seed("participations", user_id=USER_ME, event_id=eid)
        fake.seed("participations", user_id=USER_ME, event_id=add_event(fake)["id"])
        return 2
    if path == "/api/me/companions":
        seed_companions(fake, eid)
        return 3
    if path == "/api/me/badges":
        make_verified(fake, USER_ME, eid)
        make_verified(fake, USER_OTHER, eid)
        return 1
    _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    _card(fake, USER_OTHER, world.korec, "2026-11-29T10:00:00+09:00")
    return 1


ME_LISTS = [
    "/api/me/participations",
    "/api/me/companions",
    "/api/me/badges",
    "/api/me/experience-cards",
]


@pytest.mark.parametrize("path", ME_LISTS)
def test_me_lists_page_past_the_end_is_200_with_true_total_r19(
    api: TestClient, fake: FakeSupabase, world: World, path: str
) -> None:
    total = _seed_me_list_rows(fake, world, path)
    for page in (total + 1, total + 7, 1_000_000):
        response = api.get(f"{path}?page={page}&size=1", headers=auth(USER_ME))
        assert response.status_code == 200, response.text
        assert response.json() == {"items": [], "page": page, "size": 1, "total": total}
    last = api.get(f"{path}?page={total}&size=1", headers=auth(USER_ME))
    assert last.status_code == 200, last.text
    assert len(last.json()["items"]) == 1 and last.json()["total"] == total
    assert fake.writes() == []


@pytest.mark.parametrize("path", ME_LISTS)
def test_me_lists_page_2_for_a_user_with_no_rows_is_200_r19(
    api: TestClient, fake: FakeSupabase, world: World, path: str
) -> None:
    _seed_me_list_rows(fake, world, path)  # rows of other users must not count
    loner = fake.seed("users", provider="demo", display_name="Loner")
    response = api.get(f"{path}?page=2", headers=auth(loner["id"]))
    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "page": 2, "size": 20, "total": 0}


def test_me_lists_accept_size_100(api: TestClient, world: World) -> None:
    for path in (
        "/api/me/participations",
        "/api/me/companions",
        "/api/me/badges",
        "/api/me/experience-cards",
    ):
        response = api.get(f"{path}?size=100", headers=auth(USER_ME))
        assert response.status_code == 200, response.text
        assert response.json() == {"items": [], "page": 1, "size": 100, "total": 0}


def test_me_companions_list(api: TestClient, fake: FakeSupabase, world: World) -> None:
    posts = seed_companions(fake, world.korec["id"])
    response = api.get("/api/me/companions", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["page"], body["size"], body["total"]) == (1, 20, 3)
    brief = event_brief_json(world.korec)

    def item(post: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return {
            "id": post["id"],
            "eventId": world.korec["id"],
            "intro": post["intro"],
            "meetAt": to_kst_iso(post["meet_at"]),
            "capacity": post["capacity"],
            "event": brief,
            **extra,
        }

    assert body["items"] == [
        item(
            posts["closed"],
            memberCount=2,
            status="CLOSED",
            seat="1B",
            isAuthor=False,
            isMine=False,
        ),
        item(posts["open"], memberCount=2, status="OPEN", seat="1B", isAuthor=False, isMine=False),
        item(posts["full"], memberCount=2, status="FULL", seat="1A", isAuthor=True, isMine=True),
    ]
    for it in body["items"]:
        assert set(it) == MY_COMPANION_KEYS
        assert_kst(it["meetAt"])
    page = api.get("/api/me/companions?page=2&size=2", headers=auth(USER_ME)).json()
    assert [i["id"] for i in page["items"]] == [posts["full"]["id"]]
    assert page["total"] == 3
    assert fake.writes() == []


def test_me_badges_list_and_type_filter(api: TestClient, fake: FakeSupabase, world: World) -> None:
    e2 = add_event(fake)
    b1 = fake.seed(
        "badges",
        user_id=USER_ME,
        event_id=world.korec["id"],
        badge_type="participation",
        badge_name="참여 뱃지",
        badge_name_ja="参加バッジ",
        badge_image="/static/badges/badge-participation.svg",
        acquired_at="2026-11-26T10:00:00+09:00",
    )
    b2 = fake.seed(
        "badges",
        user_id=USER_ME,
        event_id=world.korec["id"],
        badge_type="complete",
        badge_name="완전 정복 뱃지",
        badge_name_ja="完全制覇バッジ",
        badge_image="/static/badges/badge-complete.svg",
        acquired_at="2026-11-26T12:00:00+09:00",
    )
    b3 = fake.seed(
        "badges",
        user_id=USER_ME,
        event_id=e2["id"],
        badge_type="participation",
        acquired_at="2026-11-27T09:00:00+09:00",
    )
    fake.seed("badges", user_id=USER_OTHER, event_id=e2["id"], badge_type="participation")
    all_ = api.get("/api/me/badges", headers=auth(USER_ME))
    assert all_.status_code == 200, all_.text
    assert all_.json() == {
        "items": [badge_json(b3, fake), badge_json(b2, fake), badge_json(b1, fake)],
        "page": 1,
        "size": 20,
        "total": 3,
    }
    for it in all_.json()["items"]:
        assert set(it) == BADGE_KEYS
        assert_kst(it["acquiredAt"])
    part = api.get("/api/me/badges?type=participation", headers=auth(USER_ME)).json()
    assert part == {
        "items": [badge_json(b3, fake), badge_json(b1, fake)],
        "page": 1,
        "size": 20,
        "total": 2,
    }
    comp = api.get("/api/me/badges?type=complete", headers=auth(USER_ME)).json()
    assert comp == {"items": [badge_json(b2, fake)], "page": 1, "size": 20, "total": 1}
    bad = api.get("/api/me/badges?type=gold", headers=auth(USER_ME))
    assert_error(bad, 400, "VALIDATION_ERROR", field="type")


def _badge_row(image: str | None) -> dict[str, Any]:
    return {
        "id": 1,
        "event_id": 1,
        "badge_type": "participation",
        "badge_name": "참여 뱃지",
        "badge_name_ja": "参加バッジ",
        "badge_image": image,
        "acquired_at": "2026-11-27T01:00:00+00:00",
    }


@pytest.mark.parametrize(
    ("stored", "wire"),
    [
        ("/static/badges/badge-participation.svg", "/api/static/badges/badge-participation.svg"),
        ("/static/badges/badge-complete.svg", "/api/static/badges/badge-complete.svg"),
        # Already under the API prefix: not prefixed twice.
        ("/api/static/badges/badge-complete.svg", "/api/static/badges/badge-complete.svg"),
        # Absolute URLs and null pass through as they are.
        ("https://cdn.example.com/badges/b.svg", "https://cdn.example.com/badges/b.svg"),
        ("http://cdn.example.com/badges/b.svg", "http://cdn.example.com/badges/b.svg"),
        ("//cdn.example.com/badges/b.svg", "//cdn.example.com/badges/b.svg"),
        (None, None),
    ],
)
def test_badge_image_is_returned_under_the_api_prefix(stored: str | None, wire: str | None) -> None:
    badge = Badge.from_row(_badge_row(stored))
    assert badge.model_dump(by_alias=True)["badgeImage"] == wire


@pytest.mark.parametrize(
    ("prefix", "expected_prefix"),
    [("/v9", "/v9"), ("v9/", "/v9"), ("", "")],
    ids=["custom", "unnormalized", "empty"],
)
def test_badge_image_prefix_comes_from_settings(
    monkeypatch: pytest.MonkeyPatch, prefix: str, expected_prefix: str
) -> None:
    # The autouse `_settings` fixture clears the settings cache again after the test.
    monkeypatch.setenv("API_PREFIX", prefix)
    get_settings.cache_clear()
    stored = "/static/badges/badge-participation.svg"
    assert Badge.from_row(_badge_row(stored)).badge_image == expected_prefix + stored
    # Already under the prefix: unchanged. With an empty prefix the app serves `/static`.
    prefixed = expected_prefix + stored
    assert Badge.from_row(_badge_row(prefixed)).badge_image == prefixed


def _card(fake: FakeSupabase, user: int, event: dict[str, Any], created: str, **extra: Any):
    pb = fake.seed(
        "badges",
        user_id=user,
        event_id=event["id"],
        badge_type="participation",
        badge_name="참여 뱃지",
        badge_name_ja="参加バッジ",
        badge_image="/static/badges/badge-participation.svg",
    )
    cb = fake.seed(
        "badges",
        user_id=user,
        event_id=event["id"],
        badge_type="complete",
        badge_name="완전 정복 뱃지",
        badge_name_ja="完全制覇バッジ",
        badge_image="/static/badges/badge-complete.svg",
    )
    return fake.seed(
        "experience_cards",
        user_id=user,
        event_id=event["id"],
        participation_badge_id=pb["id"],
        complete_badge_id=cb["id"],
        event_image=event["image_url"],
        user_image=storage_url(f"uploads/{user}/card.jpg"),
        event_date=event["start_date"],
        venue=event["venue_name"],
        venue_ja=event["venue_name_ja"],
        created_at=created,
        updated_at=created,
        **extra,
    )


def test_me_experience_cards_list(api: TestClient, fake: FakeSupabase, world: World) -> None:
    e2 = add_event(fake)
    older = _card(fake, USER_ME, world.korec, "2026-11-28T10:00:00+09:00", memo="첫 카드")
    newer = _card(fake, USER_ME, e2, "2026-11-29T10:00:00+09:00")
    _card(fake, USER_OTHER, e2, "2026-11-29T11:00:00+09:00")
    response = api.get("/api/me/experience-cards", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "items": [card_json(fake, newer), card_json(fake, older)],
        "page": 1,
        "size": 20,
        "total": 2,
    }
    for it in body["items"]:
        assert set(it) == CARD_KEYS
        assert set(it["participationBadge"]) == BADGE_KEYS
    paged = api.get("/api/me/experience-cards?page=2&size=1", headers=auth(USER_ME)).json()
    assert paged == {"items": [card_json(fake, older)], "page": 2, "size": 1, "total": 2}


def test_card_with_missing_badges_serialises_nulls(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = fake.seed("experience_cards", user_id=USER_ME, event_id=world.korec["id"])
    response = api.get(f"/api/experience-cards/{card['id']}", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == card_json(fake, card)
    assert body["participationBadge"] is None and body["completeBadge"] is None
    assert body["eventDate"] is None and body["userImage"] is None


# ==========================================================================
# A14 / A15 experience cards
# ==========================================================================


def test_get_card_own_other_missing(api: TestClient, fake: FakeSupabase, world: World) -> None:
    mine = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    theirs = _card(fake, USER_OTHER, world.korec, "2026-11-29T10:00:00+09:00")
    ok = api.get(f"/api/experience-cards/{mine['id']}", headers=auth(USER_ME))
    assert ok.status_code == 200, ok.text
    assert ok.json() == card_json(fake, mine)
    assert_error(
        api.get(f"/api/experience-cards/{theirs['id']}", headers=auth(USER_ME)), 403, "FORBIDDEN"
    )
    assert_error(
        api.get("/api/experience-cards/999999", headers=auth(USER_ME)), 404, "CARD_NOT_FOUND"
    )


def test_patch_card_memo_and_user_image(api: TestClient, fake: FakeSupabase, world: World) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    response = api.patch(
        f"/api/experience-cards/{card['id']}",
        json={"memo": "잊지 못할 하루"},
        headers=auth(USER_ME),
    )
    assert response.status_code == 200, response.text
    row = fake.one("experience_cards", id=card["id"])
    assert row["memo"] == "잊지 못할 하루"
    assert response.json() == card_json(fake, row)
    assert response.json()["updatedAt"] != to_kst_iso("2026-11-29T10:00:00+09:00")
    (entry,) = fake.entries("update", "experience_cards")
    assert set(entry["values"]) == {"memo", "updated_at"}

    new_image = storage_url(f"uploads/{USER_ME}/8f14e45f-ceea-467a-9575-2a1f1e4d3b9c.png")
    second = api.patch(
        f"/api/experience-cards/{card['id']}", json={"userImage": new_image}, headers=auth(USER_ME)
    )
    assert second.status_code == 200, second.text
    assert second.json()["userImage"] == new_image
    assert second.json()["memo"] == "잊지 못할 하루"
    assert set(fake.entries("update", "experience_cards")[-1]["values"]) == {
        "user_image",
        "updated_at",
    }

    cleared = api.patch(
        f"/api/experience-cards/{card['id']}", json={"userImage": None}, headers=auth(USER_ME)
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["userImage"] is None


def test_patch_card_memo_500_chars_passes(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    response = api.patch(
        f"/api/experience-cards/{card['id']}", json={"memo": "가" * 500}, headers=auth(USER_ME)
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"memo": None}, "memo"),
        ({"memo": "가" * 501}, "memo"),
        ({"userImage": "https://evil.example.com/a.png"}, "userImage"),
        ({"userImage": storage_url("other/a.png")}, "userImage"),
        *[({"userImage": url}, "userImage") for url in TRICK_STORAGE_URLS],
    ],
    ids=["null-memo", "long-memo", "foreign-image", "not-uploads", *TRICK_STORAGE_URL_IDS],
)
def test_patch_card_validation(
    api: TestClient, fake: FakeSupabase, world: World, body: dict[str, Any], field: str
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    response = api.patch(f"/api/experience-cards/{card['id']}", json=body, headers=auth(USER_ME))
    assert_error(response, 400, "VALIDATION_ERROR", field=field)
    assert fake.writes() == []


def test_patch_other_users_card_is_403(api: TestClient, fake: FakeSupabase, world: World) -> None:
    theirs = _card(fake, USER_OTHER, world.korec, "2026-11-29T10:00:00+09:00", memo="남의 메모")
    response = api.patch(
        f"/api/experience-cards/{theirs['id']}", json={"memo": "hacked"}, headers=auth(USER_ME)
    )
    assert_error(response, 403, "FORBIDDEN")
    assert fake.writes() == []
    assert fake.one("experience_cards", id=theirs["id"])["memo"] == "남의 메모"


def test_patch_card_missing_is_404_after_validation(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    missing = api.patch("/api/experience-cards/999999", json={"memo": "x"}, headers=auth(USER_ME))
    assert_error(missing, 404, "CARD_NOT_FOUND")
    invalid = api.patch(
        "/api/experience-cards/999999", json={"memo": "가" * 501}, headers=auth(USER_ME)
    )
    assert_error(invalid, 400, "VALIDATION_ERROR", field="memo")


@pytest.mark.parametrize(
    ("body", "field"),
    [({"memo": None}, "memo"), ({"userImage": "https://evil.example.com/a.png"}, "userImage")],
    ids=["null-memo", "foreign-image"],
)
@pytest.mark.parametrize("target", ["missing", "other"])
def test_patch_card_validation_comes_before_404_and_403(
    api: TestClient,
    fake: FakeSupabase,
    world: World,
    target: str,
    body: dict[str, Any],
    field: str,
) -> None:
    if target == "missing":
        card_id = 999999
    else:
        card_id = _card(fake, USER_OTHER, world.korec, "2026-11-29T10:00:00+09:00")["id"]
    response = api.patch(f"/api/experience-cards/{card_id}", json=body, headers=auth(USER_ME))
    assert_error(response, 400, "VALIDATION_ERROR", field=field)
    assert fake.writes() == []


def test_patch_card_empty_body_writes_nothing_r22(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00", memo="그대로")
    before = copy.deepcopy(card)
    response = api.patch(f"/api/experience-cards/{card['id']}", json={}, headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert response.json() == card_json(fake, before)
    assert fake.writes() == []
    assert fake.one("experience_cards", id=card["id"]) == before
    # The 404 and 403 checks still apply to an empty body.
    missing = api.patch("/api/experience-cards/999999", json={}, headers=auth(USER_ME))
    assert_error(missing, 404, "CARD_NOT_FOUND")
    theirs = _card(fake, USER_OTHER, world.korec, "2026-11-29T10:00:00+09:00")
    other = api.patch(f"/api/experience-cards/{theirs['id']}", json={}, headers=auth(USER_ME))
    assert_error(other, 403, "FORBIDDEN")
    assert fake.writes() == []


# ==========================================================================
# Frontend compatibility keys (additive)
#
# Spec R1 to R8 of the 2026-11-28 compatibility assignment: the backend returns the keys the
# frontend reads BESIDE the existing ones. Every expected value below comes from the seeded
# rows (the backing column or count), and every old key keeps its value and its position.
# ==========================================================================

OLD_BADGE_ORDER = [
    "id",
    "eventId",
    "badgeType",
    "badgeName",
    "badgeNameJa",
    "badgeImage",
    "acquiredAt",
]
# Keys added after the first frontend release: `event` (R6), `stickerPlacements` (D10).
NEW_CARD_KEYS = {"event", "stickerPlacements"}
OLD_CARD_ORDER = [
    "id",
    "eventId",
    "eventTitle",
    "eventTitleJa",
    "eventImage",
    "userImage",
    "eventDate",
    "venue",
    "venueJa",
    "memo",
    "participationBadge",
    "completeBadge",
    "createdAt",
    "updatedAt",
]
OLD_PROFILE_ORDER = ["id", "displayName", "pictureUrl", "bio", "language"]
OLD_SUMMARY_ORDER = [
    "participatedCount",
    "verifiedCount",
    "badgeCount",
    "cardCount",
    "companionCount",
]
OLD_SUBMISSION_ORDER = [
    "id",
    "missionId",
    "submissionType",
    "text",
    "imageUrl",
    "verificationStatus",
    "submittedAt",
]
OLD_MY_PARTICIPATION_ORDER = ["id", "eventId", "status", "verifiedAt", "createdAt", "event"]
OLD_MY_COMPANION_ORDER = [
    "id",
    "eventId",
    "intro",
    "meetAt",
    "capacity",
    "memberCount",
    "status",
    "seat",
    "isAuthor",
    "event",
]
NEW_PROFILE_KEYS = {"nickname", "profileImage", "provider", "createdAt", "avatarEmoji"}
NEW_SUMMARY_KEYS = {
    "participatedEventCount",
    "verifiedEventCount",
    "experienceCardCount",
    "participationBadgeCount",
    "completeBadgeCount",
    "recruitmentCount",
}
NESTED_PARTICIPATION_KEYS = {
    "id",
    "eventId",
    "userId",
    "status",
    "verificationMethod",
    "verifiedAt",
    "createdAt",
}


def assert_old_keys_first(body: dict[str, Any], old: list[str], new: set[str]) -> None:
    """The existing keys come first in their old order; only the new keys follow them."""
    keys = list(body)
    assert keys[: len(old)] == old, keys
    assert set(keys[len(old) :]) == new, keys
    assert len(keys) == len(old) + len(new), keys


def assert_badge_compat(badge: dict[str, Any], row: dict[str, Any], event: dict[str, Any] | None):
    """R5 on one wire badge: old keys as before, `event` is the brief of the badge's event."""
    assert_old_keys_first(badge, OLD_BADGE_ORDER, {"event"})
    assert badge["id"] == row["id"]
    assert badge["eventId"] == row["event_id"]
    assert badge["badgeType"] == row["badge_type"]
    assert badge["badgeName"] == row["badge_name"]
    assert badge["badgeNameJa"] == row["badge_name_ja"]
    assert badge["badgeImage"] == wire_badge_image(row["badge_image"])
    assert badge["acquiredAt"] == to_kst_iso(row["acquired_at"])
    if event is None:
        assert badge["event"] is None
        return
    assert event["id"] == row["event_id"]
    assert badge["event"] == event_brief_json(event)
    assert set(badge["event"]) == EVENT_BRIEF_KEYS
    assert_kst(badge["event"]["startDate"])
    assert_kst(badge["event"]["endDate"])


def assert_card_compat(card: dict[str, Any], row: dict[str, Any], fake: FakeSupabase) -> None:
    """R6 on one wire card: old keys as before, `event` agrees with eventId and the titles."""
    assert_old_keys_first(card, OLD_CARD_ORDER, NEW_CARD_KEYS)
    event = fake.one("events", id=row["event_id"])
    assert card["event"] == event_brief_json(event)
    assert set(card["event"]) == EVENT_BRIEF_KEYS
    assert card["event"]["id"] == card["eventId"] == row["event_id"]
    assert card["event"]["title"] == card["eventTitle"] == event["title"]
    assert card["event"]["titleJa"] == card["eventTitleJa"] == event["title_ja"]
    for key, badge_key in (
        ("participationBadge", "participation_badge_id"),
        ("completeBadge", "complete_badge_id"),
    ):
        if row[badge_key] is None:
            assert card[key] is None
        else:
            assert_badge_compat(card[key], fake.one("badges", id=row[badge_key]), event)


def _drop_event(fake: FakeSupabase, event_id: int) -> None:
    """A concurrent delete of the events row: rows that point at it are left in place."""
    fake.tables["events"] = [r for r in fake.tables["events"] if r["id"] != event_id]


# ---- R1 /me profile --------------------------------------------------------------------------


def _seed_profile_users(fake: FakeSupabase) -> tuple[dict[str, Any], dict[str, Any]]:
    # provider is taken from the column: the LINE row has no line_user_id and the demo row has
    # one, so a value derived from line_user_id would come out wrong for both.
    line_user = fake.seed(
        "users",
        provider="line",
        display_name="라인 사용자",
        picture_url="https://profile.line-scdn.net/line-user",
        bio="LINE으로 가입",
        language="ko",
        created_at="2026-11-01T09:30:00+00:00",
    )
    demo_user = fake.seed(
        "users",
        provider="demo",
        line_user_id="Udemo-has-a-line-id",
        display_name="デモ",
        picture_url=None,
        created_at="2026-10-31T20:15:42+00:00",
    )
    return line_user, demo_user


def test_compat_get_me_has_frontend_profile_keys(api: TestClient, fake: FakeSupabase) -> None:
    line_user, demo_user = _seed_profile_users(fake)
    line = api.get("/api/me", headers=auth(line_user["id"]))
    assert line.status_code == 200, line.text
    assert line.json() == {
        "id": line_user["id"],
        "displayName": "라인 사용자",
        "pictureUrl": "https://profile.line-scdn.net/line-user",
        "bio": "LINE으로 가입",
        "language": "ko",
        "nickname": "라인 사용자",
        "profileImage": "https://profile.line-scdn.net/line-user",
        "provider": "line",
        "createdAt": "2026-11-01T18:30:00+09:00",
        "avatarEmoji": None,
    }
    assert_old_keys_first(line.json(), OLD_PROFILE_ORDER, NEW_PROFILE_KEYS)

    demo = api.get("/api/me", headers=auth(demo_user["id"]))
    assert demo.status_code == 200, demo.text
    body = demo.json()
    assert body["provider"] == "demo"
    assert body["nickname"] == body["displayName"] == "デモ"
    assert body["profileImage"] is None and body["pictureUrl"] is None
    assert body["createdAt"] == "2026-11-01T05:15:42+09:00"
    assert_kst(body["createdAt"])
    assert_old_keys_first(body, OLD_PROFILE_ORDER, NEW_PROFILE_KEYS)
    for absent in ("email", "isAdmin", "is_admin", "lineUserId"):
        assert absent not in body and absent not in line.json()
    assert fake.writes() == []


def test_compat_patch_me_response_has_frontend_profile_keys(
    api: TestClient, fake: FakeSupabase
) -> None:
    line_user, _ = _seed_profile_users(fake)
    headers = auth(line_user["id"])
    renamed = api.patch("/api/me", json={"displayName": "새 이름"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    row = fake.one("users", id=line_user["id"])
    assert row["display_name"] == "새 이름"
    assert renamed.json() == {
        "id": line_user["id"],
        "displayName": "새 이름",
        "pictureUrl": row["picture_url"],
        "bio": row["bio"],
        "language": row["language"],
        "nickname": "새 이름",
        "profileImage": row["picture_url"],
        "provider": "line",
        # created_at is not touched by the update; updated_at is not returned.
        "createdAt": "2026-11-01T18:30:00+09:00",
        "avatarEmoji": None,
    }
    assert_old_keys_first(renamed.json(), OLD_PROFILE_ORDER, NEW_PROFILE_KEYS)

    cleared = api.patch("/api/me", json={"pictureUrl": None}, headers=headers)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["pictureUrl"] is None and cleared.json()["profileImage"] is None
    assert cleared.json()["nickname"] == cleared.json()["displayName"] == "새 이름"

    empty = api.patch("/api/me", json={}, headers=headers)
    assert empty.status_code == 200, empty.text
    assert empty.json()["provider"] == "line"
    assert empty.json()["createdAt"] == "2026-11-01T18:30:00+09:00"
    for absent in ("email", "isAdmin"):
        assert absent not in empty.json()
    # The request body is unchanged: the frontend names are not accepted as input.
    rejected = api.patch("/api/me", json={"nickname": "x"}, headers=headers)
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["displayName"] == "새 이름"


# ---- R2 /me/summary --------------------------------------------------------------------------


def test_compat_me_summary_counts_back_each_new_key(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    korec = world.korec
    events = [korec, *[add_event(fake, title=f"행사 {n}") for n in range(2, 10)]]
    # 9 participations: 5 joined, 2 verified, 2 completed -> participated 9, verified 4.
    statuses = ["joined"] * 5 + ["verified"] * 2 + ["completed"] * 2
    for event, status in zip(events, statuses, strict=True):
        fake.seed("participations", user_id=USER_ME, event_id=event["id"], status=status)
    # 6 participation badges: one per verified/completed participation plus two on joined
    # events, so the badge counts cannot be read off the participation counts.
    for event in events[3:]:
        fake.seed("badges", user_id=USER_ME, event_id=event["id"], badge_type="participation")
    completes = [
        fake.seed("badges", user_id=USER_ME, event_id=event["id"], badge_type="complete")
        for event in events[7:]
    ]
    # One card for two complete badges.
    fake.seed(
        "experience_cards",
        user_id=USER_ME,
        event_id=events[7]["id"],
        complete_badge_id=completes[0]["id"],
    )
    # Companions: seed_companions gives USER_ME 3 memberships and 1 authored post; two more
    # authored posts, each with the author's own seat -> memberships 5, authored posts 3.
    seed_companions(fake, korec["id"])
    for intro in ("내가 모집 1", "내가 모집 2"):
        post = fake.seed(
            "companion_posts",
            event_id=events[1]["id"],
            author_id=USER_ME,
            intro=intro,
            meet_at="2099-02-01T12:00:00+09:00",
            capacity=3,
        )
        fake.seed("companion_members", post_id=post["id"], user_id=USER_ME, seat="1A")
    # Another user's rows of every kind, none of which may be counted for USER_ME.
    for event in events[:3]:
        fake.seed("participations", user_id=USER_OTHER, event_id=event["id"], status="completed")
        fake.seed("badges", user_id=USER_OTHER, event_id=event["id"], badge_type="participation")
        fake.seed("badges", user_id=USER_OTHER, event_id=event["id"], badge_type="complete")
        fake.seed("experience_cards", user_id=USER_OTHER, event_id=event["id"])

    me = USER_ME
    expected_counts = {
        "participated": len(fake.rows("participations", user_id=me)),
        "verified": len(
            [
                r
                for r in fake.rows("participations", user_id=me)
                if r["status"] in ("verified", "completed")
            ]
        ),
        "badges": len(fake.rows("badges", user_id=me)),
        "participation_badges": len(fake.rows("badges", user_id=me, badge_type="participation")),
        "complete_badges": len(fake.rows("badges", user_id=me, badge_type="complete")),
        "cards": len(fake.rows("experience_cards", user_id=me)),
        "memberships": len(fake.rows("companion_members", user_id=me)),
        "authored": len(fake.rows("companion_posts", author_id=me)),
    }
    # The seed is built so that no two counts coincide by accident.
    assert expected_counts == {
        "participated": 9,
        "verified": 4,
        "badges": 8,
        "participation_badges": 6,
        "complete_badges": 2,
        "cards": 1,
        "memberships": 5,
        "authored": 3,
    }
    assert len(set(expected_counts.values())) == len(expected_counts)

    response = api.get("/api/me/summary", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "participatedCount": 9,
        "verifiedCount": 4,
        "badgeCount": 8,
        "cardCount": 1,
        "companionCount": 5,
        "participatedEventCount": 9,
        "verifiedEventCount": 4,
        "experienceCardCount": 1,
        "participationBadgeCount": 6,
        "completeBadgeCount": 2,
        "recruitmentCount": 3,
    }
    assert_old_keys_first(body, OLD_SUMMARY_ORDER, NEW_SUMMARY_KEYS)
    assert body["participatedEventCount"] == body["participatedCount"]
    assert body["verifiedEventCount"] == body["verifiedCount"]
    assert body["experienceCardCount"] == body["cardCount"]
    assert body["participationBadgeCount"] + body["completeBadgeCount"] == body["badgeCount"]
    assert body["recruitmentCount"] != body["companionCount"]
    for key in NEW_SUMMARY_KEYS:
        assert type(body[key]) is int, key

    # USER_THIRD authored one post (seed_companions "pending") and holds its seat; nothing else.
    third = api.get("/api/me/summary", headers=auth(USER_THIRD)).json()
    assert third["recruitmentCount"] == 1 and third["companionCount"] == 1
    assert third["participationBadgeCount"] == 0 and third["completeBadgeCount"] == 0
    # USER_OTHER: 3 participation and 3 complete badges, 2 authored posts in seed_companions.
    other = api.get("/api/me/summary", headers=auth(USER_OTHER)).json()
    assert other["participationBadgeCount"] == 3
    assert other["completeBadgeCount"] == 3
    assert other["recruitmentCount"] == len(fake.rows("companion_posts", author_id=USER_OTHER))
    assert other["recruitmentCount"] == 2
    assert fake.writes() == []


def test_compat_me_summary_for_a_user_with_no_rows_is_all_zero(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    seed_companions(fake, world.korec["id"])
    make_verified(fake, USER_ME, world.korec["id"])
    loner = fake.seed("users", provider="demo", display_name="Loner")
    body = api.get("/api/me/summary", headers=auth(loner["id"])).json()
    assert body == dict.fromkeys(OLD_SUMMARY_ORDER + sorted(NEW_SUMMARY_KEYS), 0)


# ---- R3 /me/participations -------------------------------------------------------------------


def test_compat_me_participations_nest_the_participation_row(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    e2 = add_event(fake, title="두 번째", title_ja=None, image_url=None)
    verified = fake.seed(
        "participations",
        user_id=USER_ME,
        event_id=world.korec["id"],
        status="verified",
        verification_method="gps",
        verified_at="2026-11-27T03:04:05+00:00",
        created_at="2026-11-27T01:00:00+00:00",
    )
    joined = fake.seed(
        "participations",
        user_id=USER_ME,
        event_id=e2["id"],
        created_at="2026-11-26T01:00:00+00:00",
    )
    fake.seed("participations", user_id=USER_OTHER, event_id=e2["id"], status="verified")
    response = api.get("/api/me/participations", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [i["id"] for i in items] == [verified["id"], joined["id"]]
    first, second = items
    assert first["participation"] == {
        "id": verified["id"],
        "eventId": world.korec["id"],
        "userId": USER_ME,
        "status": "verified",
        "verificationMethod": "gps",
        "verifiedAt": "2026-11-27T12:04:05+09:00",
        "createdAt": "2026-11-27T10:00:00+09:00",
    }
    assert second["participation"] == {
        "id": joined["id"],
        "eventId": e2["id"],
        "userId": USER_ME,
        "status": "joined",
        "verificationMethod": None,
        "verifiedAt": None,
        "createdAt": "2026-11-26T10:00:00+09:00",
    }
    for item, row, event in ((first, verified, world.korec), (second, joined, e2)):
        assert_old_keys_first(item, OLD_MY_PARTICIPATION_ORDER, {"participation"})
        assert set(item["participation"]) == NESTED_PARTICIPATION_KEYS
        # The flat fields stay beside the nested object with the same values.
        assert item["id"] == item["participation"]["id"] == row["id"]
        assert item["eventId"] == item["participation"]["eventId"] == row["event_id"]
        assert item["status"] == item["participation"]["status"] == row["status"]
        assert item["verifiedAt"] == item["participation"]["verifiedAt"]
        assert item["createdAt"] == item["participation"]["createdAt"]
        assert item["event"] == event_brief_json(event)
    assert_kst(first["participation"]["verifiedAt"])


# ---- R4 /me/companions -----------------------------------------------------------------------


def test_compat_me_companions_is_mine_equals_is_author(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    posts = seed_companions(fake, world.korec["id"])
    items = api.get("/api/me/companions", headers=auth(USER_ME)).json()["items"]
    by_id = {i["id"]: i for i in items}
    assert set(by_id) == {posts["full"]["id"], posts["open"]["id"], posts["closed"]["id"]}
    for item in items:
        assert_old_keys_first(item, OLD_MY_COMPANION_ORDER, {"isMine"})
        assert type(item["isMine"]) is bool
        assert item["isMine"] == item["isAuthor"]
        row = fake.one("companion_posts", id=item["id"])
        assert item["isMine"] is (row["author_id"] == USER_ME)
    assert by_id[posts["full"]["id"]]["isMine"] is True  # authored
    assert by_id[posts["open"]["id"]]["isMine"] is False  # joined
    assert by_id[posts["closed"]["id"]]["isMine"] is False  # joined
    # The same post seen by its other member is not theirs.
    theirs = api.get("/api/me/companions", headers=auth(USER_OTHER)).json()["items"]
    full_for_other = next(i for i in theirs if i["id"] == posts["full"]["id"])
    assert full_for_other["isMine"] is False and full_for_other["isAuthor"] is False
    open_for_other = next(i for i in theirs if i["id"] == posts["open"]["id"])
    assert open_for_other["isMine"] is True and open_for_other["isAuthor"] is True


# ---- R5 Badge.event --------------------------------------------------------------------------


def test_compat_me_badges_carry_their_own_event(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    e2 = add_event(fake, title="다른 행사", title_ja=None, venue_name_ja=None, image_url=None)
    on_korec = fake.seed(
        "badges",
        user_id=USER_ME,
        event_id=world.korec["id"],
        badge_type="participation",
        badge_name="참여 뱃지",
        badge_name_ja="参加バッジ",
        badge_image="/static/badges/badge-participation.svg",
        acquired_at="2026-11-26T10:00:00+09:00",
    )
    on_e2 = fake.seed(
        "badges",
        user_id=USER_ME,
        event_id=e2["id"],
        badge_type="complete",
        acquired_at="2026-11-27T10:00:00+09:00",
    )
    response = api.get("/api/me/badges", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [i["id"] for i in items] == [on_e2["id"], on_korec["id"]]
    assert_badge_compat(items[0], on_e2, e2)
    assert_badge_compat(items[1], on_korec, world.korec)
    # Each badge gets its own event's brief, not another badge's.
    assert items[0]["event"]["id"] == e2["id"] and items[0]["event"]["titleJa"] is None
    assert items[0]["event"]["venueNameJa"] is None and items[0]["event"]["imageUrl"] is None
    assert items[1]["event"]["id"] == world.korec["id"]
    assert items[1]["event"]["titleJa"] == KOREC_TITLE_JA
    assert items[1]["event"]["startDate"] == to_kst_iso(KOREC_START)


def test_compat_verify_participation_badge_carries_event(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    part = fake.seed("participations", user_id=USER_ME, event_id=eid)
    response = verify(api, part["id"], NEAR_LAT, NEAR_LNG, NEAR_ACC)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == VERIFY_KEYS
    badge = fake.one("badges", user_id=USER_ME, event_id=eid, badge_type="participation")
    assert_badge_compat(body["participationBadge"], badge, world.korec)
    assert body["participationBadge"]["event"]["id"] == body["eventId"] == eid


def test_compat_submission_complete_badge_and_card_carry_event(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    make_verified(fake, USER_ME, eid)
    url = storage_url("uploads/1/0b5e6a52-3f56-4c47-9a39-2d6f9d1a7c11.jpg")
    assert (
        submit(api, world.photo["id"], {"submissionType": "photo", "imageUrl": url}).status_code
        == 201
    )
    response = submit(api, world.text["id"], {"submissionType": "text", "text": "끝!"})
    assert response.status_code == 201, response.text
    body = response.json()
    complete = fake.one("badges", user_id=USER_ME, event_id=eid, badge_type="complete")
    card = fake.one("experience_cards", user_id=USER_ME, event_id=eid)
    # R5: completeBadge.event.
    assert_badge_compat(body["completeBadge"], complete, world.korec)
    # R6: experienceCard.event, the field the completion screen reads right away.
    assert_card_compat(body["experienceCard"], card, fake)
    assert body["experienceCard"]["event"]["id"] == eid
    assert body["experienceCard"]["completeBadge"] == body["completeBadge"]
    assert body["experienceCard"]["participationBadge"]["event"] == event_brief_json(world.korec)


# ---- R6 ExperienceCard.event -----------------------------------------------------------------


def test_compat_card_list_get_and_patch_carry_event(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    e2 = add_event(fake, title="제목만 있는 행사", title_ja=None)
    on_korec = _card(fake, USER_ME, world.korec, "2026-11-28T10:00:00+09:00", memo="첫 카드")
    on_e2 = _card(fake, USER_ME, e2, "2026-11-29T10:00:00+09:00")
    _card(fake, USER_OTHER, e2, "2026-11-29T11:00:00+09:00")

    listing = api.get("/api/me/experience-cards", headers=auth(USER_ME))
    assert listing.status_code == 200, listing.text
    items = listing.json()["items"]
    assert [i["id"] for i in items] == [on_e2["id"], on_korec["id"]]
    assert_card_compat(items[0], on_e2, fake)
    assert_card_compat(items[1], on_korec, fake)
    assert items[0]["event"]["titleJa"] is None and items[0]["eventTitleJa"] is None
    assert items[1]["event"]["titleJa"] == items[1]["eventTitleJa"] == KOREC_TITLE_JA

    fetched = api.get(f"/api/experience-cards/{on_e2['id']}", headers=auth(USER_ME))
    assert fetched.status_code == 200, fetched.text
    assert_card_compat(fetched.json(), on_e2, fake)
    assert fetched.json() == items[0]

    patched = api.patch(
        f"/api/experience-cards/{on_korec['id']}", json={"memo": "수정"}, headers=auth(USER_ME)
    )
    assert patched.status_code == 200, patched.text
    row = fake.one("experience_cards", id=on_korec["id"])
    assert patched.json()["memo"] == row["memo"] == "수정"
    assert_card_compat(patched.json(), row, fake)
    assert patched.json()["event"] == event_brief_json(world.korec)


def test_compat_card_without_badges_still_carries_event(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = fake.seed("experience_cards", user_id=USER_ME, event_id=world.korec["id"])
    response = api.get(f"/api/experience-cards/{card['id']}", headers=auth(USER_ME))
    assert response.status_code == 200, response.text
    assert_card_compat(response.json(), card, fake)
    assert response.json()["participationBadge"] is None
    assert response.json()["completeBadge"] is None


def test_compat_event_is_null_only_when_the_events_row_is_gone(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    gone = add_event(fake, title="곧 삭제될 행사")
    kept = _card(fake, USER_ME, world.korec, "2026-11-28T10:00:00+09:00")
    orphan = _card(fake, USER_ME, gone, "2026-11-29T10:00:00+09:00")
    _drop_event(fake, gone["id"])

    cards = api.get("/api/me/experience-cards", headers=auth(USER_ME))
    assert cards.status_code == 200, cards.text
    by_id = {c["id"]: c for c in cards.json()["items"]}
    # The card is not dropped and no brief is made up for it.
    assert set(by_id) == {kept["id"], orphan["id"]}
    assert_card_compat(by_id[kept["id"]], kept, fake)
    lost = by_id[orphan["id"]]
    assert_old_keys_first(lost, OLD_CARD_ORDER, NEW_CARD_KEYS)
    assert lost["event"] is None
    assert lost["eventId"] == gone["id"]
    for key, column in (
        ("participationBadge", "participation_badge_id"),
        ("completeBadge", "complete_badge_id"),
    ):
        assert_badge_compat(lost[key], fake.one("badges", id=orphan[column]), None)
    single = api.get(f"/api/experience-cards/{orphan['id']}", headers=auth(USER_ME))
    assert single.status_code == 200, single.text
    assert single.json()["event"] is None

    badges = api.get("/api/me/badges", headers=auth(USER_ME))
    assert badges.status_code == 200, badges.text
    body = badges.json()
    assert body["total"] == len(fake.rows("badges", user_id=USER_ME)) == 4
    for item in body["items"]:
        row = fake.one("badges", id=item["id"])
        expected = world.korec if row["event_id"] == world.korec["id"] else None
        assert_badge_compat(item, row, expected)
    assert sum(item["event"] is None for item in body["items"]) == 2


# ---- R7 MissionSubmission.image --------------------------------------------------------------


def test_compat_missions_list_my_submission_image(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    eid = world.korec["id"]
    make_verified(fake, USER_ME, eid)
    url = storage_url("uploads/1/p.jpg")
    photo_sub = fake.seed(
        "mission_submissions",
        mission_id=world.photo["id"],
        user_id=USER_ME,
        submission_type="photo",
        image_url=url,
    )
    text_sub = fake.seed(
        "mission_submissions",
        mission_id=world.text["id"],
        user_id=USER_ME,
        submission_type="text",
        text_content="소감",
    )
    body = api.get(f"/api/events/{eid}/missions", headers=auth(USER_ME)).json()
    subs = {i["id"]: i["mySubmission"] for i in body["items"]}
    photo, text = subs[world.photo["id"]], subs[world.text["id"]]
    assert subs[world.optional["id"]] is None
    for wire, row in ((photo, photo_sub), (text, text_sub)):
        assert_old_keys_first(wire, OLD_SUBMISSION_ORDER, {"image"})
        assert wire["image"] == wire["imageUrl"] == row["image_url"]
        assert wire["id"] == row["id"] and wire["text"] == row["text_content"]
    assert photo["image"] == url
    assert text["image"] is None and text["imageUrl"] is None


def test_compat_submission_response_image(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    make_verified(fake, USER_ME, world.korec["id"])
    url = storage_url("uploads/1/0b5e6a52-3f56-4c47-9a39-2d6f9d1a7c11.jpg")
    photo = submit(api, world.photo["id"], {"submissionType": "photo", "imageUrl": url})
    assert photo.status_code == 201, photo.text
    sub = photo.json()["submission"]
    assert_old_keys_first(sub, OLD_SUBMISSION_ORDER, {"image"})
    assert sub["image"] == sub["imageUrl"] == url
    assert sub == submission_json(fake.one("mission_submissions", id=sub["id"]))

    text = submit(api, world.text["id"], {"submissionType": "text", "text": "좋았다"})
    assert text.status_code == 201, text.text
    sub = text.json()["submission"]
    assert_old_keys_first(sub, OLD_SUBMISSION_ORDER, {"image"})
    assert sub["image"] is None and sub["imageUrl"] is None
    assert sub["text"] == "좋았다"


# ---- R8 /me/badges?badgeType= ----------------------------------------------------------------


def _seed_badge_kinds(fake: FakeSupabase, world: World) -> tuple[list[int], list[int]]:
    e2, e3 = add_event(fake), add_event(fake, title="세 번째")
    part = [
        fake.seed(
            "badges",
            user_id=USER_ME,
            event_id=event["id"],
            badge_type="participation",
            acquired_at=at,
        )
        for event, at in (
            (world.korec, "2026-11-26T10:00:00+09:00"),
            (e2, "2026-11-27T10:00:00+09:00"),
            (e3, "2026-11-28T10:00:00+09:00"),
        )
    ]
    comp = fake.seed(
        "badges",
        user_id=USER_ME,
        event_id=world.korec["id"],
        badge_type="complete",
        acquired_at="2026-11-26T12:00:00+09:00",
    )
    fake.seed("badges", user_id=USER_OTHER, event_id=e2["id"], badge_type="complete")
    return [b["id"] for b in reversed(part)], [comp["id"]]


def test_compat_badge_type_alias_filters_like_type(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part_ids, comp_ids = _seed_badge_kinds(fake, world)
    headers = auth(USER_ME)
    for kind, ids in (("participation", part_ids), ("complete", comp_ids)):
        by_type = api.get(f"/api/me/badges?type={kind}", headers=headers)
        by_alias = api.get(f"/api/me/badges?badgeType={kind}", headers=headers)
        assert by_alias.status_code == 200, by_alias.text
        assert [i["id"] for i in by_alias.json()["items"]] == ids
        assert by_alias.json()["total"] == len(ids)
        assert {i["badgeType"] for i in by_alias.json()["items"]} == {kind}
        assert by_alias.json() == by_type.json()
    paged = api.get("/api/me/badges?badgeType=participation&page=2&size=2", headers=headers)
    assert paged.json() == {
        "items": [badge_json(fake.one("badges", id=part_ids[2]), fake)],
        "page": 2,
        "size": 2,
        "total": 3,
    }


def test_compat_type_wins_over_badge_type(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part_ids, comp_ids = _seed_badge_kinds(fake, world)
    headers = auth(USER_ME)
    both = api.get("/api/me/badges?type=complete&badgeType=participation", headers=headers)
    assert both.status_code == 200, both.text
    assert [i["id"] for i in both.json()["items"]] == comp_ids
    assert both.json()["total"] == 1
    reverse = api.get("/api/me/badges?badgeType=complete&type=participation", headers=headers)
    assert [i["id"] for i in reverse.json()["items"]] == part_ids
    assert reverse.json()["total"] == 3


def test_compat_no_badge_filter_is_unfiltered(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    part_ids, comp_ids = _seed_badge_kinds(fake, world)
    body = api.get("/api/me/badges", headers=auth(USER_ME)).json()
    assert body["total"] == 4
    assert {i["id"] for i in body["items"]} == set(part_ids + comp_ids)


def test_compat_invalid_badge_type_is_400_like_invalid_type(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    _seed_badge_kinds(fake, world)
    headers = auth(USER_ME)
    by_type = api.get("/api/me/badges?type=gold", headers=headers)
    type_body = assert_error(by_type, 400, "VALIDATION_ERROR", field="type")
    by_alias = api.get("/api/me/badges?badgeType=gold", headers=headers)
    alias_body = assert_error(by_alias, 400, "VALIDATION_ERROR", field="badgeType")
    assert set(alias_body) == set(type_body)
    # The alias is validated like `type` itself: an empty value, and an invalid value beside
    # a valid `type`, are refused too ("type wins" is about two valid values).
    empty = api.get("/api/me/badges?badgeType=", headers=headers)
    assert_error(empty, 400, "VALIDATION_ERROR", field="badgeType")
    beside_type = api.get("/api/me/badges?type=participation&badgeType=gold", headers=headers)
    assert_error(beside_type, 400, "VALIDATION_ERROR", field="badgeType")
    assert fake.writes() == []


# ==========================================================================
# D10: sticker placements on an experience card
# ==========================================================================

TWO_PLACEMENTS = [
    {"type": "participation", "x": 0.12345678, "y": 0.9},
    {"type": "complete", "x": -0.5, "y": 1.5},
]
TWO_STORED = [
    {"type": "participation", "x": 0.1235, "y": 0.9},
    {"type": "complete", "x": -0.5, "y": 1.5},
]


def _patch_card(api: TestClient, card_id: int, body: Any, user: int = USER_ME):
    return api.patch(f"/api/experience-cards/{card_id}", json=body, headers=auth(user))


def test_d10_new_card_reads_null_placements(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    assert card["sticker_placements"] is None
    detail = api.get(f"/api/experience-cards/{card['id']}", headers=auth(USER_ME))
    assert detail.status_code == 200, detail.text
    assert detail.json()["stickerPlacements"] is None
    listed = api.get("/api/me/experience-cards", headers=auth(USER_ME)).json()["items"]
    assert [item["stickerPlacements"] for item in listed] == [None]


def test_d10_patch_placements_stored_and_read_from_every_place(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00", memo="메모")
    response = _patch_card(api, card["id"], {"stickerPlacements": TWO_PLACEMENTS})
    assert response.status_code == 200, response.text
    row = fake.one("experience_cards", id=card["id"])
    assert row["sticker_placements"] == TWO_STORED
    assert row["memo"] == "메모"
    assert response.json() == card_json(fake, row)
    assert response.json()["stickerPlacements"] == TWO_STORED
    (entry,) = fake.entries("update", "experience_cards")
    assert set(entry["values"]) == {"sticker_placements", "updated_at"}

    detail = api.get(f"/api/experience-cards/{card['id']}", headers=auth(USER_ME)).json()
    assert detail["stickerPlacements"] == TWO_STORED
    listed = api.get("/api/me/experience-cards", headers=auth(USER_ME)).json()["items"]
    assert [item["stickerPlacements"] for item in listed] == [TWO_STORED]
    # The mission-completion response builds its card with the same function.
    (built,) = build_experience_cards(fake, [row])
    assert built.model_dump(by_alias=True)["stickerPlacements"] == TWO_STORED


def test_d10_memo_only_patch_keeps_placements_and_null_clears(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    assert _patch_card(api, card["id"], {"stickerPlacements": TWO_PLACEMENTS}).status_code == 200
    memo = _patch_card(api, card["id"], {"memo": "새 메모"})
    assert memo.status_code == 200, memo.text
    assert memo.json()["stickerPlacements"] == TWO_STORED
    assert set(fake.entries("update", "experience_cards")[-1]["values"]) == {"memo", "updated_at"}

    cleared = _patch_card(api, card["id"], {"stickerPlacements": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["stickerPlacements"] is None
    assert cleared.json()["memo"] == "새 메모"
    assert fake.one("experience_cards", id=card["id"])["sticker_placements"] is None


def test_d10_empty_list_is_saved_not_null(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    response = _patch_card(api, card["id"], {"stickerPlacements": []})
    assert response.status_code == 200, response.text
    assert response.json()["stickerPlacements"] == []


def test_d10_badge_type_key_is_accepted_and_type_wins(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    body = {
        "stickerPlacements": [
            {"badgeType": "complete", "x": 0.5, "y": 0.5},
            {"type": "participation", "badgeType": "complete", "x": 1, "y": 0, "extra": "dropped"},
        ]
    }
    response = _patch_card(api, card["id"], body)
    assert response.status_code == 200, response.text
    assert fake.one("experience_cards", id=card["id"])["sticker_placements"] == [
        {"type": "complete", "x": 0.5, "y": 0.5},
        {"type": "participation", "x": 1.0, "y": 0.0},
    ]


_P = {"type": "participation", "x": 0.5, "y": 0.5}
_C = {"type": "complete", "x": 0.5, "y": 0.5}


@pytest.mark.parametrize(
    "value",
    [
        "not-a-list",
        {"type": "complete", "x": 0.5, "y": 0.5},
        [{"type": "gold", "x": 0.5, "y": 0.5}],
        [{"x": 0.5, "y": 0.5}],
        [{"type": "complete", "y": 0.5}],
        [{"type": "complete", "x": 0.5}],
        [{"type": "complete", "x": -0.51, "y": 0.5}],
        [{"type": "complete", "x": 0.5, "y": 1.51}],
        [{"type": "complete", "x": "0.5", "y": 0.5}],
        [{"type": "complete", "x": True, "y": 0.5}],
        [{"type": "complete", "x": None, "y": 0.5}],
        [_C, _C],
        [_P, _C, _P],
        [_P] * 11,
        ["complete"],
    ],
    ids=[
        "string",
        "object",
        "unknown-type",
        "no-type",
        "no-x",
        "no-y",
        "x-below",
        "y-above",
        "string-number",
        "bool-number",
        "null-number",
        "duplicate-type",
        "duplicate-among-three",
        "eleven-items",
        "item-not-object",
    ],
)
def test_d10_invalid_placements_are_400_with_field(
    api: TestClient, fake: FakeSupabase, world: World, value: Any
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    response = _patch_card(api, card["id"], {"stickerPlacements": value})
    assert_error(response, 400, "VALIDATION_ERROR", field="stickerPlacements")
    assert fake.entries("update", "experience_cards") == []


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity"])
def test_d10_non_finite_numbers_are_400(
    api: TestClient, fake: FakeSupabase, world: World, raw: str
) -> None:
    card = _card(fake, USER_ME, world.korec, "2026-11-29T10:00:00+09:00")
    content = '{"stickerPlacements": [{"type": "complete", "x": ' + raw + ', "y": 0.5}]}'
    response = api.patch(
        f"/api/experience-cards/{card['id']}",
        content=content,
        headers={**auth(USER_ME), "Content-Type": "application/json"},
    )
    assert_error(response, 400, "VALIDATION_ERROR", field="stickerPlacements")


def test_d10_another_users_card_is_refused(
    api: TestClient, fake: FakeSupabase, world: World
) -> None:
    theirs = _card(fake, USER_OTHER, world.korec, "2026-11-29T10:00:00+09:00")
    response = _patch_card(api, theirs["id"], {"stickerPlacements": TWO_PLACEMENTS})
    assert_error(response, 403, "FORBIDDEN")
    assert fake.one("experience_cards", id=theirs["id"])["sticker_placements"] is None
