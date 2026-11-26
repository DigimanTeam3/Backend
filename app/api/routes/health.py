from fastapi import APIRouter
from sqlalchemy import text

from app.api.deps import DbSession
from app.core.exceptions import AppError
from app.schemas.common import HealthResponse

router = APIRouter(prefix="/health", tags=["health"])


@router.get("", response_model=HealthResponse)
def health() -> HealthResponse:
    """서버가 떠 있는지만 확인 (배포 헬스체크용)."""
    return HealthResponse(status="ok")


@router.get("/db", response_model=HealthResponse)
def health_db(db: DbSession) -> HealthResponse:
    """DB 연결까지 확인."""
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:  # 연결 실패 이유를 그대로 노출하지 않는다.
        raise AppError(503, "DB_UNAVAILABLE", "데이터베이스에 연결할 수 없습니다.") from exc
    return HealthResponse(status="ok")
