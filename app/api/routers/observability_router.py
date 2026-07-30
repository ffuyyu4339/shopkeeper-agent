"""受保护的运行诊断和 Prometheus 指标端点。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from app.api.dependencies import get_observability_access
from app.api.errors import APIError
from app.config.app_config import app_config
from app.observability.health import dependency_health_service
from app.observability.metrics import render_metrics
from app.security.authorization import AuthorizedAccess

observability_router = APIRouter(tags=["observability"])


@observability_router.get("/api/diagnostics")
async def diagnostics(
    _access: Annotated[AuthorizedAccess, Depends(get_observability_access)],
):
    if not (
        app_config.observability.enabled
        and app_config.observability.diagnostics_enabled
    ):
        raise APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="query_validation_failed",
            message="诊断端点未启用。",
        )
    return (await dependency_health_service.check()).to_dict()


@observability_router.get("/metrics", response_class=Response)
async def metrics(
    _access: Annotated[AuthorizedAccess, Depends(get_observability_access)],
) -> Response:
    if not (
        app_config.observability.enabled and app_config.observability.metrics_enabled
    ):
        raise APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="query_validation_failed",
            message="指标端点未启用。",
        )
    content, content_type = render_metrics()
    return Response(content=content, headers={"Content-Type": content_type})
