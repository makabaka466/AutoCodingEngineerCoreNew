"""把一次 `ace-db` 工具运行的审计回填为只读查询证据；两条流程共用。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from autocoding_agent.model.conversation.message import ChatMessage, MessageRole
from autocoding_agent.model.database.query import DataQuery, QueryResult
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.services.database.query_execution import (
    failed_observation,
    query_audit,
    successful_observations,
)

SampleStore = Callable[[Any, list[DataQuery], list[QueryResult], str], None]


def _records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    # 断电可能截断文件末尾的多字节字符；忽略无效字节，保留前面完整的记录行。
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def _query(record: dict[str, Any]) -> DataQuery | None:
    try:
        return DataQuery(
            name=str(record.get("name") or ""),
            purpose=str(record.get("purpose") or "只读工具查询。"),
            project_id=record.get("project_id") or None,
            datasource_id=record.get("datasource_id") or None,
            sql=str(record.get("sql") or ""),
            parameters=record.get("parameters") or {},
            max_rows=int(record.get("max_rows") or 100),
        )
    except (TypeError, ValueError):
        return None


def _result(record: dict[str, Any], query: DataQuery) -> QueryResult | None:
    try:
        return QueryResult(
            query_name=query.name,
            source=record.get("source"),
            columns=[str(item) for item in record.get("columns") or []],
            rows=[row for row in record.get("rows") or [] if isinstance(row, dict)],
            returned_rows=int(record.get("returned_rows") or 0),
            truncated=bool(record.get("truncated", False)),
            redacted_columns=[str(item) for item in record.get("redacted_columns") or []],
        )
    except (TypeError, ValueError):
        return None


def ingest_db_tool_audit(
    session: Any,
    audit_path: Path,
    command_id: str,
    *,
    stage: str | None = None,
    sample_store: SampleStore | None = None,
) -> int:
    """读取临时审计文件；只回填查询，不重复保存工具原始输出。

    `sample_store` 仅供需要额外保存业务行样本的流程使用（如异常诊断报告）。
    """

    queries: list[DataQuery] = []
    results: list[QueryResult] = []
    failures: list[tuple[DataQuery, str]] = []
    seen = {
        (item.query_name, getattr(item, "project_id", None))
        for item in session.query_observations
    }
    for record in _records(audit_path):
        if record.get("kind") != "query":
            continue
        query = _query(record)
        if query is None:
            continue
        key = (query.name, query.project_id)
        if key in seen:
            continue
        seen.add(key)
        session.db_tool_query_calls += 1
        if query.project_id and query.project_id not in session.touched_project_ids:
            session.touched_project_ids.append(query.project_id)
        if record.get("status") == "succeeded":
            result = _result(record, query)
            if result is not None:
                queries.append(query)
                results.append(result)
                continue
        failures.append((query, str(record.get("error") or "只读查询失败。")[:800]))

    if queries:
        session.query_observations.extend(successful_observations(queries, results, stage))
        session.messages.append(ChatMessage(
            role=MessageRole.SYSTEM,
            content=f"已通过只读数据库工具完成 {len(queries)} 个查询。",
        ))
        event = AgentEvent(
            type=EventType.DATABASE_QUERIES_EXECUTED,
            message=f"Executed {len(queries)} bounded queries through ace-db.",
            actor="host",
            command_id=command_id,
            data={
                "query_stage": stage,
                "db_tool_query_calls": session.db_tool_query_calls,
                "queries": [
                    {**query_audit(query, result),
                     "redacted_columns": result.redacted_columns}
                    for query, result in zip(queries, results, strict=True)
                ],
            },
        )
        session.events.append(event)
        if sample_store is not None:
            sample_store(session, queries, results, event.id)

    for query, detail in failures:
        session.query_observations.append(failed_observation(session, query, detail, stage))
        session.events.append(AgentEvent(
            type=EventType.DATABASE_QUERY_FAILED,
            message="The ace-db read-only query failed and was returned for correction.",
            actor="host",
            command_id=command_id,
            data={
                "query_stage": stage,
                "queries": [query_audit(query)],
                "error": detail,
            },
        ))
    return len(queries)
