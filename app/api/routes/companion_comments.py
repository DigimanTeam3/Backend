"""Companion post comments (D8a). Thin handlers: the rules live in
`app/services/companion_comments.py`.

Paths are complete here; `app/api/router.py` adds only the `/api` prefix.
"""

from typing import Annotated

from fastapi import APIRouter, Path, Query

from app.core.security import CurrentUser, OptionalUser
from app.db.supabase import SupabaseDep
from app.schemas.companion_comment import (
    CompanionComment,
    CompanionCommentCreate,
    CompanionCommentList,
    CompanionCommentUpdate,
)
from app.services import companion_comments as service

router = APIRouter(tags=["companion-comments"])

# Ids are Postgres BIGINT: out-of-range values are a 400 here, not a 500 from PostgREST.
BIGINT_MAX = 2**63 - 1
PostId = Annotated[int, Path(alias="postId", ge=1, le=BIGINT_MAX)]
CommentId = Annotated[int, Path(alias="commentId", ge=1, le=BIGINT_MAX)]


@router.get("/companions/{postId}/comments", response_model=CompanionCommentList)
def list_comments(
    post_id: PostId,
    user_id: OptionalUser,
    db: SupabaseDep,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=50),
) -> CompanionCommentList:
    return service.list_comments(db, post_id, user_id, page, size)


@router.post(
    "/companions/{postId}/comments",
    response_model=CompanionComment,
    status_code=201,
)
def create_comment(
    post_id: PostId, body: CompanionCommentCreate, user_id: CurrentUser, db: SupabaseDep
) -> CompanionComment:
    return service.create_comment(db, post_id, user_id, body)


@router.patch("/companions/{postId}/comments/{commentId}", response_model=CompanionComment)
def update_comment(
    post_id: PostId,
    comment_id: CommentId,
    body: CompanionCommentUpdate,
    user_id: CurrentUser,
    db: SupabaseDep,
) -> CompanionComment:
    return service.update_comment(db, post_id, comment_id, user_id, body)


@router.delete("/companions/{postId}/comments/{commentId}", status_code=204)
def delete_comment(
    post_id: PostId, comment_id: CommentId, user_id: CurrentUser, db: SupabaseDep
) -> None:
    service.delete_comment(db, post_id, comment_id, user_id)
