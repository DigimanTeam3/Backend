"""D18: a LINE sign-in fills an empty profile picture, and never replaces a stored one.

LINE is the `httpx.MockTransport` of `tests/test_events_contract.py`; its Supabase fake is
extended here with `update`, the one operation this rule adds to the sign-in.
"""

import importlib
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.db.supabase import get_supabase
from tests.test_events_contract import (
    USER_COLUMNS,
    _env,  # noqa: F401  (autouse fixture: dummy settings)
    _FakeSupabase,
    _line_body,
    _LineMock,
    _Query,
    _Result,
    line,  # noqa: F401  (fixture: LINE answered by a mock transport)
)

LINE_PICTURE = "https://profile.line-scdn.net/taro"
NEW_PICTURE = "https://profile.line-scdn.net/taro-new"
SUB = "U-line-user-1"


class _UpdatingQuery(_Query):
    def update(self, changes: dict[str, Any], **_: Any) -> "_UpdatingQuery":
        self.op, self.payload = "update", changes
        return self

    def execute(self) -> _Result:
        if self.op != "update":
            return super().execute()
        self._record()
        if self.db.update_error is not None:
            raise self.db.update_error
        for column in self.payload:
            self._check_column(column)
        rows = [r for r in self.db.tables.setdefault(self.table_name, []) if self._match(r)]
        for row in rows:
            row.update(self.payload)
        return _Result([dict(row) for row in rows])


class _UpdatingFake(_FakeSupabase):
    def __init__(self) -> None:
        super().__init__()
        self.update_error: Exception | None = None

    def table(self, name: str) -> _Query:
        return _UpdatingQuery(self, name)


@pytest.fixture
def fake_db() -> _UpdatingFake:
    db = _UpdatingFake()
    db.seed("users", [], USER_COLUMNS)
    return db


@pytest.fixture
def client(fake_db: _UpdatingFake) -> Iterator[TestClient]:
    app = importlib.import_module("app.main").create_app()
    app.dependency_overrides[get_supabase] = lambda: fake_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _sign_up(client: TestClient, fake_db: _UpdatingFake) -> dict[str, Any]:
    """First sign-in: creates the user, with the LINE picture of that moment."""
    response = client.post("/api/auth/line", json=_line_body())
    assert response.status_code == 200, response.text
    (row,) = fake_db.tables["users"]
    assert row["picture_url"] == LINE_PICTURE
    fake_db.queries.clear()
    return row


def _sign_in_again(client: TestClient) -> dict[str, Any]:
    response = client.post("/api/auth/line", json=_line_body(code="second-code"))
    assert response.status_code == 200, response.text
    return response.json()


def _updates(fake_db: _UpdatingFake) -> list[dict[str, Any]]:
    return [q for q in fake_db.queries_for("users") if q["op"] == "update"]


@pytest.mark.parametrize("stored", [None, "", "   "], ids=["null", "empty", "whitespace"])
def test_sign_in_fills_an_empty_picture(
    client: TestClient,
    fake_db: _UpdatingFake,
    line: _LineMock,  # noqa: F811
    stored: str | None,
) -> None:
    row = _sign_up(client, fake_db)
    row["picture_url"] = stored
    line.verify_payload["picture"] = NEW_PICTURE

    body = _sign_in_again(client)

    assert body["user"]["id"] == row["id"]
    assert body["user"]["pictureUrl"] == NEW_PICTURE
    assert row["picture_url"] == NEW_PICTURE
    (update,) = _updates(fake_db)
    assert update["payload"]["picture_url"] == NEW_PICTURE
    assert "display_name" not in update["payload"]
    assert ("eq", "id", row["id"], False) in update["filters"]
    assert len(fake_db.tables["users"]) == 1


def test_sign_in_never_overwrites_a_stored_picture(
    client: TestClient,
    fake_db: _UpdatingFake,
    line: _LineMock,  # noqa: F811
) -> None:
    row = _sign_up(client, fake_db)
    line.verify_payload["picture"] = NEW_PICTURE

    body = _sign_in_again(client)

    assert body["user"]["pictureUrl"] == LINE_PICTURE
    assert row["picture_url"] == LINE_PICTURE
    assert _updates(fake_db) == []


@pytest.mark.parametrize("picture", ["absent", None, "", "  ", 7], ids=str)
def test_sign_in_without_a_picture_in_the_token_writes_nothing(
    client: TestClient,
    fake_db: _UpdatingFake,
    line: _LineMock,  # noqa: F811
    picture: Any,
) -> None:
    row = _sign_up(client, fake_db)
    row["picture_url"] = None
    if picture == "absent":
        del line.verify_payload["picture"]
    else:
        line.verify_payload["picture"] = picture

    body = _sign_in_again(client)

    assert body["user"]["pictureUrl"] is None
    assert row["picture_url"] is None
    assert _updates(fake_db) == []


@pytest.mark.parametrize(
    "error",
    [
        APIError({"code": "57014", "message": "canceling statement due to timeout"}),
        RuntimeError("connection reset"),
    ],
    ids=["api-error", "other-error"],
)
def test_a_failed_picture_write_does_not_fail_the_sign_in(
    client: TestClient,
    fake_db: _UpdatingFake,
    line: _LineMock,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    row = _sign_up(client, fake_db)
    row["picture_url"] = None
    line.verify_payload["picture"] = NEW_PICTURE
    fake_db.update_error = error

    with caplog.at_level(logging.WARNING, logger="app.services.line_auth"):
        body = _sign_in_again(client)

    # The answer is the stored row: the picture that could not be saved is not shown.
    assert body["user"]["id"] == row["id"]
    assert body["user"]["pictureUrl"] is None
    assert body["accessToken"]
    assert row["picture_url"] is None
    assert len(_updates(fake_db)) == 1
    warnings = [r.getMessage() for r in caplog.records if r.name == "app.services.line_auth"]
    assert warnings, "the failed write is logged"
    for message in warnings:
        assert NEW_PICTURE not in message
        assert "line-id-token-dummy" not in message
        assert "line-access-token-dummy" not in message


def test_filling_the_picture_leaves_the_display_name_alone(
    client: TestClient,
    fake_db: _UpdatingFake,
    line: _LineMock,  # noqa: F811
) -> None:
    row = _sign_up(client, fake_db)
    row.update(display_name="Edited Name", picture_url=None)  # as PATCH /api/me would
    line.verify_payload["name"] = "Taro Renamed"
    line.verify_payload["picture"] = NEW_PICTURE

    body = _sign_in_again(client)

    assert body["user"]["displayName"] == "Edited Name"
    assert body["user"]["pictureUrl"] == NEW_PICTURE
    assert (row["display_name"], row["picture_url"]) == ("Edited Name", NEW_PICTURE)


def test_first_sign_in_still_creates_the_user_with_one_insert(
    client: TestClient,
    fake_db: _UpdatingFake,
    line: _LineMock,  # noqa: F811
) -> None:
    response = client.post("/api/auth/line", json=_line_body())
    assert response.status_code == 200, response.text
    assert response.json()["user"]["pictureUrl"] == LINE_PICTURE
    assert [q["op"] for q in fake_db.queries_for("users")] == ["select", "insert"]
