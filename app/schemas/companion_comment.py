"""Companion post comments (D8a) request and response models.

The author shape is the post's own `UserSummary`, so both screens render a person the same way.
"""

from pydantic import field_validator

from app.schemas.base import CamelModel, PageResponse
from app.schemas.companion import UserSummary

COMMENT_MAX_LENGTH = 200


class CompanionCommentCreate(CamelModel):
    """Body of `POST /companions/{postId}/comments`. A failure is a 400 `VALIDATION_ERROR`."""

    content: str

    @field_validator("content")
    @classmethod
    def check_content(cls, value: str) -> str:
        """1-200 characters (code points) after stripping surrounding whitespace."""
        value = value.strip()
        if not value:
            raise ValueError("content must not be empty")
        if len(value) > COMMENT_MAX_LENGTH:
            raise ValueError(f"content must be at most {COMMENT_MAX_LENGTH} characters")
        return value


class CompanionCommentUpdate(CompanionCommentCreate):
    """Body of `PATCH /companions/{postId}/comments/{commentId}`: the same rule as creating."""


class CompanionComment(CamelModel):
    id: int
    post_id: int
    author: UserSummary
    content: str
    created_at: str
    is_mine: bool


class CompanionCommentList(PageResponse[CompanionComment]):
    """`{ items, page, size, total }`, oldest first."""
