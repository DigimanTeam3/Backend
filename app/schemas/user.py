from pydantic import BaseModel, Field

from app.core.enums import AuthProvider, Language
from app.schemas.common import KSTDateTime, ORMModel


class UserOut(ORMModel):
    id: int
    provider: AuthProvider
    nickname: str
    email: str | None
    language: Language
    profile_image: str | None
    bio: str | None
    is_admin: bool
    created_at: KSTDateTime


class UserUpdate(BaseModel):
    """보낸 필드만 수정. profile_image는 /uploads/images로 받은 URL."""

    nickname: str | None = Field(None, min_length=1, max_length=30)
    bio: str | None = Field(None, max_length=300)
    profile_image: str | None = Field(None, max_length=500)
    language: Language | None = None


class MySummary(BaseModel):
    participated_event_count: int
    verified_event_count: int
    participation_badge_count: int
    complete_badge_count: int
    experience_card_count: int
    recruitment_count: int
