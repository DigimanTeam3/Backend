"""D13 event favorites: a heart on an event (docs/domains/D13-event-favorites.md).

`POST|DELETE /api/events/{eventId}/favorite`, `GET /api/me/favorites`, and the
`isFavorite` flag on `GET /api/events` and `GET /api/events/{eventId}`.

The database is the migration-backed fake of `tests/test_rpc_idempotency.py`: its
`favorites` table, primary key and defaults come from `0009_favorites.sql` itself.
No network is used.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.supabase import get_supabase
from app.main import create_app
from tests.test_rpc_idempotency import _FakeSupabase

JWT_SECRET = "test-only-jwt-secret-not-real-0123456789abcdef"
STATE_KEYS = {"eventId", "isFavorite"}


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_ANON_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JWT_SECRET_KEY", JWT_SECRET)
    monkeypatch.setenv("API_PREFIX", "/api")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _event(db: _FakeSupabase, event_id: int, *, ended: bool = False, **extra: Any) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    end = now - timedelta(days=1) if ended else now + timedelta(days=8)
    db.seed(
        "events",
        id=event_id,
        source="seed",
        external_id=f"d13-{event_id}",
        title=f"행사 {event_id}",
        title_ja=f"イベント{event_id}",
        category="festival",
        area="mapo-seodaemun",
        start_date=_iso(now - timedelta(days=3) + timedelta(hours=event_id)),
        end_date=_iso(end),
        venue_name="KOREC 신촌",
        address="서울 서대문구",
        description="데모 행사",
        lat=37.5582,
        lng=126.9370,
        is_free=True,
        **extra,
    )


@pytest.fixture
def db() -> _FakeSupabase:
    fake = _FakeSupabase()
    for name in ("A", "B", "Guest"):
        fake.seed("users", display_name=name, provider="demo")
    for event_id in range(1, 6):
        _event(fake, event_id)
    return fake


@pytest.fixture
def client(db: _FakeSupabase) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_supabase] = lambda: db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _auth(user_id: int) -> dict[str, str]:
    token, _ = create_access_token(user_id)
    return {"Authorization": f"Bearer {token}"}


def _expired(user_id: int) -> dict[str, str]:
    past = datetime.now(UTC) - timedelta(hours=1)
    token = jwt.encode(
        {"sub": str(user_id), "iat": past - timedelta(days=1), "exp": past},
        JWT_SECRET,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


USER_A, USER_B, GUEST = 1, 2, 3


def _favorite(db: _FakeSupabase, user_id: int, event_id: int, created_at: datetime) -> None:
    db.seed("favorites", user_id=user_id, event_id=event_id, created_at=_iso(created_at))


def _assert_error(response: Any, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["code"] == code, body
    assert set(body) <= {"code", "message", "field", "detail"}


def _favorite_reads(db: _FakeSupabase) -> list[dict[str, Any]]:
    return [read for read in db.reads if read["table"] == "favorites"]


# --------------------------------------------------------------------------
# POST /api/events/{eventId}/favorite
# --------------------------------------------------------------------------


def test_post_favorite_returns_state_and_stores_one_row(
    client: TestClient, db: _FakeSupabase
) -> None:
    response = client.post("/api/events/2/favorite", headers=_auth(USER_A))
    assert response.status_code == 200, response.text
    assert response.json() == {"eventId": 2, "isFavorite": True}
    assert [(r["user_id"], r["event_id"]) for r in db.rows("favorites")] == [(USER_A, 2)]


def test_post_favorite_twice_keeps_one_row_and_the_first_time(
    client: TestClient, db: _FakeSupabase
) -> None:
    first_time = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)
    _favorite(db, USER_A, 2, first_time)
    for _ in range(2):
        response = client.post("/api/events/2/favorite", headers=_auth(USER_A))
        assert response.status_code == 200, response.text
        assert response.json() == {"eventId": 2, "isFavorite": True}
    rows = db.rows("favorites", user_id=USER_A, event_id=2)
    assert len(rows) == 1
    assert datetime.fromisoformat(rows[0]["created_at"]) == first_time


def test_post_favorite_does_not_overwrite_and_ignores_duplicates(
    client: TestClient, db: _FakeSupabase
) -> None:
    client.post("/api/events/2/favorite", headers=_auth(USER_A))
    writes = [w for w in db.writes if w["table"] == "favorites"]
    assert [w["op"] for w in writes] == ["upsert"]
    assert writes[0]["payload"] == {"user_id": USER_A, "event_id": 2}


def test_post_favorite_double_tap_race_is_not_a_500(
    client: TestClient, db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other tap's row landed between our check and our write: a 23505 is still a heart."""
    original = db._execute

    def racing(query: Any) -> Any:
        if query._table == "favorites" and query._verb == "upsert":
            db.seed("favorites", user_id=USER_A, event_id=3)
            raise APIError({"code": "23505", "message": "duplicate key value"})
        return original(query)

    monkeypatch.setattr(db, "_execute", racing)
    response = client.post("/api/events/3/favorite", headers=_auth(USER_A))
    assert response.status_code == 200, response.text
    assert response.json() == {"eventId": 3, "isFavorite": True}


