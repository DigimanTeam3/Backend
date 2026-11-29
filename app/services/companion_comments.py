"""Companion post comments (D8a): list, create, delete; edit (D17).

Plain PostgREST calls only (`select("*")` with `eq`/`in_`, `insert`, `update`, `delete`), as in
`app/services/companions.py`. Sorting and pagination are done in Python.
"""

from typing import Any

from postgrest.exceptions import APIError
from supabase import Client

from app.core.exceptions import AppError
from app.core.time import parse_datetime, to_kst_iso
from app.schemas.companion import UserSummary
from app.schemas.companion_comment import (
    CompanionComment,
    CompanionCommentCreate,
    CompanionCommentList,
    CompanionCommentUpdate,
)

TABLE = "companion_comments"

# The token's user id has no `users` row (for example, the user was deleted).
FOREIGN_KEY_VIOLATION = "23503"


def _select(db: Client, table: str, **filters: Any) -> list[dict[str, Any]]:
    query = db.table(table).select("*")
    for column, value in filters.items():
        query = query.eq(column, value)
    return query.execute().data or []


def _ensure_post(db: Client, post_id: int) -> None:
    """Same 404 as the post detail (`app/services/companions.py`)."""
    if not _select(db, "companion_posts", id=post_id):
        raise AppError(404, "COMPANION_NOT_FOUND", "Companion post not found")


def _users_by_id(db: Client, user_ids: set[int]) -> dict[int, dict[str, Any]]:
    if not user_ids:
        return {}
    rows = db.table("users").select("*").in_("id", sorted(user_ids)).execute().data or []
    return {row["id"]: row for row in rows}


def _to_model(
    row: dict[str, Any], users: dict[int, dict[str, Any]], user_id: int | None
) -> CompanionComment:
    author = users.get(row["author_id"], {})
    return CompanionComment(
        id=row["id"],
        post_id=row["post_id"],
        author=UserSummary(id=row["author_id"], nickname=author.get("display_name") or ""),
        content=row["content"],
        created_at=to_kst_iso(row["created_at"]),
        is_mine=user_id is not None and row["author_id"] == user_id,
    )


def list_comments(
    db: Client, post_id: int, user_id: int | None, page: int, size: int
) -> CompanionCommentList:
    """Comments of a post, oldest first."""
    _ensure_post(db, post_id)
    rows = sorted(
        _select(db, TABLE, post_id=post_id),
        key=lambda row: (parse_datetime(row["created_at"]), row["id"]),
    )
    start = (page - 1) * size
    window = rows[start : start + size]
    users = _users_by_id(db, {row["author_id"] for row in window})
    return CompanionCommentList(
        items=[_to_model(row, users, user_id) for row in window],
        page=page,
        size=size,
        total=len(rows),
    )


def create_comment(
    db: Client, post_id: int, author_id: int, body: CompanionCommentCreate
) -> CompanionComment:
    _ensure_post(db, post_id)
    try:
        row = (
            db.table(TABLE)
            .insert({"post_id": post_id, "author_id": author_id, "content": body.content})
            .execute()
            .data[0]
        )
    except APIError as exc:
        if exc.code == FOREIGN_KEY_VIOLATION:
            raise AppError(401, "UNAUTHORIZED", "The signed-in user no longer exists") from exc
        raise
    return _to_model(row, _users_by_id(db, {author_id}), author_id)


def _own_comment(db: Client, post_id: int, comment_id: int, user_id: int, action: str) -> None:
    """404 unless the comment is on this post, 403 unless `user_id` wrote it."""
    _ensure_post(db, post_id)
    rows = _select(db, TABLE, id=comment_id, post_id=post_id)
    if not rows:
        raise AppError(404, "COMMENT_NOT_FOUND", "Comment not found")
    if rows[0]["author_id"] != user_id:
        raise AppError(403, "NOT_AUTHOR", f"Only the author can {action} this comment")


def update_comment(
    db: Client, post_id: int, comment_id: int, user_id: int, body: CompanionCommentUpdate
) -> CompanionComment:
    """Only the comment's author may edit it. `created_at` is kept; there is no edited mark."""
    _own_comment(db, post_id, comment_id, user_id, "edit")
    rows = (
        db.table(TABLE)
        .update({"content": body.content})
        .eq("id", comment_id)
        .eq("post_id", post_id)
        .execute()
        .data
    )
    if not rows:  # Deleted between the check and the update.
        raise AppError(404, "COMMENT_NOT_FOUND", "Comment not found")
    return _to_model(rows[0], _users_by_id(db, {user_id}), user_id)


def delete_comment(db: Client, post_id: int, comment_id: int, user_id: int) -> None:
    """Only the comment's author may delete it. A comment of another post is not found."""
    _own_comment(db, post_id, comment_id, user_id, "delete")
    db.table(TABLE).delete().eq("id", comment_id).eq("post_id", post_id).execute()
