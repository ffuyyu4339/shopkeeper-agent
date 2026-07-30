"""Load tenant-scoped grants and enforce the authorization rollout mode."""

from dataclasses import dataclass

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import APIError
from app.api.security import AccessPrincipal
from app.config.app_config import AuthorizationConfig, app_config
from app.models.access import (
    AccessGrantMySQL,
    AccessRoleMySQL,
    AccessSubjectMySQL,
    AccessSubjectRoleMySQL,
    AccessTenantMySQL,
)
from app.models.column_info import ColumnInfoMySQL
from app.models.table_info import TableInfoMySQL
from app.observability.logging import audit_event
from app.observability.metrics import AUTHORIZATION_DECISIONS


@dataclass(frozen=True)
class AuthorizationContext:
    tenant_id: str
    subject: str
    enforced: bool
    table_ids: frozenset[str] = frozenset()
    column_ids: frozenset[str] = frozenset()
    metric_ids: frozenset[str] = frozenset()
    allowed_columns: dict[str, frozenset[str]] | None = None
    schema_columns: dict[str, frozenset[str]] | None = None

    @classmethod
    def unrestricted(cls, principal: AccessPrincipal) -> "AuthorizationContext":
        return cls(
            tenant_id=principal.tenant_id,
            subject=principal.subject,
            enforced=False,
            allowed_columns=None,
            schema_columns=None,
        )

    @property
    def has_query_resources(self) -> bool:
        return bool(self.column_ids or self.metric_ids)


@dataclass(frozen=True)
class AuthorizedAccess:
    principal: AccessPrincipal
    authorization: AuthorizationContext


@dataclass(frozen=True)
class LoadedAccess:
    tenant_key: str
    roles: set[str]
    scopes: set[str]
    table_ids: set[str]
    column_ids: set[str]
    metric_ids: set[str]
    allowed_columns: dict[str, frozenset[str]]
    schema_columns: dict[str, frozenset[str]]


class AccessPolicyRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def load(self, principal: AccessPrincipal) -> LoadedAccess | None:
        identity = await self.session.execute(
            select(AccessSubjectMySQL, AccessTenantMySQL.tenant_key)
            .join(
                AccessTenantMySQL, AccessTenantMySQL.id == AccessSubjectMySQL.tenant_id
            )
            .where(
                AccessSubjectMySQL.issuer == principal.issuer,
                AccessSubjectMySQL.external_subject == principal.external_subject,
                AccessSubjectMySQL.active.is_(True),
                AccessTenantMySQL.active.is_(True),
            )
        )
        row = identity.first()
        if row is None:
            return None
        subject, tenant_key = row
        if tenant_key != principal.tenant_id:
            raise APIError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="tenant_mismatch",
                message="身份租户与授权租户不一致。",
            )

        role_rows = (
            (
                await self.session.execute(
                    select(AccessRoleMySQL)
                    .join(
                        AccessSubjectRoleMySQL,
                        AccessSubjectRoleMySQL.role_id == AccessRoleMySQL.id,
                    )
                    .where(
                        AccessSubjectRoleMySQL.subject_id == subject.id,
                        AccessSubjectRoleMySQL.tenant_id == subject.tenant_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        role_ids = [role.id for role in role_rows]
        grants = []
        if role_ids:
            grants = (
                (
                    await self.session.execute(
                        select(AccessGrantMySQL).where(
                            AccessGrantMySQL.role_id.in_(role_ids),
                            AccessGrantMySQL.tenant_id == subject.tenant_id,
                            AccessGrantMySQL.action == "query",
                        )
                    )
                )
                .scalars()
                .all()
            )

        roles = {role.name for role in role_rows}
        scopes = {scope for role in role_rows for scope in (role.scopes or [])}
        table_ids = {
            grant.resource_id for grant in grants if grant.resource_type == "table"
        }
        raw_column_ids = {
            grant.resource_id for grant in grants if grant.resource_type == "column"
        }
        metric_ids = {
            grant.resource_id for grant in grants if grant.resource_type == "metric"
        }

        table_name_rows = []
        if table_ids:
            table_name_rows = (
                await self.session.execute(
                    select(TableInfoMySQL.id, TableInfoMySQL.name).where(
                        TableInfoMySQL.id.in_(table_ids)
                    )
                )
            ).all()
        table_names = {
            table_id: (table_name or table_id)
            for table_id, table_name in table_name_rows
        }

        allowed_rows = []
        if raw_column_ids:
            allowed_rows = (
                await self.session.execute(
                    select(
                        ColumnInfoMySQL.id,
                        ColumnInfoMySQL.table_id,
                        ColumnInfoMySQL.name,
                    ).where(ColumnInfoMySQL.id.in_(raw_column_ids))
                )
            ).all()
        allowed_columns_mut: dict[str, set[str]] = {}
        column_ids: set[str] = set()
        for column_id, table_id, column_name in allowed_rows:
            if table_id not in table_ids:
                continue
            column_ids.add(column_id)
            sql_table_name = table_names.get(table_id)
            if sql_table_name is None:
                continue
            allowed_columns_mut.setdefault(sql_table_name, set()).add(column_name)

        schema_rows = []
        if table_ids:
            schema_rows = (
                await self.session.execute(
                    select(ColumnInfoMySQL.table_id, ColumnInfoMySQL.name).where(
                        ColumnInfoMySQL.table_id.in_(table_ids)
                    )
                )
            ).all()
        schema_columns_mut: dict[str, set[str]] = {}
        for table_id, column_name in schema_rows:
            sql_table_name = table_names.get(table_id)
            if sql_table_name is None:
                continue
            schema_columns_mut.setdefault(sql_table_name, set()).add(column_name)

        return LoadedAccess(
            tenant_key=tenant_key,
            roles=roles,
            scopes=scopes,
            table_ids=table_ids,
            column_ids=column_ids,
            metric_ids=metric_ids,
            allowed_columns={
                key: frozenset(value) for key, value in allowed_columns_mut.items()
            },
            schema_columns={
                key: frozenset(value) for key, value in schema_columns_mut.items()
            },
        )


class AuthorizationService:
    def __init__(self, config: AuthorizationConfig):
        self.config = config

    async def authorize(
        self,
        principal: AccessPrincipal,
        repository: AccessPolicyRepository | None,
    ) -> AuthorizedAccess:
        if self.config.mode == "disabled":
            AUTHORIZATION_DECISIONS.labels("disabled", "allow").inc()
            return AuthorizedAccess(
                principal=principal,
                authorization=AuthorizationContext.unrestricted(principal),
            )

        if repository is None:
            raise RuntimeError("authorization repository is required")
        try:
            loaded = await repository.load(principal)
        except APIError as error:
            if self.config.mode == "enforce":
                AUTHORIZATION_DECISIONS.labels("enforce", "deny").inc()
                raise
            self._report(principal, decision=error.code)
            return AuthorizedAccess(
                principal=principal,
                authorization=AuthorizationContext.unrestricted(principal),
            )

        if loaded is None:
            if self.config.mode == "enforce":
                AUTHORIZATION_DECISIONS.labels("enforce", "deny").inc()
                raise APIError(
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="authorization_denied",
                    message="当前身份未配置数据访问权限。",
                )
            self._report(principal, decision="subject_missing")
            return AuthorizedAccess(
                principal=principal,
                authorization=AuthorizationContext.unrestricted(principal),
            )

        enriched = principal.with_access(roles=loaded.roles, scopes=loaded.scopes)
        if self.config.mode == "report_only":
            AUTHORIZATION_DECISIONS.labels("report_only", "would_allow").inc()
            self._report(enriched, decision="would_allow")
            return AuthorizedAccess(
                principal=enriched,
                authorization=AuthorizationContext.unrestricted(enriched),
            )
        AUTHORIZATION_DECISIONS.labels("enforce", "allow").inc()
        return AuthorizedAccess(
            principal=enriched,
            authorization=AuthorizationContext(
                tenant_id=loaded.tenant_key,
                subject=enriched.subject,
                enforced=True,
                table_ids=frozenset(loaded.table_ids),
                column_ids=frozenset(loaded.column_ids),
                metric_ids=frozenset(loaded.metric_ids),
                allowed_columns=loaded.allowed_columns,
                schema_columns=loaded.schema_columns,
            ),
        )

    @staticmethod
    def _report(principal: AccessPrincipal, *, decision: str) -> None:
        audit_event(
            "authorization_report",
            component="authorization",
            operation="load_policy",
            outcome=decision,
            tenant_id=principal.tenant_id,
            auth_method=principal.auth_method,
        )


authorization_service = AuthorizationService(app_config.authorization)


def require_query_resources(access: AuthorizedAccess) -> AuthorizedAccess:
    if access.authorization.enforced and not access.authorization.has_query_resources:
        raise APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="authorization_denied",
            message="当前身份无权访问问数资源。",
        )
    return access