def test_post_favorite_other_database_errors_are_not_hidden(
    client: TestClient, db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = db._execute

    def failing(query: Any) -> Any:
        if query._table == "favorites" and query._verb == "upsert":
            raise APIError({"code": "57014", "message": "canceling statement"})
        return original(query)

    monkeypatch.setattr(db, "_execute", failing)
    safe = TestClient(client.app, raise_server_exceptions=False)
    assert safe.post("/api/events/3/favorite", headers=_auth(USER_A)).status_code >= 500


@pytest.mark.parametrize("method", ["post", "delete"])
def test_favorite_write_without_token_is_401(client: TestClient, method: str) -> None:
    _assert_error(getattr(client, method)("/api/events/2/favorite"), 401, "UNAUTHORIZED")


@pytest.mark.parametrize("method", ["post", "delete"])
@pytest.mark.parametrize("headers", ["expired", "malformed"])
def test_favorite_write_with_bad_token_is_401(
    client: TestClient, method: str, headers: str
) -> None:
    sent = _expired(USER_A) if headers == "expired" else {"Authorization": "Bearer nope"}
    response = getattr(client, method)("/api/events/2/favorite", headers=sent)
    _assert_error(response, 401, "UNAUTHORIZED")


@pytest.mark.parametrize("method", ["post", "delete"])
@pytest.mark.parametrize("bad", ["abc", "0", "-1", "1.5", "99999999999999999999", "%201"])
def test_favorite_write_bad_id_is_answered_like_the_detail_route(
    client: TestClient, method: str, bad: str
) -> None:
    detail = client.get(f"/api/events/{bad}")
    response = getattr(client, method)(f"/api/events/{bad}/favorite", headers=_auth(USER_A))
    assert (response.status_code, response.json()["code"]) == (
        detail.status_code,
        detail.json()["code"],
    )


@pytest.mark.parametrize("method", ["post", "delete"])
def test_favorite_write_unknown_event_is_404(
    client: TestClient, db: _FakeSupabase, method: str
) -> None:
    response = getattr(client, method)("/api/events/999/favorite", headers=_auth(USER_A))
    _assert_error(response, 404, "EVENT_NOT_FOUND")
    assert client.get("/api/events/999").json()["code"] == "EVENT_NOT_FOUND"
    assert db.rows("favorites") == []


def test_guest_can_put_a_heart(client: TestClient) -> None:
    guest = client.post("/api/auth/demo-login").json()
    headers = {"Authorization": f"Bearer {guest['accessToken']}"}
    response = client.post("/api/events/4/favorite", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"eventId": 4, "isFavorite": True}
    listed = client.get("/api/me/favorites", headers=headers).json()
    assert [item["id"] for item in listed["items"]] == [4]


# --------------------------------------------------------------------------
# DELETE /api/events/{eventId}/favorite
# --------------------------------------------------------------------------


def test_delete_favorite_returns_state_and_removes_only_the_callers_row(
    client: TestClient, db: _FakeSupabase
) -> None:
    now = datetime.now(UTC)
    _favorite(db, USER_A, 2, now)
    _favorite(db, USER_B, 2, now)
    _favorite(db, USER_A, 3, now)
    response = client.delete("/api/events/2/favorite", headers=_auth(USER_A))
    assert response.status_code == 200, response.text
    assert response.json() == {"eventId": 2, "isFavorite": False}
    remaining = sorted((r["user_id"], r["event_id"]) for r in db.rows("favorites"))
    assert remaining == [(USER_A, 3), (USER_B, 2)]


def test_delete_favorite_without_a_heart_is_200(client: TestClient, db: _FakeSupabase) -> None:
    for _ in range(2):
        response = client.delete("/api/events/2/favorite", headers=_auth(USER_A))
        assert response.status_code == 200, response.text
        assert response.json() == {"eventId": 2, "isFavorite": False}
    assert db.rows("favorites") == []


def test_favorite_state_body_has_exactly_two_keys(client: TestClient) -> None:
    for method in ("post", "delete"):
        body = getattr(client, method)("/api/events/1/favorite", headers=_auth(USER_A)).json()
        assert set(body) == STATE_KEYS


# --------------------------------------------------------------------------
# GET /api/me/favorites
# --------------------------------------------------------------------------


def test_my_favorites_newest_first_then_larger_event_id(
    client: TestClient, db: _FakeSupabase
) -> None:
    base = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    _favorite(db, USER_A, 1, base)
    _favorite(db, USER_A, 2, base + timedelta(minutes=5))
    _favorite(db, USER_A, 3, base + timedelta(minutes=5))
    _favorite(db, USER_A, 4, base + timedelta(minutes=1))
    body = client.get("/api/me/favorites", headers=_auth(USER_A)).json()
    assert [item["id"] for item in body["items"]] == [3, 2, 4, 1]
    assert (body["page"], body["size"], body["total"]) == (1, 20, 4)
    assert all(item["isFavorite"] is True for item in body["items"])


def test_my_favorites_items_are_event_list_items(client: TestClient, db: _FakeSupabase) -> None:
    _favorite(db, USER_A, 2, datetime.now(UTC))
    mine = client.get("/api/me/favorites", headers=_auth(USER_A)).json()["items"][0]
    listed = client.get("/api/events", headers=_auth(USER_A)).json()["items"]
    same = next(item for item in listed if item["id"] == 2)
    assert set(mine) == set(same)
    assert mine == {**same, "distance": None}


def test_my_favorites_items_carry_the_organizer_last(client: TestClient, db: _FakeSupabase) -> None:
    _event(db, 7, organizer="마포구청", organizer_ja="麻浦区庁")
    _event(db, 8, organizer=" 기타 ", organizer_ja="その他")
    _event(db, 9, organizer="서울시")
    for index, event_id in enumerate((7, 8, 9)):
        _favorite(db, USER_A, event_id, datetime.now(UTC) - timedelta(minutes=index))
    items = client.get("/api/me/favorites", headers=_auth(USER_A)).json()["items"]
    assert [item["id"] for item in items] == [7, 8, 9]
    assert [(item["organizer"], item["organizerJa"]) for item in items] == [
        ("마포구청", "麻浦区庁"),
        (None, None),  # the placeholder is no organizer
        ("서울시", None),  # not translated
    ]
    for item in items:
        assert list(item)[-3:] == ["isFavorite", "organizer", "organizerJa"]


def test_my_favorites_paging(client: TestClient, db: _FakeSupabase) -> None:
    base = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    for event_id in range(1, 6):
        _favorite(db, USER_A, event_id, base + timedelta(minutes=event_id))
    page2 = client.get("/api/me/favorites?page=2&size=2", headers=_auth(USER_A)).json()
    assert [item["id"] for item in page2["items"]] == [3, 2]
    assert (page2["page"], page2["size"], page2["total"]) == (2, 2, 5)
    past = client.get("/api/me/favorites?page=9&size=2", headers=_auth(USER_A)).json()
    assert (past["items"], past["total"]) == ([], 5)


@pytest.mark.parametrize(
    "query",
    ["page=0", "size=0", "size=101", "page=abc", "size=1.5", "page=1000001"],
)
def test_my_favorites_paging_errors_match_my_participations(client: TestClient, query: str) -> None:
    ours = client.get(f"/api/me/favorites?{query}", headers=_auth(USER_A))
    theirs = client.get(f"/api/me/participations?{query}", headers=_auth(USER_A))
    assert ours.status_code == theirs.status_code == 400
    assert (ours.json()["code"], ours.json().get("field")) == (
        theirs.json()["code"],
        theirs.json().get("field"),
    )


def test_my_favorites_size_100_is_allowed(client: TestClient) -> None:
    assert client.get("/api/me/favorites?size=100", headers=_auth(USER_A)).status_code == 200


def test_my_favorites_keep_ended_events(client: TestClient, db: _FakeSupabase) -> None:
    _event(db, 9, ended=True)
    _favorite(db, USER_A, 9, datetime.now(UTC))
    body = client.get("/api/me/favorites", headers=_auth(USER_A)).json()
    assert [item["id"] for item in body["items"]] == [9]
    assert 9 not in [item["id"] for item in client.get("/api/events").json()["items"]]


def test_my_favorites_empty_for_a_new_user(client: TestClient, db: _FakeSupabase) -> None:
    _favorite(db, USER_B, 1, datetime.now(UTC))
    body = client.get("/api/me/favorites", headers=_auth(GUEST)).json()
    assert body == {"items": [], "page": 1, "size": 20, "total": 0}


def test_my_favorites_never_show_another_users_hearts(
    client: TestClient, db: _FakeSupabase
) -> None:
    now = datetime.now(UTC)
    _favorite(db, USER_A, 1, now)
    _favorite(db, USER_B, 2, now)
    _favorite(db, USER_B, 3, now)
    body = client.get("/api/me/favorites", headers=_auth(USER_A)).json()
    assert ([item["id"] for item in body["items"]], body["total"]) == ([1], 1)


def test_my_favorites_without_token_is_401(client: TestClient) -> None:
    _assert_error(client.get("/api/me/favorites"), 401, "UNAUTHORIZED")
    _assert_error(client.get("/api/me/favorites", headers=_expired(USER_A)), 401, "UNAUTHORIZED")


def test_my_favorites_reads_events_in_one_query(client: TestClient, db: _FakeSupabase) -> None:
    for event_id in range(1, 6):
        _favorite(db, USER_A, event_id, datetime.now(UTC) + timedelta(seconds=event_id))
    db.reads.clear()
    client.get("/api/me/favorites", headers=_auth(USER_A))
    assert len([read for read in db.reads if read["table"] == "events"]) == 1


# --------------------------------------------------------------------------
# isFavorite on GET /api/events
# --------------------------------------------------------------------------


def _flags(body: dict[str, Any]) -> dict[int, bool]:
    return {item["id"]: item["isFavorite"] for item in body["items"]}


def test_list_is_favorite_false_without_token(client: TestClient, db: _FakeSupabase) -> None:
    _favorite(db, USER_A, 2, datetime.now(UTC))
    db.reads.clear()
    response = client.get("/api/events")
    assert response.status_code == 200
    assert _flags(response.json()) == dict.fromkeys(range(1, 6), False)
    assert _favorite_reads(db) == []


def test_list_is_favorite_true_only_on_the_callers_hearts(
    client: TestClient, db: _FakeSupabase
) -> None:
    now = datetime.now(UTC)
    _favorite(db, USER_A, 2, now)
    _favorite(db, USER_A, 4, now)
    _favorite(db, USER_B, 3, now)
    body = client.get("/api/events", headers=_auth(USER_A)).json()
    assert _flags(body) == {1: False, 2: True, 3: False, 4: True, 5: False}


@pytest.mark.parametrize(
    "headers",
    [
        "expired",
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "garbage"},
        {"Authorization": ""},
    ],
    ids=["expired", "malformed", "empty-bearer", "basic", "no-scheme", "empty"],
)
def test_list_with_an_unusable_token_is_still_200_and_not_signed_in(
    client: TestClient, db: _FakeSupabase, headers: Any
) -> None:
    _favorite(db, USER_A, 2, datetime.now(UTC))
    sent = _expired(USER_A) if headers == "expired" else headers
    response = client.get("/api/events", headers=sent)
    assert response.status_code == 200, response.text
    assert _flags(response.json()) == dict.fromkeys(range(1, 6), False)
    assert response.json() == client.get("/api/events").json()


