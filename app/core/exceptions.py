"""Error contract: every error response is `{ code, message, field?, detail? }` at the top level.

The frontend picks its copy from `code`; `message` is an English description for
logs. FastAPI's default `{"detail": ...}` wrapper is never sent.
"""

import logging
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

# Starlette's base class, so that unknown routes (404) and wrong methods (405) are covered too.
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

# First elements of a validation error `loc`: where the value came from, not a field name.
_REQUEST_LOCATIONS = frozenset({"body", "query", "path", "header", "cookie"})

_HTTP_STATUS_CODES: dict[int, str] = {
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    413: "FILE_TOO_LARGE",
    429: "RATE_LIMITED",
}


class AppError(Exception):
    """Raised by routes and services: `raise AppError(404, "EVENT_NOT_FOUND", "Event not found")`.

    `field` names the offending request field (camelCase, as the client sent it).
    `detail` carries structured extras such as `{"distanceMeters": 812, "radiusMeters": 300}`.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        field: str | None = None,
        detail: dict[str, Any] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.field = field
        self.detail = detail
        self.headers = dict(headers) if headers else None


def error_body(
    code: str,
    message: str,
    field: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the error envelope; `field` and `detail` are left out when None."""
    body: dict[str, Any] = {"code": code, "message": message}
    if field is not None:
        body["field"] = field
    if detail is not None:
        body["detail"] = detail
    return body


def _status_phrase(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "HTTP error"


def _field_from_loc(loc: tuple[Any, ...] | list[Any]) -> str | None:
    """Last named element of a validation `loc`, ignoring the location and list indexes.

    `("body", "meetAt")` -> `"meetAt"`, `("body", "history", 0, "role")` -> `"role"`,
    `("body",)` -> None. Pydantic reports aliases, so this is the camelCase name.
    """
    for part in reversed(loc):
        if isinstance(part, str) and part not in _REQUEST_LOCATIONS:
            return part
    return None


def _sanitize_validation_errors(errors: Any) -> list[dict[str, Any]]:
    """Keep only JSON-safe keys. `input` may echo user data and `ctx` may hold exceptions."""
    return [
        {
            "loc": [part if isinstance(part, int) else str(part) for part in error.get("loc", ())],
            "msg": str(error.get("msg", "")),
            "type": str(error.get("type", "")),
        }
        for error in errors
    ]


async def _handle_app_error(_: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(exc.code, exc.message, exc.field, exc.detail),
        headers=exc.headers,
    )


async def _handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    errors = _sanitize_validation_errors(exc.errors())
    field: str | None = None
    message = "Request validation failed"
    if errors:
        first = errors[0]
        field = _field_from_loc(first["loc"])
        message = f"{field}: {first['msg']}" if field else first["msg"] or message
    return JSONResponse(
        status_code=400,
        content=error_body("VALIDATION_ERROR", message, field, {"errors": errors}),
    )


async def _handle_http_exception(_: Request, exc: StarletteHTTPException) -> Response:
    headers = getattr(exc, "headers", None)
    if exc.status_code in (204, 304):
        return Response(status_code=exc.status_code, headers=headers)

    code = _HTTP_STATUS_CODES.get(exc.status_code, "HTTP_ERROR")
    detail = exc.detail
    if isinstance(detail, str) and detail:
        body = error_body(code, detail)
    elif (
        isinstance(detail, Mapping)
        and isinstance(detail.get("code"), str)
        and isinstance(detail.get("message"), str)
    ):
        # HTTPException(detail={"code": ..., "message": ...}) is unwrapped to the top level.
        field = detail.get("field")
        body = error_body(
            detail["code"], detail["message"], field if isinstance(field, str) else None
        )
    else:
        body = error_body(code, _status_phrase(exc.status_code))
    return JSONResponse(status_code=exc.status_code, content=body, headers=headers)


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    # The traceback stays in the server log. The body never carries exception text.
    logger.error("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse(
        status_code=500,
        content=error_body("INTERNAL_ERROR", "Internal server error"),
    )


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _handle_app_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(Exception, _handle_unexpected_error)
