import asyncio

from app.agent.nodes.merge_retrieved_info import merge_retrieved_info
from app.entities.column_info import ColumnInfo
from app.entities.metric_info import MetricInfo
from app.entities.table_info import TableInfo
from app.entities.value_info import ValueInfo
from app.security.authorization import AuthorizationContext


def column(column_id: str, name: str) -> ColumnInfo:
    return ColumnInfo(
        id=column_id,
        name=name,
        type="varchar",
        role="dimension",
        examples=[],
        description=name,
        alias=[],
        table_id="fact_order",
    )


class FakeMetaRepository:
    def __init__(self) -> None:
        self.loaded_columns: list[str] = []

    async def get_column_info_by_id(self, column_id: str):
        self.loaded_columns.append(column_id)
        raise AssertionError("all required authorized columns were already retrieved")

    async def get_key_columns_by_table_id(self, table_id, *, allowed_column_ids):
        assert table_id == "fact_order"
        assert allowed_column_ids == frozenset({"fact_order.order_amount"})
        return []

    async def get_table_info_by_id(self, table_id):
        return TableInfo(table_id, table_id, "fact", "orders")


class FakeRuntime:
    def __init__(self, context):
        self.context = context
        self.events = []
        self.stream_writer = self.events.append


def test_unauthorized_resources_never_enter_merged_agent_state() -> None:
    repository = FakeMetaRepository()
    authorization = AuthorizationContext(
        tenant_id="tenant-a",
        subject="user-a",
        enforced=True,
        table_ids=frozenset({"fact_order"}),
        column_ids=frozenset({"fact_order.order_amount"}),
        metric_ids=frozenset({"GMV"}),
        allowed_columns={"fact_order": frozenset({"order_amount"})},
        schema_columns={"fact_order": frozenset({"order_amount", "customer_id"})},
    )
    runtime = FakeRuntime(
        {"meta_mysql_repository": repository, "authorization": authorization}
    )
    state = {
        "retrieved_column_infos": [
            column("fact_order.order_amount", "order_amount"),
            column("fact_order.customer_id", "customer_id"),
        ],
        "retrieved_metric_infos": [
            MetricInfo("GMV", "GMV", "sales", ["fact_order.order_amount"], []),
            MetricInfo(
                "PRIVATE",
                "private",
                "private",
                ["fact_order.customer_id"],
                [],
            ),
        ],
        "retrieved_value_infos": [
            ValueInfo(
                "fact_order.customer_id.secret",
                "secret",
                "fact_order.customer_id",
            )
        ],
    }

    result = asyncio.run(merge_retrieved_info(state, runtime))

    assert [item["name"] for item in result["metric_infos"]] == ["GMV"]
    assert [item["name"] for item in result["table_infos"][0]["columns"]] == [
        "order_amount"
    ]
    assert repository.loaded_columns == []
