"""Verify the selected-event helper's wire contract and evidence boundary."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.db.supabase import get_supabase
from app.main import create_app
from app.services import concierge, event_helper

PATH = "/api/concierge/helper"


@pytest.fixture
def helper(d6_env):
    d6_env("OPENAI_API_KEY", "")
    concierge.reset_rate_limits()
    db = MagicMock()
    query = db.table.return_value.select.return_value.eq.return_value.limit.return_value
    query.execute.return_value = SimpleNamespace(
        data=[{
            "start_date": "2026-11-28T16:00:00+00:00",
            "venue_name_ja": "新村",
            "is_free": True,
            "official_url": "javascript:alert(1)",
        }]
    )
    app = create_app()
    app.dependency_overrides[get_supabase] = lambda: db
    with TestClient(app) as client:
        yield client, db, query
    concierge.reset_rate_limits()


def test_known_facts_are_rendered_without_provider(helper):
    client, db, _ = helper
    result = client.post(PATH, json={"eventId": 25, "question": "いつ、どこ？無料？"})
    assert result.status_code == 200
    assert result.json() == {
        "eventId": 25,
        "answer": "開催期間：2026-11-29T01:00:00+09:00\n会場：新村\n参加費：無料",
        "citations": [
            {"field": "date", "value": "2026-11-29T01:00:00+09:00"},
            {"field": "venue", "value": "新村"},
            {"field": "fee", "value": "無料"},
        ],
        "notInSource": False,
    }
    db.table.assert_called_once_with("events")
    db.table.return_value.select.return_value.eq.assert_called_once_with("id", 25)


@pytest.mark.parametrize("question", ["公式リンクは？", "駐車場はありますか？"])
def test_unknown_or_unsafe_source_is_explicit(helper, question):
    client, _, _ = helper
    response = client.post(PATH, json={"eventId": 25, "question": question}).json()
    assert response["notInSource"]
    assert response["citations"] == []
    assert "javascript:" not in response["answer"]


@pytest.mark.parametrize(
    ("completion", "expected"),
    [
        ('{"fields":["venue"]}', [{"field": "venue", "value": "新村"}]),
        ('{"fields":["invented"]}', []),
        (TimeoutError(), []),
    ],
)
def test_only_valid_model_topics_can_select_evidence(
    helper, d6_env, monkeypatch, completion, expected
):
    d6_env("OPENAI_API_KEY", "test-only")
    provider = (
        AsyncMock(side_effect=completion)
        if isinstance(completion, Exception)
        else AsyncMock(return_value=completion)
    )
    monkeypatch.setattr(event_helper, "_structured_completion", provider)
    client, _, _ = helper
    question = "現地への行き先を教えて"
    response = client.post(PATH, json={"eventId": 25, "question": question}).json()
    assert response["citations"] == expected
    assert response["notInSource"] is (not expected)
    messages = provider.await_args.args[0]
    assert messages[-1]["content"] == question
    assert "新村" not in str(messages)


def test_missing_event_and_invalid_input(helper):
    client, _, query = helper
    query.execute.return_value = SimpleNamespace(data=[])
    missing = client.post(PATH, json={"eventId": 25, "question": "いつ？"})
    assert missing.status_code == 404
    assert missing.json()["code"] == "EVENT_NOT_FOUND"
    for payload in (
        {"eventId": 0, "question": "いつ？"},
        {"eventId": 25, "question": "  "},
        {"eventId": 25, "question": "あ" * 501},
    ):
        assert client.post(PATH, json=payload).status_code == 400


def test_body_cap_and_rate_limit_before_parse(helper, monkeypatch):
    client, db, _ = helper
    response = client.post(PATH, content=iter([b"x" * 2048, b"y" * 2049]))
    assert response.status_code == 413

    def limited(bucket, client_key):
        assert bucket == "messages"
        raise event_helper.AppError(429, "RATE_LIMITED", "Too many requests")

    monkeypatch.setattr(concierge, "check_rate_limit", limited)
    assert client.post(PATH, content=b"bad json").status_code == 429
    db.table.assert_not_called()


def test_mixed_question_returns_known_fact_and_marks_unknown_part(helper):
    client, _, _ = helper
    response = client.post(
        PATH, json={"eventId": 25, "question": "無料ですか？車椅子で入れますか？"}
    ).json()
    assert response["notInSource"]
    assert response["citations"] == [{"field": "fee", "value": "無料"}]


def test_accessibility_question_keeps_fee_citation_and_marks_access_unknown(helper):
    client, _, _ = helper
    response = client.post(
        PATH, json={"eventId": 25, "question": "無料で車椅子でも入れますか？"}
    ).json()
    assert response["notInSource"] is True
    assert response["citations"] == [{"field": "fee", "value": "無料"}]


@pytest.mark.parametrize(
    "question",
    ["電話で予約できますか？", "予約方法を教えて", "予約の仕方は？", "予約について教えて"],
)
def test_reservation_method_is_not_answered_by_reservation_required(helper, question):
    client, _, _ = helper
    response = client.post(PATH, json={"eventId": 25, "question": question}).json()
    assert response["notInSource"] is True
    assert response["citations"] == []
    assert "掲載情報では確認できない" in response["answer"]


@pytest.mark.parametrize(
    "question",
    [
        "無料で、予約方法は？",
        "無料です。そして電話で予約できますか？",
        "無料です。また予約方法を教えて",
        "無料で予約の仕方と申込先を教えて",
    ],
)
def test_known_fact_survives_unsupported_reservation_clause(helper, question):
    client, _, _ = helper
    response = client.post(PATH, json={"eventId": 25, "question": question}).json()
    assert response["notInSource"] is True
    assert response["citations"] == [{"field": "fee", "value": "無料"}]
    assert response["answer"].startswith("参加費：無料\n")


@pytest.mark.parametrize("question", ["予約は必要ですか？", "要予約ですか？"])
def test_reservation_status_question_can_use_boolean_fact(helper, question):
    client, _, query = helper
    query.execute.return_value = SimpleNamespace(data=[{"reservation_required": True}])
    response = client.post(PATH, json={"eventId": 25, "question": question}).json()
    assert response["notInSource"] is False
    assert response["citations"] == [{"field": "reservation", "value": "要予約"}]


def test_reservation_status_and_unconfirmed_method_keep_status_citation(helper):
    client, _, query = helper
    query.execute.return_value = SimpleNamespace(data=[{"reservation_required": True}])
    response = client.post(
        PATH, json={"eventId": 25, "question": "予約は必要で電話でも予約できますか？"}
    ).json()
    assert response["notInSource"] is True
    assert response["citations"] == [{"field": "reservation", "value": "要予約"}]


def test_known_unsupported_accessibility_question_skips_model(helper, d6_env, monkeypatch):
    d6_env("OPENAI_API_KEY", "test-only")
    provider = AsyncMock(return_value='{"fields":["venue"]}')
    monkeypatch.setattr(event_helper, "_structured_completion", provider)
    client, _, _ = helper
    response = client.post(PATH, json={"eventId": 25, "question": "車椅子でも入れますか？"}).json()
    assert response["notInSource"] is True
    assert response["citations"] == []
    provider.assert_not_awaited()
