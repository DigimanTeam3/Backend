"""Liveness (`/api/health`) and database readiness (`/api/health/db`)."""

import logging

from fastapi import APIRouter

from app.core.exceptions import AppError
from app.db.supabase import SupabaseDep

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/health", tags=["health"])


@router.get("")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/db")
def health_db(supabase: SupabaseDep) -> dict[str, str]:
    """Read one row from `events`. Any failure is a 503 that names neither the URL nor a key."""
    try:
        supabase.table("events").select("id").limit(1).execute()
    except Exception as exc:
        # Only the exception class and the PostgREST/SQLSTATE code are logged: the
        # exception text can contain the project URL.
        logger.warning(
            "health/db check failed: %s (code=%s)", type(exc).__name__, getattr(exc, "code", None)
        )
        raise AppError(503, "DB_UNAVAILABLE", "Database is not reachable") from exc
    return {"status": "ok", "db": "ok"}
