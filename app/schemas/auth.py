"""Auth wire models (S01): LINE login, demo login and the shared login response."""

from typing import Literal

from pydantic import Field, field_validator

from app.schemas.base import CamelModel


class AuthorizeUrlResponse(CamelModel):
    """`GET /api/auth/line/authorize-url` -> `{ url, state, nonce }`."""

    url: str
    state: str
    nonce: str


class LineLoginRequest(CamelModel):
    """`POST /api/auth/line` body.

    Every field is optional here so that the route can answer a missing or blank
    field with `400 INVALID_REQUEST` (and `field`) instead of `VALIDATION_ERROR`.
    """

    code: str | None = None
    redirect_uri: str | None = None
    code_verifier: str | None = None
    nonce: str | None = None


class DemoLoginRequest(CamelModel):
    """`POST /api/auth/demo-login` body (optional as a whole)."""

    display_name: str = Field(default="ゲスト", min_length=1, max_length=50)
    language: Literal["ja", "ko"] = "ja"

    @field_validator("display_name")
    @classmethod
    def _strip_display_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("displayName must not be blank")
        return stripped


class AuthUser(CamelModel):
    id: int
    display_name: str
    picture_url: str | None = None
    # D18: one emoji the client shows instead of the picture when it is set. Last key.
    avatar_emoji: str | None = None


class LoginResponse(CamelModel):
    """`{ accessToken, expiresAt (KST +09:00), user: { id, displayName, pictureUrl } }`."""

    # D18: `user` also carries `avatarEmoji` as its last key (the docstring is the schema
    # description in the OpenAPI document and is kept as it was).

    access_token: str
    expires_at: str
    user: AuthUser
