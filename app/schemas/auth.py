from pydantic import BaseModel, Field

from app.core.enums import Language
from app.schemas.user import UserOut


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int  # 초
    user: UserOut
    is_new_user: bool


class LineAuthorizeUrl(BaseModel):
    url: str
    state: str  # 프론트가 sessionStorage에 보관했다가 callback의 state와 비교
    nonce: str  # 로그인 요청(/auth/line)에 그대로 보냄


class LineLoginRequest(BaseModel):
    code: str = Field(min_length=1, max_length=512)
    redirect_uri: str = Field(min_length=1, max_length=500)
    nonce: str | None = Field(None, max_length=128)


class DemoLoginRequest(BaseModel):
    language: Language = Language.ja
