"""Stable API error contract shared by authentication and authorization."""

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class APIError(HTTPException):
    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message, headers=headers)
        self.code = code
        self.message = message


async def api_error_handler(request: Request, error: APIError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status_code,
        headers=error.headers,
        content={
            "code": error.code,
            "message": error.message,
            "request_id": getattr(request.state, "request_id", ""),
        },
    )


async def http_error_handler(request: Request, error: HTTPException) -> JSONResponse:
    code = (
        "dependency_unavailable"
        if error.status_code >= 500
        else "query_validation_failed"
    )
    return JSONResponse(
        status_code=error.status_code,
        headers=error.headers,
        content={
            "code": code,
            "message": "请求无法处理。",
            "request_id": getattr(request.state, "request_id", ""),
        },
    )


async def validation_error_handler(
    request: Request, _error: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "code": "query_validation_failed",
            "message": "请求参数不符合接口约束。",
            "request_id": getattr(request.state, "request_id", ""),
        },
    )
