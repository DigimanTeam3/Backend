"""Companion chat (D8b) request and response models.

One private room per companion post. `sender` reuses the post author's shape
(`UserSummary` from `app/schemas/companion.py`).
"""

from pydantic import field_validator

from app.schemas.base import CamelModel
from app.schemas.companion import UserSummary

CONTENT_MAX_LENGTH = 500


class ChatMessageCreate(CamelModel):
    """Body of `POST /companions/{postId}/messages`. A failure is a 400 `VALIDATION_ERROR`."""

    content: str

    @field_validator("content")
    @classmethod
    def check_content(cls, value: str) -> str:
        """1-500 characters (code points) after stripping surrounding whitespace."""
        value = value.strip()
        if not value:
            raise ValueError("content must not be empty")
        if len(value) > CONTENT_MAX_LENGTH:
            raise ValueError(f"content must be at most {CONTENT_MAX_LENGTH} characters")
        return value


class ChatMessage(CamelModel):
    id: int
    post_id: int
    sender: UserSummary
    content: str
    created_at: str
    is_mine: bool


class ChatMessageList(CamelModel):
    """`{ items, hasMore }`, ascending by `id`. Poll with `afterId` = the last id seen."""

    items: list[ChatMessage]
    has_more: bool
