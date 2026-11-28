"""Companion chat (D8b): one private room per companion post.

Members are the post author plus every accepted requester. Acceptance is read from
`companion_members`: the `accept_companion_request` RPC inserts the seat row in the same
transaction that marks the request ACCEPTED, and the post detail counts members the same
way. A cancelled request is deleted, a rejected one never gets a seat, so neither is a
member. The room opens with the first accepted member; nothing is stored to create it.
"""

from typing import Any

from postgrest.exceptions import APIError
from supabase import Client

from app.core.exceptions import AppError
from app.core.time import to_kst_iso
from app.schemas.companion_chat import ChatMessage, ChatMessageCreate, ChatMessageList
from app.services.companions import (
    FOREIGN_KEY_VIOLATION,
    _get_post,
    _select,
    _unknown_user,
    _user_summary,
    _users_by_id,
)


def _require_member(db: Client, post_id: int, user_id: int) -> None:
    """404 unknown post, 403 `CHAT_NOT_MEMBER`, 409 `CHAT_NOT_OPEN` (author, nobody accepted)."""
    post = _get_post(db, post_id)
    author_id = post["author_id"]
    member_ids = {row["user_id"] for row in _select(db, "companion_members", post_id=post_id)}
    accepted = member_ids - {author_id}
    if user_id == author_id:
        if not accepted:
            raise AppError(409, "CHAT_NOT_OPEN", "The chat opens once a request is accepted")
        return
    if user_id not in accepted:
        raise AppError(403, "CHAT_NOT_MEMBER", "Only the author and accepted members can chat")


def _to_models(db: Client, rows: list[dict[str, Any]], user_id: int) -> list[ChatMessage]:
    users = _users_by_id(db, {row["sender_id"] for row in rows})
    return [
        ChatMessage(
            id=row["id"],
            post_id=row["post_id"],
            sender=_user_summary(users, row["sender_id"]),
            content=row["content"],
            created_at=to_kst_iso(row["created_at"]),
            is_mine=row["sender_id"] == user_id,
        )
        for row in rows
    ]


def list_messages(
    db: Client, post_id: int, user_id: int, after_id: int, size: int
) -> ChatMessageList:
    """Messages with `id > after_id`, ascending; one extra row tells whether more exist."""
    _require_member(db, post_id, user_id)
    rows = (
        db.table("chat_messages")
        .select("*")
        .eq("post_id", post_id)
        .gt("id", after_id)
        .order("id")
        .limit(size + 1)
        .execute()
        .data
        or []
    )
    return ChatMessageList(items=_to_models(db, rows[:size], user_id), has_more=len(rows) > size)


def send_message(db: Client, post_id: int, user_id: int, body: ChatMessageCreate) -> ChatMessage:
    _require_member(db, post_id, user_id)
    try:
        row = (
            db.table("chat_messages")
            .insert({"post_id": post_id, "sender_id": user_id, "content": body.content})
            .execute()
            .data[0]
        )
    except APIError as exc:
        if exc.code == FOREIGN_KEY_VIOLATION:
            raise _unknown_user(exc) from exc
        raise
    return _to_models(db, [row], user_id)[0]
