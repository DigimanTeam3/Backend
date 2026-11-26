"""공통 에러 응답.

모든 에러는 {"code": "...", "message": "...", "detail": ...} 형식으로 내려간다.
프론트는 `code`로 locales 문구를 고르고, `message`는 디버깅용으로만 쓴다.
"""

import logging
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException  # 없는 경로 404 등 Starlette 예외까지 잡기 위해 기반 클래스 사용

logger = logging.getLogger(__name__)


class AppError(Exception):
    """서비스 로직에서 던지는 예외. 예: raise AppError(404, "EVENT_NOT_FOUND", "행사를 찾을 수 없습니다.")"""

    def __init__(self, status_code: int, code: str, message: str, detail: Any = None) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.detail = detail
        super().__init__(message)


_HTTP_CODE_MAP = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR",
    500: "INTERNAL_SERVER_ERROR",
}


def error_body(code: str, message: str, detail: Any = None) -> dict[str, Any]:
    return {"code": code, "message": message, "detail": detail}


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code, exc.message, exc.detail), headers=headers)

    @app.exception_handler(HTTPException)
    async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
        code = _HTTP_CODE_MAP.get(exc.status_code, "HTTP_ERROR")
        return JSONResponse(
            status_code=exc.status_code, content=error_body(code, str(exc.detail)), headers=getattr(exc, "headers", None)
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [{"loc": list(e.get("loc", [])), "msg": e.get("msg"), "type": e.get("type")} for e in exc.errors()]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=error_body("VALIDATION_ERROR", "요청 값이 올바르지 않습니다.", errors),
        )

    @app.exception_handler(IntegrityError)
    async def _integrity_error(_: Request, exc: IntegrityError) -> JSONResponse:
        # 동시 요청으로 유니크 제약에 걸린 경우 등. DB 원문은 노출하지 않는다.
        logger.warning("IntegrityError: %s", exc.orig)
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content=error_body("CONFLICT", "이미 처리된 요청입니다."))
