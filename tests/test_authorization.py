"""Tenant authorization loading and rollout behavior tests."""

import asyncio

import pytest

from app.api.errors import APIError
from app.api.security import AccessPrincipal
from app.config.app_config import AuthorizationConfig
from app.security.authorization import (
    AuthorizationService,
    LoadedAccess,
    require_query_resources,
)


def principal(subject: str = "user-a", tenant: str = "tenant-a") -> AccessPrincipal:
    return AccessPrincipal(
        subject=subject,
        tenant_id=tenant,
        auth_method="oidc",
        issuer="https://identity.example/realms/shopkeeper",
        external_subject=subject,
    )


def loaded(tenant: str = "tenant-a") -> LoadedAccess:
    return LoadedAccess(
        tenant_key=tenant,
        roles={"analyst", "observer"},
        scopes={"observability:read"},
        table_ids={"fact_order"},
        column_ids={"fact_order.order_amount"},
        metric_ids={"GMV"},
        allowed_columns={"fact_order": frozenset({"order_amount"})},
        schema_columns={"fact_order": frozenset({"order_amount", "customer_id"})},
    )


class FakeRepository:
    def __init__(self, result):
        self.result = result

    async def load(self, _principal):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_enforce_enriches_principal_and_unions_role_grants() -> None:
    service = AuthorizationService(AuthorizationConfig(mode="enforce"))

    access = asyncio.run(service.authorize(principal(), FakeRepository(loaded())))

    assert access.principal.roles == ("analyst", "observer")
    assert access.principal.scopes == frozenset({"observability:read"})
    assert access.authorization.column_ids == frozenset({"fact_order.order_amount"})
    assert require_query_resources(access) is access


def test_enforce_rejects_unknown_subject() -> None:
    service = AuthorizationService(AuthorizationConfig(mode="enforce"))

    with pytest.raises(APIError) as exc_info:
        asyncio.run(service.authorize(principal(), FakeRepository(None)))

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "authorization_denied"


def test_report_only_does_not_enforce_missing_subject() -> None:
    service = AuthorizationService(AuthorizationConfig(mode="report_only"))

    access = asyncio.run(service.authorize(principal(), FakeRepository(None)))

    assert access.authorization.enforced is False


def test_concurrent_principals_do_not_share_authorization_context() -> None:
    class PerSubjectRepository:
        async def load(self, selected):
            snapshot = loaded(selected.tenant_id)
            return LoadedAccess(
                **{
                    **snapshot.__dict__,
                    "column_ids": {f"fact_order.{selected.subject}"},
                }
            )

    service = AuthorizationService(AuthorizationConfig(mode="enforce"))

    async def run():
        return await asyncio.gather(
            service.authorize(principal("amount"), PerSubjectRepository()),
            service.authorize(principal("quantity"), PerSubjectRepository()),
        )

    first, second = asyncio.run(run())
    assert first.authorization.column_ids == frozenset({"fact_order.amount"})
    assert second.authorization.column_ids == frozenset({"fact_order.quantity"})
