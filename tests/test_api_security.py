"""Authentication, JWKS and rate limiting tests."""

import asyncio
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from starlette.requests import Request

from app.api.errors import APIError
from app.api.security import (
    AuthenticationService,
    InMemoryRateLimiter,
    JWKSCache,
    RedisFixedWindowRateLimiter,
)
from app.config.app_config import APIAccessConfig, OIDCConfig


def make_request(host: str = "127.0.0.1") -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/query",
            "headers": [],
            "client": (host, 12345),
        }
    )


def access_config(*, mode: str, api_key: str = "") -> APIAccessConfig:
    return APIAccessConfig(
        mode=mode,
        api_key=api_key,
        api_key_tenant="service",
        operations_api_key="",
        oidc=OIDCConfig(
            issuer="https://identity.example/realms/shopkeeper",
            audience="shopkeeper-api",
            jwks_url="https://identity.example/certs",
        ),
        rate_limit_requests=10,
        rate_limit_window_seconds=60,
    )


def test_api_key_mode_requires_strong_key() -> None:
    with pytest.raises(ValidationError, match="至少 32 个字符"):
        access_config(mode="api_key", api_key="short")


def test_api_key_authentication_does_not_expose_key() -> None:
    api_key = "a" * 32
    service = AuthenticationService(access_config(mode="api_key", api_key=api_key))

    principal = asyncio.run(
        service.authenticate(make_request(), api_key=api_key, bearer=None)
    )

    assert principal.subject != api_key
    assert principal.tenant_id == "service"
    assert principal.auth_method == "api_key"


def test_disabled_authentication_uses_client_identity() -> None:
    service = AuthenticationService(access_config(mode="disabled"))

    principal = asyncio.run(
        service.authenticate(make_request("10.0.0.8"), api_key=None, bearer=None)
    )

    assert principal.subject == "10.0.0.8"
    assert principal.tenant_id == "development"


def _token(
    private_key,
    *,
    audience: str = "shopkeeper-api",
    expires_at: int | None = None,
    issued_at: int | None = None,
) -> str:
    now = int(time.time())
    selected_iat = issued_at if issued_at is not None else now
    return jwt.encode(
        {
            "sub": "user-123",
            "tenant_id": "tenant-a",
            "iss": "https://identity.example/realms/shopkeeper",
            "aud": audience,
            "iat": selected_iat,
            "nbf": selected_iat - 1,
            "exp": expires_at if expires_at is not None else now + 60,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )


def test_oidc_validates_signature_audience_and_expiry(monkeypatch) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    service = AuthenticationService(access_config(mode="oidc"))

    async def get_key(_kid: str):
        return private_key.public_key()

    monkeypatch.setattr(service.jwks, "get_key", get_key)

    def bearer(token: str) -> HTTPAuthorizationCredentials:
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    principal = asyncio.run(
        service.authenticate(
            make_request(), api_key=None, bearer=bearer(_token(private_key))
        )
    )
    assert principal.subject == "user-123"
    assert principal.tenant_id == "tenant-a"

    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for invalid in (
        _token(private_key, audience="other-api"),
        _token(private_key, expires_at=int(time.time()) - 120),
        _token(private_key, issued_at=int(time.time()) + 600),
        _token(other_key),
    ):
        with pytest.raises(APIError) as exc_info:
            asyncio.run(
                service.authenticate(
                    make_request(), api_key=None, bearer=bearer(invalid)
                )
            )
        assert exc_info.value.status_code == 401
        assert exc_info.value.code == "invalid_token"


def test_jwks_unavailable_without_cache_returns_503(monkeypatch) -> None:
    cache = JWKSCache(access_config(mode="oidc").oidc)

    async def fail_refresh():
        raise ValueError("unavailable")

    monkeypatch.setattr(cache, "_refresh", fail_refresh)
    with pytest.raises(APIError) as exc_info:
        asyncio.run(cache.get_key("unknown"))

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "dependency_unavailable"


def test_unknown_kid_refreshes_once_then_returns_401(monkeypatch) -> None:
    cache = JWKSCache(access_config(mode="oidc").oidc)
    refreshes = 0

    async def refresh():
        nonlocal refreshes
        refreshes += 1
        cache._keys = {"different-key": object()}
        cache._expires_at = time.monotonic() + 60

    monkeypatch.setattr(cache, "_refresh", refresh)
    with pytest.raises(APIError) as exc_info:
        asyncio.run(cache.get_key("unknown"))

    assert refreshes == 1
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "invalid_token"


def test_stale_cached_key_is_used_during_temporary_jwks_outage(monkeypatch) -> None:
    cache = JWKSCache(access_config(mode="oidc").oidc)
    cached_key = object()
    cache._keys = {"known": cached_key}
    cache._expires_at = 0

    async def fail_refresh():
        raise ValueError("unavailable")

    monkeypatch.setattr(cache, "_refresh", fail_refresh)

    assert asyncio.run(cache.get_key("known")) is cached_key


def test_rate_limiter_returns_retry_after() -> None:
    limiter = InMemoryRateLimiter(requests=1, window_seconds=60)

    asyncio.run(limiter.acquire("tenant:subject"))
    with pytest.raises(APIError) as exc_info:
        asyncio.run(limiter.acquire("tenant:subject"))

    assert exc_info.value.status_code == 429
    assert int(exc_info.value.headers["Retry-After"]) >= 1


def test_redis_rate_limiter_uses_shared_atomic_counter() -> None:
    class FakeRedis:
        def __init__(self):
            self.calls = []
            self.results = [(1, 60), (2, 59)]

        async def eval(self, *args):
            self.calls.append(args)
            return self.results.pop(0)

    class FakeManager:
        def __init__(self):
            self.client = FakeRedis()

        def get_client(self):
            return self.client

    manager = FakeManager()
    limiter = RedisFixedWindowRateLimiter(
        requests=1, window_seconds=60, manager=manager
    )

    asyncio.run(limiter.acquire("tenant-a:user-a"))
    with pytest.raises(APIError) as exc_info:
        asyncio.run(limiter.acquire("tenant-a:user-a"))

    assert exc_info.value.status_code == 429
    assert exc_info.value.headers["Retry-After"] == "59"
    assert manager.client.calls[0][2] == "shopkeeper:rate:tenant-a:user-a"


def test_redis_rate_limiter_fails_closed_when_redis_is_unavailable() -> None:
    class FailingManager:
        def get_client(self):
            raise ConnectionError("redis unavailable")

    limiter = RedisFixedWindowRateLimiter(
        requests=10, window_seconds=60, manager=FailingManager()
    )

    with pytest.raises(APIError) as exc_info:
        asyncio.run(limiter.acquire("tenant-a:user-a"))

    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "dependency_unavailable"
