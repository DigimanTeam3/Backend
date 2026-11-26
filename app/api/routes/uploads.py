from fastapi import APIRouter, File, UploadFile, status

from app.api.deps import CurrentUser
from app.core.config import settings
from app.core.exceptions import AppError
from app.schemas.upload import UploadResult
from app.services.media import save_image

router = APIRouter(prefix="/uploads", tags=["uploads"])


@router.post("/images", response_model=UploadResult, status_code=status.HTTP_201_CREATED)
async def upload_image(user: CurrentUser, file: UploadFile = File(...)) -> UploadResult:
    """이미지 1장 업로드 → URL. 모집글 image, 미션 제출 image, 프로필, 카드 user_image에 그 URL을 넣는다.

    프론트에서 업로드 전에 리사이즈·압축해서 보내는 것을 권장 (최대 MAX_UPLOAD_MB).
    """
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise AppError(413, "FILE_TOO_LARGE", "파일이 너무 큽니다.", {"max_mb": settings.MAX_UPLOAD_MB})
    url, content_type = save_image(data)
    return UploadResult(url=url, content_type=content_type, size=len(data))
