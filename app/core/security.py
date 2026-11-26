"""서비스 JWT 발급/검증. LINE·데모 로그인 모두 로그인 성공 후 이 토큰을 발급한다."""

from datetime import timedelta
from typing import Any

import jwt

from app.core.config import settings
from app.core.time import utcnow


def create_access_token(subject: str | int, extra_claims: dict[str, Any] | None = None) -> str:
    now = utcnow()
    payload: dict[str, Any] = {
        "sub": str(subject),
        "iat": now,
        "exp": now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> dict[str, Any]:
    """만료·위조 시 jwt.PyJWTError 계열 예외를 던진다."""
    return jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
