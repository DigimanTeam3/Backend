"""이미지 업로드 저장 (EC2 로컬 디스크, 기획서 8.8). DB에는 URL만 저장한다."""

import secrets
from pathlib import Path

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.time import utcnow

# 매직 바이트로 실제 형식을 확인 (Content-Type 헤더만 믿지 않는다)
_SIGNATURES: list[tuple[str, str, bytes, int]] = [
    ("image/jpeg", "jpg", b"\xff\xd8\xff", 0),
    ("image/png", "png", b"\x89PNG\r\n\x1a\n", 0),
    ("image/gif", "gif", b"GIF8", 0),
    ("image/webp", "webp", b"WEBP", 8),
]


def detect_image(data: bytes) -> tuple[str, str] | None:
    for content_type, ext, sig, offset in _SIGNATURES:
        if data[offset : offset + len(sig)] == sig:
            if content_type == "image/webp" and data[:4] != b"RIFF":
                continue
            return content_type, ext
    return None


def save_image(data: bytes) -> tuple[str, str]:
    """저장하고 (url, content_type)을 돌려준다."""
    if not data:
        raise AppError(400, "EMPTY_FILE", "빈 파일입니다.")
    if len(data) > settings.MAX_UPLOAD_MB * 1024 * 1024:
        raise AppError(413, "FILE_TOO_LARGE", "파일이 너무 큽니다.", {"max_mb": settings.MAX_UPLOAD_MB})
    detected = detect_image(data)
    if detected is None:
        raise AppError(400, "UNSUPPORTED_IMAGE_TYPE", "jpg, png, gif, webp 이미지만 올릴 수 있습니다.")
    content_type, ext = detected

    sub_dir = f"images/{utcnow():%Y%m}"
    filename = f"{secrets.token_hex(16)}.{ext}"
    target_dir = Path(settings.MEDIA_ROOT) / sub_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / filename).write_bytes(data)
    return f"{settings.media_base_url}/{sub_dir}/{filename}", content_type


def ensure_own_media_url(url: str | None, field: str) -> None:
    """이미지 필드에는 우리 서버에 업로드한 URL만 허용한다 (외부 임의 URL 차단)."""
    if url is None:
        return
    if not url.startswith(f"{settings.media_base_url}/"):
        raise AppError(422, "INVALID_IMAGE_URL", "업로드 API로 받은 이미지 URL만 사용할 수 있습니다.", {"field": field})
