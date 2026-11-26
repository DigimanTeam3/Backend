"""라우터에서 Depends로 주입하는 공통 의존성."""

from typing import Annotated

import jwt
from fastapi import Depends, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.exceptions import AppError
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models import User

DbSession = Annotated[Session, Depends(get_db)]

# auto_error=False: 토큰이 없을 때 FastAPI 기본 403 대신 우리 401 에러 형식으로 처리하기 위함.
bearer_scheme = HTTPBearer(auto_error=False)
BearerCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)]


def _user_from_token(db: Session, token: str) -> User:
    try:
        user_id = int(decode_access_token(token)["sub"])
    except (jwt.PyJWTError, KeyError, ValueError) as exc:
        raise AppError(401, "INVALID_TOKEN", "토큰이 만료되었거나 올바르지 않습니다.") from exc
    user = db.get(User, user_id)
    if user is None:
        raise AppError(401, "INVALID_TOKEN", "토큰의 사용자를 찾을 수 없습니다.")
    return user


def get_current_user(db: DbSession, credentials: BearerCredentials) -> User:
    if credentials is None:
        raise AppError(401, "UNAUTHORIZED", "로그인이 필요합니다.")
    return _user_from_token(db, credentials.credentials)


def get_optional_user(db: DbSession, credentials: BearerCredentials) -> User | None:
    """로그인 없이도 쓸 수 있는 API용. 토큰을 보냈는데 잘못됐으면 401 (프론트가 로그아웃 처리하도록)."""
    if credentials is None:
        return None
    return _user_from_token(db, credentials.credentials)


CurrentUser = Annotated[User, Depends(get_current_user)]
OptionalUser = Annotated[User | None, Depends(get_optional_user)]


class PageParams:
    def __init__(
        self,
        page: Annotated[int, Query(ge=1)] = 1,
        size: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> None:
        self.page = page
        self.size = size

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.size


Pagination = Annotated[PageParams, Depends()]
