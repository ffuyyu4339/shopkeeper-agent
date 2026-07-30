"""Knowledge build versioning, alias switching, and failure safety tests."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
from app.repositories.qdrant.vector_contract import activate_collection_aliases
from app.services.meta_knowledge_service import MetaKnowledgeService


class FakeSession:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class FakeQdrant:
    def __init__(self, aliases: dict[str, str] | None = None) -> None:
        self.aliases = aliases or {}
        self.updates = 0

    async def get_aliases(self):
        return SimpleNamespace(
            aliases=[
                SimpleNamespace(alias_name=name, collection_name=collection)
                for name, collection in self.aliases.items()
            ]
        )

    async def update_collection_aliases(self, operations) -> None:
        self.updates += 1
        for operation in operations:
            if hasattr(operation, "delete_alias"):
                self.aliases.pop(operation.delete_alias.alias_name, None)
            if hasattr(operation, "create_alias"):
                self.aliases[operation.create_alias.alias_name] = (
                    operation.create_alias.collection_name
                )


class FakeIndices:
    def __init__(self, aliases: dict[str, str] | None = None) -> None:
        self.aliases = aliases or {}

    async def exists_alias(self, *, name: str) -> bool:
        return name in self.aliases

    async def update_aliases(self, *, actions) -> None:
        for action in actions:
            if "remove" in action:
                self.aliases.pop(action["remove"]["alias"], None)
            if "add" in action:
                self.aliases[action["add"]["alias"]] = action["add"]["index"]

    async def delete_alias(self, *, index: str, name: str) -> None:
        self.aliases.pop(name, None)


def _service(builds, qdrant=None, es_indices=None, meta=None):
    qdrant = qdrant or FakeQdrant()
    es_client = SimpleNamespace(indices=es_indices or FakeIndices())
    return MetaKnowledgeService(
        meta_mysql_repository=meta or SimpleNamespace(),
        dw_mysql_repository=SimpleNamespace(),
        column_qdrant_repository=ColumnQdrantRepository(qdrant),
        embedding_client=SimpleNamespace(model_name="test-model", dimensions=2),
        value_es_repository=ValueESRepository(es_client),
        metric_qdrant_repository=MetricQdrantRepository(qdrant),
        knowledge_build_repository=builds,
    )


def test_qdrant_aliases_switch_in_one_update() -> None:
    client = FakeQdrant({"column_info_active": "column_info_v_old"})

    asyncio.run(
        activate_collection_aliases(
            client,
            {
                "column_info_active": "column_info_v_new",
                "metric_info_active": "metric_info_v_new",
            },
        )
    )

    assert client.updates == 1
    assert client.aliases == {
        "column_info_active": "column_info_v_new",
        "metric_info_active": "metric_info_v_new",
    }


def test_elasticsearch_alias_switch_is_atomic_request() -> None:
    indices = FakeIndices({"value_info_active": "value_info_v_old"})
    repository = ValueESRepository(
        SimpleNamespace(indices=indices), index_name="value_info_v_new"
    )

    asyncio.run(repository.activate_alias("value_info_active"))

    assert indices.aliases == {"value_info_active": "value_info_v_new"}


def test_build_failure_is_recorded_without_switching_aliases() -> None:
    class FailingDW:
        async def get_column_types(self, _table_name):
            raise RuntimeError("dependency unavailable")

    class Builds:
        def __init__(self) -> None:
            self.session = FakeSession()
            self.build = None
            self.failed_as = None
            self.released = False

        async def acquire_lock(self, _environment):
            return None

        async def release_lock(self, _environment):
            self.released = True

        async def get(self, _build_id):
            return self.build

        async def begin_build(self, **kwargs):
            self.build = SimpleNamespace(status="building", **kwargs)
            return self.build

        async def mark_failed(self, _build_id, failure_class):
            self.failed_as = failure_class

    builds = Builds()
    qdrant = FakeQdrant(
        {
            "column_info_active": "column_info_v_current",
            "metric_info_active": "metric_info_v_current",
        }
    )
    service = _service(builds, qdrant=qdrant)
    service.dw_mysql_repository = FailingDW()

    with pytest.raises(RuntimeError, match="dependency unavailable"):
        asyncio.run(
            service.build(
                Path("config/meta_config.yaml"),
                build_id="failedbuild",
            )
        )

    assert builds.failed_as == "RuntimeError"
    assert builds.released is True
    assert qdrant.updates == 0
    assert qdrant.aliases["column_info_active"] == "column_info_v_current"


def test_failed_metadata_activation_restores_previous_aliases() -> None:
    old = SimpleNamespace(
        build_id="old",
        status="active",
        embedding_model="test-model",
        embedding_dimensions=2,
        qdrant_collections={
            "column": "column_info_v_old",
            "metric": "metric_info_v_old",
        },
        es_indices={"value": "value_info_v_old"},
        manifest={},
    )
    new = SimpleNamespace(
        build_id="new",
        status="validated",
        embedding_model="test-model",
        embedding_dimensions=2,
        qdrant_collections={
            "column": "column_info_v_new",
            "metric": "metric_info_v_new",
        },
        es_indices={"value": "value_info_v_new"},
        manifest={"tables": [], "columns": [], "metrics": [], "column_metrics": []},
    )

    class Builds:
        def __init__(self) -> None:
            self.session = FakeSession()
            self.released = False

        async def acquire_lock(self, _environment):
            return None

        async def release_lock(self, _environment):
            self.released = True

        async def require(self, build_id):
            return {"old": old, "new": new}[build_id]

        async def get_state(self, _environment):
            return SimpleNamespace(active_build_id="old")

    class FailingMeta:
        async def replace_table_metadata(self, _tables, _columns):
            raise RuntimeError("transaction failed")

    builds = Builds()
    qdrant = FakeQdrant(
        {
            "column_info_active": "column_info_v_old",
            "metric_info_active": "metric_info_v_old",
        }
    )
    es_indices = FakeIndices({"value_info_active": "value_info_v_old"})
    service = _service(
        builds,
        qdrant=qdrant,
        es_indices=es_indices,
        meta=FailingMeta(),
    )

    with pytest.raises(RuntimeError, match="transaction failed"):
        asyncio.run(service.activate("new"))

    assert qdrant.aliases == {
        "column_info_active": "column_info_v_old",
        "metric_info_active": "metric_info_v_old",
    }
    assert es_indices.aliases == {"value_info_active": "value_info_v_old"}
    assert builds.session.rollbacks == 1
    assert builds.released is True


def test_manifest_digest_is_order_independent() -> None:
    first = MetaKnowledgeService.manifest_digest({"tables": [], "metrics": ["a"]})
    second = MetaKnowledgeService.manifest_digest({"metrics": ["a"], "tables": []})

    assert first == second


def test_build_id_rejects_unsafe_physical_index_name() -> None:
    service = _service(SimpleNamespace())

    with pytest.raises(ValueError, match="build_id"):
        asyncio.run(
            service.build(Path("config/meta_config.yaml"), build_id="Unsafe/Name")
        )


def test_activation_rejects_build_from_different_embedding_contract() -> None:
    incompatible = SimpleNamespace(
        build_id="old-model",
        status="validated",
        embedding_model="different-model",
        embedding_dimensions=3,
    )

    class Builds:
        def __init__(self) -> None:
            self.session = FakeSession()
            self.released = False

        async def acquire_lock(self, _environment):
            return None

        async def release_lock(self, _environment):
            self.released = True

        async def require(self, _build_id):
            return incompatible

    builds = Builds()
    service = _service(builds)

    with pytest.raises(RuntimeError, match="Embedding 模型或维度"):
        asyncio.run(service.activate("old-model"))

    assert builds.released is True


def test_cleanup_keeps_active_and_latest_successful_build() -> None:
    class Builds:
        def __init__(self) -> None:
            self.session = FakeSession()
            self.keep_ids = set()

        async def acquire_lock(self, _environment):
            return None

        async def release_lock(self, _environment):
            return None

        async def get_state(self, _environment):
            return SimpleNamespace(active_build_id="active", previous_build_id=None)

        async def latest_successful_ids(self, limit=2):
            assert limit == 2
            return ["active", "fallback"]

        async def list_cleanup_candidates(self, keep_ids):
            self.keep_ids = keep_ids
            return []

    builds = Builds()

    assert asyncio.run(_service(builds).cleanup()) == []
    assert builds.keep_ids == {"active", "fallback"}
