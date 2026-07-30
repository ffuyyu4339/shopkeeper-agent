"""关键 Agent 节点的成功、校验失败与执行失败路径。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.nodes.add_extra_context import add_extra_context
from app.agent.nodes.extract_keywords import extract_keywords
from app.agent.nodes.filter_metric import filter_metric
from app.agent.nodes.filter_table import filter_table
from app.agent.nodes.generate_sql import generate_sql
from app.agent.nodes.run_sql import run_sql
from app.agent.nodes.validate_sql import validate_sql
from app.security.authorization import AuthorizationContext


class Chain:
    def __init__(self, result):
        self.ainvoke = AsyncMock(return_value=result)


def runtime(**context):
    events = []
    value = SimpleNamespace(context=context, stream_writer=events.append)
    return value, events


@pytest.mark.anyio
async def test_add_extra_context_builds_date_and_db_info() -> None:
    repository = SimpleNamespace(
        get_db_info=AsyncMock(return_value={"dialect": "mysql", "version": "8.4"})
    )
    value, events = runtime(dw_mysql_repository=repository)

    result = await add_extra_context({}, value)

    assert result["db_info"] == {"dialect": "mysql", "version": "8.4"}
    assert result["date_info"]["quarter"].startswith("Q")
    assert events[-1]["status"] == "success"


@pytest.mark.anyio
async def test_extract_keywords_keeps_original_query(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.agent.nodes.extract_keywords.jieba.analyse.extract_tags",
        lambda *_args, **_kwargs: ["销售额", "销售额"],
    )
    value, events = runtime()

    result = await extract_keywords({"query": "查询销售额"}, value)

    assert result == {"keywords": ["销售额", "查询销售额"]}
    assert events[-1]["status"] == "success"


@pytest.mark.anyio
async def test_filter_metric_selects_original_objects(monkeypatch) -> None:
    metrics = [
        {"name": "GMV", "description": "成交额", "relevant_columns": []},
        {"name": "订单数", "description": "订单量", "relevant_columns": []},
    ]
    monkeypatch.setattr(
        "app.agent.nodes.filter_metric.build_prompt_chain", lambda _name: Chain(["GMV"])
    )
    value, events = runtime()

    result = await filter_metric({"query": "成交额", "metric_infos": metrics}, value)

    assert result["metric_infos"] == [metrics[0]]
    assert events[-1]["status"] == "success"


@pytest.mark.anyio
async def test_filter_table_limits_columns(monkeypatch) -> None:
    tables = [
        {
            "name": "orders",
            "description": "订单",
            "columns": [
                {"name": "amount", "description": "金额"},
                {"name": "secret", "description": "内部字段"},
            ],
        }
    ]
    monkeypatch.setattr(
        "app.agent.nodes.filter_table.build_prompt_chain",
        lambda _name: Chain({"orders": ["amount"]}),
    )
    value, events = runtime()

    result = await filter_table({"query": "成交额", "table_infos": tables}, value)

    assert [item["name"] for item in result["table_infos"][0]["columns"]] == ["amount"]
    assert events[-1]["status"] == "success"


@pytest.mark.anyio
async def test_generate_sql_returns_candidate(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.agent.nodes.generate_sql.build_prompt_chain",
        lambda _name: Chain("SELECT amount FROM orders"),
    )
    value, events = runtime()
    state = {
        "query": "成交额",
        "table_infos": [],
        "metric_infos": [],
        "date_info": {},
        "db_info": {},
    }

    result = await generate_sql(state, value)

    assert result == {"sql": "SELECT amount FROM orders", "correction_attempts": 0}
    assert events[-1]["status"] == "success"


def sql_runtime(repository):
    return runtime(
        dw_mysql_repository=repository,
        authorization=AuthorizationContext(
            tenant_id="tenant-a",
            subject="user-a",
            enforced=True,
            allowed_columns={"orders": frozenset({"amount"})},
            schema_columns={"orders": frozenset({"amount"})},
        ),
    )


@pytest.mark.anyio
async def test_validate_and_run_sql_success() -> None:
    repository = SimpleNamespace(
        validate=AsyncMock(return_value=None),
        run=AsyncMock(return_value=[{"amount": 12}]),
    )
    value, events = sql_runtime(repository)
    state = {"sql": "SELECT amount FROM orders", "table_infos": [{"name": "orders"}]}

    assert await validate_sql(state, value) == {"error": None}
    await run_sql(state, value)

    assert events[-1] == {"type": "result", "data": [{"amount": 12}]}
    repository.run.assert_awaited_once_with(
        state["sql"],
        allowed_tables={"orders"},
        allowed_columns={"orders": frozenset({"amount"})},
        schema_columns={"orders": frozenset({"amount"})},
    )


@pytest.mark.anyio
async def test_validate_sql_returns_safe_correction_error() -> None:
    repository = SimpleNamespace(validate=AsyncMock(side_effect=ValueError("bad sql")))
    value, events = sql_runtime(repository)

    result = await validate_sql(
        {"sql": "SELECT bad FROM orders", "table_infos": [{"name": "orders"}]},
        value,
    )

    assert result == {"error": "bad sql"}
    assert events[-1]["status"] == "success"


@pytest.mark.anyio
async def test_run_sql_failure_is_reported_and_raised() -> None:
    repository = SimpleNamespace(run=AsyncMock(side_effect=TimeoutError("slow")))
    value, events = sql_runtime(repository)

    with pytest.raises(TimeoutError):
        await run_sql(
            {"sql": "SELECT amount FROM orders", "table_infos": [{"name": "orders"}]},
            value,
        )

    assert events[-1]["status"] == "error"
