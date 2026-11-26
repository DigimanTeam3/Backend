from pydantic import BaseModel, Field

from app.schemas.common import KSTDateTime, UserBrief


class RecruitmentCreate(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=2000)
    image: str | None = Field(None, max_length=500)


class RecruitmentUpdate(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=100)
    content: str | None = Field(None, min_length=1, max_length=2000)
    image: str | None = Field(None, max_length=500)


class RecruitmentOut(BaseModel):
    id: int
    event_id: int
    event_name: str
    author: UserBrief
    title: str
    content: str
    image: str | None
    comment_count: int
    is_mine: bool
    created_at: KSTDateTime
    updated_at: KSTDateTime


class CommentCreate(BaseModel):
    content: str = Field(min_length=1, max_length=500)


class CommentOut(BaseModel):
    id: int
    recruitment_id: int
    author: UserBrief
    content: str
    is_mine: bool
    created_at: KSTDateTime
