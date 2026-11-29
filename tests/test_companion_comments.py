"""D8a companion comments: `GET/POST /api/companions/{postId}/comments`, `DELETE .../{commentId}`;
D17 `PATCH .../{commentId}`.

Supabase is replaced by a small in-memory fake that allows only the call surface the
service uses (`table().select("*")/eq/in_/insert/update/delete/execute`). It mirrors the
`companion_comments` table of migration 0007: BIGSERIAL id, `now()` default for
`created_at`, and the foreign keys to `companion_posts` and `users`.
"""

import itertools
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.api.routes import companion_comments
from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.supabase import get_supabase
from app.main import create_app
from app.services import companion_comments as comment_service

MIGRATION = (
    Path(__file__).resolve().parents[1] / "supabase" / "migrations" / "0007_companion_comments.sql"
)

AUTHOR, OTHER, THIRD = 1, 2, 3
POST, OTHER_POST, MISSING_POST = 10, 11, 999
COMMENTS_PATH = "/companions/{postId}/comments"


# --------------------------------------------------------------------------
# In-memory Supabase fake
# --------------------------------------------------------------------------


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
        assert self._op is None, f"one operation per query, got {op} after {self._op}"
        self._op, self._payload = op, payload
        return self

    def select(self, *columns: str) -> "_Query":
        assert columns in ((), ("*",)), "select('*') only"
        return self._start("select")

    def insert(self, row: dict[str, Any]) -> "_Query":
        return self._start("insert", dict(row))

    def update(self, values: dict[str, Any]) -> "_Query":
        return self._start("update", dict(values))

    def delete(self) -> "_Query":
        return self._start("delete")

    def eq(self, column: str, value: Any) -> "_Query":
        assert self._op in ("select", "update", "delete")
        self._filters.append((column, {str(value)}))
        return self

    def in_(self, column: str, values: list[Any]) -> "_Query":
        assert self._op == "select"
        self._filters.append((column, {str(value) for value in values}))
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        return all(str(row.get(column)) in allowed for column, allowed in self._filters)

    def execute(self) -> _Result:
        rows = self._db.tables[self._table]
        if self._op == "select":
            return _Result([dict(row) for row in rows if self._matches(row)])
        if self._op == "delete":
            assert self._filters, "delete without a filter"
            gone = [row for row in rows if self._matches(row)]
            self._db.tables[self._table] = [row for row in rows if not self._matches(row)]
            return _Result(gone)
        if self._op == "update":
            self._db.update_filters.append(sorted(column for column, _ in self._filters))
            self._db.update_bodies.append(dict(self._payload or {}))
            changed = []
            for row in rows:
                if self._matches(row):
                    row.update(self._payload or {})
                    changed.append(dict(row))
            return _Result(changed)
        assert self._op == "insert"
        return _Result([self._db.insert(self._table, self._payload or {})])


class FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "users": [],
            "companion_posts": [],
            "companion_comments": [],
        }
        self._ids = itertools.count(100)
        # The filter columns of each update, to check it is narrowed by id and post_id.
        self.update_filters: list[list[str]] = []
        self.update_bodies: list[dict[str, Any]] = []
        self._clock = datetime(2026, 11, 28, 3, 0, tzinfo=UTC)

    def table(self, name: str) -> _Query:
        assert name in self.tables, f"unexpected table {name}"
        return _Query(self, name)

    def _exists(self, table: str, row_id: Any) -> bool:
        return any(row["id"] == row_id for row in self.tables[table])

    def insert(self, table: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert table == "companion_comments", f"unexpected insert into {table}"
        for column, parent in (("post_id", "companion_posts"), ("author_id", "users")):
            if not self._exists(parent, payload.get(column)):
                raise APIError({"message": "fk", "code": "23503", "hint": None, "details": None})
        assert 0 < len(payload["content"].strip()) <= 200
        self._clock += timedelta(minutes=1)
        row = {"id": next(self._ids), "created_at": self._clock.isoformat(), **payload}
        self.tables[table].append(row)
        return dict(row)


def make_fake() -> FakeSupabase:
    fake = FakeSupabase()
    for user_id, name in ((AUTHOR, "Author"), (OTHER, "Other"), (THIRD, "Third")):
        fake.tables["users"].append({"id": user_id, "display_name": name})
    for post_id in (POST, OTHER_POST):
        fake.tables["companion_posts"].append({"id": post_id, "author_id": AUTHOR})
    return fake


# --------------------------------------------------------------------------
# Fixtures and helpers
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
    prefix = get_settings().api_prefix
    # Included routers stay nested in `app.routes`, so ask the OpenAPI document instead.
    if f"{prefix}{COMMENTS_PATH}" not in app.openapi()["paths"]:
        app.include_router(companion_comments.router, prefix=prefix)
        app.openapi_schema = None
    app.dependency_overrides[get_supabase] = lambda: fake
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def auth(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(user_id)[0]}"}


def url(post_id: int, comment_id: int | None = None) -> str:
    base = f"/api/companions/{post_id}/comments"
    return base if comment_id is None else f"{base}/{comment_id}"


def assert_error(response, status: int, code: str, field: str | None = None) -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    assert body.get("field") == field, body
    return body


OTHER_SUMMARY = {
    "id": OTHER,
    "nickname": "Other",
    "pictureUrl": None,
    "avatarEmoji": None,
    "bio": None,
}


def post_comment(client: TestClient, content: str, user: int = OTHER, post_id: int = POST):
    return client.post(url(post_id), json={"content": content}, headers=auth(user))


def post_ok(client: TestClient, content: str, user: int = OTHER, post_id: int = POST) -> dict:
    response = post_comment(client, content, user, post_id)
    assert response.status_code == 201, response.text
    return response.json()


# --------------------------------------------------------------------------
# Migration
# --------------------------------------------------------------------------


def test_migration_adds_one_idempotent_table_with_rls() -> None:
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS companion_comments" in sql
    assert "REFERENCES companion_posts(id) ON DELETE CASCADE" in sql
    assert "REFERENCES users(id) ON DELETE CASCADE" in sql
    assert "VARCHAR(200) NOT NULL" in sql
    assert "CHECK (length(btrim(content)) > 0)" in sql
    assert "CREATE INDEX IF NOT EXISTS" in sql and "(post_id, created_at)" in sql
    assert "ALTER TABLE companion_comments ENABLE ROW LEVEL SECURITY" in sql
    statements = [part for part in sql.split(";") if part.strip()]
    touched = [s for s in statements if "companion_comments" not in s]
    assert all(s.strip().startswith("--") for s in touched), touched


# --------------------------------------------------------------------------
# GET
# --------------------------------------------------------------------------


def test_list_is_public_oldest_first_and_not_mine_without_token(client: TestClient) -> None:
    first = post_ok(client, "first", user=OTHER)
    second = post_ok(client, "second", user=AUTHOR)

    response = client.get(url(POST))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["page"] == 1 and body["size"] == 20 and body["total"] == 2
    assert [item["id"] for item in body["items"]] == [first["id"], second["id"]]
    assert all(item["isMine"] is False for item in body["items"])
    item = body["items"][0]
    assert set(item) == {"id", "postId", "author", "content", "createdAt", "isMine"}
    assert item["author"] == OTHER_SUMMARY
    assert item["postId"] == POST
    assert item["createdAt"].endswith("+09:00")


def test_list_marks_own_comments(client: TestClient) -> None:
    post_ok(client, "mine", user=OTHER)
    post_ok(client, "theirs", user=THIRD)
    body = client.get(url(POST), headers=auth(OTHER)).json()
    assert [(item["content"], item["isMine"]) for item in body["items"]] == [
        ("mine", True),
        ("theirs", False),
    ]


def test_list_paginates_and_only_shows_this_post(client: TestClient) -> None:
    ids = [post_ok(client, f"c{i}")["id"] for i in range(5)]
    post_ok(client, "elsewhere", post_id=OTHER_POST)

    body = client.get(url(POST), params={"page": 2, "size": 2}).json()
    assert body["page"] == 2 and body["size"] == 2 and body["total"] == 5
    assert [item["id"] for item in body["items"]] == ids[2:4]

    last = client.get(url(POST), params={"page": 3, "size": 2}).json()
    assert [item["id"] for item in last["items"]] == ids[4:]


@pytest.mark.parametrize("params", [{"page": 0}, {"size": 0}, {"size": 51}])
def test_list_rejects_bad_query(client: TestClient, params: dict[str, int]) -> None:
    response = client.get(url(POST), params=params)
    assert_error(response, 400, "VALIDATION_ERROR", next(iter(params)))


def test_list_unknown_post_is_404(client: TestClient) -> None:
    assert_error(client.get(url(MISSING_POST)), 404, "COMPANION_NOT_FOUND")


def test_list_with_invalid_token_is_401(client: TestClient) -> None:
    response = client.get(url(POST), headers={"Authorization": "Bearer not-a-token"})
    assert_error(response, 401, "UNAUTHORIZED")


# --------------------------------------------------------------------------
# POST
# --------------------------------------------------------------------------


def test_create_returns_201_with_trimmed_content(client: TestClient, fake: FakeSupabase) -> None:
    response = post_comment(client, "  안녕하세요, 같이 가요!  ", user=OTHER)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["content"] == "안녕하세요, 같이 가요!"
    assert body["postId"] == POST
    assert body["author"] == OTHER_SUMMARY
    assert body["isMine"] is True
    assert body["createdAt"].endswith("+09:00")
    assert fake.tables["companion_comments"][0]["content"] == "안녕하세요, 같이 가요!"


def test_create_accepts_200_characters(client: TestClient) -> None:
    assert post_ok(client, "가" * 200)["content"] == "가" * 200


def test_create_requires_login(client: TestClient, fake: FakeSupabase) -> None:
    response = client.post(url(POST), json={"content": "hi"})
    assert_error(response, 401, "UNAUTHORIZED")
    assert fake.tables["companion_comments"] == []


@pytest.mark.parametrize("content", ["", "   ", "\n\t", "a" * 201])
def test_create_rejects_bad_content(client: TestClient, fake: FakeSupabase, content: str) -> None:
    assert_error(post_comment(client, content), 400, "VALIDATION_ERROR", "content")
    assert fake.tables["companion_comments"] == []


def test_create_rejects_missing_content(client: TestClient) -> None:
    response = client.post(url(POST), json={}, headers=auth(OTHER))
    assert_error(response, 400, "VALIDATION_ERROR", "content")


def test_create_unknown_post_is_404(client: TestClient, fake: FakeSupabase) -> None:
    assert_error(post_comment(client, "hi", post_id=MISSING_POST), 404, "COMPANION_NOT_FOUND")
    assert fake.tables["companion_comments"] == []


def test_create_by_deleted_user_is_401(client: TestClient) -> None:
    assert_error(post_comment(client, "hi", user=4242), 401, "UNAUTHORIZED")


# --------------------------------------------------------------------------
# DELETE
# --------------------------------------------------------------------------


def test_author_deletes_own_comment(client: TestClient, fake: FakeSupabase) -> None:
    comment = post_ok(client, "bye", user=OTHER)
    response = client.delete(url(POST, comment["id"]), headers=auth(OTHER))
    assert response.status_code == 204, response.text
    assert response.content == b""
    assert fake.tables["companion_comments"] == []
    assert client.get(url(POST)).json()["total"] == 0


def test_second_user_cannot_delete_someone_elses_comment(
    client: TestClient, fake: FakeSupabase
) -> None:
    comment = post_ok(client, "keep me", user=OTHER)
    # Not even the post's author may delete another user's comment.
    for user in (THIRD, AUTHOR):
        response = client.delete(url(POST, comment["id"]), headers=auth(user))
        assert_error(response, 403, "NOT_AUTHOR")
    assert len(fake.tables["companion_comments"]) == 1


def test_delete_requires_login(client: TestClient) -> None:
    comment = post_ok(client, "x")
    assert_error(client.delete(url(POST, comment["id"])), 401, "UNAUTHORIZED")


def test_delete_unknown_comment_is_404(client: TestClient) -> None:
    response = client.delete(url(POST, 123456), headers=auth(OTHER))
    assert_error(response, 404, "COMMENT_NOT_FOUND")


def test_delete_comment_of_another_post_is_404(client: TestClient, fake: FakeSupabase) -> None:
    comment = post_ok(client, "other post", post_id=OTHER_POST)
    response = client.delete(url(POST, comment["id"]), headers=auth(OTHER))
    assert_error(response, 404, "COMMENT_NOT_FOUND")
    assert len(fake.tables["companion_comments"]) == 1


def test_delete_on_unknown_post_is_404(client: TestClient) -> None:
    comment = post_ok(client, "x")
    response = client.delete(url(MISSING_POST, comment["id"]), headers=auth(OTHER))
    assert_error(response, 404, "COMPANION_NOT_FOUND")


def test_delete_rejects_bad_comment_id(client: TestClient) -> None:
    response = client.delete(url(POST, 0), headers=auth(OTHER))
    assert_error(response, 400, "VALIDATION_ERROR", "commentId")


# --------------------------------------------------------------------------
# PATCH (D17)
# --------------------------------------------------------------------------


def patch_comment(
    client: TestClient, comment_id: int, content: Any, user: int | None = OTHER, post_id: int = POST
):
    headers = auth(user) if user is not None else {}
    return client.patch(url(post_id, comment_id), json={"content": content}, headers=headers)


def test_author_edits_own_comment(client: TestClient, fake: FakeSupabase) -> None:
    comment = post_ok(client, "before", user=OTHER)
    response = patch_comment(client, comment["id"], "  after edit  ")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["content"] == "after edit"
    assert body["id"] == comment["id"]
    assert body["postId"] == POST
    assert body["author"] == OTHER_SUMMARY
    assert body["isMine"] is True
    assert body["createdAt"] == comment["createdAt"]
    assert set(body) == set(comment)
    stored = fake.tables["companion_comments"]
    assert len(stored) == 1 and stored[0]["content"] == "after edit"
    assert fake.update_filters == [["id", "post_id"]]
    assert fake.update_bodies == [{"content": "after edit"}]


def test_edited_text_shows_in_the_list_at_the_same_place(client: TestClient) -> None:
    first = post_ok(client, "first", user=OTHER)
    post_ok(client, "second", user=THIRD)
    assert patch_comment(client, first["id"], "first, edited").status_code == 200
    items = client.get(url(POST)).json()["items"]
    assert [item["content"] for item in items] == ["first, edited", "second"]
    assert items[0]["createdAt"] == first["createdAt"]


def test_edit_accepts_200_characters(client: TestClient) -> None:
    comment = post_ok(client, "x")
    assert patch_comment(client, comment["id"], "가" * 200).json()["content"] == "가" * 200


def test_second_user_cannot_edit_someone_elses_comment(
    client: TestClient, fake: FakeSupabase
) -> None:
    comment = post_ok(client, "keep me", user=OTHER)
    for user in (THIRD, AUTHOR):
        assert_error(patch_comment(client, comment["id"], "hijack", user=user), 403, "NOT_AUTHOR")
    assert fake.tables["companion_comments"][0]["content"] == "keep me"
    assert fake.update_filters == []


def test_edit_requires_login(client: TestClient, fake: FakeSupabase) -> None:
    comment = post_ok(client, "x")
    assert_error(patch_comment(client, comment["id"], "y", user=None), 401, "UNAUTHORIZED")
    assert fake.tables["companion_comments"][0]["content"] == "x"


def test_edit_unknown_comment_is_404(client: TestClient, fake: FakeSupabase) -> None:
    assert_error(patch_comment(client, 123456, "y"), 404, "COMMENT_NOT_FOUND")
    assert fake.update_filters == []


def test_edit_of_comment_deleted_after_the_check_is_404(
    client: TestClient, fake: FakeSupabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The update matches no row (deleted between the author check and the update).
    monkeypatch.setattr(comment_service, "_own_comment", lambda *args: None)
    assert_error(patch_comment(client, 123456, "y"), 404, "COMMENT_NOT_FOUND")
    assert fake.update_filters == [["id", "post_id"]]


def test_edit_comment_of_another_post_is_404(client: TestClient, fake: FakeSupabase) -> None:
    comment = post_ok(client, "other post", post_id=OTHER_POST)
    assert_error(patch_comment(client, comment["id"], "y"), 404, "COMMENT_NOT_FOUND")
    assert fake.tables["companion_comments"][0]["content"] == "other post"
    assert fake.update_filters == []


def test_edit_on_unknown_post_is_404(client: TestClient, fake: FakeSupabase) -> None:
    comment = post_ok(client, "x")
    response = patch_comment(client, comment["id"], "y", post_id=MISSING_POST)
    assert_error(response, 404, "COMPANION_NOT_FOUND")
    assert fake.update_filters == []


@pytest.mark.parametrize("content", ["", "   ", "\n\t", "a" * 201, None, 5])
def test_edit_rejects_bad_content(client: TestClient, fake: FakeSupabase, content: Any) -> None:
    comment = post_ok(client, "x")
    assert_error(patch_comment(client, comment["id"], content), 400, "VALIDATION_ERROR", "content")
    assert fake.tables["companion_comments"][0]["content"] == "x"
    assert fake.update_filters == []


def test_edit_rejects_missing_content(client: TestClient) -> None:
    comment = post_ok(client, "x")
    response = client.patch(url(POST, comment["id"]), json={}, headers=auth(OTHER))
    assert_error(response, 400, "VALIDATION_ERROR", "content")


def test_edit_rejects_bad_comment_id(client: TestClient) -> None:
    assert_error(patch_comment(client, 0, "y"), 400, "VALIDATION_ERROR", "commentId")


# --- D18: the author's picture; never a bio ------------------------------------------------


def _set_profile(fake: FakeSupabase, user_id: int, **columns: Any) -> None:
    for row in fake.tables["users"]:
        if row["id"] == user_id:
            row.update(columns)


def test_comment_author_carries_the_picture_but_never_the_bio(
    client: TestClient, fake: FakeSupabase
) -> None:
    _set_profile(fake, OTHER, picture_url="https://profile.line-scdn.net/other", bio="내 소개")
    expected = {**OTHER_SUMMARY, "pictureUrl": "https://profile.line-scdn.net/other"}

    created = post_comment(client, "hello")
    assert created.status_code == 201, created.text
    assert list(created.json()["author"]) == ["id", "nickname", "pictureUrl", "avatarEmoji", "bio"]
    assert created.json()["author"] == expected

    # The picture is only for signed-in viewers (owner's decision, 11/29 16:23).
    for headers, seen in (({}, {**expected, "pictureUrl": None}), (auth(OTHER), expected)):
        listing = client.get(url(POST), headers=headers)
        assert listing.json()["items"][0]["author"] == seen
        assert "내 소개" not in listing.text
    assert "profile.line-scdn.net" not in client.get(url(POST)).text

    edited = patch_comment(client, created.json()["id"], "edited")
    assert edited.json()["author"] == expected


@pytest.mark.parametrize("blank", ["", "  "])
def test_comment_author_blank_picture_is_null(
    client: TestClient, fake: FakeSupabase, blank: str
) -> None:
    _set_profile(fake, OTHER, picture_url=blank, bio=blank)
    assert post_ok(client, "hello")["author"] == OTHER_SUMMARY


def test_comment_author_carries_the_emoji_avatar(client: TestClient, fake: FakeSupabase) -> None:
    _set_profile(fake, OTHER, avatar_emoji="🦊")

    created = post_comment(client, "hello")

    assert created.json()["author"] == {**OTHER_SUMMARY, "avatarEmoji": "🦊"}
    assert client.get(url(POST)).json()["items"][0]["author"]["avatarEmoji"] == "🦊"


def test_comment_list_shows_the_picture_to_any_signed_in_viewer(
    client: TestClient, fake: FakeSupabase
) -> None:
    picture = "https://profile.line-scdn.net/other"
    _set_profile(fake, OTHER, picture_url=picture, avatar_emoji="🦊")
    assert post_comment(client, "hello").status_code == 201
    viewer = next(row for row in fake.tables["users"] if row["id"] != OTHER)
    viewer["provider"] = "demo"  # a guest is signed in like anyone else

    signed_in = client.get(url(POST), headers=auth(viewer["id"])).json()["items"][0]["author"]
    anonymous = client.get(url(POST)).json()["items"][0]["author"]

    assert (signed_in["pictureUrl"], signed_in["avatarEmoji"]) == (picture, "🦊")
    assert (anonymous["pictureUrl"], anonymous["avatarEmoji"]) == (None, "🦊")
