"""
FastAPI 依赖组装

集中声明 API 层需要的依赖函数，把 Session、Repository、Client 和 Service
按职责组装起来。路由层只通过 Depends 声明自己需要什么对象，具体创建细节
都收敛在这里，避免 HTTP 处理函数直接感知底层基础设施。
"""

import secrets
from typing import Annotated

from fastapi import Depends, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import APIError
from app.api.security import (
    AccessPrincipal,
    api_key_header,
    authenticate_request,
    authentication_service,
    bearer_scheme,
    operations_key_header,
    require_query_access,
)
from app.clients.embedding_client_manager import (
    EmbeddingClient,
    embedding_client_manager,
)
from app.clients.es_client_manager import es_client_manager
from app.clients.mysql_client_manager import (
    dw_mysql_client_manager,
    meta_mysql_client_manager,
)
from app.clients.qdrant_client_manager import qdrant_client_manager
from app.config.app_config import app_config
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
from app.security.authorization import (
    AccessPolicyRepository,
    AuthorizationContext,
    AuthorizedAccess,
    authorization_service,
    require_query_resources,
)
from app.services.query_service import QueryService


async def get_meta_session():
    """创建一次请求内使用的元数据库 Session"""

    # yield 之后的清理逻辑由 async with 负责，FastAPI 会在请求结束后继续执行退出流程
    async with meta_mysql_client_manager.session_factory() as meta_session:
        yield meta_session


async def get_meta_mysql_repository(
    session: Annotated[AsyncSession, Depends(get_meta_session)],
) -> MetaMySQLRepository:
    """基于请求级 Session 创建元数据仓储"""

    return MetaMySQLRepository(session)


async def get_authorized_access(
    principal: Annotated[AccessPrincipal, Depends(authenticate_request)],
) -> AuthorizedAccess:
    if app_config.authorization.mode == "disabled":
        return await authorization_service.authorize(principal, None)
    async with meta_mysql_client_manager.session_factory() as session:
        return await authorization_service.authorize(
            principal, AccessPolicyRepository(session)
        )


async def get_authorized_query_access(
    principal: Annotated[AccessPrincipal, Depends(require_query_access)],
) -> AuthorizedAccess:
    if app_config.authorization.mode == "disabled":
        access = await authorization_service.authorize(principal, None)
    else:
        async with meta_mysql_client_manager.session_factory() as session:
            access = await authorization_service.authorize(
                principal, AccessPolicyRepository(session)
            )
    return require_query_resources(access)


async def get_observability_access(
    request: Request,
    operations_key: str | None = Security(operations_key_header),
    api_key: str | None = Security(api_key_header),
    bearer: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> AuthorizedAccess:
    expected = app_config.api_access.operations_api_key.get_secret_value()
    if expected and operations_key and secrets.compare_digest(operations_key, expected):
        principal = AccessPrincipal(
            subject="operations",
            tenant_id="operations",
            scopes=frozenset({"observability:read"}),
            auth_method="operations_api_key",
            issuer="operations_api_key",
            external_subject="operations",
        )
        return AuthorizedAccess(
            principal=principal,
            authorization=AuthorizationContext.unrestricted(principal),
        )

    principal = await authentication_service.authenticate(
        request, api_key=api_key, bearer=bearer
    )
    if app_config.authorization.mode == "disabled":
        access = await authorization_service.authorize(principal, None)
    else:
        async with meta_mysql_client_manager.session_factory() as session:
            access = await authorization_service.authorize(
                principal, AccessPolicyRepository(session)
            )
    if (
        app_config.api_access.mode != "disabled"
        and "observability:read" not in access.principal.scopes
    ):
        raise APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="authorization_denied",
            message="当前身份无权访问运行观测信息。",
        )
    return access


async def get_embedding_client() -> EmbeddingClient:
    """获取应用启动阶段初始化好的 Embedding 客户端"""

    return embedding_client_manager.get_client()


async def get_dw_session():
    """创建一次请求内使用的数仓 Session"""

    async with dw_mysql_client_manager.session_factory() as dw_session:
        yield dw_session


async def get_dw_mysql_repository(
    session: Annotated[AsyncSession, Depends(get_dw_session)],
) -> DWMySQLRepository:
    """基于请求级 Session 创建数仓仓储"""

    return DWMySQLRepository(session)


async def get_column_qdrant_repository() -> ColumnQdrantRepository:
    """创建字段向量检索仓储"""

    return ColumnQdrantRepository(qdrant_client_manager.client)


async def get_metric_qdrant_repository() -> MetricQdrantRepository:
    """创建指标向量检索仓储"""

    return MetricQdrantRepository(qdrant_client_manager.client)


async def get_value_es_repository() -> ValueESRepository:
    """创建字段取值全文检索仓储"""

    return ValueESRepository(es_client_manager.client)


async def get_query_service(
    meta_mysql_repository: Annotated[
        MetaMySQLRepository, Depends(get_meta_mysql_repository)
    ],
    embedding_client: Annotated[EmbeddingClient, Depends(get_embedding_client)],
    dw_mysql_repository: Annotated[DWMySQLRepository, Depends(get_dw_mysql_repository)],
    column_qdrant_repository: Annotated[
        ColumnQdrantRepository, Depends(get_column_qdrant_repository)
    ],
    metric_qdrant_repository: Annotated[
        MetricQdrantRepository, Depends(get_metric_qdrant_repository)
    ],
    value_es_repository: Annotated[ValueESRepository, Depends(get_value_es_repository)],
) -> QueryService:
    """组装一次查询所需的业务服务"""

    # QueryService 只接收已经创建好的依赖对象，本身不关心这些对象来自 MySQL、Qdrant 还是 ES
    return QueryService(
        meta_mysql_repository=meta_mysql_repository,
        embedding_client=embedding_client,
        dw_mysql_repository=dw_mysql_repository,
        column_qdrant_repository=column_qdrant_repository,
        metric_qdrant_repository=metric_qdrant_repository,
        value_es_repository=value_es_repository,
    )
