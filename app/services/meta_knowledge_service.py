"""Versioned metadata knowledge-base build lifecycle."""

import hashlib
import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, Protocol

from omegaconf import OmegaConf

from app.clients.embedding_client_manager import EmbeddingClient
from app.config.app_config import app_config
from app.config.meta_config import MetaConfig
from app.entities.column_info import ColumnInfo
from app.entities.column_metric import ColumnMetric
from app.entities.metric_info import MetricInfo
from app.entities.table_info import TableInfo
from app.entities.value_info import ValueInfo
from app.models.knowledge_build import KnowledgeBuildMySQL
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.meta.knowledge_build_repository import (
    KnowledgeBuildRepository,
)
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
from app.repositories.qdrant.vector_contract import (
    activate_collection_aliases,
    ensure_vector_collection,
    remove_collection_aliases,
)

SCHEMA_VERSION = "20260730_02"
BUILD_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


class KnowledgeBuildValidationError(RuntimeError):
    """A physical index does not match its recorded build contract."""


class KnowledgeBuildStateError(RuntimeError):
    """A lifecycle command is invalid for the build's current state."""


class VectorRepository(Protocol):
    collection_name: str

    async def recreate_collection(self) -> None: ...

    async def upsert(
        self,
        ids: list[str],
        embeddings: list[list[float]],
        payloads: list[dict[str, Any]],
        batch_size: int = 10,
    ) -> None: ...


