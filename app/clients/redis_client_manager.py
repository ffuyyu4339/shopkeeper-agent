"""Application-level async Redis client used by shared rate limiting."""

from redis.asyncio import Redis

from app.config.app_config import RedisConfig, app_config


class RedisClientManager:
    def __init__(self, config: RedisConfig):
        self.config = config
        self.client: Redis | None = None

    def init(self) -> None:
        self.client = Redis(
            host=self.config.host,
            port=self.config.port,
            db=self.config.database,
            password=self.config.password.get_secret_value() or None,
            ssl=self.config.ssl,
            socket_timeout=self.config.socket_timeout_seconds,
            socket_connect_timeout=self.config.socket_timeout_seconds,
            decode_responses=True,
        )

    def get_client(self) -> Redis:
        if self.client is None:
            raise ConnectionError("Redis client is not initialized")
        return self.client

    async def close(self) -> None:
        if self.client is not None:
            await self.client.aclose()
            self.client = None


redis_client_manager = RedisClientManager(app_config.redis)
