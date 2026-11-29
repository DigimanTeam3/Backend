"""D5 companions contract tests (S06~S08): posts, requests, seat matching 1A..1D.

Written from the agreed wire contract, not from the implementation. Supabase is
replaced by an in-memory fake that implements exactly the client call surface the
contract allows (`table().select("*")/eq/in_/insert/update/delete/execute` and
`rpc("accept_companion_request", ...).execute()`); anything else fails loudly.

The fake mirrors the database: BIGSERIAL ids, `now()` defaults, NOT NULL, CHECK,
FOREIGN KEY, UNIQUE (raising real `postgrest.exceptions.APIError` with SQLSTATE
codes) and ON DELETE CASCADE. Its `accept_companion_request` follows the plpgsql in
`supabase/migrations/0002_rpc_functions.sql`; the parameter names are parsed from
that file at test time, so a renamed parameter fails here.
"""

import copy
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.core.config import get_settings
from app.core.security import create_access_token
from app.core.time import to_kst_iso
from app.db.supabase import get_supabase
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "supabase" / "migrations"
SCHEMA_SQL = (MIGRATIONS / "0001_initial_schema.sql").read_text(encoding="utf-8")
RPC_SQL = (MIGRATIONS / "0002_rpc_functions.sql").read_text(encoding="utf-8")

SEATS = ["1A", "1B", "1C", "1D"]
# The order in which the fake's RPC raises; checked against the SQL below.
RPC_ERROR_ORDER = [
    "POST_NOT_FOUND",
    "NOT_AUTHOR",
    "POST_CLOSED",
    "REQUEST_NOT_FOUND",
    "REQUEST_NOT_PENDING",
    "POST_FULL",
]


# --------------------------------------------------------------------------
# Parsing the migrations
# --------------------------------------------------------------------------


def _split_top_level(text: str) -> list[str]:
    """Split on commas that are not inside parentheses (`NUMERIC(10,2)` stays whole)."""
    parts, depth, current = [], 0, []
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return [part for part in parts if part.strip()]


def _function_match(sql: str, name: str) -> re.Match[str]:
    match = re.search(
        rf"FUNCTION\s+{name}\s*\((?P<params>.*?)\)\s*RETURNS\s+\w+(?P<rest>.*?)\$\$(?P<body>.*?)\$\$",
        sql,
        re.S | re.I,
    )
    assert match, f"function {name} not found in 0002_rpc_functions.sql"
    return match


def rpc_param_names(sql: str, name: str) -> frozenset[str]:
    params = _function_match(sql, name).group("params")
    names = set()
    for part in _split_top_level(params):
        word = re.match(r"\s*([A-Za-z_]\w*)", part)
        assert word, f"cannot parse parameter {part!r}"
        names.add(word.group(1).lower())
    return frozenset(names)


def table_columns(sql: str) -> dict[str, frozenset[str]]:
    tables: dict[str, frozenset[str]] = {}
    for match in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", sql, re.S):
        columns = set()
        for line in match.group(2).splitlines():
            column = re.match(r"\s*([a-z_][a-z0-9_]*)\s+[A-Z]", line)
            if column:
                columns.add(column.group(1))
        tables[match.group(1)] = frozenset(columns)
    return tables


ACCEPT_RPC = "accept_companion_request"
ACCEPT_RPC_PARAMS = rpc_param_names(RPC_SQL, ACCEPT_RPC)
COLUMNS = table_columns(SCHEMA_SQL)
TABLES = ("users", "events", "companion_posts", "companion_members", "companion_requests")

TIMESTAMP_COLUMNS = {
    "users": {"created_at", "updated_at"},
    "events": {"start_date", "end_date", "synced_at", "created_at", "updated_at"},
    "companion_posts": {"meet_at", "created_at", "updated_at"},
    "companion_members": {"joined_at"},
    "companion_requests": {"decided_at", "created_at"},
}
NOW_DEFAULTS = {
    "users": ("created_at", "updated_at"),
    "events": ("created_at", "updated_at"),
    "companion_posts": ("created_at", "updated_at"),
    "companion_members": ("joined_at",),
    "companion_requests": ("created_at",),
}
VALUE_DEFAULTS: dict[str, dict[str, Any]] = {
    "companion_requests": {"status": "PENDING", "decided_at": None},
}
NOT_NULL = {
    "users": ("display_name",),
    "events": ("title", "start_date", "end_date", "venue_name"),
    "companion_posts": ("event_id", "author_id", "intro", "meet_at", "capacity"),
    "companion_members": ("post_id", "user_id", "seat"),
    "companion_requests": ("post_id", "user_id", "status"),
}
FOREIGN_KEYS = {
    "companion_posts": (("event_id", "events"), ("author_id", "users")),
    "companion_members": (("post_id", "companion_posts"), ("user_id", "users")),
    "companion_requests": (("post_id", "companion_posts"), ("user_id", "users")),
}
UNIQUE = {
    "companion_members": (
        ("uq_companion_member_user", ("post_id", "user_id")),
        ("uq_companion_member_seat", ("post_id", "seat")),
    ),
    "companion_requests": (("uq_companion_request_user", ("post_id", "user_id")),),
}
CASCADE_CHILDREN = {"companion_posts": ("companion_members", "companion_requests")}


# --------------------------------------------------------------------------
# In-memory Supabase fake
# --------------------------------------------------------------------------


def api_error(message: str, code: str) -> APIError:
    return APIError({"message": message, "code": code, "hint": None, "details": None})


def _json_roundtrip(value: Any) -> Any:
    """What supabase-py sends: JSON. A datetime or a set fails like it does over HTTP."""
    return json.loads(json.dumps(value))