class MetaKnowledgeService:
    """Build, validate, activate, roll back, and clean versioned indexes."""

    def __init__(
        self,
        meta_mysql_repository: MetaMySQLRepository,
        dw_mysql_repository: DWMySQLRepository,
        column_qdrant_repository: ColumnQdrantRepository,
        embedding_client: EmbeddingClient,
        value_es_repository: ValueESRepository,
        metric_qdrant_repository: MetricQdrantRepository,
        knowledge_build_repository: KnowledgeBuildRepository | None = None,
    ):
        self.meta_mysql_repository = meta_mysql_repository
        self.dw_mysql_repository = dw_mysql_repository
        self.column_qdrant_repository = column_qdrant_repository
        self.embedding_client = embedding_client
        self.value_es_repository = value_es_repository
        self.metric_qdrant_repository = metric_qdrant_repository
        self.knowledge_build_repository = knowledge_build_repository

    @property
    def _builds(self) -> KnowledgeBuildRepository:
        if self.knowledge_build_repository is None:
            raise RuntimeError("知识库生命周期仓储尚未配置")
        return self.knowledge_build_repository

    @staticmethod
    def _load_config(config_path: Path) -> MetaConfig:
        context = OmegaConf.load(config_path)
        schema = OmegaConf.structured(MetaConfig)
        return OmegaConf.to_object(OmegaConf.merge(schema, context))

    @staticmethod
    def _version_names(build_id: str) -> tuple[dict[str, str], dict[str, str]]:
        return (
            {
                "column": f"column_info_v_{build_id}",
                "metric": f"metric_info_v_{build_id}",
            },
            {"value": f"value_info_v_{build_id}"},
        )

    @staticmethod
    def _vector_points(
        *,
        collection_name: str,
        entity_id: str,
        payload: dict[str, Any],
        texts: Sequence[tuple[str, str]],
    ) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        for source, text in texts:
            normalized_text = text.strip()
            if not normalized_text:
                continue
            point_id = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"shopkeeper-agent:{collection_name}:{entity_id}:{source}",
            )
            points.append(
                {
                    "id": str(point_id),
                    "embedding_text": normalized_text,
                    "payload": payload,
                }
            )
        return points

    async def _collect_manifest(self, meta_config: MetaConfig) -> dict[str, Any]:
        tables: list[TableInfo] = []
        columns: list[ColumnInfo] = []
        values: list[ValueInfo] = []
        metrics: list[MetricInfo] = []
        column_metrics: list[ColumnMetric] = []

        for table in meta_config.tables:
            tables.append(
                TableInfo(
                    id=table.name,
                    name=table.name,
                    role=table.role,
                    description=table.description,
                )
            )
            column_types = await self.dw_mysql_repository.get_column_types(table.name)
            for column in table.columns:
                examples = await self.dw_mysql_repository.get_column_values(
                    table.name, column.name
                )
                column_info = ColumnInfo(
                    id=f"{table.name}.{column.name}",
                    name=column.name,
                    type=column_types[column.name],
                    role=column.role,
                    examples=examples,
                    description=column.description,
                    alias=column.alias,
                    table_id=table.name,
                )
                columns.append(column_info)
                if column.sync:
                    raw_values = await self.dw_mysql_repository.get_column_values(
                        table.name, column.name, 100000
                    )
                    values.extend(
                        ValueInfo(
                            id=f"{column_info.id}.{value}",
                            value=value,
                            column_id=column_info.id,
                        )
                        for value in raw_values
                    )

        for metric in meta_config.metrics:
            metrics.append(
                MetricInfo(
                    id=metric.name,
                    name=metric.name,
                    description=metric.description,
                    relevant_columns=metric.relevant_columns,
                    alias=metric.alias,
                )
            )
            column_metrics.extend(
                ColumnMetric(column_id=column, metric_id=metric.name)
                for column in metric.relevant_columns
            )

        return {
            "tables": [asdict(item) for item in tables],
            "columns": [asdict(item) for item in columns],
            "values": [asdict(item) for item in values],
            "metrics": [asdict(item) for item in metrics],
            "column_metrics": [asdict(item) for item in column_metrics],
        }

    @staticmethod
    def _points_for_columns(
        columns: list[ColumnInfo], collection_name: str
    ) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        for column in columns:
            points.extend(
                MetaKnowledgeService._vector_points(
                    collection_name=collection_name,
                    entity_id=column.id,
                    payload=asdict(column),
                    texts=[
                        ("name", column.name),
                        ("description", column.description),
                        *[
                            (f"alias:{index}", alias)
                            for index, alias in enumerate(column.alias)
                        ],
                    ],
                )
            )
        return points

    @staticmethod
    def _points_for_metrics(
        metrics: list[MetricInfo], collection_name: str
    ) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        for metric in metrics:
            points.extend(
                MetaKnowledgeService._vector_points(
                    collection_name=collection_name,
                    entity_id=metric.id,
                    payload=asdict(metric),
                    texts=[
                        ("name", metric.name),
                        ("description", metric.description),
                        *[
                            (f"alias:{index}", alias)
                            for index, alias in enumerate(metric.alias)
                        ],
                    ],
                )
            )
        return points

    async def _replace_vector_index(
        self,
        repository: VectorRepository,
        points: list[dict[str, Any]],
    ) -> None:
        embeddings = await self.embedding_client.aembed_documents(
            [point["embedding_text"] for point in points]
        )
        if len(embeddings) != len(points):
            raise RuntimeError(
                "Embedding 返回数量与索引点数量不一致："
                f"expected={len(points)}, actual={len(embeddings)}"
            )
        await repository.recreate_collection()
        await repository.upsert(
            [point["id"] for point in points],
            embeddings,
            [point["payload"] for point in points],
        )

    async def build(self, config_path: Path, *, build_id: str | None = None) -> str:
        """Build isolated physical indexes without changing active aliases."""

        environment = app_config.runtime.environment
        build_id = build_id or uuid.uuid4().hex[:16]
        if BUILD_ID_PATTERN.fullmatch(build_id) is None:
            raise ValueError(
                "build_id 只能包含小写字母、数字、下划线和连字符，长度不超过 32"
            )
        qdrant_names, es_names = self._version_names(build_id)
        await self._builds.acquire_lock(environment)
        await self._builds.session.commit()
        try:
            existing = await self._builds.get(build_id)
            if existing is not None and existing.status in {
                "built",
                "validated",
                "active",
                "ready",
            }:
                self._ensure_embedding_compatible(existing)
                await self._builds.session.commit()
                return build_id

            await self._builds.begin_build(
                build_id=build_id,
                schema_version=SCHEMA_VERSION,
                embedding_model=self.embedding_client.model_name,
                embedding_dimensions=self.embedding_client.dimensions,
                qdrant_collections=qdrant_names,
                es_indices=es_names,
            )
            await self._builds.session.commit()

            meta_config = self._load_config(config_path)
            manifest = await self._collect_manifest(meta_config)
            columns = [ColumnInfo(**item) for item in manifest["columns"]]
            metrics = [MetricInfo(**item) for item in manifest["metrics"]]
            values = [ValueInfo(**item) for item in manifest["values"]]
            column_points = self._points_for_columns(columns, qdrant_names["column"])
            metric_points = self._points_for_metrics(metrics, qdrant_names["metric"])

            column_repository = ColumnQdrantRepository(
                self.column_qdrant_repository.client,
                collection_name=qdrant_names["column"],
            )
            metric_repository = MetricQdrantRepository(
                self.metric_qdrant_repository.client,
                collection_name=qdrant_names["metric"],
            )
            value_repository = ValueESRepository(
                self.value_es_repository.client,
                index_name=es_names["value"],
            )
            await self._replace_vector_index(column_repository, column_points)
            await self._replace_vector_index(metric_repository, metric_points)
            await value_repository.delete_index()
            await value_repository.ensure_index()
            await value_repository.index(values)

            manifest["samples"] = {
                "column": column_points[0]["embedding_text"] if column_points else None,
                "metric": metric_points[0]["embedding_text"] if metric_points else None,
                "value": values[0].value if values else None,
            }
            counts = {
                "tables": len(manifest["tables"]),
                "columns": len(columns),
                "values": len(values),
                "metrics": len(metrics),
                "column_metrics": len(manifest["column_metrics"]),
                "column_vectors": len(column_points),
                "metric_vectors": len(metric_points),
            }
            await self._builds.mark_built(
                build_id,
                manifest=manifest,
                object_counts=counts,
            )
            await self._builds.session.commit()
            return build_id
        except Exception as error:
            await self._builds.session.rollback()
            if await self._builds.get(build_id) is not None:
                await self._builds.mark_failed(build_id, type(error).__name__)
                await self._builds.session.commit()
            raise
        finally:
            await self._builds.release_lock(environment)
            await self._builds.session.commit()

    async def validate(self, build_id: str) -> dict[str, Any]:
        """Validate dimensions, exact counts, and one sample query per index."""

        build = await self._builds.require(build_id)
        if build.status not in {"built", "validated", "active", "ready"}:
            raise KnowledgeBuildStateError(
                f"构建 {build_id} 当前状态不能校验：{build.status}"
            )
        self._ensure_embedding_compatible(build)

        column_name = build.qdrant_collections["column"]
        metric_name = build.qdrant_collections["metric"]
        value_name = build.es_indices["value"]
        await ensure_vector_collection(
            self.column_qdrant_repository.client,
            column_name,
            dimensions=build.embedding_dimensions,
        )
        await ensure_vector_collection(
            self.metric_qdrant_repository.client,
            metric_name,
            dimensions=build.embedding_dimensions,
        )
        column_repository = ColumnQdrantRepository(
            self.column_qdrant_repository.client, collection_name=column_name
        )
        metric_repository = MetricQdrantRepository(
            self.metric_qdrant_repository.client, collection_name=metric_name
        )
        value_repository = ValueESRepository(
            self.value_es_repository.client, index_name=value_name
        )
        actual_counts = {
            "column_vectors": await column_repository.count(),
            "metric_vectors": await metric_repository.count(),
            "values": await value_repository.count(),
        }
        expected_counts = {name: build.object_counts[name] for name in actual_counts}
        if actual_counts != expected_counts:
            raise KnowledgeBuildValidationError(
                f"索引对象数量不一致：expected={expected_counts}, actual={actual_counts}"
            )

        sample_results: dict[str, bool] = {}
        for kind, repository in (
            ("column", column_repository),
            ("metric", metric_repository),
        ):
            sample = build.manifest["samples"].get(kind)
            if sample:
                embedding = await self.embedding_client.aembed_query(sample)
                sample_results[kind] = bool(
                    await repository.search(embedding, score_threshold=0, limit=1)
                )
            else:
                sample_results[kind] = True
        value_sample = build.manifest["samples"].get("value")
        sample_results["value"] = (
            bool(
                await value_repository.search(value_sample, score_threshold=0, limit=1)
            )
            if value_sample
            else True
        )
        if not all(sample_results.values()):
            raise KnowledgeBuildValidationError(f"抽样检索失败：{sample_results}")

        summary = {
            "counts": actual_counts,
            "dimensions": build.embedding_dimensions,
            "samples": sample_results,
        }
        await self._builds.mark_validated(build_id, summary)
        await self._builds.session.commit()
        return summary

    async def _switch_aliases(self, build: KnowledgeBuildMySQL) -> None:
        await activate_collection_aliases(
            self.column_qdrant_repository.client,
            {
                ColumnQdrantRepository.active_alias: build.qdrant_collections["column"],
                MetricQdrantRepository.active_alias: build.qdrant_collections["metric"],
            },
        )
        await ValueESRepository(
            self.value_es_repository.client,
            index_name=build.es_indices["value"],
        ).activate_alias(ValueESRepository.active_alias)

    def _ensure_embedding_compatible(self, build: KnowledgeBuildMySQL) -> None:
        if (
            build.embedding_model != self.embedding_client.model_name
            or build.embedding_dimensions != self.embedding_client.dimensions
        ):
            raise KnowledgeBuildStateError(
                "构建使用的 Embedding 模型或维度与当前运行时不一致："
                f"build=({build.embedding_model}, {build.embedding_dimensions}), "
                f"runtime=({self.embedding_client.model_name}, "
                f"{self.embedding_client.dimensions})"
            )

    async def _restore_aliases(self, build: KnowledgeBuildMySQL | None) -> None:
        if build is not None:
            await self._switch_aliases(build)
            return
        await remove_collection_aliases(
            self.column_qdrant_repository.client,
            {
                ColumnQdrantRepository.active_alias,
                MetricQdrantRepository.active_alias,
            },
        )
        await self.value_es_repository.remove_alias(ValueESRepository.active_alias)

    async def activate(self, build_id: str) -> None:
        """Switch aliases, then transactionally publish its metadata manifest."""

        environment = app_config.runtime.environment
        await self._builds.acquire_lock(environment)
        await self._builds.session.commit()
        previous: KnowledgeBuildMySQL | None = None
        aliases_switched = False
        try:
            target = await self._builds.require(build_id)
            if target.status not in {"validated", "active", "ready"}:
                raise KnowledgeBuildStateError(
                    f"构建 {build_id} 未通过校验：{target.status}"
                )
            self._ensure_embedding_compatible(target)
            state = await self._builds.get_state(environment)
            if state and state.active_build_id == build_id:
                await self._builds.session.commit()
                return
            if state and state.active_build_id:
                previous = await self._builds.require(state.active_build_id)
            await self._builds.session.commit()

            await activate_collection_aliases(
                self.column_qdrant_repository.client,
                {
                    ColumnQdrantRepository.active_alias: target.qdrant_collections[
                        "column"
                    ],
                    MetricQdrantRepository.active_alias: target.qdrant_collections[
                        "metric"
                    ],
                },
            )
            aliases_switched = True
            try:
                await ValueESRepository(
                    self.value_es_repository.client,
                    index_name=target.es_indices["value"],
                ).activate_alias(ValueESRepository.active_alias)
            except Exception:
                await self._restore_aliases(previous)
                aliases_switched = False
                raise
            manifest = target.manifest
            await self.meta_mysql_repository.replace_table_metadata(
                [TableInfo(**item) for item in manifest["tables"]],
                [ColumnInfo(**item) for item in manifest["columns"]],
            )
            await self.meta_mysql_repository.replace_metric_metadata(
                [MetricInfo(**item) for item in manifest["metrics"]],
                [ColumnMetric(**item) for item in manifest["column_metrics"]],
            )
            await self._builds.set_active(environment, build_id)
            await self._builds.session.commit()
        except Exception:
            await self._builds.session.rollback()
            if aliases_switched:
                await self._restore_aliases(previous)
            raise
        finally:
            await self._builds.release_lock(environment)
            await self._builds.session.commit()

    async def rollback(self) -> str:
        """Activate the previously successful build and return its identifier."""

        state = await self._builds.get_state(app_config.runtime.environment)
        if state is None or state.previous_build_id is None:
            raise KnowledgeBuildStateError("没有可回滚的上一成功版本")
        previous_build_id = state.previous_build_id
        await self._builds.session.commit()
        await self.activate(previous_build_id)
        return previous_build_id

    async def cleanup(self) -> list[str]:
        """Delete physical indexes except current and previous successful builds."""

        environment = app_config.runtime.environment
        await self._builds.acquire_lock(environment)
        await self._builds.session.commit()
        cleaned: list[str] = []
        try:
            state = await self._builds.get_state(environment)
            keep_ids = (
                {state.active_build_id, state.previous_build_id} - {None}
                if state
                else set()
            )
            if len(keep_ids) < 2:
                for successful_id in await self._builds.latest_successful_ids(limit=2):
                    keep_ids.add(successful_id)
                    if len(keep_ids) == 2:
                        break
            candidates = await self._builds.list_cleanup_candidates(keep_ids)
            for build in candidates:
                for collection_name in build.qdrant_collections.values():
                    await ColumnQdrantRepository(
                        self.column_qdrant_repository.client,
                        collection_name=collection_name,
                    ).delete_collection()
                for index_name in build.es_indices.values():
                    await ValueESRepository(
                        self.value_es_repository.client,
                        index_name=index_name,
                    ).delete_index()
                await self._builds.mark_cleaned(build.build_id)
                cleaned.append(build.build_id)
            await self._builds.session.commit()
            return cleaned
        except Exception:
            await self._builds.session.rollback()
            raise
        finally:
            await self._builds.release_lock(environment)
            await self._builds.session.commit()

    @staticmethod
    def manifest_digest(manifest: dict[str, Any]) -> str:
        """Stable digest useful for idempotence assertions and audit output."""

        payload = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
        return hashlib.sha256(payload).hexdigest()