def test_list_with_a_token_from_another_secret_is_not_signed_in(
    client: TestClient, db: _FakeSupabase
) -> None:
    _favorite(db, USER_A, 2, datetime.now(UTC))
    forged = jwt.encode(
        {"sub": str(USER_A), "exp": datetime.now(UTC) + timedelta(hours=1)},
        "another-secret-that-is-long-enough-0123456789",
        algorithm="HS256",
    )
    response = client.get("/api/events", headers={"Authorization": f"Bearer {forged}"})
    assert response.status_code == 200
    assert _flags(response.json())[2] is False


def test_list_without_jwt_secret_still_answers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JWT_SECRET_KEY", "")
    get_settings.cache_clear()
    response = client.get("/api/events", headers={"Authorization": "Bearer whatever"})
    assert response.status_code == 200, response.text


def test_list_makes_one_favorites_query_per_request(client: TestClient, db: _FakeSupabase) -> None:
    for event_id in (1, 3, 5):
        _favorite(db, USER_A, event_id, datetime.now(UTC))
    db.reads.clear()
    body = client.get("/api/events", headers=_auth(USER_A)).json()
    assert len(body["items"]) == 5
    reads = _favorite_reads(db)
    assert len(reads) == 1
    filters = {(f["op"], *f["on"]): next(iter(f["on"].values())) for f in reads[0]["filters"]}
    assert filters[("eq", "user_id")] == USER_A
    assert sorted(filters[("in", "event_id")]) == [1, 2, 3, 4, 5]