def _filter_text(value: Any) -> str:
    """PostgREST filters travel as query-string text (`eq.5`, `eq.true`)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class _Result:
    def __init__(self, data: Any) -> None:
        self.data = data


class _Query:
    def __init__(self, db: "FakeSupabase", table: str) -> None:
        self._db = db
        self._table = table
        self._op: str | None = None
        self._payload: dict[str, Any] | None = None
        self._filters: list[tuple[str, set[str]]] = []

    def _start(self, op: str, payload: dict[str, Any] | None = None) -> "_Query":
        assert self._op is None, (
            f"{self._table}: one operation per query, got {op} after {self._op}"
        )
        self._op = op
        self._payload = payload
        return self

    def select(self, *columns: str) -> "_Query":
        assert columns in ((), ("*",)), f"select{columns!r}: the contract allows select('*') only"
        return self._start("select")

    def insert(self, row: dict[str, Any]) -> "_Query":
        assert isinstance(row, dict), "the contract allows insert(dict) only"
        return self._start("insert", _json_roundtrip(row))

    def update(self, values: dict[str, Any]) -> "_Query":
        assert isinstance(values, dict) and values, "update(dict) needs at least one column"
        return self._start("update", _json_roundtrip(values))

    def delete(self) -> "_Query":
        return self._start("delete")

    def eq(self, column: str, value: Any) -> "_Query":
        assert self._op in ("select", "update", "delete"), f"eq() after {self._op}"
        assert value is not None, "eq(col, None) never matches in PostgREST"
        self._db.check_columns(self._table, [column])
        self._filters.append((column, {_filter_text(value)}))
        return self

    def in_(self, column: str, values: list[Any]) -> "_Query":
        assert self._op == "select", f"in_() after {self._op}"
        values = list(values)
        assert all(value is not None for value in values)
        self._db.check_columns(self._table, [column])
        self._filters.append((column, {_filter_text(value) for value in values}))
        return self

    def matches(self, row: dict[str, Any]) -> bool:
        return all(
            row.get(column) is not None and _filter_text(row[column]) in allowed
            for column, allowed in self._filters
        )

    def execute(self) -> _Result:
        assert self._op is not None, f"{self._table}: execute() without an operation"
        return self._db.run(self._table, self._op, self._payload, self)


class _RpcCall:
    def __init__(self, run: Callable[[], dict[str, Any]]) -> None:
        self._run = run

    def execute(self) -> _Result:
        return _Result(self._run())


class FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {name: [] for name in TABLES}
        self._seq: dict[str, int] = dict.fromkeys(TABLES, 0)
        self._last_stamp = datetime.now(UTC) - timedelta(seconds=1)
        # Every call the service made through the client, in order.
        self.log: list[tuple[str, str, Any]] = []
        self.rpc_calls: list[dict[str, Any]] = []
        # Test knobs.
        self.fail_insert_tables: set[str] = set()
        self.before_insert: dict[str, Callable[[dict[str, Any]], None]] = {}

    # -- client surface -----------------------------------------------------

    def table(self, name: str) -> _Query:
        assert name in self.tables, f"unknown table {name!r}"
        return _Query(self, name)

    def rpc(self, name: str, params: dict[str, Any] | None = None) -> _RpcCall:
        assert name == ACCEPT_RPC, f"unexpected rpc {name!r}"
        params = _json_roundtrip(params or {})
        assert set(params) == set(ACCEPT_RPC_PARAMS), (
            f"rpc parameters {sorted(params)} != SQL signature {sorted(ACCEPT_RPC_PARAMS)}"
        )
        self.log.append(("rpc", name, dict(params)))
        self.rpc_calls.append(dict(params))
        return _RpcCall(lambda: self._accept_companion_request(params))

    # -- helpers ------------------------------------------------------------

    def now(self) -> datetime:
        return datetime.now(UTC)

    def _stamp(self) -> str:
        """`now()`, strictly increasing so that creation order is visible in timestamps."""
        stamp = max(self.now(), self._last_stamp + timedelta(microseconds=1))
        self._last_stamp = stamp
        return stamp.isoformat()

    def check_columns(self, table: str, columns: Any) -> None:
        unknown = sorted(set(columns) - COLUMNS[table])
        if unknown:
            raise api_error(f'column "{unknown[0]}" of relation "{table}" does not exist', "42703")

    def _normalize(self, table: str, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        for column in TIMESTAMP_COLUMNS[table]:
            value = out.get(column)
            if value is None:
                continue
            if not isinstance(value, str):
                raise api_error(f"invalid input syntax for type timestamp: {value!r}", "22007")
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                raise api_error(
                    f'invalid input syntax for type timestamp with time zone: "{value}"', "22007"
                ) from None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)  # Supabase sessions run in UTC
            out[column] = parsed.astimezone(UTC).isoformat()
        return out

    def _validate(self, table: str, row: dict[str, Any], ignore_id: int | None = None) -> None:
        for column in NOT_NULL[table]:
            if row.get(column) is None:
                raise api_error(f'null value in column "{column}" of relation "{table}"', "23502")
        if table == "companion_posts":
            if not isinstance(row["capacity"], int) or not 2 <= row["capacity"] <= 4:
                raise api_error("violates check constraint companion_posts_capacity_check", "23514")
            if len(row["intro"]) > 60:
                raise api_error("value too long for type character varying(60)", "22001")
        if table == "companion_members" and row["seat"] not in SEATS:
            raise api_error("violates check constraint companion_members_seat_check", "23514")
        if table == "companion_requests" and row["status"] not in (
            "PENDING",
            "ACCEPTED",
            "REJECTED",
        ):
            raise api_error("violates check constraint companion_requests_status_check", "23514")
        for column, parent in FOREIGN_KEYS.get(table, ()):
            if not any(p["id"] == row[column] for p in self.tables[parent]):
                raise api_error(
                    f'insert or update on table "{table}" violates foreign key', "23503"
                )
        for constraint, columns in UNIQUE.get(table, ()):
            key = tuple(row[c] for c in columns)
            for other in self.tables[table]:
                if other["id"] != ignore_id and tuple(other[c] for c in columns) == key:
                    raise api_error(
                        f'duplicate key value violates unique constraint "{constraint}"', "23505"
                    )

    def _materialize(self, table: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.check_columns(table, payload)
        row = dict.fromkeys(COLUMNS[table])
        row.update(VALUE_DEFAULTS.get(table, {}))
        for column in NOW_DEFAULTS[table]:
            row[column] = self._stamp()
        row.update(payload)
        if row.get("id") is None:
            row["id"] = self._seq[table] + 1
        row = self._normalize(table, row)
        self._validate(table, row)
        self._seq[table] = max(self._seq[table], row["id"])
        return row

    def seed(self, table: str, **values: Any) -> dict[str, Any]:
        """Insert directly, as SQL would: defaults and constraints apply, nothing is logged."""
        row = self._materialize(table, _json_roundtrip(values))
        self.tables[table].append(row)
        return dict(row)

    def find(self, table: str, **where: Any) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.tables[table]
            if all(row.get(k) == v for k, v in where.items())
        ]

    # -- table operations ---------------------------------------------------

    def run(self, table: str, op: str, payload: Any, query: _Query) -> _Result:
        self.log.append((op, table, payload))
        rows = self.tables[table]
        if op == "select":
            return _Result([dict(row) for row in rows if query.matches(row)])

        if op == "insert":
            hook = self.before_insert.get(table)
            if hook:
                hook(payload)
            if table in self.fail_insert_tables:
                raise api_error("simulated failure: connection reset", "08006")
            row = self._materialize(table, payload)
            rows.append(row)
            return _Result([dict(row)])

        assert query._filters, f"{op} on {table} without a filter"
        matched = [row for row in rows if query.matches(row)]

        if op == "update":
            self.check_columns(table, payload)
            assert "id" not in payload, "ids are never updated"
            updated = []
            for row in matched:
                candidate = self._normalize(table, {**row, **payload})
                self._validate(table, candidate, ignore_id=row["id"])
                updated.append((row, candidate))
            for row, candidate in updated:
                row.clear()
                row.update(candidate)
            return _Result([dict(row) for row, _ in updated])

        assert op == "delete"
        ids = {row["id"] for row in matched}
        self.tables[table] = [row for row in rows if row["id"] not in ids]
        for child in CASCADE_CHILDREN.get(table, ()):
            self.tables[child] = [row for row in self.tables[child] if row["post_id"] not in ids]
        return _Result([dict(row) for row in matched])

    # -- the RPC, following 0002_rpc_functions.sql --------------------------

    def _accept_companion_request(self, params: dict[str, Any]) -> dict[str, Any]:
        post_id = int(params["p_post_id"])
        request_id = int(params["p_request_id"])
        author_id = int(params["p_author_id"])

        posts = self.find("companion_posts", id=post_id)
        if not posts:
            raise api_error("POST_NOT_FOUND", "P0001")
        post = posts[0]
        if post["author_id"] != author_id:
            raise api_error("NOT_AUTHOR", "P0001")
        if datetime.fromisoformat(post["meet_at"]) <= self.now():
            raise api_error("POST_CLOSED", "P0001")

        requests = self.find("companion_requests", id=request_id, post_id=post_id)
        if not requests:
            raise api_error("REQUEST_NOT_FOUND", "P0001")
        if requests[0]["status"] != "PENDING":
            raise api_error("REQUEST_NOT_PENDING", "P0001")

        member_count = len(self.find("companion_members", post_id=post_id))
        if member_count >= post["capacity"]:
            raise api_error("POST_FULL", "P0001")
        next_seat = SEATS[member_count]

        snapshot = copy.deepcopy(self.tables)  # one transaction
        try:
            member = self._materialize(
                "companion_members",
                {"post_id": post_id, "user_id": requests[0]["user_id"], "seat": next_seat},
            )
            self.tables["companion_members"].append(member)
            decided_at = self._stamp()
            for row in self.tables["companion_requests"]:
                if row["id"] == request_id:
                    row.update(status="ACCEPTED", decided_at=decided_at)
            if member_count + 1 >= post["capacity"]:
                for row in self.tables["companion_requests"]:
                    if row["post_id"] == post_id and row["status"] == "PENDING":
                        row.update(status="REJECTED", decided_at=decided_at)
        except Exception:
            self.tables = snapshot
            raise
        return {
            "post_id": post_id,
            "request_id": request_id,
            "assigned_seat": next_seat,
            "member_count": member_count + 1,
        }


# --------------------------------------------------------------------------
# Seed data
# --------------------------------------------------------------------------

AUTHOR, B, C, D, E, OUTSIDER = 1, 2, 3, 4, 5, 6
NICKNAMES = {
    AUTHOR: "작성자",
    B: "비비",
    C: "씨씨",
    D: "디디",
    E: "이이",
    OUTSIDER: "구경꾼",
}
ONGOING, OTHER_ONGOING, ENDED = 11, 12, 13


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def hours_from_now(hours: float) -> datetime:
    return _now() + timedelta(hours=hours)


def iso(dt: datetime) -> str:
    return dt.isoformat()


def user_summary(user_id: int, **profile: Any) -> dict[str, Any]:
    """`UserSummary` on the wire: a user without a picture, an emoji or a bio."""
    return {
        "id": user_id,
        "nickname": NICKNAMES[user_id],
        "pictureUrl": None,
        "avatarEmoji": None,
        "bio": None,
        **profile,
    }


def make_fake() -> FakeSupabase:
    fake = FakeSupabase()
    for user_id, nickname in NICKNAMES.items():
        fake.seed("users", id=user_id, display_name=nickname, provider="demo")
    now = _now()
    fake.seed(
        "events",
        id=ONGOING,
        title="신촌 겨울 축제",
        title_ja="新村ウィンターフェス",
        category="festival",
        area="mapo-seodaemun",
        start_date=iso(now - timedelta(days=2)),
        end_date=iso(now + timedelta(days=3)),
        venue_name="KOREC 신촌",
        venue_name_ja="KOREC新村",
        image_url="https://example.invalid/korec.jpg",
    )
    fake.seed(
        "events",
        id=OTHER_ONGOING,
        title="한강 전시",
        title_ja=None,
        category="exhibition",
        area="yongsan-yeouido",
        start_date=iso(now - timedelta(days=1)),
        end_date=iso(now + timedelta(days=5)),
        venue_name="여의도 한강공원",
        venue_name_ja=None,
        image_url=None,
    )
    fake.seed(
        "events",
        id=ENDED,
        title="지난 공연",
        title_ja="終わった公演",
        category="performance",
        area="jongno-jung",
        start_date=iso(now - timedelta(days=10)),
        end_date=iso(now - timedelta(days=1)),
        venue_name="세종문화회관",
        venue_name_ja="世宗文化会館",
        image_url=None,
    )
    return fake


def event_row(fake: FakeSupabase, event_id: int) -> dict[str, Any]:
    return fake.find("events", id=event_id)[0]


def seed_post(
    fake: FakeSupabase,
    *,
    author: int,
    meet_at: datetime,
    capacity: int = 3,
    event_id: int = ONGOING,
    members: tuple[int, ...] = (),
    intro: str = "같이 가요",
) -> int:
    """A post with the author on 1A and `members` on the following seats (as accepted)."""
    post = fake.seed(
        "companion_posts",
        event_id=event_id,
        author_id=author,
        intro=intro,
        meet_at=iso(meet_at),
        capacity=capacity,
    )
    for index, user_id in enumerate((author, *members)):
        fake.seed("companion_members", post_id=post["id"], user_id=user_id, seat=SEATS[index])
        if index:
            fake.seed(
                "companion_requests",
                post_id=post["id"],
                user_id=user_id,
                status="ACCEPTED",
                decided_at=iso(_now()),
            )
    return post["id"]


# --------------------------------------------------------------------------
# Fixtures and HTTP helpers
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch):
    for name in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JWT_SECRET_KEY", "test-only-secret-not-real-0123456789abcdef")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake() -> FakeSupabase:
    return make_fake()


@pytest.fixture
def client(fake: FakeSupabase):
    app = create_app()
    app.dependency_overrides[get_supabase] = lambda: fake
    # Unhandled exceptions become the 500 envelope, so a failure shows as a status mismatch.
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def auth(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)[0]}"}


def assert_error(response, status: int, code: str, field: str | None = None) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    assert body.get("field") == field, body
    return body


def post_body(**overrides: Any) -> dict[str, Any]:
    return {"meetAt": iso(hours_from_now(24)), "capacity": 3, "intro": "같이 구경해요"} | overrides


def create(client: TestClient, user: int = AUTHOR, event_id: int = ONGOING, **overrides: Any):
    return client.post(
        f"/api/events/{event_id}/companions", json=post_body(**overrides), headers=auth(user)
    )


def create_ok(client: TestClient, user: int = AUTHOR, event_id: int = ONGOING, **overrides):
    response = create(client, user, event_id, **overrides)
    assert response.status_code == 201, response.text
    return response.json()


def request_join(client: TestClient, post_id: int, user: int):
    return client.post(f"/api/companions/{post_id}/requests", headers=auth(user))


def request_ok(client: TestClient, post_id: int, user: int) -> int:
    response = request_join(client, post_id, user)
    assert response.status_code == 201, response.text
    return response.json()["myRequest"]["id"]


def accept(client: TestClient, post_id: int, request_id: int, user: int = AUTHOR):
    return client.post(
        f"/api/companions/{post_id}/requests/{request_id}/accept", headers=auth(user)
    )


def reject(client: TestClient, post_id: int, request_id: int, user: int = AUTHOR):
    return client.post(
        f"/api/companions/{post_id}/requests/{request_id}/reject", headers=auth(user)
    )


def cancel(client: TestClient, post_id: int, user: int):
    return client.delete(f"/api/companions/{post_id}/requests/me", headers=auth(user))


def detail(client: TestClient, post_id: int, user: int) -> dict[str, Any]:
    response = client.get(f"/api/companions/{post_id}", headers=auth(user))
    assert response.status_code == 200, response.text
    return response.json()


def list_posts(client: TestClient, event_id: int = ONGOING, user: int | None = None, **params):
    headers = auth(user) if user is not None else {}
    return client.get(f"/api/events/{event_id}/companions", params=params, headers=headers)


SUMMARY_KEYS = {
    "id",
    "eventId",
    "author",
    "intro",
    "meetAt",
    "capacity",
    "memberCount",
    "status",
    "isMine",
    "myRequestStatus",
    "createdAt",
}
DETAIL_KEYS = SUMMARY_KEYS | {"event", "members", "myRequest", "requests"}
EVENT_KEYS = {
    "id",
    "title",
    "titleJa",
    "venueName",
    "venueNameJa",
    "imageUrl",
    "startDate",
    "endDate",
}


def expected_event(fake: FakeSupabase, event_id: int) -> dict[str, Any]:
    row = event_row(fake, event_id)
    return {
        "id": event_id,
        "title": row["title"],
        "titleJa": row["title_ja"],
        "venueName": row["venue_name"],
        "venueNameJa": row["venue_name_ja"],
        "imageUrl": row["image_url"],
        "startDate": to_kst_iso(row["start_date"]),
        "endDate": to_kst_iso(row["end_date"]),
    }


def seats(body: dict[str, Any]) -> list[tuple[str, int]]:
    return [(m["seat"], m["user"]["id"]) for m in body["members"]]


def request_statuses(body: dict[str, Any]) -> list[tuple[int, str]]:
    return [(r["user"]["id"], r["status"]) for r in body["requests"]]


def _direct_writes(fake: FakeSupabase, since: int) -> list[tuple[str, str]]:
    return [
        (op, table)
        for op, table, _ in fake.log[since:]
        if op in ("insert", "update", "delete")
        and table in ("companion_members", "companion_requests", "companion_posts")
    ]


# --------------------------------------------------------------------------
# The migrations the fake is built from
# --------------------------------------------------------------------------


def test_accept_rpc_signature_is_parsed_from_the_migration() -> None:
    assert ACCEPT_RPC_PARAMS == {"p_post_id", "p_request_id", "p_author_id"}


def test_fake_rpc_follows_the_sql_check_order_and_seats() -> None:
    body = _function_match(RPC_SQL, ACCEPT_RPC).group("body")
    raised = re.findall(r"RAISE EXCEPTION '(\w+)'", body)
    assert raised == RPC_ERROR_ORDER
    seat_array = re.search(r"ARRAY\[(.*?)\]", body)
    assert seat_array and re.findall(r"'(\w+)'", seat_array.group(1)) == SEATS
    assert "v_seats[v_member_count + 1]" in body  # 1-based: the author (count 1) gets 1B next
    assert "IF v_member_count + 1 >= v_capacity THEN" in body
    assert {"companion_posts", "companion_members", "companion_requests"} <= set(COLUMNS)


def test_service_maps_every_sql_raise_to_an_api_code() -> None:
    from app.services.companions import RPC_ERRORS

    assert set(RPC_ERRORS) == set(RPC_ERROR_ORDER)
    assert RPC_ERRORS["POST_NOT_FOUND"][:2] == (404, "COMPANION_NOT_FOUND")
    # Only the missing-post token is renamed on the wire; every other code is the token.
    assert {token: api for token, (_, api, _) in RPC_ERRORS.items() if token != api} == {
        "POST_NOT_FOUND": "COMPANION_NOT_FOUND"
    }


def test_fake_rpc_rejects_misspelled_parameters(fake: FakeSupabase) -> None:
    with pytest.raises(AssertionError):
        fake.rpc(ACCEPT_RPC, {"p_post_id": 1, "p_request_id": 1, "p_authorid": 1})
    with pytest.raises(AssertionError):
        fake.rpc(ACCEPT_RPC, {"p_post_id": 1, "p_request_id": 1})


def test_fake_enforces_unique_seats_and_users(fake: FakeSupabase) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(5))
    with pytest.raises(APIError) as seat:
        fake.table("companion_members").insert(
            {"post_id": post_id, "user_id": B, "seat": "1A"}
        ).execute()
    assert seat.value.code == "23505"
    with pytest.raises(APIError) as user:
        fake.table("companion_members").insert(
            {"post_id": post_id, "user_id": AUTHOR, "seat": "1B"}
        ).execute()
    assert user.value.code == "23505"
    fake.table("companion_requests").insert({"post_id": post_id, "user_id": B}).execute()
    with pytest.raises(APIError) as dup:
        fake.table("companion_requests").insert({"post_id": post_id, "user_id": B}).execute()
    assert dup.value.code == "23505"
    with pytest.raises(APIError) as capacity:
        fake.table("companion_posts").insert(
            {
                "event_id": ONGOING,
                "author_id": B,
                "intro": "x",
                "meet_at": iso(hours_from_now(1)),
                "capacity": 5,
            }
        ).execute()
    assert capacity.value.code == "23514"


# --------------------------------------------------------------------------
# GET /api/events/{eventId}/companions
# --------------------------------------------------------------------------


def test_list_is_public_and_returns_event_and_page(client: TestClient, fake: FakeSupabase) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(30), intro="한 줄 소개")

    response = list_posts(client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"event", "items", "page", "size", "total"}
    assert body["event"] == expected_event(fake, ONGOING)
    assert (body["page"], body["size"], body["total"]) == (1, 20, 1)
    (item,) = body["items"]
    assert set(item) == SUMMARY_KEYS
    post = fake.find("companion_posts", id=post_id)[0]
    assert item == {
        "id": post_id,
        "eventId": ONGOING,
        "author": user_summary(AUTHOR),
        "intro": "한 줄 소개",
        "meetAt": to_kst_iso(post["meet_at"]),
        "capacity": 3,
        "memberCount": 1,
        "status": "OPEN",
        "isMine": False,
        "myRequestStatus": None,
        "createdAt": to_kst_iso(post["created_at"]),
    }
    assert item["meetAt"].endswith("+09:00") and item["createdAt"].endswith("+09:00")


def test_list_marks_own_post_and_own_request(client: TestClient, fake: FakeSupabase) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(30))
    request_ok(client, post_id, B)

    as_author = list_posts(client, user=AUTHOR).json()["items"][0]
    as_requester = list_posts(client, user=B).json()["items"][0]
    as_outsider = list_posts(client, user=OUTSIDER).json()["items"][0]

    assert (as_author["isMine"], as_author["myRequestStatus"]) == (True, None)
    assert (as_requester["isMine"], as_requester["myRequestStatus"]) == (False, "PENDING")
    assert (as_outsider["isMine"], as_outsider["myRequestStatus"]) == (False, None)


def test_list_unknown_event_is_404(client: TestClient) -> None:
    assert_error(list_posts(client, event_id=99999), 404, "EVENT_NOT_FOUND")


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"size": 51}, "size"),
        ({"size": 0}, "size"),
        ({"page": 0}, "page"),
        ({"status": "FULL"}, "status"),
        ({"status": "open"}, "status"),
    ],
)
def test_list_rejects_bad_query(client: TestClient, params: dict[str, Any], field: str) -> None:
    assert_error(list_posts(client, **params), 400, "VALIDATION_ERROR", field)


def test_list_accepts_size_50(client: TestClient) -> None:
    response = list_posts(client, size=50)
    assert response.status_code == 200, response.text
    assert (response.json()["size"], response.json()["total"]) == (50, 0)


def test_list_with_invalid_token_is_401(client: TestClient) -> None:
    response = client.get(
        f"/api/events/{ONGOING}/companions", headers={"Authorization": "Bearer not-a-jwt"}
    )
    assert_error(response, 401, "UNAUTHORIZED")


def _seed_mixed_posts(fake: FakeSupabase) -> dict[str, int]:
    ids = {}
    ids["open_late"] = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(48))
    ids["open_early"] = seed_post(fake, author=B, meet_at=hours_from_now(24))
    ids["open_tie"] = seed_post(fake, author=C, meet_at=hours_from_now(24))
    ids["full"] = seed_post(fake, author=D, meet_at=hours_from_now(12), capacity=2, members=(E,))
    ids["closed_recent"] = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(-2))
    ids["closed_full"] = seed_post(
        fake, author=OUTSIDER, meet_at=hours_from_now(-1), capacity=2, members=(B,)
    )
    ids["closed_old"] = seed_post(fake, author=OUTSIDER, meet_at=hours_from_now(-5))
    seed_post(fake, author=E, meet_at=hours_from_now(3), event_id=OTHER_ONGOING)
    return ids


def test_list_status_filter_and_sort(client: TestClient, fake: FakeSupabase) -> None:
    ids = _seed_mixed_posts(fake)

    default = list_posts(client).json()
    explicit_open = list_posts(client, status="OPEN").json()
    everything = list_posts(client, status="ALL").json()

    open_order = [ids["open_early"], ids["open_tie"], ids["open_late"]]
    assert [item["id"] for item in default["items"]] == open_order
    assert default["total"] == 3
    assert explicit_open == default
    assert [item["id"] for item in everything["items"]] == [
        *open_order,
        ids["full"],
        ids["closed_old"],
        ids["closed_recent"],
        ids["closed_full"],
    ]
    assert [item["status"] for item in everything["items"]] == [
        "OPEN",
        "OPEN",
        "OPEN",
        "FULL",
        "CLOSED",
        "CLOSED",
        "CLOSED",
    ]
    assert everything["total"] == 7
    full = everything["items"][3]
    assert (full["memberCount"], full["capacity"]) == (2, 2)
    assert all(item["eventId"] == ONGOING for item in everything["items"])


def test_list_pagination_after_filtering(client: TestClient, fake: FakeSupabase) -> None:
    ids = _seed_mixed_posts(fake)

    page2 = list_posts(client, status="ALL", page=2, size=4).json()
    assert (page2["page"], page2["size"], page2["total"]) == (2, 4, 7)
    assert [item["id"] for item in page2["items"]] == [
        ids["closed_old"],
        ids["closed_recent"],
        ids["closed_full"],
    ]

    beyond = list_posts(client, status="ALL", page=3, size=4).json()
    assert (beyond["items"], beyond["total"]) == ([], 7)

    open_page2 = list_posts(client, page=2, size=2).json()
    assert [item["id"] for item in open_page2["items"]] == [ids["open_late"]]
    assert (open_page2["page"], open_page2["size"], open_page2["total"]) == (2, 2, 3)


# --------------------------------------------------------------------------
# POST /api/events/{eventId}/companions
# --------------------------------------------------------------------------


def test_create_requires_login(client: TestClient, fake: FakeSupabase) -> None:
    response = client.post(f"/api/events/{ONGOING}/companions", json=post_body())
    assert_error(response, 401, "UNAUTHORIZED")
    assert fake.tables["companion_posts"] == []


def test_create_returns_detail_with_author_on_seat_1a(
    client: TestClient, fake: FakeSupabase
) -> None:
    meet_at = hours_from_now(26)

    response = create(client, meetAt=iso(meet_at), capacity=4, intro="신촌역 2번 출구에서 만나요")

    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == DETAIL_KEYS
    (post,) = fake.tables["companion_posts"]
    assert (post["event_id"], post["author_id"], post["capacity"]) == (ONGOING, AUTHOR, 4)
    assert post["intro"] == "신촌역 2번 출구에서 만나요"
    assert datetime.fromisoformat(post["meet_at"]) == meet_at
    (member,) = fake.tables["companion_members"]
    assert (member["post_id"], member["user_id"], member["seat"]) == (post["id"], AUTHOR, "1A")
    assert fake.tables["companion_requests"] == []

    assert body["id"] == post["id"]
    assert body["eventId"] == ONGOING
    assert body["author"] == user_summary(AUTHOR)
    assert body["intro"] == "신촌역 2번 출구에서 만나요"
    assert body["meetAt"] == to_kst_iso(meet_at)
    assert body["meetAt"].endswith("+09:00")
    assert body["createdAt"].endswith("+09:00")
    assert (body["capacity"], body["memberCount"], body["status"]) == (4, 1, "OPEN")
    assert (body["isMine"], body["myRequestStatus"], body["myRequest"]) == (True, None, None)
    assert body["requests"] == []
    assert body["event"] == expected_event(fake, ONGOING)
    assert body["event"]["startDate"].endswith("+09:00")
    (seat,) = body["members"]
    assert set(seat) == {"user", "seat", "joinedAt", "isMe"}
    assert seat["user"] == user_summary(AUTHOR)
    assert (seat["seat"], seat["isMe"]) == ("1A", True)
    assert seat["joinedAt"] == to_kst_iso(member["joined_at"])
    assert seat["joinedAt"].endswith("+09:00")


def test_create_reads_meet_at_offsets_and_naive_as_utc(client: TestClient) -> None:
    meet_at = hours_from_now(30).replace(minute=0, second=0)
    naive_utc = meet_at.replace(tzinfo=None).isoformat()
    body = create_ok(client, meetAt=naive_utc)
    assert body["meetAt"] == to_kst_iso(meet_at)

    kst = to_kst_iso(meet_at + timedelta(hours=1))
    other = create_ok(client, user=B, meetAt=kst)
    assert other["meetAt"] == kst


@pytest.mark.parametrize("capacity", [1, 5, 0, -1])
def test_create_rejects_capacity_out_of_range(
    client: TestClient, fake: FakeSupabase, capacity: int
) -> None:
    assert_error(create(client, capacity=capacity), 400, "VALIDATION_ERROR", "capacity")
    assert fake.tables["companion_posts"] == []


@pytest.mark.parametrize("capacity", [2, 4])
def test_create_accepts_capacity_bounds(client: TestClient, capacity: int) -> None:
    assert create_ok(client, capacity=capacity)["capacity"] == capacity


def test_create_missing_capacity_is_validation_error(client: TestClient) -> None:
    body = post_body()
    del body["capacity"]
    response = client.post(f"/api/events/{ONGOING}/companions", json=body, headers=auth(AUTHOR))
    assert_error(response, 400, "VALIDATION_ERROR", "capacity")


@pytest.mark.parametrize(
    "intro",
    [
        "가" * 61,
        "a" * 61,
        "",
        "   ",
        "\t 　",
        "첫 줄\n둘째 줄",
        "첫 줄\r둘째 줄",
        "  " + "가" * 61 + "  ",
    ],
    ids=["61-hangul", "61-ascii", "empty", "spaces", "tab-ideographic-space", "lf", "cr", "61-pad"],
)
def test_create_rejects_bad_intro(client: TestClient, fake: FakeSupabase, intro: str) -> None:
    assert_error(create(client, intro=intro), 400, "VALIDATION_ERROR", "intro")
    assert fake.tables["companion_posts"] == []


def test_create_missing_intro_is_validation_error(client: TestClient) -> None:
    body = post_body()
    del body["intro"]
    response = client.post(f"/api/events/{ONGOING}/companions", json=body, headers=auth(AUTHOR))
    assert_error(response, 400, "VALIDATION_ERROR", "intro")


def test_create_accepts_60_characters_after_stripping(client: TestClient) -> None:
    assert create_ok(client, intro="가" * 60)["intro"] == "가" * 60
    padded = create_ok(client, user=B, intro="  " + "나" * 60 + " ")
    assert padded["intro"] == "나" * 60


@pytest.mark.parametrize(
    "intro",
    [
        "카톡 010-1234-5678 연락주세요",
        "01012345678 로 문자 주세요",
        "010.1234.5678",
        "+82 10 1234 5678 으로 연락",
        "０１０-１２３４-５６７８",
        "https://open.kakao.com/o/abc",
        "http://example.com 참고",
        "ｈｔｔｐｓ://line.me/ti/p/x",
        "www.example.com 에서 봐요",
    ],
)
def test_create_rejects_contact_info(client: TestClient, fake: FakeSupabase, intro: str) -> None:
    assert_error(create(client, intro=intro), 400, "CONTACT_INFO_NOT_ALLOWED", "intro")
    assert fake.tables["companion_posts"] == []


def test_create_allows_ordinary_numbers_in_intro(client: TestClient) -> None:
    assert create_ok(client, intro="오후 2시 정문 앞, 3명이서 봐요")["status"] == "OPEN"


def test_create_rejects_meet_at_in_the_past(client: TestClient) -> None:
    response = create(client, meetAt=iso(hours_from_now(-1)))
    assert_error(response, 400, "VALIDATION_ERROR", "meetAt")


def test_create_meet_at_window_ends_24h_after_event_end(
    client: TestClient, fake: FakeSupabase
) -> None:
    end = datetime.fromisoformat(event_row(fake, ONGOING)["end_date"])

    too_late = create(client, meetAt=iso(end + timedelta(hours=24, minutes=1)))
    assert_error(too_late, 400, "VALIDATION_ERROR", "meetAt")

    at_limit = create(client, meetAt=iso(end + timedelta(hours=24)))
    assert at_limit.status_code == 201, at_limit.text


@pytest.mark.parametrize("meet_at", ["tomorrow", "", None])
def test_create_rejects_unparseable_meet_at(client: TestClient, meet_at: Any) -> None:
    assert_error(create(client, meetAt=meet_at), 400, "VALIDATION_ERROR", "meetAt")


def test_create_unknown_event_is_404_after_body_validation(client: TestClient) -> None:
    assert_error(create(client, event_id=99999), 404, "EVENT_NOT_FOUND")
    assert_error(create(client, event_id=99999, capacity=5), 400, "VALIDATION_ERROR", "capacity")


def test_create_on_ended_event_is_422_before_meet_at_rules(
    client: TestClient, fake: FakeSupabase
) -> None:
    assert_error(create(client, event_id=ENDED), 422, "EVENT_ENDED")
    past = create(client, event_id=ENDED, meetAt=iso(hours_from_now(-30)))
    assert_error(past, 422, "EVENT_ENDED")
    assert fake.tables["companion_posts"] == []


def test_create_second_open_post_is_409(client: TestClient, fake: FakeSupabase) -> None:
    create_ok(client)
    assert_error(create(client, meetAt=iso(hours_from_now(40))), 409, "ALREADY_POSTED")
    assert len(fake.tables["companion_posts"]) == 1
    # meetAt rules come before the duplicate check.
    past = create(client, meetAt=iso(hours_from_now(-1)))
    assert_error(past, 400, "VALIDATION_ERROR", "meetAt")


def test_create_is_not_blocked_by_closed_or_full_posts_or_other_events(
    client: TestClient, fake: FakeSupabase
) -> None:
    seed_post(fake, author=AUTHOR, meet_at=hours_from_now(-3))
    assert create(client).status_code == 201

    seed_post(fake, author=B, meet_at=hours_from_now(10), capacity=2, members=(C,))
    assert create(client, user=B).status_code == 201

    seed_post(fake, author=D, meet_at=hours_from_now(10), event_id=OTHER_ONGOING)
    assert create(client, user=D).status_code == 201


def test_create_rolls_back_post_when_author_seat_fails(
    client: TestClient, fake: FakeSupabase
) -> None:
    fake.fail_insert_tables.add("companion_members")

    response = create(client)

    assert_error(response, 500, "POST_CREATE_FAILED")
    assert fake.tables["companion_posts"] == []
    assert fake.tables["companion_members"] == []
    assert ("insert", "companion_posts") in [(op, t) for op, t, _ in fake.log]


# --------------------------------------------------------------------------
# GET /api/companions/{postId}
# --------------------------------------------------------------------------


def test_detail_requires_login_and_known_post(client: TestClient, fake: FakeSupabase) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(5))
    assert_error(client.get(f"/api/companions/{post_id}"), 401, "UNAUTHORIZED")
    assert_error(client.get("/api/companions/99999", headers=auth(B)), 404, "COMPANION_NOT_FOUND")
    assert_error(
        client.get("/api/companions/abc", headers=auth(B)), 400, "VALIDATION_ERROR", "postId"
    )


def test_detail_of_past_post_is_closed(client: TestClient, fake: FakeSupabase) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(-1), capacity=2, members=(B,))
    body = detail(client, post_id, OUTSIDER)
    assert (body["status"], body["memberCount"]) == ("CLOSED", 2)


# --------------------------------------------------------------------------
# POST /api/companions/{postId}/requests
# --------------------------------------------------------------------------


def test_request_returns_201_detail_with_my_request(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client)["id"]

    response = request_join(client, post_id, B)

    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == DETAIL_KEYS
    (row,) = fake.tables["companion_requests"]
    assert (row["post_id"], row["user_id"], row["status"]) == (post_id, B, "PENDING")
    assert body["myRequest"] == {
        "id": row["id"],
        "status": "PENDING",
        "createdAt": to_kst_iso(row["created_at"]),
    }
    assert body["myRequest"]["createdAt"].endswith("+09:00")
    assert (body["myRequestStatus"], body["isMine"], body["requests"]) == ("PENDING", False, [])
    assert seats(body) == [("1A", AUTHOR)]
    assert body["members"][0]["isMe"] is False


def test_request_requires_login(client: TestClient, fake: FakeSupabase) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(5))
    assert_error(client.post(f"/api/companions/{post_id}/requests"), 401, "UNAUTHORIZED")


def test_request_unknown_post_is_404(client: TestClient) -> None:
    assert_error(request_join(client, 99999, B), 404, "COMPANION_NOT_FOUND")


def test_request_on_own_post_is_403(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client)["id"]
    assert_error(request_join(client, post_id, AUTHOR), 403, "OWN_POST")
    assert fake.tables["companion_requests"] == []


def test_duplicate_request_is_409(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client)["id"]
    request_ok(client, post_id, B)
    assert_error(request_join(client, post_id, B), 409, "ALREADY_REQUESTED")
    assert len(fake.tables["companion_requests"]) == 1


def test_request_after_rejection_is_still_already_requested(client: TestClient) -> None:
    post_id = create_ok(client)["id"]
    request_id = request_ok(client, post_id, B)
    assert reject(client, post_id, request_id).status_code == 200
    assert_error(request_join(client, post_id, B), 409, "ALREADY_REQUESTED")


def test_unique_violation_on_request_insert_maps_to_already_requested(
    client: TestClient, fake: FakeSupabase
) -> None:
    post_id = create_ok(client)["id"]

    def concurrent_twin(payload: dict[str, Any]) -> None:
        fake.seed("companion_requests", post_id=payload["post_id"], user_id=payload["user_id"])

    fake.before_insert["companion_requests"] = concurrent_twin

    assert_error(request_join(client, post_id, B), 409, "ALREADY_REQUESTED")
    assert len(fake.tables["companion_requests"]) == 1


def test_request_on_full_post_is_409_post_full(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client, capacity=2)["id"]
    request_id = request_ok(client, post_id, B)
    assert accept(client, post_id, request_id).json()["status"] == "FULL"

    assert_error(request_join(client, post_id, C), 409, "POST_FULL")
    # Checked before the status: an existing request wins over FULL, and so does OWN_POST.
    assert_error(request_join(client, post_id, B), 409, "ALREADY_REQUESTED")
    assert_error(request_join(client, post_id, AUTHOR), 403, "OWN_POST")
    assert len(fake.tables["companion_requests"]) == 1


def test_request_on_closed_post_is_409_post_closed(client: TestClient, fake: FakeSupabase) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(-1))
    assert_error(request_join(client, post_id, B), 409, "POST_CLOSED")
    assert_error(request_join(client, post_id, AUTHOR), 403, "OWN_POST")
    assert fake.tables["companion_requests"] == []

    closed_and_full = seed_post(
        fake, author=C, meet_at=hours_from_now(-1), capacity=2, members=(D,)
    )
    assert_error(request_join(client, closed_and_full, B), 409, "POST_CLOSED")


# --------------------------------------------------------------------------
# POST /api/companions/{postId}/requests/{requestId}/accept
# --------------------------------------------------------------------------


def test_accept_assigns_seats_in_order_fills_and_auto_rejects(
    client: TestClient, fake: FakeSupabase
) -> None:
    post_id = create_ok(client, capacity=3)["id"]
    req_b = request_ok(client, post_id, B)
    req_c = request_ok(client, post_id, C)
    req_d = request_ok(client, post_id, D)

    before = len(fake.log)
    first = accept(client, post_id, req_b)
    assert first.status_code == 200, first.text
    assert fake.rpc_calls == [{"p_post_id": post_id, "p_request_id": req_b, "p_author_id": AUTHOR}]
    assert _direct_writes(fake, before) == []  # the RPC does all the writing
    body = first.json()
    assert set(body) == DETAIL_KEYS
    assert seats(body) == [("1A", AUTHOR), ("1B", B)]
    assert (body["memberCount"], body["status"], body["isMine"]) == (2, "OPEN", True)
    assert request_statuses(body) == [(C, "PENDING"), (D, "PENDING")]
    assert all(m["joinedAt"].endswith("+09:00") for m in body["members"])
    assert [m["isMe"] for m in body["members"]] == [True, False]

    second = accept(client, post_id, req_c)
    assert second.status_code == 200, second.text
    body = second.json()
    assert seats(body) == [("1A", AUTHOR), ("1B", B), ("1C", C)]
    assert (body["memberCount"], body["status"]) == (3, "FULL")
    assert request_statuses(body) == [(D, "REJECTED")]

    rows = {row["user_id"]: row for row in fake.tables["companion_requests"]}
    assert {uid: row["status"] for uid, row in rows.items()} == {
        B: "ACCEPTED",
        C: "ACCEPTED",
        D: "REJECTED",
    }
    assert all(row["decided_at"] is not None for row in rows.values())

    # D was auto-rejected by the RPC: the request check fires before the capacity check.
    assert_error(accept(client, post_id, req_d), 409, "REQUEST_NOT_PENDING")

    # A PENDING request on a FULL post (only possible by direct insert) hits POST_FULL.
    stray = fake.seed("companion_requests", post_id=post_id, user_id=E)
    assert_error(accept(client, post_id, stray["id"]), 409, "POST_FULL")
    assert len(fake.tables["companion_members"]) == 3

    # A new request on the full post is refused before it reaches the RPC.
    assert_error(request_join(client, post_id, OUTSIDER), 409, "POST_FULL")


def test_accepted_user_sees_their_seat(client: TestClient) -> None:
    post_id = create_ok(client, capacity=4)["id"]
    req_b = request_ok(client, post_id, B)
    accept(client, post_id, req_b)

    body = detail(client, post_id, B)

    assert (body["myRequestStatus"], body["myRequest"]["status"]) == ("ACCEPTED", "ACCEPTED")
    assert body["myRequest"]["id"] == req_b
    assert body["requests"] == []
    assert [(m["seat"], m["isMe"]) for m in body["members"]] == [("1A", False), ("1B", True)]


def test_accept_by_non_author_is_403(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client)["id"]
    req_b = request_ok(client, post_id, B)

    assert_error(accept(client, post_id, req_b, user=C), 403, "NOT_AUTHOR")
    assert_error(accept(client, post_id, req_b, user=B), 403, "NOT_AUTHOR")
    assert fake.find("companion_requests", id=req_b)[0]["status"] == "PENDING"
    assert len(fake.tables["companion_members"]) == 1


def test_accept_unknown_post_is_404(client: TestClient, fake: FakeSupabase) -> None:
    # No pre-check: the fake RPC raises the SQL token POST_NOT_FOUND, and the API answers
    # with the frontend's code. The SQL token itself never reaches the client.
    response = accept(client, 99999, 1)
    assert_error(response, 404, "COMPANION_NOT_FOUND")
    assert "POST_NOT_FOUND" not in response.text
    assert len(fake.rpc_calls) == 1


def test_accept_request_of_another_post_is_404(client: TestClient, fake: FakeSupabase) -> None:
    mine = create_ok(client)["id"]
    theirs = create_ok(client, user=C)["id"]
    foreign = request_ok(client, theirs, B)

    assert_error(accept(client, mine, foreign), 404, "REQUEST_NOT_FOUND")
    assert_error(accept(client, mine, 99999), 404, "REQUEST_NOT_FOUND")
    assert fake.find("companion_requests", id=foreign)[0]["status"] == "PENDING"


def test_accept_twice_is_409_request_not_pending(client: TestClient) -> None:
    post_id = create_ok(client, capacity=4)["id"]
    req_b = request_ok(client, post_id, B)
    assert accept(client, post_id, req_b).status_code == 200
    assert_error(accept(client, post_id, req_b), 409, "REQUEST_NOT_PENDING")


def test_accept_on_closed_post_is_409(client: TestClient, fake: FakeSupabase) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(-1))
    pending = fake.seed("companion_requests", post_id=post_id, user_id=B)
    assert_error(accept(client, post_id, pending["id"]), 409, "POST_CLOSED")
    assert_error(accept(client, post_id, pending["id"], user=C), 403, "NOT_AUTHOR")


def test_accept_requires_login(client: TestClient) -> None:
    response = client.post("/api/companions/1/requests/1/accept")
    assert_error(response, 401, "UNAUTHORIZED")


# --------------------------------------------------------------------------
# POST /api/companions/{postId}/requests/{requestId}/reject
# --------------------------------------------------------------------------


def test_reject_flow(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client)["id"]
    req_b = request_ok(client, post_id, B)
    req_c = request_ok(client, post_id, C)

    response = reject(client, post_id, req_b)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == DETAIL_KEYS
    assert request_statuses(body) == [(B, "REJECTED"), (C, "PENDING")]
    assert (body["memberCount"], body["status"]) == (1, "OPEN")
    assert fake.find("companion_requests", id=req_b)[0]["status"] == "REJECTED"
    assert fake.find("companion_requests", id=req_c)[0]["status"] == "PENDING"

    assert_error(reject(client, post_id, req_b), 409, "REQUEST_NOT_PENDING")

    seen_by_b = detail(client, post_id, B)
    assert (seen_by_b["myRequestStatus"], seen_by_b["myRequest"]["status"]) == (
        "REJECTED",
        "REJECTED",
    )
    assert seen_by_b["requests"] == []


def test_reject_errors(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client, capacity=4)["id"]
    theirs = create_ok(client, user=D)["id"]
    req_b = request_ok(client, post_id, B)
    foreign = request_ok(client, theirs, C)

    assert_error(reject(client, 99999, req_b), 404, "COMPANION_NOT_FOUND")
    assert_error(reject(client, post_id, req_b, user=C), 403, "NOT_AUTHOR")
    # Author check comes before the request lookup.
    assert_error(reject(client, post_id, 99999, user=C), 403, "NOT_AUTHOR")
    assert_error(reject(client, post_id, 99999), 404, "REQUEST_NOT_FOUND")
    assert_error(reject(client, post_id, foreign), 404, "REQUEST_NOT_FOUND")
    assert fake.find("companion_requests", id=foreign)[0]["status"] == "PENDING"

    assert accept(client, post_id, req_b).status_code == 200
    assert_error(reject(client, post_id, req_b), 409, "REQUEST_NOT_PENDING")
    assert fake.find("companion_requests", id=req_b)[0]["status"] == "ACCEPTED"


# --------------------------------------------------------------------------
# DELETE /api/companions/{postId}/requests/me
# --------------------------------------------------------------------------


def test_cancel_pending_request_deletes_it(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client)["id"]
    request_ok(client, post_id, B)
    request_ok(client, post_id, C)

    response = cancel(client, post_id, B)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == DETAIL_KEYS
    assert (body["myRequest"], body["myRequestStatus"], body["requests"]) == (None, None, [])
    assert fake.find("companion_requests", post_id=post_id, user_id=B) == []
    assert len(fake.find("companion_requests", post_id=post_id, user_id=C)) == 1

    assert_error(cancel(client, post_id, B), 404, "REQUEST_NOT_FOUND")
    # No CANCELLED status: the user may ask again.
    assert request_join(client, post_id, B).status_code == 201


def test_cancel_errors(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client, capacity=4)["id"]
    req_b = request_ok(client, post_id, B)
    req_c = request_ok(client, post_id, C)
    accept(client, post_id, req_b)
    reject(client, post_id, req_c)

    assert_error(cancel(client, 99999, B), 404, "COMPANION_NOT_FOUND")
    assert_error(cancel(client, post_id, D), 404, "REQUEST_NOT_FOUND")
    assert_error(cancel(client, post_id, B), 409, "REQUEST_NOT_PENDING")
    assert_error(cancel(client, post_id, C), 409, "REQUEST_NOT_PENDING")
    assert {row["user_id"]: row["status"] for row in fake.tables["companion_requests"]} == {
        B: "ACCEPTED",
        C: "REJECTED",
    }
    assert_error(client.delete(f"/api/companions/{post_id}/requests/me"), 401, "UNAUTHORIZED")


# --------------------------------------------------------------------------
# Visibility of requests
# --------------------------------------------------------------------------


def test_requests_are_visible_only_to_the_author(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client, capacity=4)["id"]
    req_b = request_ok(client, post_id, B)
    req_c = request_ok(client, post_id, C)
    req_d = request_ok(client, post_id, D)
    accept(client, post_id, req_b)
    reject(client, post_id, req_c)

    author_view = detail(client, post_id, AUTHOR)
    assert (author_view["isMine"], author_view["myRequest"], author_view["myRequestStatus"]) == (
        True,
        None,
        None,
    )
    assert [r["id"] for r in author_view["requests"]] == [req_c, req_d]
    assert request_statuses(author_view) == [(C, "REJECTED"), (D, "PENDING")]
    for item in author_view["requests"]:
        assert set(item) == {"id", "user", "status", "createdAt"}
        assert item["user"] == user_summary(item["user"]["id"])
        assert item["createdAt"].endswith("+09:00")

    requester_view = detail(client, post_id, D)
    assert requester_view["requests"] == []
    assert requester_view["isMine"] is False
    assert requester_view["myRequestStatus"] == "PENDING"
    assert requester_view["myRequest"]["id"] == req_d
    assert set(requester_view["myRequest"]) == {"id", "status", "createdAt"}

    outsider_view = detail(client, post_id, OUTSIDER)
    assert outsider_view["requests"] == []
    assert (outsider_view["myRequest"], outsider_view["myRequestStatus"]) == (None, None)
    assert outsider_view["isMine"] is False
    assert [m["isMe"] for m in outsider_view["members"]] == [False, False]
    assert seats(outsider_view) == seats(author_view) == [("1A", AUTHOR), ("1B", B)]


def test_author_requests_are_ordered_by_created_at_then_id(
    client: TestClient, fake: FakeSupabase
) -> None:
    post_id = seed_post(fake, author=AUTHOR, meet_at=hours_from_now(10), capacity=4)
    base = _now()
    late = fake.seed(
        "companion_requests",
        post_id=post_id,
        user_id=B,
        created_at=iso(base + timedelta(minutes=2)),
    )
    early_1 = fake.seed(
        "companion_requests",
        post_id=post_id,
        user_id=C,
        created_at=iso(base + timedelta(minutes=1)),
    )
    early_2 = fake.seed(
        "companion_requests",
        post_id=post_id,
        user_id=D,
        created_at=iso(base + timedelta(minutes=1)),
    )

    body = detail(client, post_id, AUTHOR)

    assert [r["id"] for r in body["requests"]] == [early_1["id"], early_2["id"], late["id"]]


# --------------------------------------------------------------------------
# Review follow-ups: false positives, races, stale tokens, strict inputs
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "intro",
    [
        "2026-11-28 18:00 신촌역 3번출구",
        "2026.11.27 18시 정문",
        "11/28 18:30 2번 출구에서 만나요",
    ],
)
def test_create_allows_dates_and_times_in_intro(client: TestClient, intro: str) -> None:
    assert create_ok(client, intro=intro)["intro"] == intro


def _decide_concurrently(fake: FakeSupabase, monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    """Make the request change to `status` just before the service's own write lands."""
    original = fake.run

    def run(table: str, op: str, payload: Any, query: _Query) -> _Result:
        if table == "companion_requests" and op in ("update", "delete"):
            for row in fake.tables[table]:
                row["status"] = status
        return original(table, op, payload, query)

    monkeypatch.setattr(fake, "run", run)


