"""LINE Login v2.1 (OpenID Connect).

흐름:
1. 프론트가 /auth/line/authorize-url 로 받은 URL로 이동 (또는 직접 조립)
2. LINE이 redirect_uri로 ?code=&state= 를 붙여 돌려보냄 → 프론트가 state 비교
3. 프론트가 POST /auth/line {code, redirect_uri, nonce}
4. 서버가 code → 토큰 교환 → id_token 검증 → 사용자 생성/조회 → 서비스 JWT 발급

Channel Secret은 서버에만 있으므로 3~4단계는 반드시 서버에서 한다.
"""

import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from app.core.config import settings
from app.core.exceptions import AppError

AUTHORIZE_URL = "https://access.line.me/oauth2/v2.1/authorize"
TOKEN_URL = "https://api.line.me/oauth2/v2.1/token"
VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"
TIMEOUT = httpx.Timeout(10.0)


@dataclass
class LineProfile:
    user_id: str  # id_token의 sub
    name: str | None
    picture: str | None
    email: str | None


def ensure_configured() -> None:
    if not settings.line_configured:
        raise AppError(503, "LINE_NOT_CONFIGURED", "LINE 로그인이 설정되지 않았습니다.")
    # Channel ID는 숫자(10자리). 'U'로 시작하는 값은 같은 화면의 "Your user ID"를 잘못 넣은 경우다.
    if not settings.LINE_CHANNEL_ID.strip().isdigit():
        raise AppError(
            503,
            "LINE_MISCONFIGURED",
            "LINE_CHANNEL_ID는 LINE Login 채널 > Basic settings의 숫자 'Channel ID'여야 합니다.",
        )


def ensure_redirect_uri_allowed(redirect_uri: str) -> None:
    if redirect_uri not in settings.LINE_REDIRECT_URIS:
        raise AppError(400, "INVALID_REDIRECT_URI", "허용되지 않은 redirect_uri입니다.", {"redirect_uri": redirect_uri})


def build_authorize_url(redirect_uri: str) -> tuple[str, str, str]:
    ensure_configured()
    ensure_redirect_uri_allowed(redirect_uri)
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.LINE_CHANNEL_ID,
            "redirect_uri": redirect_uri,
            "state": state,
            # email은 LINE 콘솔에서 이메일 권한을 승인받은 뒤에만 요청 (LINE_REQUEST_EMAIL=true)
            "scope": "profile openid email" if settings.LINE_REQUEST_EMAIL else "profile openid",
            "nonce": nonce,
        }
    )
    return f"{AUTHORIZE_URL}?{query}", state, nonce


def exchange_code(code: str, redirect_uri: str) -> str:
    """인가 코드를 토큰으로 교환하고 id_token을 돌려준다."""
    try:
        res = httpx.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": settings.LINE_CHANNEL_ID,
                "client_secret": settings.LINE_CHANNEL_SECRET,
            },
            timeout=TIMEOUT,
        )
    except httpx.HTTPError as exc:
        raise AppError(502, "LINE_UNAVAILABLE", "LINE 서버와 통신하지 못했습니다.") from exc
    if res.status_code != 200 or "id_token" not in res.json():
        raise AppError(401, "LINE_AUTH_FAILED", "LINE 인증에 실패했습니다.", {"line_status": res.status_code})
    return res.json()["id_token"]


def verify_id_token(id_token: str, nonce: str | None) -> LineProfile:
    """LINE verify API로 서명·만료·client_id(aud)·nonce를 검증한다."""
    data = {"id_token": id_token, "client_id": settings.LINE_CHANNEL_ID}
    if nonce:
        data["nonce"] = nonce
    try:
        res = httpx.post(VERIFY_URL, data=data, timeout=TIMEOUT)
    except httpx.HTTPError as exc:
        raise AppError(502, "LINE_UNAVAILABLE", "LINE 서버와 통신하지 못했습니다.") from exc
    if res.status_code != 200:
        raise AppError(401, "LINE_AUTH_FAILED", "LINE 인증에 실패했습니다.", {"line_status": res.status_code})
    payload = res.json()
    return LineProfile(
        user_id=payload["sub"],
        name=payload.get("name"),
        picture=payload.get("picture"),
        email=payload.get("email"),
    )


def login_with_code(code: str, redirect_uri: str, nonce: str | None) -> LineProfile:
    ensure_configured()
    ensure_redirect_uri_allowed(redirect_uri)
    id_token = exchange_code(code, redirect_uri)
    return verify_id_token(id_token, nonce)
