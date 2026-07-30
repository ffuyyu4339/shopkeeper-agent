"""Authentication, JWKS verification and request rate limiting."""

import asyncio
import hashlib
import math
import secrets
import time
from dataclasses import dataclass, replace
from typing import Any, Literal

import httpx
import jwt
from fastapi import Request, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from redis.exceptions import RedisError

from app.api.errors import APIError
from app.clients.redis_client_manager import RedisClientManager, redis_client_manager
from app.config.app_config import APIAccessConfig, OIDCConfig, app_config
from app.observability.metrics import ACCESS_REJECTIONS

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
operations_key_header = APIKeyHeader(name="X-Operations-Key", auto_error=False)
bearer_scheme = HTTPBearer(auto_error=False)

AuthMethod = Literal["disabled", "api_key", "oidc", "operations_api_key"]


@dataclass(frozen=True)
class AccessPrincipal:
    subject: str
    tenant_id: str
    roles: tuple[str, ...] = ()
    scopes: frozenset[str] = frozenset()
    auth_method: AuthMethod = "disabled"
    issuer: str = ""
    external_subject: str = ""

    def with_access(self, *, roles: set[str], scopes: set[str]) -> "AccessPrincipal":
        return replace(self, roles=tuple(sorted(roles)), scopes=frozenset(scopes))


@dataclass
class _RateWindow:
    started_at: float
    count: int = 0


class InMemoryRateLimiter:
    """Single-process fixed window limiter; Redis replaces this in phase 2."""

    def __init__(self, *, requests: int, window_seconds: int):
        self.requests = requests
        self.window_seconds = window_seconds
        self._windows: dict[str, _RateWindow] = {}
        self._lock = asyncio.Lock()
        self._operations = 0

    async def acquire(self, identity: str) -> None:
        now = time.monotonic()
        async with self._lock:
            self._operations += 1
            if self._operations % 128 == 0:
                self._windows = {
                    key: window
                    for key, window in self._windows.items()
                    if now - window.started_at < self.window_seconds
                }

            window = self._windows.get(identity)
            if window is None or now - window.started_at >= self.window_seconds:
                self._windows[identity] = _RateWindow(started_at=now, count=1)
                return
            if window.count >= self.requests:
                if (
                    app_config.observability.enabled
                    and app_config.observability.metrics_enabled
                ):
                    ACCESS_REJECTIONS.labels("rate_limit").inc()
                retry_after = max(
                    1,
                    math.ceil(self.window_seconds - (now - window.started_at)),
                )
                raise APIError(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    code="rate_limited",
                    message="请求过于频繁，请稍后重试。",
                    headers={"Retry-After": str(retry_after)},
                )
            window.count += 1


class RedisFixedWindowRateLimiter:
    """Atomic fixed-window counter shared by every backend replica."""

    _script = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('TTL', KEYS[1])
