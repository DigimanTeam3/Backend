"""LINE Login v2.1 (OpenID Connect, PKCE) and demo guest login.

Flow for `POST /api/auth/line`:
1. The frontend sends the user to LINE with `code_challenge` (S256) and a `nonce`.
2. LINE redirects back with `?code=&state=`; the frontend checks `state`.
3. The frontend posts `{ code, redirectUri, codeVerifier, nonce }`.
4. Here: code + code_verifier -> tokens, id_token verified by LINE and checked
   locally (iss, aud, nonce, sub), user found or created by `line_user_id`, service JWT
   issued. An existing user's display_name/picture_url are never overwritten by a login,
   because users edit them through `PATCH /api/me`. The one write to an existing user is
   the picture of the id_token when the stored `picture_url` is null or blank (D18).

The user's identity comes only from the verified id_token payload. Tokens, codes,
the channel secret and LINE response bodies are never logged or put in an error.
"""

import hmac
import logging
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from postgrest.exceptions import APIError
from supabase import Client

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.security import create_access_token
from app.core.time import to_kst_iso, utcnow
from app.schemas.auth import (
    AuthorizeUrlResponse,
    AuthUser,
    DemoLoginRequest,
    LineLoginRequest,
    LoginResponse,
)

logger = logging.getLogger(__name__)

AUTHORIZE_URL = "https://access.line.me/oauth2/v2.1/authorize"
# Offer the linked official account as a friend after consent, so LINE alerts can reach the user.
LINE_BOT_PROMPT = "aggressive"
TOKEN_URL = "https://api.line.me/oauth2/v2.1/token"
VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"
LINE_ISSUER = "https://access.line.me"
LINE_SCOPE = "profile openid"
DEFAULT_LINE_DISPLAY_NAME = "LINE User"
DISPLAY_NAME_MAX = 50
HTTP_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
USER_COLUMNS = "id,display_name,picture_url,avatar_emoji"
UNIQUE_VIOLATION = "23505"

_LOGIN_FAILED_MESSAGE = "LINE login failed"

# Checked in this order; the first missing or blank one is reported (camelCase).
_REQUIRED_LINE_FIELDS: tuple[tuple[str, str], ...] = (
    ("code", "code"),
    ("redirect_uri", "redirectUri"),
    ("code_verifier", "codeVerifier"),
    ("nonce", "nonce"),
)


@dataclass(frozen=True)
class LineProfile:
    line_user_id: str
    display_name: str
    picture_url: str | None


def _http_client() -> httpx.Client:
    """Test seam: tests replace this to return a client on an `httpx.MockTransport`."""
    return httpx.Client(timeout=HTTP_TIMEOUT)


def _login_failed() -> AppError:
    return AppError(401, "LINE_AUTH_FAILED", _LOGIN_FAILED_MESSAGE)


# --------------------------------------------------------------------------
# Configuration checks
# --------------------------------------------------------------------------


def _line_not_configured() -> AppError:
    return AppError(503, "LINE_NOT_CONFIGURED", "LINE login is not configured")


def ensure_line_configured(*, require_secret: bool = True) -> str:
    """Return the channel id. Missing channel id (or secret, when required) -> 503."""
    settings = get_settings()
    channel_id = settings.line_channel_id.strip()
    if not channel_id:
        raise _line_not_configured()
    if require_secret and not settings.line_channel_secret.strip():
        raise _line_not_configured()
    return channel_id


def ensure_jwt_configured() -> None:
    """503 before any side effect (the LINE code is single-use; demo rows are not orphaned)."""
    if not get_settings().jwt_secret_key:
        raise AppError(503, "JWT_NOT_CONFIGURED", "JWT_SECRET_KEY is not configured")


def ensure_redirect_uri_allowed(redirect_uri: str | None) -> str:
    """Exact string match against `LINE_REDIRECT_URIS`; otherwise 400 on `redirectUri`."""
    if not redirect_uri or redirect_uri not in get_settings().line_redirect_uri_list:
        raise AppError(400, "INVALID_REQUEST", "redirectUri is not allowed", field="redirectUri")
    return redirect_uri


# --------------------------------------------------------------------------
# Authorize URL
# --------------------------------------------------------------------------


