"""D8b companion chat contract tests: `/api/companions/{postId}/messages`.

Supabase is replaced by a small in-memory fake that allows only the calls the chat needs
(`select("*")` with `eq`/`in_`/`gt`/`order`/`limit`, and `insert`). Membership comes from
`companion_members`, which `accept_companion_request` fills; tests flip that data directly.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.api.routes import companion_chat
from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.supabase import get_supabase
from app.main import create_app

AUTHOR, MEMBER, PENDING, REJECTED, CANCELLED, STRANGER = 1, 2, 3, 4, 5, 6
POST = 10
EMPTY_POST = 11  # nobody accepted yet
UNKNOWN_POST = 999
CHAT_PATH = "/companions/{postId}/messages"


class _Result:
    def __init__(self, data: Any) -> None:
        self.data = data


class _Query:
    def __init__(self, db: "FakeSupabase", table: str) -> None:
        self._db, self._table = db, table
        self._op: str | None = None
        self._row: dict[str, Any] | None = None
        self._filters: list[tuple[str, str, Any]] = []
        self._order: str | None = None
        self._limit: int | None = None

    def select(self, *columns: str) -> "_Query":
        assert columns in ((), ("*",))
        self._op = "select"
        return self

    def insert(self, row: dict[str, Any]) -> "_Query":
        self._op, self._row = "insert", dict(row)
        return self

    def eq(self, column: str, value: Any) -> "_Query":
        self._filters.append(("eq", column, value))
        return self

    def in_(self, column: str, values: list[Any]) -> "_Query":
        self._filters.append(("in", column, values))
        return self

    def gt(self, column: str, value: Any) -> "_Query":
        self._filters.append(("gt", column, value))
        return self

    def order(self, column: str, *, desc: bool = False) -> "_Query":
        assert not desc
        self._order = column
        return self

    def limit(self, count: int) -> "_Query":
        self._limit = count
        return self

    def _match(self, row: dict[str, Any]) -> bool:
        for op, column, value in self._filters:
            if op == "eq" and row[column] != value:
                return False
            if op == "in" and row[column] not in value:
                return False
            if op == "gt" and not row[column] > value:
                return False
        return True

    def execute(self) -> _Result:
        rows = self._db.tables[self._table]
        if self._op == "insert":
            assert self._table == "chat_messages", f"unexpected insert into {self._table}"
            row = {
                "id": self._db.next_id(),
                "created_at": datetime.now(UTC).isoformat(),
                **self._row,
            }
            rows.append(row)
            return _Result([dict(row)])
        found = [dict(row) for row in rows if self._match(row)]
        if self._order:
            found.sort(key=lambda row: row[self._order])
        if self._limit is not None:
            found = found[: self._limit]
        return _Result(found)


class FakeSupabase:
    def __init__(self) -> None:
        self._id = 100
        now = datetime.now(UTC)
        self.tables: dict[str, list[dict[str, Any]]] = {
            "users": [{"id": uid, "display_name": f"user{uid}"} for uid in range(1, 7)],
            "companion_posts": [
                {"id": POST, "author_id": AUTHOR, "event_id": 1, "capacity": 4},
                {"id": EMPTY_POST, "author_id": AUTHOR, "event_id": 1, "capacity": 4},
            ],
            "companion_members": [
                {"post_id": POST, "user_id": AUTHOR, "seat": "1A"},
                {"post_id": POST, "user_id": MEMBER, "seat": "1B"},
                {"post_id": EMPTY_POST, "user_id": AUTHOR, "seat": "1A"},
            ],
            # A cancelled request is deleted, so CANCELLED has no row at all.
            "companion_requests": [
                {"id": 1, "post_id": POST, "user_id": MEMBER, "status": "ACCEPTED"},
                {"id": 2, "post_id": POST, "user_id": PENDING, "status": "PENDING"},
                {"id": 3, "post_id": POST, "user_id": REJECTED, "status": "REJECTED"},
                {"id": 4, "post_id": EMPTY_POST, "user_id": PENDING, "status": "PENDING"},
            ],
            "chat_messages": [],
        }
        self._now = now

    def next_id(self) -> int:
        self._id += 1
        return self._id

    def table(self, name: str) -> _Query:
        assert name in self.tables, f"unexpected table {name}"
        return _Query(self, name)

    def rpc(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("the chat calls no RPC")

    def accept(self, post_id: int, user_id: int, seat: str) -> None:
        """What `accept_companion_request` leaves behind."""
        self.tables["companion_members"].append(
            {"post_id": post_id, "user_id": user_id, "seat": seat}
        )
        for row in self.tables["companion_requests"]:
            if row["post_id"] == post_id and row["user_id"] == user_id:
                row["status"] = "ACCEPTED"

    def seed_messages(self, post_id: int, count: int, sender_id: int = AUTHOR) -> list[int]:
        ids = []
        for n in range(count):
            row_id = self.next_id()
            created = self._now + timedelta(seconds=n)
            self.tables["chat_messages"].append(
                {
                    "id": row_id,
                    "post_id": post_id,
                    "sender_id": sender_id,
                    "content": f"m{n}",
                    "created_at": created.isoformat(),
                }
            )
            ids.append(row_id)
        return ids


@pytest.fixture(autouse=True)
def _jwt_secret(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JWT_SECRET_KEY", "test-only-secret-not-real-0123456789abcdef")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def fake() -> FakeSupabase:
    return FakeSupabase()


def _api_routes(routes: list[Any]) -> Iterator[APIRoute]:
    """Every APIRoute, also inside routers that newer FastAPI keeps as `_IncludedRouter`."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _api_routes(inner.routes)