def test_list_by_distance_also_flags_hearts(client: TestClient, db: _FakeSupabase) -> None:
    _favorite(db, USER_A, 3, datetime.now(UTC))
    body = client.get(
        "/api/events?sort=distance&lat=37.5582&lng=126.9370", headers=_auth(USER_A)
    ).json()
    assert _flags(body)[3] is True
    assert sum(_flags(body).values()) == 1


def test_list_empty_page_makes_no_favorites_query(client: TestClient, db: _FakeSupabase) -> None:
    db.reads.clear()
    body = client.get("/api/events?category=exhibition", headers=_auth(USER_A)).json()
    assert body["items"] == []
    assert _favorite_reads(db) == []


# --------------------------------------------------------------------------
# isFavorite on GET /api/events/{eventId}
# --------------------------------------------------------------------------


def test_detail_is_favorite_follows_post_and_delete(client: TestClient) -> None:
    assert client.get("/api/events/2").json()["isFavorite"] is False
    assert client.get("/api/events/2", headers=_auth(USER_A)).json()["isFavorite"] is False
    client.post("/api/events/2/favorite", headers=_auth(USER_A))
    assert client.get("/api/events/2", headers=_auth(USER_A)).json()["isFavorite"] is True
    assert client.get("/api/events/2", headers=_auth(USER_B)).json()["isFavorite"] is False
    assert client.get("/api/events/2").json()["isFavorite"] is False
    client.delete("/api/events/2/favorite", headers=_auth(USER_A))
    assert client.get("/api/events/2", headers=_auth(USER_A)).json()["isFavorite"] is False