def build_authorize_url(
    redirect_uri: str | None, code_challenge: str | None = None
) -> AuthorizeUrlResponse:
    channel_id = ensure_line_configured(require_secret=False)
    allowed_redirect = ensure_redirect_uri_allowed(redirect_uri)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": channel_id,
        "redirect_uri": allowed_redirect,
        "state": state,
        "scope": LINE_SCOPE,
        "nonce": nonce,
        "bot_prompt": LINE_BOT_PROMPT,
    }
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    return AuthorizeUrlResponse(
        url=f"{AUTHORIZE_URL}?{urlencode(params)}", state=state, nonce=nonce
    )


# --------------------------------------------------------------------------
# LINE calls
# --------------------------------------------------------------------------


def _post_form(url: str, data: dict[str, str], step: str) -> dict[str, Any]:
    """POST a form to LINE and return the JSON object. Any failure -> 401 LINE_AUTH_FAILED."""
    try:
        with _http_client() as client:
            response = client.post(url, data=data)
    except httpx.HTTPError as exc:
        logger.warning("LINE %s request failed: %s", step, type(exc).__name__)
        raise _login_failed() from None

    if not response.is_success:
        logger.warning("LINE %s rejected: status=%s", step, response.status_code)
        raise _login_failed()
    try:
        payload = response.json()
    except ValueError:
        logger.warning("LINE %s returned a non-JSON body", step)
        raise _login_failed() from None
    if not isinstance(payload, dict):
        logger.warning("LINE %s returned a non-object body", step)
        raise _login_failed()
    return payload


def exchange_code(code: str, redirect_uri: str, code_verifier: str) -> str:
    """Exchange the authorization code (with the PKCE verifier) and return the id_token."""
    settings = get_settings()
    payload = _post_form(
        TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": settings.line_channel_id.strip(),
            "client_secret": settings.line_channel_secret.strip(),
            "code_verifier": code_verifier,
        },
        "token exchange",
    )
    id_token = payload.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        logger.warning("LINE token exchange returned no id_token")
        raise _login_failed()
    return id_token


def verify_id_token(id_token: str, nonce: str) -> LineProfile:
    """Verify the id_token at LINE, then check iss, aud, nonce and sub locally."""
    channel_id = get_settings().line_channel_id.strip()
    claims = _post_form(
        VERIFY_URL,
        {"id_token": id_token, "client_id": channel_id, "nonce": nonce},
        "id_token verify",
    )

    if claims.get("iss") != LINE_ISSUER:
        logger.warning("LINE id_token rejected: issuer mismatch")
        raise _login_failed()
    if claims.get("aud") != channel_id:
        logger.warning("LINE id_token rejected: audience mismatch")
        raise _login_failed()
    claimed_nonce = claims.get("nonce")
    if not isinstance(claimed_nonce, str) or not hmac.compare_digest(
        claimed_nonce.encode("utf-8"), nonce.encode("utf-8")
    ):
        logger.warning("LINE id_token rejected: nonce mismatch")
        raise _login_failed()
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        logger.warning("LINE id_token rejected: missing subject")
        raise _login_failed()

    name = claims.get("name")
    picture = claims.get("picture")
    display_name = name.strip() if isinstance(name, str) else ""
    return LineProfile(
        line_user_id=subject,
        display_name=(display_name or DEFAULT_LINE_DISPLAY_NAME)[:DISPLAY_NAME_MAX],
        picture_url=picture if isinstance(picture, str) and picture else None,
    )


# --------------------------------------------------------------------------
# Users and tokens
# --------------------------------------------------------------------------


def _first_row(data: Any) -> dict[str, Any]:
    if isinstance(data, list) and data and isinstance(data[0], dict) and "id" in data[0]:
        return data[0]
    raise AppError(500, "INTERNAL_ERROR", "Failed to save user")


def _find_line_user(db: Client, line_user_id: str) -> dict[str, Any] | None:
    data = (
        db.table("users")
        .select(USER_COLUMNS)
        .eq("line_user_id", line_user_id)
        .limit(1)
        .execute()
        .data
    )
    if isinstance(data, list) and data and isinstance(data[0], dict) and "id" in data[0]:
        return data[0]
    return None


