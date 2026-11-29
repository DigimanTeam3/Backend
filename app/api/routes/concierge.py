"""AI concierge (S16), 予約券 saved conditions (S17) and notifications (S18) routes.

Thin handlers: the rules live in `app/services/concierge.py`. The two public concierge
routes run their rate limit as a route dependency, so it is counted before the body is
read or validated, and they parse the body themselves:
- `/concierge/transcribe` streams the multipart body through a hard byte cap and parses
  it with a spool limit above that cap, so the audio never leaves memory (INV-8).
  Starlette's default form parsing would spool a part over 1 MB to a temporary file.
- `/concierge/messages` validates its JSON after the limiter, reusing the app's
  `400 VALIDATION_ERROR` handler.

The rate-limit key is `request.client.host`. This code never reads `X-Forwarded-For`;
uvicorn does, for trusted forwarders only, and puts the forwarded address in
`request.client`. The container starts uvicorn with `--proxy-headers` and trusts the
platform proxy (`FORWARDED_ALLOW_IPS`, default `*`, see `Dockerfile`), so each user
behind the hosting proxy gets their own bucket. With `*` uvicorn uses the leftmost
entry, which a client can pre-fill; narrowing the variable to the proxy range closes that.
"""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.security import CurrentUser
from app.db.supabase import SupabaseDep
from app.schemas.concierge import (
    ConciergeMessageRequest,
    ConciergeMessageResponse,
    ConciergeSpeechRequest,
    Notification,
    NotificationListResponse,
    SavedCondition,
    SavedConditionCreate,
    SavedConditionListResponse,
    TranscribeResponse,
)
from app.schemas.event_helper import EventHelperRequest, EventHelperResponse
from app.services import concierge as service
from app.services.event_helper import answer_event_question

router = APIRouter(tags=["concierge"])

# Room for the multipart boundary and part headers around a clip of exactly MAX_AUDIO_BYTES.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
# text (500 chars) + 20 history turns of 2000 chars, UTF-8, with JSON overhead.
MAX_MESSAGE_BODY_BYTES = 256 * 1024
# 600 characters, each up to a 6-byte JSON escape, with room to spare.
MAX_SPEECH_BODY_BYTES = 8 * 1024

ConditionId = Annotated[str, Path(alias="conditionId")]
NotificationId = Annotated[str, Path(alias="notificationId")]


def _client_key(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"


def _limit_transcribe(request: Request) -> None:
    service.check_rate_limit("transcribe", _client_key(request))


def _limit_messages(request: Request) -> None:
    service.check_rate_limit("messages", _client_key(request))


def _limit_speech(request: Request) -> None:
    limit = get_settings().speech_rate_limit_per_minute
    service.check_rate_limit("speech", _client_key(request), limit)


def _declared_length(request: Request) -> int | None:
    raw = request.headers.get("content-length", "").strip()
    # A malformed value is left to the streaming cap rather than trusted.
    return int(raw) if raw.isascii() and raw.isdigit() else None


async def _capped_stream(
    request: Request, cap: int, too_large: AppError
) -> AsyncGenerator[bytes, None]:
    """Yield the request body, raising `too_large` as soon as more than `cap` bytes arrive."""
    received = 0
    async with aclosing(request.stream()) as stream:
        async for chunk in stream:
            received += len(chunk)
            if received > cap:
                raise too_large
            yield chunk


class _InMemoryMultiPartParser(MultiPartParser):
    def __init__(self, request: Request, body_cap: int) -> None:
        super().__init__(
            request.headers,
            _capped_stream(request, body_cap, service.audio_too_large()),
            max_files=1,
            max_fields=8,
        )
        # Above the body cap, so the SpooledTemporaryFile behind the part never rolls to disk.
        self.spool_max_size = body_cap + 1


async def _read_audio_part(request: Request) -> tuple[bytes, str | None, str | None]:
    """`(bytes, filename, content type)` of the `audio` part, parsed fully in memory."""
    body_cap = service.MAX_AUDIO_BYTES + MULTIPART_OVERHEAD_BYTES
    declared = _declared_length(request)
    if declared is not None and declared > body_cap:
        raise service.audio_too_large()

    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "multipart/form-data":
        raise service.audio_invalid("a multipart/form-data body is required")

    parser = _InMemoryMultiPartParser(request, body_cap)
    try:
        # An AppError from the capped stream is not a FormParserError, so the parser
        # re-raises it unchanged and the client gets the 413.
        form = await parser.parse()
    except MultiPartException:
        raise service.audio_invalid("the multipart body is malformed") from None

    try:
        part = form.get("audio")
        if not isinstance(part, UploadFile):
            raise service.audio_invalid("an audio file is required")
        if part.size is not None and part.size > service.MAX_AUDIO_BYTES:
            raise service.audio_too_large()
        return await part.read(), part.filename, part.content_type
    finally:
        await form.close()


_AUDIO_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["audio"],
                    "properties": {"audio": {"type": "string", "format": "binary"}},
                }
            }
        },
    }
}

