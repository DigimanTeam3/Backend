from urllib.parse import parse_qs, urlparse

from app.services import line_auth
from tests.conftest import PREFIX, login


def test_demo_login_and_me(client):
    headers = login(client)
    me = client.get(f"{PREFIX}/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["provider"] == "demo"
    assert me.json()["nickname"].startswith("Guest-")


def test_demo_login_creates_separate_users(client):
    a = client.get(f"{PREFIX}/me", headers=login(client)).json()["id"]
    b = client.get(f"{PREFIX}/me", headers=login(client)).json()["id"]
    assert a != b


def test_me_requires_token(client):
    res = client.get(f"{PREFIX}/me")
    assert res.status_code == 401
    assert res.json()["code"] == "UNAUTHORIZED"


def test_invalid_token(client):
    res = client.get(f"{PREFIX}/me", headers={"Authorization": "Bearer nope"})
    assert res.status_code == 401
    assert res.json()["code"] == "INVALID_TOKEN"


def test_update_me(client):
    headers = login(client)
    res = client.patch(f"{PREFIX}/me", json={"nickname": "Taro", "language": "ko"}, headers=headers)
    assert res.status_code == 200
    assert res.json()["nickname"] == "Taro"
    assert res.json()["language"] == "ko"
    bad = client.patch(f"{PREFIX}/me", json={"profile_image": "https://evil.example/x.png"}, headers=headers)
    assert bad.json()["code"] == "INVALID_IMAGE_URL"


def test_line_authorize_url(client):
    res = client.get(f"{PREFIX}/auth/line/authorize-url", params={"redirect_uri": "http://testserver/dev"})
    assert res.status_code == 200
    query = parse_qs(urlparse(res.json()["url"]).query)
    assert query["client_id"] == ["1234567890"]
    assert query["state"] == [res.json()["state"]]
    assert query["nonce"] == [res.json()["nonce"]]


def test_line_rejects_unknown_redirect_uri(client):
    res = client.get(f"{PREFIX}/auth/line/authorize-url", params={"redirect_uri": "https://evil.example/cb"})
    assert res.status_code == 400
    assert res.json()["code"] == "INVALID_REDIRECT_URI"


def test_line_login_creates_then_reuses_user(client, monkeypatch):
    monkeypatch.setattr(line_auth, "exchange_code", lambda code, redirect_uri: "id-token")
    monkeypatch.setattr(
        line_auth,
        "verify_id_token",
        lambda token, nonce: line_auth.LineProfile(user_id="U123", name="Hana", picture=None, email=None),
    )
    body = {"code": "abc", "redirect_uri": "http://testserver/dev", "nonce": "n"}
    first = client.post(f"{PREFIX}/auth/line", json=body)
    assert first.status_code == 200, first.text
    assert first.json()["is_new_user"] is True
    assert first.json()["user"]["provider"] == "line"
    assert first.json()["user"]["nickname"] == "Hana"

    second = client.post(f"{PREFIX}/auth/line", json=body)
    assert second.json()["is_new_user"] is False
    assert second.json()["user"]["id"] == first.json()["user"]["id"]


def test_line_user_id_in_channel_id_is_reported(client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "LINE_CHANNEL_ID", "Uedd0000000000000000000000000000")
    res = client.get(f"{PREFIX}/auth/line/authorize-url", params={"redirect_uri": "http://testserver/dev"})
    assert res.status_code == 503
    assert res.json()["code"] == "LINE_MISCONFIGURED"


def test_line_not_configured(client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "LINE_CHANNEL_SECRET", None)
    res = client.post(f"{PREFIX}/auth/line", json={"code": "abc", "redirect_uri": "http://testserver/dev"})
    assert res.status_code == 503
    assert res.json()["code"] == "LINE_NOT_CONFIGURED"
