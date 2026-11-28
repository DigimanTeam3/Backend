"""Base schemas for the wire contract: camelCase JSON, paged lists, error body."""

from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """snake_case in Python, camelCase on the wire.

    Requests are accepted by alias (`meetAt`) or by field name (`meet_at`). FastAPI
    serializes response models by alias; when dumping by hand use
    `model_dump(by_alias=True)`.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


class PageResponse[T](CamelModel):
    """List envelope: `{ items, page, size, total }`."""

    items: list[T]
    page: int
    size: int
    total: int


class ApiErrorBody(CamelModel):
    """Error envelope: `{ code, message, field?, detail? }` (None values are omitted)."""

    code: str
    message: str
    field: str | None = None
    detail: dict[str, Any] | None = None
