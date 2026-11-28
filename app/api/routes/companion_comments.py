"""Companion post comments (D8a). Thin handlers: the rules live in
`app/services/companion_comments.py`.

Paths are complete here; `app/api/router.py` adds only the `/api` prefix.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from fastapi.routing import APIRoute

from app.core.exceptions import AppError
from app.core.security import CurrentUser, OptionalUser
from app.db.supabase import SupabaseDep
from app.schemas.companion_comment import (
    CompanionComment,
    CompanionCommentCreate,
    CompanionCommentList,
)
from app.services import companion_comments as service
from app.services.concierge import check_rate_limit

MAX_WRITE_BODY_BYTES = 16 * 1024


class CompanionWriteRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            if request.method == "POST":
                body = await _read_bounded_body(request)

                async def receive():
                    return {"type": "http.request", "body": body, "more_body": False}

                request = Request(request.scope, receive)
            return await handler(request)

        return guarded


async def _read_bounded_body(request: Request) -> bytes:
    too_large = AppError(413, "PAYLOAD_TOO_LARGE", "Request body is too large")
    length = request.headers.get("content-length", "").strip()
    if length.isascii() and length.isdecimal():
        length = length.lstrip("0")
        maximum = str(MAX_WRITE_BODY_BYTES)
        if (len(length), length) > (len(maximum), maximum):
            raise too_large
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_WRITE_BODY_BYTES:
            raise too_large
        body.extend(chunk)
    return bytes(body)


def _limit_companion_writer(user_id: CurrentUser) -> int:
    check_rate_limit("companion-writes", str(user_id))
    return user_id


CompanionWriter = Annotated[int, Depends(_limit_companion_writer)]

router = APIRouter(tags=["companion-comments"], route_class=CompanionWriteRoute)

# Ids are Postgres BIGINT: out-of-range values are a 400 here, not a 500 from PostgREST.
BIGINT_MAX = 2**63 - 1
PostId = Annotated[int, Path(alias="postId", ge=1, le=BIGINT_MAX)]
CommentId = Annotated[int, Path(alias="commentId", ge=1, le=BIGINT_MAX)]


@router.get(
    "/companions/{postId}/comments",
    response_model=CompanionCommentList,
    openapi_extra={"security": [{}]},
)
def list_comments(
    post_id: PostId,
    user_id: OptionalUser,
    db: SupabaseDep,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=50),
) -> CompanionCommentList:
    """List public comments. A bearer token is optional and marks the caller's comments."""
    return service.list_comments(db, post_id, user_id, page, size)


@router.post(
    "/companions/{postId}/comments",
    response_model=CompanionComment,
    status_code=201,
)
def create_comment(
    post_id: PostId, body: CompanionCommentCreate, user_id: CompanionWriter, db: SupabaseDep
) -> CompanionComment:
    return service.create_comment(db, post_id, user_id, body)


@router.delete("/companions/{postId}/comments/{commentId}", status_code=204)
def delete_comment(
    post_id: PostId, comment_id: CommentId, user_id: CompanionWriter, db: SupabaseDep
) -> None:
    service.delete_comment(db, post_id, comment_id, user_id)
