"""Validated, idempotent import of versioned tenant access policies."""

from typing import Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.access import (
    AccessGrantMySQL,
    AccessRoleMySQL,
    AccessSubjectMySQL,
    AccessSubjectRoleMySQL,
    AccessTenantMySQL,
)

POLICY_NAMESPACE = UUID("9b47ed70-51de-48b3-9145-693f797a9c70")


class PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GrantPolicy(PolicyModel):
    resource_type: Literal["table", "column", "metric"]
    resource_id: str = Field(min_length=1, max_length=255)
    action: Literal["query"] = "query"

    @model_validator(mode="after")
    def reject_wildcards(self):
        if "*" in self.resource_id:
            raise ValueError("授权资源必须精确声明，不能包含通配符")
        return self


class RolePolicy(PolicyModel):
    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(default_factory=list)
    grants: list[GrantPolicy] = Field(default_factory=list)


class SubjectPolicy(PolicyModel):
    issuer: str = Field(min_length=1, max_length=255)
    external_subject: str = Field(min_length=1, max_length=255)
    display_name: str | None = Field(default=None, max_length=128)
    roles: list[str] = Field(default_factory=list)


class TenantPolicy(PolicyModel):
    key: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    roles: list[RolePolicy] = Field(default_factory=list)
    subjects: list[SubjectPolicy] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_role_references(self):
        names = [role.name for role in self.roles]
        if len(names) != len(set(names)):
            raise ValueError("同一租户内角色名不能重复")
        known = set(names)
        missing = {
            role
            for subject in self.subjects
            for role in subject.roles
            if role not in known
        }
        if missing:
            raise ValueError("主体引用了未声明角色：" + ", ".join(sorted(missing)))
        return self


class AccessPolicyDocument(PolicyModel):
    version: Literal[1]
    tenants: list[TenantPolicy]

    @model_validator(mode="after")
    def validate_global_identity_uniqueness(self):
        identities = [
            (subject.issuer, subject.external_subject)
            for tenant in self.tenants
            for subject in tenant.subjects
        ]
        if len(identities) != len(set(identities)):
            raise ValueError("(issuer, external_subject) 必须全局唯一")
        return self


def _stable_id(*parts: str) -> str:
    return str(uuid5(POLICY_NAMESPACE, ":".join(parts)))


class AccessPolicyImporter:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def apply(self, document: AccessPolicyDocument) -> dict[str, int]:
        counts = {"tenants": 0, "roles": 0, "subjects": 0, "grants": 0}
        for tenant_policy in document.tenants:
            tenant = await self._upsert_tenant(tenant_policy)
            roles = await self._replace_roles(tenant, tenant_policy, counts)
            await self._replace_subjects(tenant, tenant_policy, roles, counts)
            counts["tenants"] += 1
        await self.session.flush()
        return counts

    async def _upsert_tenant(self, policy: TenantPolicy) -> AccessTenantMySQL:
        tenant = (
            await self.session.execute(
                select(AccessTenantMySQL).where(
                    AccessTenantMySQL.tenant_key == policy.key
                )
            )
        ).scalar_one_or_none()
        if tenant is None:
            tenant = AccessTenantMySQL(
                id=_stable_id("tenant", policy.key),
                tenant_key=policy.key,
                name=policy.name,
                active=True,
            )
            self.session.add(tenant)
        else:
            tenant.name = policy.name
            tenant.active = True
        return tenant

    async def _replace_roles(
        self,
        tenant: AccessTenantMySQL,
        policy: TenantPolicy,
        counts: dict[str, int],
    ) -> dict[str, AccessRoleMySQL]:
        existing = {
            role.name: role
            for role in (
                await self.session.execute(
                    select(AccessRoleMySQL).where(
                        AccessRoleMySQL.tenant_id == tenant.id
                    )
                )
            ).scalars()
        }
        roles: dict[str, AccessRoleMySQL] = {}
        for role_policy in policy.roles:
            role = existing.get(role_policy.name)
            if role is None:
                role = AccessRoleMySQL(
                    id=_stable_id("role", policy.key, role_policy.name),
                    tenant_id=tenant.id,
                    name=role_policy.name,
                    scopes=sorted(set(role_policy.scopes)),
                )
                self.session.add(role)
            else:
                role.scopes = sorted(set(role_policy.scopes))
            roles[role.name] = role
            await self.session.execute(
                delete(AccessGrantMySQL).where(AccessGrantMySQL.role_id == role.id)
            )
            for grant in role_policy.grants:
                self.session.add(
                    AccessGrantMySQL(
                        id=_stable_id(
                            "grant",
                            role.id,
                            grant.resource_type,
                            grant.resource_id,
                            grant.action,
                        ),
                        tenant_id=tenant.id,
                        role_id=role.id,
                        resource_type=grant.resource_type,
                        resource_id=grant.resource_id,
                        action=grant.action,
                    )
                )
                counts["grants"] += 1
            counts["roles"] += 1
        return roles

    async def _replace_subjects(
        self,
        tenant: AccessTenantMySQL,
        policy: TenantPolicy,
        roles: dict[str, AccessRoleMySQL],
        counts: dict[str, int],
    ) -> None:
        for subject_policy in policy.subjects:
            subject = (
                await self.session.execute(
                    select(AccessSubjectMySQL).where(
                        AccessSubjectMySQL.issuer == subject_policy.issuer,
                        AccessSubjectMySQL.external_subject
                        == subject_policy.external_subject,
                    )
                )
            ).scalar_one_or_none()
            if subject is not None and subject.tenant_id != tenant.id:
                raise ValueError("同一外部主体不能关联到多个租户")
            if subject is None:
                subject = AccessSubjectMySQL(
                    id=_stable_id(
                        "subject",
                        subject_policy.issuer,
                        subject_policy.external_subject,
                    ),
                    tenant_id=tenant.id,
                    issuer=subject_policy.issuer,
                    external_subject=subject_policy.external_subject,
                    display_name=subject_policy.display_name,
                    active=True,
                )
                self.session.add(subject)
            else:
                subject.display_name = subject_policy.display_name
                subject.active = True
            await self.session.execute(
                delete(AccessSubjectRoleMySQL).where(
                    AccessSubjectRoleMySQL.subject_id == subject.id
                )
            )
            for role_name in sorted(set(subject_policy.roles)):
                self.session.add(
                    AccessSubjectRoleMySQL(
                        subject_id=subject.id,
                        role_id=roles[role_name].id,
                        tenant_id=tenant.id,
                    )
                )
            counts["subjects"] += 1
