"""统一错误对象与 HTTP 状态映射。

所有错误响应体都是 ``{code, message, details, retryable}``（03 契约第8节）。
状态映射：
- 输入错 422；资源不存在 404；快照不匹配/冲突 409；
- 能力未实现 501（UNSUPPORTED_CAPABILITY，绝不是 500）；
- Origin/Host 不允许 403；未知内部异常 500（INTERNAL_ERROR，仅真实缺陷）。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from lowair.schemas import ErrorCode, LowairError
from lowair.storage import jsonio

logger = logging.getLogger("lowair.api")

STATUS_BY_CODE: dict[str, int] = {
    ErrorCode.VALIDATION_ERROR.value: 422,
    ErrorCode.NOT_FOUND.value: 404,
    ErrorCode.CONFLICT.value: 409,
    ErrorCode.STALE_INPUT.value: 409,
    ErrorCode.JOB_INTERRUPTED.value: 409,
    ErrorCode.UNSUPPORTED_CAPABILITY.value: 501,
    ErrorCode.SOURCE_UNAVAILABLE.value: 422,
    ErrorCode.PARTIAL_DATA.value: 422,
    ErrorCode.CRS_MISMATCH.value: 422,
    ErrorCode.MISSING_HEIGHT.value: 422,
    ErrorCode.UNKNOWN_POPULATION.value: 422,
    ErrorCode.NO_RECEIVER.value: 422,
    ErrorCode.NO_PATH.value: 422,
    ErrorCode.WEATHER_LIMIT.value: 422,
    ErrorCode.PAYLOAD_LIMIT.value: 422,
    ErrorCode.ENDURANCE_LIMIT.value: 422,
    ErrorCode.SLA_LIMIT.value: 422,
    ErrorCode.SOLVER_LIMIT.value: 422,
}

DEFAULT_STATUS = 400


def status_for(code: str) -> int:
    return STATUS_BY_CODE.get(str(code), DEFAULT_STATUS)


def error_body(code: str, message: str, details: Any = None, retryable: bool = False) -> dict[str, Any]:
    return {
        "code": str(code),
        "message": str(message),
        "details": jsonio.to_jsonable(details or {}),
        "retryable": bool(retryable),
    }


def error_response(
    code: str, message: str, details: Any = None, retryable: bool = False, status: int | None = None
) -> JSONResponse:
    body = error_body(code, message, details, retryable)
    return JSONResponse(status_code=status or status_for(code), content=body)


def lowair_error_response(exc: LowairError) -> JSONResponse:
    return error_response(
        str(exc.code), exc.message, exc.details, exc.retryable, status_for(str(exc.code))
    )


def _validation_details(exc: RequestValidationError) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for error in exc.errors():
        items.append(
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
        )
    return items


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(LowairError)
    async def _handle_lowair(_request: Request, exc: LowairError) -> JSONResponse:
        return lowair_error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(
            ErrorCode.VALIDATION_ERROR.value,
            "request payload failed validation",
            {"errors": _validation_details(exc)},
            retryable=False,
            status=422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = ErrorCode.NOT_FOUND.value if exc.status_code == 404 else ErrorCode.VALIDATION_ERROR.value
        if exc.status_code == 405:
            code = ErrorCode.VALIDATION_ERROR.value
        return error_response(
            code,
            str(exc.detail),
            {"status_code": exc.status_code},
            retryable=False,
            status=exc.status_code,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return error_response(
            "INTERNAL_ERROR",
            "internal error; see server log",
            {"exception": type(exc).__name__},
            retryable=True,
            status=500,
        )


__all__ = [
    "DEFAULT_STATUS",
    "STATUS_BY_CODE",
    "error_body",
    "error_response",
    "install_error_handlers",
    "lowair_error_response",
    "status_for",
]