def _build_app():
    """The real app; the chat router is included here only if `router.py` does not mount it."""
    app = create_app()
    prefix = get_settings().api_prefix
    if f"{prefix}{CHAT_PATH}" not in app.openapi()["paths"]:
        app.include_router(companion_chat.router, prefix=prefix)
        app.openapi_schema = None
    return app


@pytest.fixture
def app():
    return _build_app()


@pytest.fixture
def client(app, fake: FakeSupabase):
    app.dependency_overrides[get_supabase] = lambda: fake
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def auth(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)[0]}"}


def url(post_id: int = POST) -> str:
    return f"/api/companions/{post_id}/messages"


def send(client: TestClient, user_id: int, content: Any, post_id: int = POST):
    return client.post(url(post_id), json={"content": content}, headers=auth(user_id))


def code_of(response) -> str:
    return response.json()["code"]


# --- Members read and write ---------------------------------------------------------------


@pytest.mark.parametrize("user_id", [AUTHOR, MEMBER])
def test_member_can_post_and_read(client: TestClient, user_id: int) -> None:
    response = send(client, user_id, "  hello  ")
    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"id", "postId", "sender", "content", "createdAt", "isMine"}
    assert body["postId"] == POST
    assert body["content"] == "hello"
    assert body["sender"] == {
        "id": user_id,
        "nickname": f"user{user_id}",
        "pictureUrl": None,
        "avatarEmoji": None,
        "bio": None,
    }
    assert body["isMine"] is True
    assert body["createdAt"].endswith("+09:00")

    listing = client.get(url(), headers=auth(user_id))
    assert listing.status_code == 200
    assert listing.json() == {"items": [body], "hasMore": False}


def test_is_mine_is_per_viewer(client: TestClient) -> None:
    sent = send(client, MEMBER, "hi").json()
    items = client.get(url(), headers=auth(AUTHOR)).json()["items"]
    assert [item["id"] for item in items] == [sent["id"]]
    assert items[0]["isMine"] is False
    assert items[0]["sender"]["id"] == MEMBER


def test_after_id_polls_only_newer_messages_ascending(
    client: TestClient, fake: FakeSupabase
) -> None:
    ids = fake.seed_messages(POST, 3)
    first = client.get(url(), headers=auth(MEMBER)).json()
    assert [item["id"] for item in first["items"]] == ids

    new = send(client, AUTHOR, "new one").json()
    polled = client.get(url(), params={"afterId": ids[-1]}, headers=auth(MEMBER)).json()
    assert [item["id"] for item in polled["items"]] == [new["id"]]
    assert polled["hasMore"] is False

    empty = client.get(url(), params={"afterId": new["id"]}, headers=auth(MEMBER)).json()
    assert empty == {"items": [], "hasMore": False}


def test_has_more_and_size(client: TestClient, fake: FakeSupabase) -> None:
    ids = fake.seed_messages(POST, 5)
    page = client.get(url(), params={"size": 2}, headers=auth(AUTHOR)).json()
    assert [item["id"] for item in page["items"]] == ids[:2]
    assert page["hasMore"] is True

    rest = client.get(url(), params={"size": 3, "afterId": ids[1]}, headers=auth(AUTHOR)).json()
    assert [item["id"] for item in rest["items"]] == ids[2:]
    assert rest["hasMore"] is False


def test_default_size_is_50(client: TestClient, fake: FakeSupabase) -> None:
    fake.seed_messages(POST, 51)
    page = client.get(url(), headers=auth(AUTHOR)).json()
    assert len(page["items"]) == 50
    assert page["hasMore"] is True


def test_messages_of_other_posts_are_not_listed(client: TestClient, fake: FakeSupabase) -> None:
    fake.seed_messages(EMPTY_POST, 2)
    assert client.get(url(), headers=auth(AUTHOR)).json()["items"] == []


# --- Errors -------------------------------------------------------------------------------


def test_not_signed_in_is_401(client: TestClient) -> None:
    assert client.get(url()).status_code == 401
    response = client.post(url(), json={"content": "hi"})
    assert response.status_code == 401
    assert code_of(response) == "UNAUTHORIZED"
    bad = client.get(url(), headers={"Authorization": "Bearer not-a-jwt"})
    assert bad.status_code == 401


def test_unknown_post_is_404_like_post_detail(client: TestClient) -> None:
    for response in (
        client.get(url(UNKNOWN_POST), headers=auth(AUTHOR)),
        send(client, AUTHOR, "hi", post_id=UNKNOWN_POST),
    ):
        assert response.status_code == 404
        assert code_of(response) == "COMPANION_NOT_FOUND"


