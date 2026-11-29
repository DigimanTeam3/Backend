"""Service JWT (HS256). LINE login and demo login both end by issuing this token.

`CurrentUser`, `OptionalUser` and `LenientUser` resolve to the integer user id in the token and do
no database lookup. The secret is read at call time, never at import time, and
neither the secret nor a token is ever logged.
"""

from datetime import timedelta
from typing import Annotated, Any

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.time import to_kst, utcnow

ALGORITHM = "HS256"

# auto_error=False: the dependencies below answer with the `{code, message}` contract themselves.
_bearer_scheme = HTTPBearer(auto_error=False, description="Service access token")


def _unauthorized(message: str) -> AppError:
    return AppError(401, "UNAUTHORIZED", message, headers={"WWW-Authenticate": "Bearer"})


def _secret() -> str:
    secret = get_settings().jwt_secret_key
    if not secret:
        raise AppError(503, "JWT_NOT_CONFIGURED", "JWT_SECRET_KEY is not configured")
    return secret


def create_access_token(user_id: int) -> tuple[str, str]:
    """Issue a token for a user. Returns `(token, expires_at)` with `expires_at` in KST ISO-8601."""
    secret = _secret()
    issued_at = utcnow().replace(microsecond=0)
    expires_at = issued_at + timedelta(minutes=get_settings().access_token_expire_minutes)
    payload: dict[str, Any] = {"sub": str(user_id), "iat": issued_at, "exp": expires_at}
    token = jwt.encode(payload, secret, algorithm=ALGORITHM)
    return token, to_kst(expires_at).isoformat(timespec="seconds")


def decode_access_token(token: str) -> int:
    """Return the user id of a valid token. Any failure raises `AppError(401, "UNAUTHORIZED")`."""
    secret = _secret()
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            options={"require": ["sub", "exp"]},
        )
    except jwt.ExpiredSignatureError:
        raise _unauthorized("Access token has expired") from None
    except jwt.PyJWTError:
        raise _unauthorized("Invalid access token") from None

    subject = payload.get("sub")
    if not (isinstance(subject, str) and subject.isascii() and subject.isdigit()):
        raise _unauthorized("Invalid access token")
    return int(subject)


def get_current_user_id(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
) -> int:
    """Require a valid bearer token. Missing or invalid -> 401 `UNAUTHORIZED`."""
    if credentials is None:
        raise _unauthorized("Authentication required")
    return decode_access_token(credentials.credentials)


def get_optional_user_id(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
) -> int | None:
    """No `Authorization` header -> None. A header that is present but invalid is still a 401."""
    if credentials is None:
        if request.headers.get("Authorization"):
            raise _unauthorized("Invalid authorization header")
        return None
    return decode_access_token(credentials.credentials)


def get_lenient_user_id(request: Request) -> int | None:
    """`GET /api/events` only (D13): any token problem means "not signed in", never a 401.

    The list was public before it read a token, so a browser may send an expired or broken
    one and must keep getting the answer it got before. The header is read here directly,
    not through `_bearer_scheme`, so the operation gains no security entry in OpenAPI.
    """
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        return decode_access_token(token)
    except AppError:  # expired, invalid, or JWT_SECRET_KEY not configured
        return None


CurrentUser = Annotated[int, Depends(get_current_user_id)]
OptionalUser = Annotated[int | None, Depends(get_optional_user_id)]
LenientUser = Annotated[int | None, Depends(get_lenient_user_id)]
