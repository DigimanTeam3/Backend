"""`POST /api/uploads/images`: one image in a multipart body, stored in Supabase Storage.

The route parses the body itself instead of declaring `file: UploadFile`. Starlette's
default form parsing spools parts over 1 MB to a temporary file on disk; here the body
is streamed through a hard byte cap and parsed with a spool limit above that cap, so
the upload never leaves memory and never exceeds the cap (INV-1, ruling R12).
"""

from collections.abc import AsyncGenerator
from contextlib import aclosing

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.core.exceptions import AppError
from app.core.security import CurrentUser
from app.db.supabase import SupabaseDep
from app.schemas.base import CamelModel
from app.services.storage import MAX_IMAGE_BYTES, upload_image

router = APIRouter(tags=["uploads"])

# Room for the multipart boundary and part headers around a file of exactly MAX_IMAGE_BYTES.
_BODY_CAP = MAX_IMAGE_BYTES + 64 * 1024


class UploadResponse(CamelModel):
    url: str


class _InMemoryMultiPartParser(MultiPartParser):
    # Above the body cap, so the SpooledTemporaryFile behind each part never rolls to disk.
    spool_max_size = _BODY_CAP + 1


def _too_large() -> AppError:
    return AppError(413, "FILE_TOO_LARGE", "Image exceeds the 10 MB limit")


def _file_required(message: str) -> AppError:
    return AppError(400, "VALIDATION_ERROR", f"file: {message}", field="file")


async def _capped_stream(request: Request) -> AsyncGenerator[bytes, None]:
    """Yield the request body, raising 413 as soon as more than `_BODY_CAP` bytes arrive."""
    received = 0
    async with aclosing(request.stream()) as stream:
        async for chunk in stream:
            received += len(chunk)
            if received > _BODY_CAP:
                raise _too_large()
            yield chunk


def _declared_length_too_large(request: Request) -> bool:
    raw = request.headers.get("content-length", "").strip()
    # A malformed value is left to the streaming cap rather than trusted.
    return raw.isascii() and raw.isdigit() and int(raw) > _BODY_CAP


_OPENAPI_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}},
                }
            }
        },
    }
}


@router.post(
    "/uploads/images",
    status_code=201,
    response_model=UploadResponse,
    openapi_extra=_OPENAPI_BODY,
)
async def upload_image_route(
    request: Request,
    user_id: CurrentUser,
    supabase: SupabaseDep,
) -> UploadResponse:
    """Upload a JPEG, PNG, GIF, WebP, HEIC or HEIF image of at most 10 MB."""
    if _declared_length_too_large(request):
        raise _too_large()

    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if media_type != "multipart/form-data":
        raise _file_required("a multipart/form-data body is required")

    parser = _InMemoryMultiPartParser(
        request.headers, _capped_stream(request), max_files=1, max_fields=8
    )
    try:
        # An AppError from the capped stream is not a FormParserError, so the parser re-raises
        # it unchanged and the client gets the 413.
        form = await parser.parse()
    except MultiPartException:
        raise _file_required("the multipart body is malformed") from None

    try:
        part = form.get("file")
        if not isinstance(part, UploadFile):
            raise _file_required("an image file is required")
        data = await part.read()
        filename = part.filename
        content_type = part.content_type
    finally:
        await form.close()

    if not data:
        raise _file_required("the image file is empty")

    # supabase-py is blocking; keep it off the event loop.
    url = await run_in_threadpool(
        upload_image,
        supabase,
        user_id=user_id,
        data=data,
        filename=filename,
        content_type=content_type,
    )
    return UploadResponse(url=url)
