"""D9 LINE push client. HTTP goes through `httpx.MockTransport`; nothing reaches LINE."""

import json
import logging

import httpx
import pytest

from app.services import line_messaging
from app.services.line_messaging import LinePushError, make_pusher, push_text

FAKE_TOKEN = "d9-fake-line-token-0123456789abcdef"


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_push_sends_the_documented_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"sentMessages": [{"id": "1"}]})

    push_text(FAKE_TOKEN, "U123", "こんにちは", client=_client(handler))

    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == "https://api.line.me/v2/bot/message/push"
    assert request.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "to": "U123",
        "messages": [{"type": "text", "text": "こんにちは"}],
    }


def test_push_caps_text_at_5000_characters() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    push_text(FAKE_TOKEN, "U1", "あ" * 6000, client=_client(handler))
    assert len(bodies[0]["messages"][0]["text"]) == 5000


@pytest.mark.parametrize("status", [400, 401, 429, 500])
def test_http_error_names_the_status_and_never_the_token(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": f"bad {FAKE_TOKEN}"})

    with pytest.raises(LinePushError) as caught:
        push_text(FAKE_TOKEN, "U1", "x", client=_client(handler))
    assert str(caught.value) == f"LINE push failed: HTTP {status}"
    assert FAKE_TOKEN not in str(caught.value)


def test_network_failure_names_only_the_error_class() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(f"timeout {FAKE_TOKEN}", request=request)

    with pytest.raises(LinePushError) as caught:
        push_text(FAKE_TOKEN, "U1", "x", client=_client(handler))
    assert str(caught.value) == "LINE push failed: ConnectTimeout"


def test_timeout_is_five_seconds() -> None:
    timeouts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, json={})

    push_text(FAKE_TOKEN, "U1", "x", client=_client(handler))
    assert line_messaging.TIMEOUT_SECONDS == 5.0
    assert set(timeouts[0].values()) == {5.0}


def test_no_token_means_no_pusher() -> None:
    assert make_pusher("") is None
    assert make_pusher(FAKE_TOKEN, client=_client(lambda r: httpx.Response(200))) is not None


def test_push_logs_never_contain_the_token(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    push = make_pusher(FAKE_TOKEN, client=_client(handler))
    assert push is not None
    with pytest.raises(LinePushError):
        push("U1", "x")
    assert FAKE_TOKEN not in caplog.text
