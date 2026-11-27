"""Image uploads to the Supabase Storage bucket (`settings.supabase_storage_bucket`).

Bytes go straight from memory to Storage: nothing is written to local disk, and no
other image host is used (INV-1). Objects are stored as `uploads/{user_id}/{uuid}.{ext}`
and the returned URL is the bucket's public object URL.
"""

import logging
import re
import uuid

import httpx
from storage3.utils import StorageException
from supabase import Client

from app.core.config import get_settings
from app.core.exceptions import AppError

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10485760; exactly this many bytes is accepted

# The bucket's allowed MIME types (migration 0006), mapped to the stored extension.
_MIME_TO_EXT: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/heic": "heic",
    "image/heif": "heif",
}

# Used only when the client sends no useful type: browsers often send HEIC as
# `application/octet-stream` or an empty type.
_EXT_TO_MIME: dict[str, str] = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "heic": "image/heic",
    "heif": "image/heif",
}

_GENERIC_TYPES = frozenset({"", "application/octet-stream"})

# Object keys we create are `uploads/<int>/<uuid>.<ext>`; anything outside this charset is
# rejected so encoded dot segments or query strings cannot slip through.
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")

_UPLOAD_PREFIX = "uploads"


def _bucket() -> str:
    return get_settings().supabase_storage_bucket


def _resolve_mime(filename: str | None, content_type: str | None) -> str:
    """Pick the MIME type to store, or raise 400 UNSUPPORTED_IMAGE_TYPE."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in _MIME_TO_EXT:
        return ct
    if ct in _GENERIC_TYPES and filename and "." in filename:
        ext = filename.rsplit(".", 1)[1].strip().lower()
        mime = _EXT_TO_MIME.get(ext)
        if mime is not None:
            return mime
    raise AppError(400, "UNSUPPORTED_IMAGE_TYPE", "Unsupported image type", field="file")


def is_public_storage_url(client: Client, url: str) -> bool:
    """True when `url` is a public object URL under `uploads/` in the configured bucket."""
    if not isinstance(url, str) or not url:
        return False
    try:
        # Pure string building (no network), so this always matches what upload_image returns.
        prefix = client.storage.from_(_bucket()).get_public_url(_UPLOAD_PREFIX) + "/"
    except ValueError:
        return False
    if not url.startswith(prefix):
        return False
    segments = url[len(prefix) :].split("/")
    return all(
        _SAFE_SEGMENT.fullmatch(segment) is not None and segment not in (".", "..")
        for segment in segments
    )


def upload_image(
    client: Client,
    *,
    user_id: int,
    data: bytes,
    filename: str | None,
    content_type: str | None,
) -> str:
    """Validate type then size, upload the bytes, return the public URL.

    Raises AppError (400/413/502).
    """
    if not data:
        raise AppError(400, "VALIDATION_ERROR", "file: an image file is required", field="file")
    mime = _resolve_mime(filename, content_type)
    if len(data) > MAX_IMAGE_BYTES:
        raise AppError(413, "FILE_TOO_LARGE", "Image exceeds the 10 MB limit")

    path = f"{_UPLOAD_PREFIX}/{user_id}/{uuid.uuid4()}.{_MIME_TO_EXT[mime]}"
    bucket = client.storage.from_(_bucket())
    try:
        # Always pass content-type: storage3 otherwise sends text/plain, which the bucket rejects.
        bucket.upload(path, bytes(data), {"content-type": mime, "upsert": "false"})
    except (StorageException, httpx.HTTPError) as exc:
        # The exception text can hold the project URL or bucket details; log class and status only.
        logger.warning(
            "Image upload failed: %s (status=%s)", type(exc).__name__, getattr(exc, "status", None)
        )
        raise AppError(502, "UPLOAD_FAILED", "Image storage is unavailable") from exc
    return bucket.get_public_url(path)