def _fill_missing_picture(db: Client, user: dict[str, Any], profile: LineProfile) -> dict[str, Any]:
    """Store the LINE picture when the user has none; a stored picture is never replaced.

    The sign-in does not depend on this write: when it fails, the stored row is answered.
    """
    picture = (profile.picture_url or "").strip()
    stored = user.get("picture_url")
    if not picture or (isinstance(stored, str) and stored.strip()):
        return user
    try:
        (
            db.table("users")
            .update({"picture_url": picture, "updated_at": to_kst_iso(utcnow())})
            .eq("id", user["id"])
            .execute()
        )
    except Exception as exc:  # noqa: BLE001 - a picture must never cost the sign-in
        # Only the error type: neither the URL nor a response body belongs in the log.
        logger.warning(
            "LINE picture not stored for user %s (%s)", user.get("id"), type(exc).__name__
        )
        return user
    return {**user, "picture_url": picture}


def get_or_create_line_user(db: Client, profile: LineProfile) -> dict[str, Any]:
    """Return the user for this LINE `sub`, creating it on the first login.

    An existing row keeps its display name and its picture; only an empty picture is
    filled from LINE. A concurrent first login loses the insert race with a unique
    violation (`23505`) and then reads the winner's row.
    """
    existing = _find_line_user(db, profile.line_user_id)
    if existing is not None:
        return _fill_missing_picture(db, existing, profile)
    try:
        result = (
            db.table("users")
            .insert(
                {
                    "provider": "line",
                    "line_user_id": profile.line_user_id,
                    "display_name": profile.display_name,
                    "picture_url": profile.picture_url,
                }
            )
            .execute()
        )
    except APIError as exc:
        if exc.code != UNIQUE_VIOLATION:
            raise
        logger.info("LINE user created concurrently; reading the existing row")
        winner = _find_line_user(db, profile.line_user_id)
        if winner is None:
            raise AppError(500, "INTERNAL_ERROR", "Failed to save user") from None
        return winner
    return _first_row(result.data)


def create_demo_user(db: Client, display_name: str, language: str) -> dict[str, Any]:
    result = (
        db.table("users")
        .insert({"provider": "demo", "display_name": display_name, "language": language})
        .execute()
    )
    return _first_row(result.data)


def build_login_response(user: dict[str, Any]) -> LoginResponse:
    user_id = int(user["id"])
    token, expires_at = create_access_token(user_id)
    return LoginResponse(
        access_token=token,
        expires_at=expires_at,
        user=AuthUser(
            id=user_id,
            display_name=user.get("display_name") or DEFAULT_LINE_DISPLAY_NAME,
            picture_url=user.get("picture_url"),
            avatar_emoji=user.get("avatar_emoji") or None,
        ),
    )


# --------------------------------------------------------------------------
# Entry points used by the routes
# --------------------------------------------------------------------------


def login_with_line(db: Client, body: LineLoginRequest | None) -> LoginResponse:
    """Checks run in the documented order; LINE is called only after every local check."""
    ensure_line_configured()
    ensure_jwt_configured()

    values: dict[str, str] = {}
    for attr, wire_name in _REQUIRED_LINE_FIELDS:
        value = getattr(body, attr, None) if body is not None else None
        if not isinstance(value, str) or not value.strip():
            raise AppError(400, "INVALID_REQUEST", f"{wire_name} is required", field=wire_name)
        values[attr] = value

    redirect_uri = ensure_redirect_uri_allowed(values["redirect_uri"])
    id_token = exchange_code(values["code"], redirect_uri, values["code_verifier"])
    profile = verify_id_token(id_token, values["nonce"])
    user = get_or_create_line_user(db, profile)
    return build_login_response(user)


def demo_login(db: Client, body: DemoLoginRequest | None) -> LoginResponse:
    """Every call creates a new guest (`provider='demo'`) so testers never share a user."""
    if not get_settings().demo_login_enabled:
        raise AppError(403, "DEMO_LOGIN_DISABLED", "Demo login is disabled")
    ensure_jwt_configured()
    request = body or DemoLoginRequest()
    user = create_demo_user(db, request.display_name, request.language)
    return build_login_response(user)
