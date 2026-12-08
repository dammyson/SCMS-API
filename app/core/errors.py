"""Error envelope: {"error": {"code", "message", "request_id", "details"}} (spec A07)."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_logger, request_id_var
from app.domain.states import InvalidTransition

log = get_logger(__name__)


class AppError(Exception):
    status_code = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None,
                 details: list[Any] | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        self.details = details or []


class BadRequest(AppError):
    status_code, code = 400, "BAD_REQUEST"


class Unauthenticated(AppError):
    status_code, code = 401, "UNAUTHENTICATED"


class Forbidden(AppError):
    status_code, code = 403, "FORBIDDEN"


class NotFound(AppError):
    status_code, code = 404, "NOT_FOUND"


class Conflict(AppError):
    status_code, code = 409, "CONFLICT"


class ValidationFailed(AppError):
    status_code, code = 422, "VALIDATION_FAILED"


class RateLimited(AppError):
    status_code, code = 429, "RATE_LIMITED"


class Unavailable(AppError):
    status_code, code = 503, "UNAVAILABLE"


def version_conflict(entity: str) -> Conflict:
    return Conflict(f"{entity} was modified by someone else; reload and retry.", code="VERSION_CONFLICT")


def _envelope(status: int, code: str, message: str, details: list[Any] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "request_id": request_id_var.get(),
                           "details": details or []}},
    )


_HTTP_CODES = {400: "BAD_REQUEST", 401: "UNAUTHENTICATED", 403: "FORBIDDEN", 404: "NOT_FOUND",
               405: "METHOD_NOT_ALLOWED", 409: "CONFLICT", 422: "VALIDATION_FAILED",
               429: "RATE_LIMITED", 503: "UNAVAILABLE"}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError):
        return _envelope(exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(InvalidTransition)
    async def _transition(_: Request, exc: InvalidTransition):
        return _envelope(409, "INVALID_STATE", str(exc),
                         [{"entity": exc.entity, "current": exc.current, "target": exc.target}])

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        details = [{"loc": list(e.get("loc", [])), "msg": e.get("msg"), "type": e.get("type")}
                   for e in exc.errors()]
        # malformed JSON body is a 400, schema violations are 422
        if any(e.get("type") == "json_invalid" for e in exc.errors()):
            return _envelope(400, "MALFORMED_REQUEST", "Request body is not valid JSON.", details)
        return _envelope(422, "VALIDATION_FAILED", "Request validation failed.", details)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException):
        return _envelope(exc.status_code, _HTTP_CODES.get(exc.status_code, "ERROR"), str(exc.detail))

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception):
        log.exception("unhandled_error", extra={"error_type": type(exc).__name__})
        return _envelope(500, "INTERNAL", "Internal error. Quote the request_id when reporting.")