_MESSAGES_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["text"],
                    "properties": {
                        "text": {"type": "string", "minLength": 1, "maxLength": 500},
                        "history": {
                            "type": "array",
                            "maxItems": 20,
                            "items": {
                                "type": "object",
                                "required": ["role", "content"],
                                "properties": {
                                    "role": {"type": "string", "enum": ["user", "assistant"]},
                                    "content": {
                                        "type": "string",
                                        "minLength": 1,
                                        "maxLength": 2000,
                                    },
                                    "text": {
                                        "type": "string",
                                        "minLength": 1,
                                        "maxLength": 2000,
                                        "description": (
                                            "frontend alias of content, accepted in its place"
                                        ),
                                    },
                                },
                            },
                        },
                    },
                }
            }
        },
    }
}


@router.post(
    "/concierge/transcribe",
    response_model=TranscribeResponse,
    dependencies=[Depends(_limit_transcribe)],
    openapi_extra=_AUDIO_OPENAPI,
)
async def transcribe_audio(request: Request) -> TranscribeResponse:
    """Japanese speech to text. webm, mp4, m4a, wav or ogg, at most 1 MB; never stored."""
    data, filename, content_type = await _read_audio_part(request)
    try:
        return await service.transcribe(data, filename, content_type)
    finally:
        del data


@router.post(
    "/concierge/messages",
    response_model=ConciergeMessageResponse,
    dependencies=[Depends(_limit_messages)],
    openapi_extra=_MESSAGES_OPENAPI,
)
async def concierge_message(request: Request, db: SupabaseDep) -> ConciergeMessageResponse:
    """Recommend real events for a request in Japanese; falls back to keyword search."""
    too_large = AppError(413, "PAYLOAD_TOO_LARGE", "Request body is too large")
    declared = _declared_length(request)
    if declared is not None and declared > MAX_MESSAGE_BODY_BYTES:
        raise too_large
    body = b"".join(
        [chunk async for chunk in _capped_stream(request, MAX_MESSAGE_BODY_BYTES, too_large)]
    )
    try:
        payload = ConciergeMessageRequest.model_validate_json(body)
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]
        raise RequestValidationError(errors) from None
    return await service.answer_message(db, payload)


@router.post(
    "/concierge/helper",
    response_model=EventHelperResponse,
    dependencies=[Depends(_limit_messages)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": EventHelperRequest.model_json_schema()}},
        },
    },
)
async def event_helper(request: Request, db: SupabaseDep) -> EventHelperResponse:
    """Answer a bounded question about one event using its published facts."""
    cap = 4096
    too_large = AppError(413, "PAYLOAD_TOO_LARGE", "Request body is too large")
    declared = _declared_length(request)
    if declared is not None and declared > cap:
        raise too_large
    body = b"".join([chunk async for chunk in _capped_stream(request, cap, too_large)])
    try:
        payload = EventHelperRequest.model_validate_json(body)
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]
        raise RequestValidationError(errors) from None
    return await answer_event_question(db, payload.event_id, payload.question)


@router.post(
    "/concierge/speech",
    response_class=Response,
    dependencies=[Depends(_limit_speech)],
    responses={
        200: {
            "description": "The text read aloud (mp3)",
            "content": {"audio/mpeg": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ConciergeSpeechRequest.model_json_schema()}},
        },
    },
)
async def concierge_speech(request: Request) -> Response:
    """A text read aloud in a natural Japanese voice, as mp3; never stored or logged."""
    too_large = AppError(413, "PAYLOAD_TOO_LARGE", "Request body is too large")
    declared = _declared_length(request)
    if declared is not None and declared > MAX_SPEECH_BODY_BYTES:
        raise too_large
    body = b"".join(
        [chunk async for chunk in _capped_stream(request, MAX_SPEECH_BODY_BYTES, too_large)]
    )
    try:
        payload = ConciergeSpeechRequest.model_validate_json(body)
    except ValidationError as exc:
        errors = [{**error, "loc": ("body", *error["loc"])} for error in exc.errors()]
        raise RequestValidationError(errors) from None
    audio = await service.speak(payload.text)
    return Response(content=audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@router.get("/saved-conditions", response_model=SavedConditionListResponse)
def list_saved_conditions(user_id: CurrentUser, db: SupabaseDep) -> SavedConditionListResponse:
    return service.list_saved_conditions(db, user_id)


@router.post("/saved-conditions", response_model=SavedCondition, status_code=201)
def create_saved_condition(
    body: SavedConditionCreate, user_id: CurrentUser, db: SupabaseDep
) -> SavedCondition:
    return service.create_saved_condition(db, user_id, body)


@router.delete("/saved-conditions/{conditionId}", status_code=204, response_class=Response)
def delete_saved_condition(
    condition_id: ConditionId, user_id: CurrentUser, db: SupabaseDep
) -> Response:
    service.delete_saved_condition(db, user_id, condition_id)
    return Response(status_code=204)


@router.get("/notifications", response_model=NotificationListResponse)
def list_notifications(user_id: CurrentUser, db: SupabaseDep) -> NotificationListResponse:
    return service.list_notifications(db, user_id)


@router.get("/notifications/{notificationId}", response_model=Notification)
def get_notification(
    notification_id: NotificationId, user_id: CurrentUser, db: SupabaseDep
) -> Notification:
    return service.get_notification(db, user_id, notification_id)
