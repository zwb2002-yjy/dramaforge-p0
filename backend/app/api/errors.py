"""Map domain errors to RFC 7807-style Problem Details responses."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as DatabasePoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import Settings
from app.shared.errors import AppError
from app.shared.runtime_admission import unavailable


def admission_problem(request: Request, settings: Settings) -> JSONResponse | None:
    """Preserve session access while an instance is holding new writes."""
    if settings.runtime_admission_mode == "normal" or request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    if request.method == "POST" and request.url.path in {
        settings.api_prefix + "/auth/login", settings.api_prefix + "/auth/logout"
    }:
        return None
    error = unavailable(settings)
    return problem_response(
        status_code=error.status_code, code=error.code, message=error.message,
        details={"request_accepted": False},
    )


def problem_response(
    *,
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"https://dramaforge.local/errors/{code.lower()}",
        "title": code,
        "status": status_code,
        "detail": message,
        "code": code,
    }
    if details:
        body["details"] = details
    return JSONResponse(status_code=status_code, content=body)


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        return problem_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            details=exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return problem_response(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Request validation failed",
            details={
                "errors": jsonable_encoder(
                    # Validation inputs (including root objects) can contain
                    # plaintext keys/passwords even when fields use SecretStr.
                    [
                        {key: value for key, value in error.items() if key not in {"input", "ctx"}}
                        for error in exc.errors()
                    ],
                    custom_encoder={Exception: str, ValueError: str},
                )
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "HTTP_ERROR"
        if exc.status_code == 404:
            code = "NOT_FOUND"
        elif exc.status_code == 401:
            code = "UNAUTHORIZED"
        elif exc.status_code == 403:
            code = "FORBIDDEN"
        detail = exc.detail if isinstance(exc.detail, str) else "HTTP error"
        return problem_response(status_code=exc.status_code, code=code, message=detail)

    @app.exception_handler(Exception)
    async def unhandled(_request: Request, exc: Exception) -> JSONResponse:
        """Map infrastructure failures to actionable Problem Details (not bare 500)."""
        if isinstance(exc, (OperationalError, InterfaceError, DisconnectionError,
                            DatabasePoolTimeout)):
            return problem_response(
                status_code=503,
                code="DATABASE_UNAVAILABLE",
                message="数据库暂时不可用，请确认 PostgreSQL 已启动。",
            )
        return problem_response(
            status_code=500,
            code="INTERNAL_ERROR",
            message="服务器暂时无法完成请求。",
        )
