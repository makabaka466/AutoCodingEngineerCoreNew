"""Shared read-only database access port."""

from typing import Protocol

from autocoding_agent.database_models import DataQuery, QueryResult


class QueryStageError(RuntimeError):
    """宿主无法继续当前只读查询阶段；由所属流程决定如何终结本条命令。"""


class DatabaseReader(Protocol):
    def describe_schema(self) -> str:
        """Return bounded schema metadata without reading business rows."""

        ...

    def execute(self, query: DataQuery) -> QueryResult:
        """Execute one bounded read-only query."""

        ...
