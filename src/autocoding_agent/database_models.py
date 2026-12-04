"""旧导入路径；类型定义位于 model.database.query。"""

from autocoding_agent.model.database.query import (
    DEFAULT_QUERY_MAX_ROWS,
    DEFAULT_QUERY_TIMEOUT_SECONDS,
    DataQuery,
    NonEmptyText,
    QueryObservation,
    QueryObservationStatus,
    QueryParameter,
    QueryResult,
    QuerySource,
    sql_fingerprint,
)

__all__ = [
    "DEFAULT_QUERY_MAX_ROWS",
    "DEFAULT_QUERY_TIMEOUT_SECONDS",
    "DataQuery",
    "NonEmptyText",
    "QueryObservation",
    "QueryObservationStatus",
    "QueryParameter",
    "QueryResult",
    "QuerySource",
    "sql_fingerprint",
]
