"""
FastAPI 应用包入口

负责创建后端应用实例，注册应用生命周期函数，并把各业务模块中的 router
挂载到同一个 app 上。HTTP 请求会先进入这里创建的 app，再按路由分发到
具体的接口处理函数。
"""

import re
import time
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError

from app.api.errors import (
    APIError,
    api_error_handler,
    http_error_handler,
    validation_error_handler,
)
from app.api.lifespan import lifespan
from app.api.routers.health_router import health_router
from app.api.routers.me_router import me_router
from app.api.routers.observability_router import observability_router
from app.api.routers.query_router import query_router
from app.config.app_config import app_config
from app.core.context import request_id_ctx_var
from app.observability.metrics import HTTP_DURATION, HTTP_REQUESTS
from app.observability.tracing import configure_tracing, safe_attributes, tracer

REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


def _select_request_id(request: Request) -> str:
    supplied = request.headers.get("X-Request-ID", "").strip()
    if supplied and REQUEST_ID_PATTERN.fullmatch(supplied):
        return supplied
    return uuid.uuid4().hex


def create_app(*, lifespan_handler=lifespan) -> FastAPI:
    """创建应用实例；测试可关闭真实基础设施生命周期。"""

    configure_tracing(
        app_config.observability,
        service_name=app_config.runtime.app_name,
    )
    application = FastAPI(
        title=app_config.runtime.app_name,
        version="0.1.0",
        lifespan=lifespan_handler,
    )
    application.state.ready = False
    application.add_exception_handler(APIError, api_error_handler)
    application.add_exception_handler(HTTPException, http_error_handler)
    application.add_exception_handler(RequestValidationError, validation_error_handler)
    application.include_router(health_router)
    application.include_router(me_router)
    application.include_router(observability_router)
    application.include_router(query_router)

    @application.middleware("http")
    async def add_request_id(request: Request, call_next):
        started = time.perf_counter()
        request_id = _select_request_id(request)
        request.state.request_id = request_id
        token = request_id_ctx_var.set(request_id)
        status_code = 500
        try:
            with tracer().start_as_current_span(
                "http.request",
                attributes=safe_attributes(**{"http.method": request.method}),
            ) as span:
                response = await call_next(request)
                status_code = response.status_code
                route = getattr(request.scope.get("route"), "path", "unmatched")
                span.set_attribute("http.route", route)
                span.set_attribute("http.status_code", status_code)
                response.headers["X-Request-ID"] = request_id
                return response
        finally:
            if (
                app_config.observability.enabled
                and app_config.observability.metrics_enabled
            ):
                route = getattr(request.scope.get("route"), "path", "unmatched")
                HTTP_REQUESTS.labels(
                    request.method,
                    route,
                    f"{status_code // 100}xx",
                ).inc()
                HTTP_DURATION.labels(request.method, route).observe(
                    time.perf_counter() - started
                )
            request_id_ctx_var.reset(token)

    return application


app = create_app()
