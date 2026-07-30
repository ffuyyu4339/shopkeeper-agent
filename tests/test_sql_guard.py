"""SQL 执行边界的只读安全策略测试。"""

import pytest

from app.security.sql_guard import SQLGuard, SQLSafetyError


@pytest.fixture
def guard() -> SQLGuard:
    return SQLGuard(max_sql_length=200)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT order_id FROM fact_order",
        "WITH recent AS (SELECT 1 AS id) SELECT id FROM recent;",
        "SELECT 'DROP TABLE is plain text' AS description",
    ],
)
def test_guard_accepts_readonly_single_query(guard: SQLGuard, sql: str) -> None:
    assert guard.validate(sql).startswith(("SELECT", "WITH"))


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "SELECT * FROM fact_order -- bypass",
        "WITH changed AS (DELETE FROM fact_order) SELECT 1",
        "SELECT SLEEP(10)",
        "SELECT LOAD_FILE('/etc/passwd')",
        "SELECT * FROM fact_order INTO OUTFILE '/tmp/orders'",
        "SELECT * FROM fact_order FOR UPDATE",
        "SELECT * FROM information_schema.tables",
    ],
)
def test_guard_rejects_high_risk_sql(guard: SQLGuard, sql: str) -> None:
    with pytest.raises(SQLSafetyError):
        guard.validate(sql)


def test_guard_rejects_overlong_sql(guard: SQLGuard) -> None:
    with pytest.raises(SQLSafetyError, match="长度超过限制"):
        guard.validate("SELECT " + "x" * 200)


def test_guard_allows_only_tables_in_query_scope() -> None:
    guard = SQLGuard(max_sql_length=500, allowed_schema="dw_test")

    sql = (
        "SELECT f.order_id FROM dw_test.fact_order f "
        "JOIN dim_date d ON f.date_id = d.date_id"
    )

    assert (
        guard.validate(
            sql,
            allowed_tables={"fact_order", "dim_date"},
        )
        == sql
    )


def test_guard_rejects_unauthorized_join_table() -> None:
    guard = SQLGuard(max_sql_length=500, allowed_schema="dw_test")

    with pytest.raises(SQLSafetyError, match="dim_customer"):
        guard.validate(
            "SELECT * FROM fact_order JOIN dim_customer USING (customer_id)",
            allowed_tables={"fact_order"},
        )


def test_guard_excludes_cte_aliases_from_real_table_scope() -> None:
    guard = SQLGuard(max_sql_length=500, allowed_schema="dw_test")
    sql = "WITH recent AS (SELECT order_id FROM fact_order) SELECT order_id FROM recent"

    assert guard.validate(sql, allowed_tables={"fact_order"}) == sql


def test_guard_rejects_other_schema_even_when_table_name_matches() -> None:
    guard = SQLGuard(max_sql_length=500, allowed_schema="dw_test")

    with pytest.raises(SQLSafetyError, match="other.fact_order"):
        guard.validate(
            "SELECT * FROM other.fact_order",
            allowed_tables={"fact_order"},
        )


@pytest.fixture
def field_policy() -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    allowed = {
        "fact_order": frozenset({"order_id", "date_id", "order_amount"}),
        "dim_date": frozenset({"date_id", "year"}),
    }
    schema = {
        "fact_order": frozenset({"order_id", "date_id", "customer_id", "order_amount"}),
        "dim_date": frozenset({"date_id", "year", "quarter"}),
    }
    return allowed, schema


def test_guard_resolves_aliases_and_authorized_columns(guard, field_policy) -> None:
    allowed, schema = field_policy
    sql = (
        "SELECT f.order_amount, d.year FROM fact_order f "
        "JOIN dim_date d ON f.date_id = d.date_id"
    )

    assert (
        guard.validate(
            sql,
            allowed_tables={"fact_order", "dim_date"},
            allowed_columns=allowed,
            schema_columns=schema,
        )
        == sql
    )


def test_guard_rejects_unauthorized_and_ambiguous_columns(guard, field_policy) -> None:
    allowed, schema = field_policy
    for sql, message in (
        ("SELECT customer_id FROM fact_order", "未授权字段"),
        (
            "SELECT date_id FROM fact_order f JOIN dim_date d ON f.date_id=d.date_id",
            "归属不明确",
        ),
    ):
        with pytest.raises(SQLSafetyError, match=message):
            guard.validate(
                sql,
                allowed_tables={"fact_order", "dim_date"},
                allowed_columns=allowed,
                schema_columns=schema,
            )


def test_guard_allows_cte_derived_from_authorized_fields(guard, field_policy) -> None:
    allowed, schema = field_policy
    sql = (
        "WITH totals AS (SELECT order_amount FROM fact_order) "
        "SELECT order_amount FROM totals"
    )

    assert (
        guard.validate(
            sql,
            allowed_tables={"fact_order"},
            allowed_columns=allowed,
            schema_columns=schema,
        )
        == sql
    )


def test_guard_rejects_cte_derived_from_unauthorized_field(guard, field_policy) -> None:
    allowed, schema = field_policy

    with pytest.raises(SQLSafetyError, match="未授权字段"):
        guard.validate(
            "WITH private AS (SELECT customer_id FROM fact_order) "
            "SELECT customer_id FROM private",
            allowed_tables={"fact_order"},
            allowed_columns=allowed,
            schema_columns=schema,
        )


def test_guard_rejects_select_star_without_full_column_grant(
    guard, field_policy
) -> None:
    allowed, schema = field_policy

    with pytest.raises(SQLSafetyError, match=r"SELECT \*"):
        guard.validate(
            "SELECT * FROM fact_order",
            allowed_tables={"fact_order"},
            allowed_columns=allowed,
            schema_columns=schema,
        )

    assert (
        guard.validate(
            "SELECT COUNT(*) FROM fact_order",
            allowed_tables={"fact_order"},
            allowed_columns=allowed,
            schema_columns=schema,
        )
        == "SELECT COUNT(*) FROM fact_order"
    )