def test_detail_without_token_does_not_read_favorites(
    client: TestClient, db: _FakeSupabase
) -> None:
    db.reads.clear()
    client.get("/api/events/2")
    assert _favorite_reads(db) == []


@pytest.mark.parametrize("headers", ["expired", {"Authorization": "Bearer not-a-jwt"}])
def test_detail_with_an_invalid_token_is_still_401(client: TestClient, headers: Any) -> None:
    sent = _expired(USER_A) if headers == "expired" else headers
    _assert_error(client.get("/api/events/2", headers=sent), 401, "UNAUTHORIZED")


def test_map_and_summaries_have_no_is_favorite(client: TestClient, db: _FakeSupabase) -> None:
    _favorite(db, USER_A, 2, datetime.now(UTC))
    items = client.get("/api/events/map", headers=_auth(USER_A)).json()["items"]
    assert items and all("isFavorite" not in item for item in items)


# --------------------------------------------------------------------------
# OpenAPI
# --------------------------------------------------------------------------


@pytest.fixture
def openapi(client: TestClient) -> dict[str, Any]:
    return client.app.openapi()


def test_openapi_has_the_three_operations(openapi: dict[str, Any]) -> None:
    paths = openapi["paths"]
    assert {"post", "delete"} <= set(paths["/api/events/{eventId}/favorite"])
    assert "get" in paths["/api/me/favorites"]
    for method, path in (
        ("post", "/api/events/{eventId}/favorite"),
        ("delete", "/api/events/{eventId}/favorite"),
        ("get", "/api/me/favorites"),
    ):
        assert paths[path][method].get("security"), (method, path)


def test_openapi_favorite_state_schema(openapi: dict[str, Any]) -> None:
    schema = openapi["components"]["schemas"]["FavoriteState"]
    assert set(schema["properties"]) == STATE_KEYS
    assert set(schema["required"]) == STATE_KEYS
    response = openapi["paths"]["/api/events/{eventId}/favorite"]["post"]["responses"]["200"]
    assert response["content"]["application/json"]["schema"]["$ref"].endswith("/FavoriteState")


def test_openapi_is_favorite_on_list_item_and_detail_only(openapi: dict[str, Any]) -> None:
    schemas = openapi["components"]["schemas"]
    for name in ("EventListItem", "EventDetail"):
        assert schemas[name]["properties"]["isFavorite"]["type"] == "boolean"
    # D16 put the organizer keys after it: two on the list item, one on the detail.
    assert list(schemas["EventListItem"]["properties"])[-3] == "isFavorite"
    assert list(schemas["EventDetail"]["properties"])[-2] == "isFavorite"
    for name in ("app__schemas__event__EventSummary", "app__schemas__companion__EventSummary"):
        assert "isFavorite" not in schemas[name]["properties"]


def test_openapi_event_list_stays_public(openapi: dict[str, Any]) -> None:
    """A lenient token read must not give `GET /api/events` a security requirement."""
    assert "security" not in openapi["paths"]["/api/events"]["get"]
    assert "security" not in openapi["paths"]["/api/events/map"]["get"]
