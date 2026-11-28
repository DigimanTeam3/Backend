"""LINE Messaging API push client: one text message to one LINE user.

Endpoint, headers and body as documented at
https://developers.line.biz/en/docs/messaging-api/sending-messages/ ("Send push messages"):
`POST https://api.line.me/v2/bot/message/push` with `Authorization: Bearer {channel access
token}`, `Content-Type: application/json` and `{"to": <userId>, "messages": [{"type": "text",
"text": ...}]}`. A text message holds at most 5000 characters.

Errors never carry the token, the request headers or the response body.
"""

from collections.abc import Callable

import httpx

PUSH_URL = "https://api.line.me/v2/bot/message/push"
TIMEOUT_SECONDS = 5.0
MAX_TEXT_LENGTH = 5000

Pusher = Callable[[str, str], None]


class LinePushError(Exception):
    """A push that did not succeed. The text names only the HTTP status or the error class."""


def push_text(
    token: str,
    to: str,
    text: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = TIMEOUT_SECONDS,
) -> None:
    """Send `text` to the LINE user `to`. Raises `LinePushError` on any failure."""
    body = {"to": to, "messages": [{"type": "text", "text": text[:MAX_TEXT_LENGTH]}]}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    owned = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        response = http.post(PUSH_URL, json=body, headers=headers, timeout=timeout)
    except httpx.HTTPError as exc:
        raise LinePushError(f"LINE push failed: {type(exc).__name__}") from None
    finally:
        if owned:
            http.close()
    if response.status_code != 200:
        raise LinePushError(f"LINE push failed: HTTP {response.status_code}")


def make_pusher(token: str, *, client: httpx.Client | None = None) -> Pusher | None:
    """A `push(to, text)` function bound to the token, or None when no token is configured."""
    if not token:
        return None

    def push(to: str, text: str) -> None:
        push_text(token, to, text, client=client)

    return push
