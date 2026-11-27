"""Companion routes (S06-S08). Thin handlers: the rules live in `app/services/companions.py`.

Paths are complete here; `app/api/router.py` adds only the `/api` prefix.
"""

from typing import Annotated

from fastapi import APIRouter, Path, Query

from app.core.security import CurrentUser, OptionalUser
from app.db.supabase import SupabaseDep
from app.schemas.companion import (
    CompanionListFilter,
    CompanionPostCreate,
    CompanionPostDetail,
    CompanionPostList,
)
from app.services import companions as service

router = APIRouter(tags=["companions"])

# Path parameters are camelCase on the wire, so a bad id reports `field: "postId"`.
# Ids are Postgres BIGINT: out-of-range values are a 400 here, not a 500 from PostgREST.
BIGINT_MAX = 2**63 - 1
EventId = Annotated[int, Path(alias="eventId", ge=1, le=BIGINT_MAX)]
PostId = Annotated[int, Path(alias="postId", ge=1, le=BIGINT_MAX)]
RequestId = Annotated[int, Path(alias="requestId", ge=1, le=BIGINT_MAX)]


@router.get("/events/{eventId}/companions", response_model=CompanionPostList)
def list_companion_posts(
    event_id: EventId,
    user_id: OptionalUser,
    db: SupabaseDep,
    status: CompanionListFilter = "OPEN",
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=50),
) -> CompanionPostList:
    return service.list_posts(db, event_id, user_id, status, page, size)


@router.post(
    "/events/{eventId}/companions",
    response_model=CompanionPostDetail,
    status_code=201,
)
def create_companion_post(
    event_id: EventId, body: CompanionPostCreate, user_id: CurrentUser, db: SupabaseDep
) -> CompanionPostDetail:
    return service.create_post(db, event_id, user_id, body)


@router.get("/companions/{postId}", response_model=CompanionPostDetail)
def get_companion_post(
    post_id: PostId, user_id: CurrentUser, db: SupabaseDep
) -> CompanionPostDetail:
    return service.get_post(db, post_id, user_id)


@router.post(
    "/companions/{postId}/requests",
    response_model=CompanionPostDetail,
    status_code=201,
)
def request_to_join(post_id: PostId, user_id: CurrentUser, db: SupabaseDep) -> CompanionPostDetail:
    return service.request_to_join(db, post_id, user_id)


@router.delete("/companions/{postId}/requests/me", response_model=CompanionPostDetail)
def cancel_my_request(
    post_id: PostId, user_id: CurrentUser, db: SupabaseDep
) -> CompanionPostDetail:
    return service.cancel_my_request(db, post_id, user_id)


@router.post(
    "/companions/{postId}/requests/{requestId}/accept",
    response_model=CompanionPostDetail,
)
def accept_request(
    post_id: PostId, request_id: RequestId, user_id: CurrentUser, db: SupabaseDep
) -> CompanionPostDetail:
    return service.accept_request(db, post_id, request_id, user_id)


@router.post(
    "/companions/{postId}/requests/{requestId}/reject",
    response_model=CompanionPostDetail,
)
def reject_request(
    post_id: PostId, request_id: RequestId, user_id: CurrentUser, db: SupabaseDep
) -> CompanionPostDetail:
    return service.reject_request(db, post_id, request_id, user_id)
