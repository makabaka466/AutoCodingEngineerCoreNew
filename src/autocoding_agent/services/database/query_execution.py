"""两条流程共用的只读查询执行与审计元数据。"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator, Sequence

from autocoding_agent.model.database.query import (
    DataQuery,
    QueryObservation,
    QueryObservationStatus,
    QueryResult,
)
from autocoding_agent.services.database.task_access import TaskDatabaseAccess, query_source


def execute_queries(
    access: TaskDatabaseAccess, session, queries: Sequence[DataQuery], *, workflow: str,
    stop_requested: Callable[[], bool], stage: str | None = None,
) -> Iterator[QueryResult]:
    """按计划逐条返回；中途失败或被停止时，调用方仍可审计已返回的成功前缀。"""
    logger = logging.getLogger(f"autocoding_agent.{workflow}.queries")
    stage_field = f" stage={stage}" if stage is not None else ""
    for index, query in enumerate(queries):
        started_at = time.monotonic()
        status = "failed"
        try:
            result = access.execute(session, query, stage, stop_requested=stop_requested)
            status = "completed"
        finally:
            logger.info(
                "database_query_timing session_id=%s workflow=%s%s query_index=%d "
                "status=%s elapsed_ms=%d", session.id, workflow, stage_field, index, status,
                max(0, int((time.monotonic() - started_at) * 1000)),
            )
        yield result


def query_result_message(
    queries: Sequence[DataQuery], results: Sequence[QueryResult], event_id: str,
) -> str:
    """仅向当前模型回送已成功的查询前缀。事件及项目消除跨库同名结果歧义。"""
    return json.dumps([
        {
            **result.model_dump(mode="json"),
            "event_id": event_id,
            "project_id": query.project_id,
            "datasource_id": result.source.datasource_id if result.source else query.datasource_id,
        }
        for query, result in zip(queries[:len(results)], results, strict=True)
    ], ensure_ascii=False, separators=(",", ":"))


def successful_observations(
    queries: Sequence[DataQuery], results: Sequence[QueryResult], stage: str | None = None,
) -> Iterator[QueryObservation]:
    """成功计划或失败前的成功前缀只登记审计元数据。"""
    for query, result in zip(queries, results, strict=True):
        yield QueryObservation(
            query_name=query.name, project_id=getattr(query, "project_id", None),
            purpose=query.purpose, source=result.source,
            datasource_id=query.datasource_id, stage=stage, returned_rows=result.returned_rows,
            truncated=result.truncated, redacted_columns=result.redacted_columns,
            catalog_info=result.catalog_info, definition_info=result.definition_info,
            sql_fingerprint=query.fingerprint,
            parameter_names=sorted(query.parameters),
        )


def failed_observation(
    session, query: DataQuery, detail: str, stage: str | None = None,
) -> QueryObservation:
    return QueryObservation(
        query_name=query.name, project_id=getattr(query, "project_id", None),
        purpose=query.purpose, source=query_source(session, query),
        datasource_id=query.datasource_id, stage=stage, status=QueryObservationStatus.FAILED,
        sql_fingerprint=query.fingerprint, parameter_names=sorted(query.parameters),
        error=detail,
    )


def query_audit(query: DataQuery, result: QueryResult | None = None) -> dict[str, object]:
    """事件可显示查询形状与结果规模，不保存 SQL 原文、参数值或业务行。"""
    audit = {
        "name": query.name, "project_id": getattr(query, "project_id", None),
        "datasource_id": query.datasource_id, "purpose": query.purpose,
        "sql_fingerprint": query.fingerprint, "parameter_names": sorted(query.parameters),
    }
    if result is not None:
        audit.update(
            source=result.source.model_dump() if result.source else None,
            returned_rows=result.returned_rows, truncated=result.truncated,
            catalog_info=result.catalog_info,
        )
        if result.definition_info is not None:
            audit["definition_info"] = result.definition_info
    return audit