def test_reject_losing_a_race_to_accept_is_409(
    client: TestClient, fake: FakeSupabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    post_id = create_ok(client)["id"]
    request_id = request_ok(client, post_id, B)
    _decide_concurrently(fake, monkeypatch, "ACCEPTED")

    assert_error(reject(client, post_id, request_id), 409, "REQUEST_NOT_PENDING")
    assert fake.find("companion_requests", id=request_id)[0]["status"] == "ACCEPTED"


def test_cancel_losing_a_race_to_accept_is_409(
    client: TestClient, fake: FakeSupabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    post_id = create_ok(client)["id"]
    request_id = request_ok(client, post_id, B)
    _decide_concurrently(fake, monkeypatch, "ACCEPTED")

    assert_error(cancel(client, post_id, B), 409, "REQUEST_NOT_PENDING")
    assert fake.find("companion_requests", id=request_id)


def test_token_for_unknown_user_is_401_not_500(client: TestClient, fake: FakeSupabase) -> None:
    ghost = 999
    assert_error(create(client, user=ghost), 401, "UNAUTHORIZED")
    assert fake.tables["companion_posts"] == []

    post_id = create_ok(client)["id"]
    assert_error(request_join(client, post_id, ghost), 401, "UNAUTHORIZED")


@pytest.mark.parametrize(
    ("path", "field"),
    [
        ("/api/companions/abc", "postId"),
        ("/api/companions/0", "postId"),
        (f"/api/companions/{2**63}", "postId"),
        ("/api/events/abc/companions", "eventId"),
        ("/api/companions/1/requests/abc/accept", "requestId"),
    ],
)
def test_bad_path_ids_are_400_with_camel_case_field(
    client: TestClient, path: str, field: str
) -> None:
    method = client.post if path.endswith("/accept") else client.get
    assert_error(method(path, headers=auth(AUTHOR)), 400, "VALIDATION_ERROR", field)


@pytest.mark.parametrize("meet_at", ["2026-11-28", 1764320400, "tomorrow"])
def test_meet_at_must_be_an_iso_datetime_string(client: TestClient, meet_at: Any) -> None:
    assert_error(create(client, meetAt=meet_at), 400, "VALIDATION_ERROR", "meetAt")


def test_intro_rejects_unicode_line_separator(client: TestClient) -> None:
    assert_error(create(client, intro="첫 줄 둘째 줄"), 400, "VALIDATION_ERROR", "intro")


# --- D18: picture and bio of companions ----------------------------------------------------

USER_SUMMARY_KEYS = ["id", "nickname", "pictureUrl", "avatarEmoji", "bio"]
PICTURES = {AUTHOR: "https://profile.line-scdn.net/author", B: "https://profile.line-scdn.net/b"}
BIOS = {AUTHOR: "작성자 소개", B: "멤버 소개", C: "신청자 소개"}


def _give_profiles(fake: FakeSupabase) -> None:
    for row in fake.tables["users"]:
        if row["id"] in PICTURES:
            row["picture_url"] = PICTURES[row["id"]]
        if row["id"] in BIOS:
            row["bio"] = BIOS[row["id"]]


def _post_with_member_and_request(client: TestClient, fake: FakeSupabase) -> int:
    post_id = create_ok(client, capacity=4)["id"]
    accept(client, post_id, request_ok(client, post_id, B))
    request_ok(client, post_id, C)
    _give_profiles(fake)
    return post_id


def test_detail_carries_picture_and_bio_of_author_members_and_requests(
    client: TestClient, fake: FakeSupabase
) -> None:
    post_id = _post_with_member_and_request(client, fake)

    body = detail(client, post_id, AUTHOR)

    assert list(body["author"]) == USER_SUMMARY_KEYS
    assert body["author"] == user_summary(AUTHOR, pictureUrl=PICTURES[AUTHOR], bio=BIOS[AUTHOR])
    assert [list(seat["user"]) for seat in body["members"]] == [USER_SUMMARY_KEYS] * 2
    assert [seat["user"] for seat in body["members"]] == [
        user_summary(AUTHOR, pictureUrl=PICTURES[AUTHOR], bio=BIOS[AUTHOR]),
        user_summary(B, pictureUrl=PICTURES[B], bio=BIOS[B]),
    ]
    (request,) = body["requests"]
    assert list(request["user"]) == USER_SUMMARY_KEYS
    assert request["user"] == user_summary(C, bio=BIOS[C])


def test_detail_needs_a_sign_in_so_a_bio_is_never_public(
    client: TestClient, fake: FakeSupabase
) -> None:
    post_id = _post_with_member_and_request(client, fake)

    response = client.get(f"/api/companions/{post_id}")

    assert_error(response, 401, "UNAUTHORIZED")
    assert BIOS[AUTHOR] not in response.text


@pytest.mark.parametrize("user", [None, AUTHOR, D])
def test_list_carries_the_picture_but_never_a_bio(
    client: TestClient, fake: FakeSupabase, user: int | None
) -> None:
    _post_with_member_and_request(client, fake)
    for row in fake.tables["users"]:
        if row["id"] == D:
            row["provider"] = "demo"  # a guest is signed in like anyone else

    response = list_posts(client, user=user)

    assert response.status_code == 200, response.text
    (item,) = response.json()["items"]
    assert list(item["author"]) == USER_SUMMARY_KEYS
    # The picture is only for signed-in viewers (owner's decision, 11/29 16:23).
    picture = PICTURES[AUTHOR] if user is not None else None
    assert item["author"] == user_summary(AUTHOR, pictureUrl=picture)
    if user is None:
        assert PICTURES[AUTHOR] not in response.text
    assert not any(bio in response.text for bio in BIOS.values())


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_picture_and_bio_are_null(client: TestClient, fake: FakeSupabase, blank: str) -> None:
    post_id = create_ok(client)["id"]
    for row in fake.tables["users"]:
        row["picture_url"] = blank
        row["bio"] = blank

    body = detail(client, post_id, AUTHOR)

    assert body["author"] == user_summary(AUTHOR)
    assert body["members"][0]["user"] == user_summary(AUTHOR)
    (item,) = list_posts(client).json()["items"]
    assert item["author"] == user_summary(AUTHOR)


def test_emoji_avatar_is_carried_wherever_the_picture_is(
    client: TestClient, fake: FakeSupabase
) -> None:
    post_id = _post_with_member_and_request(client, fake)
    emoji = {AUTHOR: "🦊", B: "👍🏽", C: "🇰🇷"}
    for row in fake.tables["users"]:
        row["avatar_emoji"] = emoji.get(row["id"], "  ")

    body = detail(client, post_id, AUTHOR)

    # Both are answered: the client shows the emoji instead of the picture.
    assert body["author"] == user_summary(
        AUTHOR, pictureUrl=PICTURES[AUTHOR], avatarEmoji="🦊", bio=BIOS[AUTHOR]
    )
    assert [seat["user"]["avatarEmoji"] for seat in body["members"]] == ["🦊", "👍🏽"]
    assert body["requests"][0]["user"]["avatarEmoji"] == "🇰🇷"
    (item,) = list_posts(client, user=D).json()["items"]
    assert item["author"] == user_summary(AUTHOR, pictureUrl=PICTURES[AUTHOR], avatarEmoji="🦊")
    # Without a sign-in the picture is withheld; the emoji, which the user chose, is not.
    (item,) = list_posts(client).json()["items"]
    assert item["author"] == user_summary(AUTHOR, avatarEmoji="🦊")


def test_blank_emoji_avatar_is_null(client: TestClient, fake: FakeSupabase) -> None:
    post_id = create_ok(client)["id"]
    for row in fake.tables["users"]:
        row["avatar_emoji"] = "  "

    assert detail(client, post_id, AUTHOR)["author"] == user_summary(AUTHOR)