@pytest.mark.parametrize("user_id", [STRANGER, PENDING, REJECTED, CANCELLED])
def test_non_member_is_403(client: TestClient, user_id: int) -> None:
    for response in (client.get(url(), headers=auth(user_id)), send(client, user_id, "hi")):
        assert response.status_code == 403
        assert code_of(response) == "CHAT_NOT_MEMBER"


def test_pending_requester_can_read_after_being_accepted(
    client: TestClient, fake: FakeSupabase
) -> None:
    send(client, AUTHOR, "welcome")
    assert client.get(url(), headers=auth(PENDING)).status_code == 403

    fake.accept(POST, PENDING, "1C")

    response = client.get(url(), headers=auth(PENDING))
    assert response.status_code == 200
    assert [item["content"] for item in response.json()["items"]] == ["welcome"]
    assert send(client, PENDING, "thanks").status_code == 201


def test_author_gets_409_until_first_accept(client: TestClient, fake: FakeSupabase) -> None:
    for response in (
        client.get(url(EMPTY_POST), headers=auth(AUTHOR)),
        send(client, AUTHOR, "anyone?", post_id=EMPTY_POST),
    ):
        assert response.status_code == 409
        assert code_of(response) == "CHAT_NOT_OPEN"
    # A pending requester on that post is still not a member.
    assert code_of(client.get(url(EMPTY_POST), headers=auth(PENDING))) == "CHAT_NOT_MEMBER"

    fake.accept(EMPTY_POST, PENDING, "1B")
    assert client.get(url(EMPTY_POST), headers=auth(AUTHOR)).status_code == 200
    assert send(client, AUTHOR, "hello", post_id=EMPTY_POST).status_code == 201


@pytest.mark.parametrize("content", ["", "   \n\t ", "a" * 501, None, 123])
def test_bad_body_is_400(client: TestClient, fake: FakeSupabase, content: Any) -> None:
    response = send(client, MEMBER, content)
    assert response.status_code == 400
    assert code_of(response) == "VALIDATION_ERROR"
    assert response.json()["field"] == "content"
    assert fake.tables["chat_messages"] == []


def test_missing_body_is_400(client: TestClient) -> None:
    response = client.post(url(), headers=auth(MEMBER))
    assert response.status_code == 400
    assert code_of(response) == "VALIDATION_ERROR"


def test_500_chars_after_trim_is_accepted(client: TestClient) -> None:
    response = send(client, MEMBER, "  " + "가" * 500 + "  ")
    assert response.status_code == 201
    assert response.json()["content"] == "가" * 500


@pytest.mark.parametrize("params", [{"afterId": -1}, {"size": 0}, {"size": 101}, {"afterId": "x"}])
def test_bad_query_is_400(client: TestClient, params: dict[str, Any]) -> None:
    response = client.get(url(), params=params, headers=auth(AUTHOR))
    assert response.status_code == 400
    assert code_of(response) == "VALIDATION_ERROR"


def test_route_is_mounted_once(app) -> None:
    methods = sorted(
        method
        for route in _api_routes(app.routes)
        if route.path.endswith(CHAT_PATH)
        for method in route.methods
    )
    assert methods == ["GET", "POST"]
    operations = app.openapi()["paths"]["/api/companions/{postId}/messages"]
    assert sorted(operations) == ["get", "post"]


# --- D18: the sender's picture; never a bio ------------------------------------------------


def test_sender_carries_the_picture_but_never_the_bio(
    client: TestClient, fake: FakeSupabase
) -> None:
    for row in fake.tables["users"]:
        if row["id"] == MEMBER:
            row.update(picture_url="https://profile.line-scdn.net/member", bio="멤버 소개")
        if row["id"] == AUTHOR:
            row.update(picture_url="  ", bio="")
    expected = {
        "id": MEMBER,
        "nickname": f"user{MEMBER}",
        "pictureUrl": "https://profile.line-scdn.net/member",
        "avatarEmoji": None,
        "bio": None,
    }

    sent = send(client, MEMBER, "hello")
    assert sent.status_code == 201, sent.text
    assert list(sent.json()["sender"]) == ["id", "nickname", "pictureUrl", "avatarEmoji", "bio"]
    assert sent.json()["sender"] == expected
    assert send(client, AUTHOR, "hi").json()["sender"]["pictureUrl"] is None

    listing = client.get(url(), headers=auth(AUTHOR))
    assert listing.json()["items"][0]["sender"] == expected
    assert "멤버 소개" not in listing.text


def test_sender_carries_the_emoji_avatar(client: TestClient, fake: FakeSupabase) -> None:
    for row in fake.tables["users"]:
        if row["id"] == MEMBER:
            row["avatar_emoji"] = "🦊"

    assert send(client, MEMBER, "hello").json()["sender"]["avatarEmoji"] == "🦊"
    assert send(client, AUTHOR, "hi").json()["sender"]["avatarEmoji"] is None
