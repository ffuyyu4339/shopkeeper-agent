import pytest
from pydantic import ValidationError

from app.security.policy_import import AccessPolicyDocument


def test_policy_rejects_wildcard_grants() -> None:
    with pytest.raises(ValidationError, match="通配符"):
        AccessPolicyDocument.model_validate(
            {
                "version": 1,
                "tenants": [
                    {
                        "key": "tenant-a",
                        "name": "Tenant A",
                        "roles": [
                            {
                                "name": "analyst",
                                "grants": [
                                    {
                                        "resource_type": "table",
                                        "resource_id": "*",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        )


def test_policy_rejects_cross_tenant_subject_identity() -> None:
    subject = {"issuer": "issuer", "external_subject": "same", "roles": []}
    with pytest.raises(ValidationError, match="全局唯一"):
        AccessPolicyDocument.model_validate(
            {
                "version": 1,
                "tenants": [
                    {"key": "a", "name": "A", "subjects": [subject]},
                    {"key": "b", "name": "B", "subjects": [subject]},
                ],
            }
        )
