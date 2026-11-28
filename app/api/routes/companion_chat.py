"""Companion chat routes (D8b). Thin handlers: the rules live in
`app/services/companion_chat.py`.

Paths are complete here; `app/api/router.py` adds only the `/api` prefix.
"""

from fastapi import APIRouter, Query

from app.api.routes.companion_comments import CompanionWriter, CompanionWriteRoute
from app.api.routes.companions import BIGINT_MAX, PostId
from app.core.security import CurrentUser
from app.db.supabase import SupabaseDep
from app.schemas.companion_chat import ChatMessage, ChatMessageCreate, ChatMessageList
from app.services import companion_chat as service

router = APIRouter(tags=["companion-chat"], route_class=CompanionWriteRoute)


@router.get("/companions/{postId}/messages", response_model=ChatMessageList)
def list_chat_messages(
    post_id: PostId,
    user_id: CurrentUser,
    db: SupabaseDep,
    after_id: int = Query(0, alias="afterId", ge=0, le=BIGINT_MAX),
    size: int = Query(50, ge=1, le=100),
) -> ChatMessageList:
    return service.list_messages(db, post_id, user_id, after_id, size)


@router.post("/companions/{postId}/messages", response_model=ChatMessage, status_code=201)
def send_chat_message(
    post_id: PostId, body: ChatMessageCreate, user_id: CompanionWriter, db: SupabaseDep
) -> ChatMessage:
    return service.send_message(db, post_id, user_id, body)
