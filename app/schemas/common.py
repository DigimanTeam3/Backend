from datetime import datetime
from typing import Annotated, Any, Generic, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict

from app.core.time import to_kst

T = TypeVar("T")

# 응답 시각은 항상 KST(+09:00)로 직렬화 → "2026-11-29T14:00:00+09:00"
KSTDateTime = Annotated[datetime, AfterValidator(to_kst)]


class ORMModel(BaseModel):
    """SQLAlchemy 객체를 그대로 응답 스키마로 변환할 때 상속한다."""

    model_config = ConfigDict(from_attributes=True)


class ErrorResponse(BaseModel):
    code: str
    message: str
    detail: Any = None


class Page(BaseModel, Generic[T]):
    """목록 응답 공통 형식."""

    items: list[T]
    total: int
    page: int
    size: int


class HealthResponse(BaseModel):
    status: str


class UserBrief(ORMModel):
    id: int
    nickname: str
    profile_image: str | None
