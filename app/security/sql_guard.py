"""Agent 生成 SQL 在进入数据库前必须通过的保守安全策略。"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from sqlglot import exp, parse_one
from sqlglot.errors import ParseError
from sqlglot.optimizer.scope import Scope, traverse_scope


class SQLSafetyError(ValueError):
    """SQL 违反只读查询安全策略。"""


def _mask_quoted_content(sql: str) -> str:
    """屏蔽字符串和引用标识符内容，只保留待审计的 SQL 结构。"""

    masked = list(sql)
    index = 0
    while index < len(sql):
        quote = sql[index]
        if quote not in {"'", '"', "`"}:
            index += 1
            continue

        index += 1
        while index < len(sql):
            char = sql[index]
            masked[index] = " "
            if char == "\\" and index + 1 < len(sql):
                index += 1
                masked[index] = " "
            elif char == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    index += 1
                    masked[index] = " "
                else:
                    break
            index += 1
        else:
            raise SQLSafetyError("SQL 包含未闭合的引用内容")
        index += 1
    return "".join(masked)


@dataclass(frozen=True)
class SQLGuard:
    """执行边界使用的单语句只读 SQL 守卫。"""

    max_sql_length: int
    allowed_schema: str | None = None

    _blocked_operations = re.compile(
        r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|"
        r"REPLACE|MERGE|CALL|EXECUTE|PREPARE|HANDLER|LOAD)\b",
        re.IGNORECASE,
    )
    _blocked_functions = re.compile(
        r"\b(SLEEP|BENCHMARK|GET_LOCK|RELEASE_LOCK|LOAD_FILE)\s*\(",
        re.IGNORECASE,
    )
    _blocked_clauses = re.compile(
        r"\bINTO\s+(OUTFILE|DUMPFILE)\b|\bFOR\s+UPDATE\b|"
        r"\bLOCK\s+IN\s+SHARE\s+MODE\b",
        re.IGNORECASE,
    )
    _system_schemas = re.compile(
        r"\b(INFORMATION_SCHEMA|PERFORMANCE_SCHEMA|MYSQL|SYS)\s*\.",
        re.IGNORECASE,
    )

    def validate(
        self,
        raw_sql: str,
        *,
        allowed_tables: Iterable[str] | None = None,
        allowed_columns: dict[str, frozenset[str]] | None = None,
        schema_columns: dict[str, frozenset[str]] | None = None,
    ) -> str:
        """规范化并验证 SQL，返回可交给数据库的只读单语句。"""

        sql = raw_sql.strip()
        if sql.endswith(";"):
            sql = sql[:-1].rstrip()
        if not sql:
            raise SQLSafetyError("SQL 不能为空")
        if len(sql) > self.max_sql_length:
            raise SQLSafetyError(
                f"SQL 长度超过限制：{len(sql)} > {self.max_sql_length}"
            )

        structural_sql = _mask_quoted_content(sql)
        if re.search(r"(--|#|/\*)", structural_sql):
            raise SQLSafetyError("SQL 不允许包含注释")
        if ";" in structural_sql:
            raise SQLSafetyError("只允许执行一条 SQL")
        if not re.match(r"^\s*(SELECT|WITH)\b", structural_sql, re.IGNORECASE):
            raise SQLSafetyError("SQL 必须以 SELECT 或 WITH 开头")
        if self._blocked_operations.search(structural_sql):
            raise SQLSafetyError("SQL 包含写入、DDL 或动态执行操作")
        if self._blocked_functions.search(structural_sql):
            raise SQLSafetyError("SQL 包含禁止的高风险函数")
        if self._blocked_clauses.search(structural_sql):
            raise SQLSafetyError("SQL 包含文件写入或锁定操作")
        if self._system_schemas.search(structural_sql):
            raise SQLSafetyError("SQL 不允许访问系统 Schema")
        expression = self._parse(sql)
        self._validate_table_scope(expression, allowed_tables)
        if allowed_columns is not None:
            self._validate_column_scope(
                expression,
                allowed_columns=allowed_columns,
                schema_columns=schema_columns or {},
            )
        return sql

    @staticmethod
    def _parse(sql: str) -> exp.Expression:
        try:
            return parse_one(sql, read="mysql")
        except ParseError as exc:
            raise SQLSafetyError(f"SQL AST 解析失败：{exc}") from exc

    def _validate_table_scope(
        self, expression: exp.Expression, allowed_tables: Iterable[str] | None
    ) -> None:
        if allowed_tables is None:
            return

        allowed = {table.casefold() for table in allowed_tables}
        cte_names = {
            cte.alias_or_name.casefold()
            for cte in expression.find_all(exp.CTE)
            if cte.alias_or_name
        }
        unauthorized: set[str] = set()
        for table in expression.find_all(exp.Table):
            table_name = table.name
            if (
                table_name.casefold() in cte_names
                and not table.db
                and not table.catalog
            ):
                continue

            qualified_name = ".".join(
                part for part in (table.catalog, table.db, table_name) if part
            )
            schema_allowed = not table.catalog and (
                not table.db
                or (
                    self.allowed_schema is not None
                    and table.db.casefold() == self.allowed_schema.casefold()
                )
            )
            if not schema_allowed or table_name.casefold() not in allowed:
                unauthorized.add(qualified_name)

        if unauthorized:
            raise SQLSafetyError(
                "SQL 引用了授权范围之外的表：" + ", ".join(sorted(unauthorized))
            )

    def _validate_column_scope(
        self,
        expression: exp.Expression,
        *,
        allowed_columns: dict[str, frozenset[str]],
        schema_columns: dict[str, frozenset[str]],
    ) -> None:
        allowed = {
            table.casefold(): {column.casefold() for column in columns}
            for table, columns in allowed_columns.items()
        }
        schemas = {
            table.casefold(): {column.casefold() for column in columns}
            for table, columns in schema_columns.items()
        }

        for scope in traverse_scope(expression):
            sources = {name.casefold(): value for name, value in scope.sources.items()}
            for selected in scope.expression.selects:
                if isinstance(selected, exp.Star):
                    self._validate_star(sources.values(), allowed, schemas)
                elif isinstance(selected, exp.Column) and selected.is_star:
                    source = sources.get(selected.table.casefold())
                    if source is None:
                        raise SQLSafetyError("SELECT * 的表别名无法解析")
                    self._validate_star([source], allowed, schemas)

            for column in scope.columns:
                self._validate_column(
                    column,
                    sources=sources,
                    allowed=allowed,
                    schemas=schemas,
                )

            for join in scope.expression.args.get("joins") or []:
                for identifier in join.args.get("using") or []:
                    self._validate_using_column(
                        identifier.name,
                        sources=sources,
                        allowed=allowed,
                        schemas=schemas,
                    )

    @staticmethod
    def _source_columns(
        source: exp.Table | Scope,
        schemas: dict[str, set[str]],
    ) -> set[str]:
        if isinstance(source, exp.Table):
            return schemas.get(source.name.casefold(), set())
        return {
            name.casefold()
            for name in source.expression.named_selects
            if name and name != "*"
        }

    @staticmethod
    def _source_allowed_columns(
        source: exp.Table | Scope,
        allowed: dict[str, set[str]],
    ) -> set[str]:
        if isinstance(source, exp.Table):
            return allowed.get(source.name.casefold(), set())
        return {
            name.casefold()
            for name in source.expression.named_selects
            if name and name != "*"
        }

    def _validate_column(
        self,
        column: exp.Column,
        *,
        sources: dict[str, exp.Table | Scope],
        allowed: dict[str, set[str]],
        schemas: dict[str, set[str]],
    ) -> None:
        name = column.name.casefold()
        if column.table:
            source = sources.get(column.table.casefold())
            if source is None:
                raise SQLSafetyError(f"字段别名无法解析：{column.sql()}")
            if name not in self._source_columns(source, schemas):
                raise SQLSafetyError(f"字段无法归属到授权 Schema：{column.sql()}")
            if name not in self._source_allowed_columns(source, allowed):
                raise SQLSafetyError(f"SQL 引用了未授权字段：{column.sql()}")
            return

        candidates = [
            source
            for source in sources.values()
            if name in self._source_columns(source, schemas)
        ]
        if not candidates:
            raise SQLSafetyError(f"字段无法归属到授权 Schema：{column.sql()}")
        if len(candidates) > 1:
            raise SQLSafetyError(f"SQL 包含归属不明确的字段：{column.sql()}")
        if name not in self._source_allowed_columns(candidates[0], allowed):
            raise SQLSafetyError(f"SQL 引用了未授权字段：{column.sql()}")

    def _validate_star(
        self,
        sources: Iterable[exp.Table | Scope],
        allowed: dict[str, set[str]],
        schemas: dict[str, set[str]],
    ) -> None:
        for source in sources:
            schema = self._source_columns(source, schemas)
            permitted = self._source_allowed_columns(source, allowed)
            if not schema or schema - permitted:
                raise SQLSafetyError("SELECT * 仅允许用于全部字段均已授权的数据源")

    def _validate_using_column(
        self,
        column_name: str,
        *,
        sources: dict[str, exp.Table | Scope],
        allowed: dict[str, set[str]],
        schemas: dict[str, set[str]],
    ) -> None:
        name = column_name.casefold()
        candidates = [
            source
            for source in sources.values()
            if name in self._source_columns(source, schemas)
        ]
        if len(candidates) < 2:
            raise SQLSafetyError(f"USING 字段无法明确解析：{column_name}")
        if any(
            name not in self._source_allowed_columns(source, allowed)
            for source in candidates
        ):
            raise SQLSafetyError(f"SQL 引用了未授权字段：{column_name}")
