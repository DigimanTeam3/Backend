"""Companion post comments (D8a): list, create, delete.

Plain PostgREST calls only (`select("*")` with `eq`/`in_`, `insert`, `delete`), as in
`app/services/companions.py`. Sorting, pagination and the exact total are requested from PostgREST.
"""

from typing import Any

from postgrest.exceptions import APIError
from supabase import Client

from app.core.exceptions import AppError
from app.core.time import to_kst_iso
from app.schemas.companion import UserSummary
from app.schemas.companion_comment import (
    CompanionComment,
    CompanionCommentCreate,
    CompanionCommentList,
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
    start = (page - 1) * size
    def query():
        return db.table(TABLE).select("*", count="exact").eq("post_id", post_id)

    try:
        # PostgreSQL offsets are signed bigint. Route pages have no such upper bound.
        if start > 2**63 - 1:
            result = query().limit(0).execute()
        else:
            result = (
                query().order("created_at").order("id").range(start, start + size - 1).execute()
            )
        rows = result.data or []
    except APIError as exc:
        if exc.code != "PGRST103":
            raise
        result = query().limit(0).execute()
        rows = []
    users = _users_by_id(db, {row["author_id"] for row in rows})
    return CompanionCommentList(
        items=[_to_model(row, users, user_id) for row in rows],
        page=page,
        size=size,
        total=result.count or 0,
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


def delete_comment(db: Client, post_id: int, comment_id: int, user_id: int) -> None:
    """Only the comment's author may delete it. A comment of another post is not found."""
    _ensure_post(db, post_id)
    rows = _select(db, TABLE, id=comment_id, post_id=post_id)
    if not rows:
        raise AppError(404, "COMMENT_NOT_FOUND", "Comment not found")
    if rows[0]["author_id"] != user_id:
        raise AppError(403, "NOT_AUTHOR", "Only the author can delete this comment")
    db.table(TABLE).delete().eq("id", comment_id).eq("post_id", post_id).execute()
