import secrets

from fastapi import APIRouter, Query
from sqlalchemy import select

from app.api.deps import DbSession
from app.core.config import settings
from app.core.enums import AuthProvider
from app.core.exceptions import AppError
from app.core.security import create_access_token
from app.models import User
from app.schemas.auth import DemoLoginRequest, LineAuthorizeUrl, LineLoginRequest, TokenResponse
from app.schemas.user import UserOut
from app.services import line_auth

router = APIRouter(prefix="/auth", tags=["auth"])


def _token_response(user: User, is_new: bool) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(user.id),
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        user=UserOut.model_validate(user),
        is_new_user=is_new,
    )


@router.get("/line/authorize-url", response_model=LineAuthorizeUrl)
def line_authorize_url(redirect_uri: str = Query(max_length=500)) -> LineAuthorizeUrl:
    """LINE 로그인 페이지 URL과 state·nonce 발급. 프론트는 state를 보관했다가 callback에서 비교한다."""
    url, state, nonce = line_auth.build_authorize_url(redirect_uri)
    return LineAuthorizeUrl(url=url, state=state, nonce=nonce)


@router.post("/line", response_model=TokenResponse)
def line_login(body: LineLoginRequest, db: DbSession) -> TokenResponse:
    """LINE 인가 코드로 로그인. 처음이면 계정을 만든다."""
    profile = line_auth.login_with_code(body.code, body.redirect_uri, body.nonce)

    user = db.scalar(select(User).where(User.line_user_id == profile.user_id))
    is_new = user is None
    if user is None:
        user = User(
            provider=AuthProvider.line,
            line_user_id=profile.user_id,
            nickname=(profile.name or "LINE User")[:50],
            profile_image=profile.picture,
            email=profile.email,
        )
        db.add(user)
    elif profile.email and not user.email:
        user.email = profile.email
    db.commit()
    db.refresh(user)
    return _token_response(user, is_new)


@router.post("/demo-login", response_model=TokenResponse, status_code=201)
def demo_login(db: DbSession, body: DemoLoginRequest | None = None) -> TokenResponse:
    """가입 없이 체험할 수 있는 게스트 계정을 새로 만든다 (심사위원·개발 테스트용).

    요청마다 새 계정이라 체험자끼리 인증·뱃지·카드가 섞이지 않는다.
    """
    if not settings.DEMO_LOGIN_ENABLED:
        raise AppError(403, "DEMO_LOGIN_DISABLED", "데모 로그인이 비활성화되어 있습니다.")
    body = body or DemoLoginRequest()
    user = User(provider=AuthProvider.demo, nickname=f"Guest-{secrets.token_hex(2).upper()}", language=body.language)
    db.add(user)
    db.commit()
    db.refresh(user)
    return _token_response(user, True)