return {count, ttl}
"""

    def __init__(
        self,
        *,
        requests: int,
        window_seconds: int,
        manager: RedisClientManager,
    ) -> None:
        self.requests = requests
        self.window_seconds = window_seconds
        self.manager = manager

    async def acquire(self, identity: str) -> None:
        key = f"shopkeeper:rate:{identity}"
        try:
            count, ttl = await self.manager.get_client().eval(
                self._script,
                1,
                key,
                self.window_seconds,
            )
        except (RedisError, OSError, ConnectionError) as error:
            raise APIError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="dependency_unavailable",
                message="查询限流服务暂时不可用。",
            ) from error
        if int(count) <= self.requests:
            return
        if (
            app_config.observability.enabled
            and app_config.observability.metrics_enabled
        ):
            ACCESS_REJECTIONS.labels("rate_limit").inc()
        raise APIError(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="rate_limited",
            message="请求过于频繁，请稍后重试。",
            headers={"Retry-After": str(max(1, int(ttl)))},
        )


class JWKSCache:
    """Caches signing keys and refreshes once when a token uses an unknown kid."""

    _algorithms = frozenset({"RS256"})

    def __init__(self, config: OIDCConfig):
        self.config = config
        self._keys: dict[str, Any] = {}
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def get_key(self, kid: str) -> Any:
        now = time.monotonic()
        cached = self._keys.get(kid)
        if cached is not None and now < self._expires_at:
            return cached

        async with self._lock:
            now = time.monotonic()
            cached = self._keys.get(kid)
            if cached is not None and now < self._expires_at:
                return cached
            try:
                await self._refresh()
            except (httpx.HTTPError, ValueError, KeyError) as error:
                cached = self._keys.get(kid)
                if cached is not None:
                    return cached
                raise APIError(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    code="dependency_unavailable",
                    message="身份验证服务暂时不可用。",
                ) from error

            key = self._keys.get(kid)
            if key is None:
                raise APIError(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    code="invalid_token",
                    message="身份令牌无效。",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return key

    async def _refresh(self) -> None:
        async with httpx.AsyncClient(
            timeout=self.config.http_timeout_seconds
        ) as client:
            response = await client.get(self.config.jwks_url)
            response.raise_for_status()
            payload = response.json()

        keys: dict[str, Any] = {}
        for item in payload.get("keys", []):
            kid = item.get("kid")
            if not kid or item.get("alg") not in self._algorithms:
                continue
            keys[kid] = jwt.PyJWK.from_dict(item).key
        if not keys:
            raise ValueError("JWKS did not contain supported signing keys")
        self._keys = keys
        self._expires_at = time.monotonic() + self.config.jwks_cache_seconds


class AuthenticationService:
    def __init__(self, config: APIAccessConfig):
        self.config = config
        self.jwks = JWKSCache(config.oidc)

    async def authenticate(
        self,
        request: Request,
        *,
        api_key: str | None,
        bearer: HTTPAuthorizationCredentials | None,
    ) -> AccessPrincipal:
        if self.config.mode == "disabled":
            subject = request.client.host if request.client else "anonymous"
            return AccessPrincipal(
                subject=subject,
                tenant_id="development",
                auth_method="disabled",
                issuer="disabled",
                external_subject=subject,
            )
        if self.config.mode == "api_key":
            return self._authenticate_api_key(api_key)
        return await self._authenticate_oidc(bearer)

    def _authenticate_api_key(self, provided: str | None) -> AccessPrincipal:
        expected = self.config.api_key.get_secret_value()
        if not provided:
            self._reject("authentication_required", "需要提供身份凭据。")
        if not secrets.compare_digest(provided or "", expected):
            self._reject("invalid_token", "身份凭据无效。")
        digest = hashlib.sha256((provided or "").encode()).hexdigest()[:16]
        return AccessPrincipal(
            subject=digest,
            tenant_id=self.config.api_key_tenant,
            auth_method="api_key",
            issuer="api_key",
            external_subject=digest,
        )

    async def _authenticate_oidc(
        self, bearer: HTTPAuthorizationCredentials | None
    ) -> AccessPrincipal:
        if bearer is None or bearer.scheme.casefold() != "bearer":
            self._reject("authentication_required", "需要登录后访问。")
        token = bearer.credentials
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            algorithm = header.get("alg")
            if not kid or algorithm not in JWKSCache._algorithms:
                raise jwt.InvalidTokenError("unsupported token header")
            key = await self.jwks.get_key(kid)
            claims = jwt.decode(
                token,
                key=key,
                algorithms=[algorithm],
                audience=self.config.oidc.audience,
                issuer=self.config.oidc.issuer,
                leeway=self.config.oidc.clock_skew_seconds,
                options={
                    "require": ["exp", "iat", "sub"],
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                },
            )
            tenant = claims.get(self.config.oidc.tenant_claim)
            subject = claims.get("sub")
            if not isinstance(tenant, str) or not tenant.strip():
                raise jwt.InvalidTokenError("tenant claim missing")
            if not isinstance(subject, str) or not subject.strip():
                raise jwt.InvalidTokenError("subject claim missing")
        except APIError:
            raise
        except jwt.PyJWTError as error:
            raise APIError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                code="invalid_token",
                message="身份令牌无效或已过期。",
                headers={"WWW-Authenticate": "Bearer"},
            ) from error
        return AccessPrincipal(
            subject=subject,
            tenant_id=tenant,
            auth_method="oidc",
            issuer=self.config.oidc.issuer,
            external_subject=subject,
        )

    @staticmethod
    def _reject(code: str, message: str) -> None:
        if (
            app_config.observability.enabled
            and app_config.observability.metrics_enabled
        ):
            ACCESS_REJECTIONS.labels("authentication").inc()
        raise APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code=code,
            message=message,
            headers={"WWW-Authenticate": "Bearer, ApiKey"},
        )


authentication_service = AuthenticationService(app_config.api_access)
if app_config.api_access.rate_limit_backend == "redis":
    query_rate_limiter = RedisFixedWindowRateLimiter(
        requests=app_config.api_access.rate_limit_requests,
        window_seconds=app_config.api_access.rate_limit_window_seconds,
        manager=redis_client_manager,
    )
else:
    query_rate_limiter = InMemoryRateLimiter(
        requests=app_config.api_access.rate_limit_requests,
        window_seconds=app_config.api_access.rate_limit_window_seconds,
    )


async def authenticate_request(
    request: Request,
    api_key: str | None = Security(api_key_header),
    bearer: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
) -> AccessPrincipal:
    return await authentication_service.authenticate(
        request, api_key=api_key, bearer=bearer
    )


async def require_query_access(
    principal: AccessPrincipal = Security(authenticate_request),
) -> AccessPrincipal:
    await query_rate_limiter.acquire(f"{principal.tenant_id}:{principal.subject}")
    return principal
