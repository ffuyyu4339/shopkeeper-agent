"""Persistence and locking for versioned knowledge-base builds."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge_build import (
    KnowledgeBuildMySQL,
    KnowledgeIndexStateMySQL,
)


class KnowledgeBuildNotFoundError(LookupError):
    """Requested build does not exist."""


class KnowledgeBuildLockError(RuntimeError):
    """Another build lifecycle command owns the environment lock."""


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class KnowledgeBuildRepository:
    """Stores build manifests, validation results, and active pointers."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        lock_session: AsyncSession | None = None,
    ):
        self.session = session
        self.lock_session = lock_session or session

    async def acquire_lock(self, environment: str, timeout_seconds: int = 0) -> None:
        if self.lock_session is self.session:
            raise RuntimeError("知识库构建锁必须使用独立数据库会话")
        result = await self.lock_session.execute(
            text("SELECT GET_LOCK(:name, :timeout)"),
            {
                "name": f"shopkeeper:knowledge-build:{environment}",
                "timeout": timeout_seconds,
            },
        )
        if result.scalar_one() != 1:
            await self.lock_session.rollback()
            raise KnowledgeBuildLockError(
                f"环境 {environment} 已有知识库生命周期任务运行"
            )

    async def release_lock(self, environment: str) -> None:
        await self.lock_session.execute(
            text("SELECT RELEASE_LOCK(:name)"),
            {"name": f"shopkeeper:knowledge-build:{environment}"},
        )
        await self.lock_session.commit()

    async def get(self, build_id: str) -> KnowledgeBuildMySQL | None:
        return await self.session.get(KnowledgeBuildMySQL, build_id)

    async def require(self, build_id: str) -> KnowledgeBuildMySQL:
        build = await self.get(build_id)
        if build is None:
            raise KnowledgeBuildNotFoundError(f"知识库构建不存在：{build_id}")
        return build

    async def begin_build(
        self,
        *,
        build_id: str,
        schema_version: str,
        embedding_model: str,
        embedding_dimensions: int,
        qdrant_collections: dict[str, str],
        es_indices: dict[str, str],
    ) -> KnowledgeBuildMySQL:
        build = await self.get(build_id)
        if build is None:
            build = KnowledgeBuildMySQL(
                build_id=build_id,
                schema_version=schema_version,
                embedding_model=embedding_model,
                embedding_dimensions=embedding_dimensions,
                status="building",
                object_counts={},
                manifest={},
                qdrant_collections=qdrant_collections,
                es_indices=es_indices,
            )
            self.session.add(build)
        else:
            build.schema_version = schema_version
            build.embedding_model = embedding_model
            build.embedding_dimensions = embedding_dimensions
            build.status = "building"
            build.started_at = _now()
            build.completed_at = None
            build.activated_at = None
            build.object_counts = {}
            build.failure_class = None
            build.manifest = {}
            build.qdrant_collections = qdrant_collections
            build.es_indices = es_indices
            build.validation_summary = None
        await self.session.flush()
        return build

    async def mark_built(
        self,
        build_id: str,
        *,
        manifest: dict[str, Any],
        object_counts: dict[str, int],
    ) -> None:
        build = await self.require(build_id)
        build.status = "built"
        build.manifest = manifest
        build.object_counts = object_counts
        build.completed_at = _now()
        build.failure_class = None

    async def mark_validated(
        self,
        build_id: str,
        summary: dict[str, Any],
    ) -> None:
        build = await self.require(build_id)
        if build.status == "built":
            build.status = "validated"
        build.validation_summary = summary
        build.completed_at = _now()

    async def mark_failed(self, build_id: str, failure_class: str) -> None:
        build = await self.require(build_id)
        build.status = "failed"
        build.failure_class = failure_class[:128]
        build.completed_at = _now()

    async def get_state(
        self,
        environment: str,
        *,
        for_update: bool = False,
    ) -> KnowledgeIndexStateMySQL | None:
        statement = select(KnowledgeIndexStateMySQL).where(
            KnowledgeIndexStateMySQL.environment == environment
        )
        if for_update:
            statement = statement.with_for_update()
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def set_active(self, environment: str, build_id: str) -> None:
        target = await self.require(build_id)
        state = await self.get_state(environment, for_update=True)
        old_active_id = state.active_build_id if state is not None else None

        if state is None:
            state = KnowledgeIndexStateMySQL(
                environment=environment,
                active_build_id=build_id,
                previous_build_id=None,
            )
            self.session.add(state)
        else:
            state.previous_build_id = old_active_id
            state.active_build_id = build_id
            state.updated_at = _now()

        if old_active_id and old_active_id != build_id:
            old_active = await self.require(old_active_id)
            old_active.status = "ready"
        target.status = "active"
        target.activated_at = _now()

    async def list_cleanup_candidates(
        self,
        keep_ids: set[str],
    ) -> list[KnowledgeBuildMySQL]:
        statement = select(KnowledgeBuildMySQL).where(
            KnowledgeBuildMySQL.status != "cleaned"
        )
        builds = list((await self.session.execute(statement)).scalars().all())
        return [build for build in builds if build.build_id not in keep_ids]

    async def latest_successful_ids(self, limit: int = 2) -> list[str]:
        statement = (
            select(KnowledgeBuildMySQL.build_id)
            .where(
                KnowledgeBuildMySQL.status.in_(
                    ["built", "validated", "active", "ready"]
                )
            )
            .order_by(KnowledgeBuildMySQL.completed_at.desc())
            .limit(limit)
        )
        return list((await self.session.execute(statement)).scalars().all())

    async def mark_cleaned(self, build_id: str) -> None:
        build = await self.require(build_id)
        build.status = "cleaned"
