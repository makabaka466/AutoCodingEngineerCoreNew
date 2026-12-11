"""受控只读数据库工具：供模型通过 Bash 直接探索授权数据源。

本工具不持有额外凭据。它只读取任务绑定的数据源快照，复用宿主现有的只读连接、
参数绑定、行数限制和敏感列脱敏，并把每次调用写入独立审计文件供宿主回填证据。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from autocoding_agent.adapters.task_artifact_store import redact_artifact_text
from autocoding_agent.config import Settings
from autocoding_agent.model.database.datasource import DataSourceDefinition, TaskDataSources
from autocoding_agent.model.database.query import (
    DEFAULT_QUERY_MAX_ROWS,
    DataQuery,
    QueryResult,
)
from autocoding_agent.services.database.datasource import DataSourceService

_QUERY_KIND = "query"
_METADATA_KIND = "metadata"


class _ToolError(ValueError):
    """可安全展示给模型的工具或查询错误。"""


def _redact(value: object) -> str:
    return redact_artifact_text(str(value))[0]


def _load_catalog(
    path: Path,
) -> tuple[str | None, dict[str, TaskDataSources], dict[str, dict[str, str | None]]]:
    """兼容旧单项目快照和多项目目录快照；默认源由宿主冻结后随快照下发。"""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _ToolError(f"任务数据源快照不可用：{_redact(exc)}") from exc
    try:
        if isinstance(payload, dict) and "projects" in payload:
            primary = payload.get("primary_project") or None
            projects = {
                str(project_id): TaskDataSources.model_validate(item)
                for project_id, item in (payload.get("projects") or {}).items()
            }
            if not projects:
                raise ValueError("空项目目录")
            defaults = {
                str(project_id): dict(item)
                for project_id, item in (payload.get("query_defaults") or {}).items()
                if project_id in projects and isinstance(item, dict)
            }
            return primary, projects, defaults
        snapshot = TaskDataSources.model_validate(payload)
        return snapshot.project, {snapshot.project: snapshot}, {}
    except (TypeError, ValueError) as exc:
        raise _ToolError(f"任务数据源快照不可用：{_redact(exc)}") from exc


def _select_project(
    primary: str | None, projects: dict[str, TaskDataSources], project: str | None,
) -> tuple[str, TaskDataSources]:
    selected = project or primary or next(iter(projects), None)
    if not selected or selected not in projects:
        raise _ToolError("该项目不在本任务授权范围，请先确认 area 与项目。")
    return selected, projects[selected]


def _record(audit_path: Path, record: dict[str, Any]) -> None:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    with audit_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        handle.flush()


def _read_audit(audit_path: Path) -> list[dict[str, Any]]:
    if not audit_path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in audit_path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            records.append(item)
    return records


def _query_count(records: Sequence[dict[str, Any]]) -> int:
    return sum(1 for item in records if item.get("kind") == _QUERY_KIND)


def _source(
    snapshot: TaskDataSources, datasource_id: str | None, default: str | None = None,
) -> DataSourceDefinition:
    if datasource_id is None:
        datasource_id = default
    if datasource_id is None:
        datasource_id = snapshot.binding.business_default
        if datasource_id is None and len(snapshot.binding.source_ids) == 1:
            datasource_id = snapshot.binding.source_ids[0]
    if datasource_id is None:
        available = ", ".join(snapshot.sources) or "无"
        raise _ToolError(f"请指定 datasource_id；当前授权来源：{available}")
    source = snapshot.sources.get(datasource_id)
    if source is None:
        raise _ToolError("该数据源不属于当前任务绑定范围。")
    return source


def _execute(
    settings: Settings, snapshot: TaskDataSources, query: DataQuery,
) -> QueryResult:
    service = DataSourceService(settings)
    return service.execute(snapshot, query, "business_data")


def _result_payload(result: QueryResult, *, tool: str) -> dict[str, Any]:
    return {
        "ok": True,
        "tool": tool,
        "query_name": result.query_name,
        "source": result.source.model_dump() if result.source else None,
        "columns": result.columns,
        "rows": result.rows,
        "returned_rows": result.returned_rows,
        "truncated": result.truncated,
        "redacted_columns": result.redacted_columns,
    }


def _json_print(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _sources(
    snapshot: TaskDataSources, defaults: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    effective = {
        "business": (defaults or {}).get("business")
        or snapshot.binding.business_default,
        "menu": (defaults or {}).get("menu") or snapshot.binding.menu_default,
    }
    return {
        "ok": True,
        "tool": "sources",
        "sources": [
            source.model_dump()
            for source in snapshot.sources.values()
        ],
        "defaults": effective,
    }


def _project_sources(
    primary: str | None,
    projects: dict[str, TaskDataSources],
    defaults: dict[str, dict[str, str | None]] | None = None,
) -> dict[str, Any]:
    selected = primary if primary in projects else next(iter(projects))
    payload = _sources(projects[selected], (defaults or {}).get(selected))
    payload.update({
        "primary_project": selected,
        "projects": [
            {
                "project_id": project_id,
                "sources": [source.model_dump() for source in snapshot.sources.values()],
                "defaults": _sources(
                    snapshot, (defaults or {}).get(project_id),
                )["defaults"],
            }
            for project_id, snapshot in projects.items()
        ],
    })
    return payload


def _tables(
    settings: Settings,
    snapshot: TaskDataSources,
    args: argparse.Namespace,
    project: str,
    default: str | None = None,
) -> dict[str, Any]:
    source = _source(snapshot, args.datasource, default)
    schema_name = (args.schema or source.schema_name or "").strip()
    parameters: dict[str, Any] = {}
    filters: list[str] = []
    if schema_name:
        filters.append(
            "OWNER = :schema" if source.database_type == "oracle"
            else "TABLE_SCHEMA = :schema"
        )
        parameters["schema"] = schema_name
    if args.like:
        filters.append("TABLE_NAME LIKE :like")
        parameters["like"] = args.like
    if source.database_type == "oracle":
        owner = "OWNER = :schema" if schema_name else "OWNER NOT IN ('SYS', 'SYSTEM')"
        table_conditions = [owner]
        view_conditions = [owner]
        if args.like:
            table_conditions.append("TABLE_NAME LIKE :like")
            view_conditions.append("VIEW_NAME LIKE :like")
        table_where = " WHERE " + " AND ".join(table_conditions)
        view_where = " WHERE " + " AND ".join(view_conditions)
        sql = (
            "SELECT OWNER AS TABLE_SCHEMA, TABLE_NAME, 'TABLE' AS TABLE_TYPE "
            f"FROM ALL_TABLES{table_where} "
            "UNION ALL "
            "SELECT OWNER AS TABLE_SCHEMA, VIEW_NAME AS TABLE_NAME, 'VIEW' AS TABLE_TYPE "
            f"FROM ALL_VIEWS{view_where} ORDER BY 1, 2"
        )
    else:
        conditions = ["TABLE_TYPE IN ('BASE TABLE', 'VIEW')", *filters]
        where = " WHERE " + " AND ".join(conditions)
        sql = (
            "SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM INFORMATION_SCHEMA.TABLES "
            f"{where} ORDER BY TABLE_SCHEMA, TABLE_NAME"
        )
    query = DataQuery(
        name="ace_tables", purpose="列出当前数据源的业务表和视图。",
        datasource_id=source.datasource_id, project_id=project, sql=sql,
        parameters=parameters, max_rows=args.max_rows,
    )
    return _result_payload(_execute(settings, snapshot, query), tool="tables")


def _describe(
    settings: Settings,
    snapshot: TaskDataSources,
    args: argparse.Namespace,
    project: str,
    default: str | None = None,
) -> dict[str, Any]:
    source = _source(snapshot, args.datasource, default)
    schema_name = (args.schema or source.schema_name or "").strip()
    if not schema_name:
        raise _ToolError("请指定 schema（数据源配置中的 schema_name 为空）。")
    if source.database_type == "oracle":
        sql = (
            "SELECT COLUMN_NAME, DATA_TYPE, DATA_LENGTH, NULLABLE, COLUMN_ID "
            "FROM ALL_TAB_COLUMNS WHERE OWNER = :schema AND TABLE_NAME = :table "
            "ORDER BY COLUMN_ID"
        )
    else:
        sql = (
            "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE, "
            "ORDINAL_POSITION FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = :schema AND TABLE_NAME = :table ORDER BY ORDINAL_POSITION"
        )
    query = DataQuery(
        name="ace_describe", purpose=f"核对表 {schema_name}.{args.table} 的列结构。",
        datasource_id=source.datasource_id, project_id=project, sql=sql,
        parameters={"schema": schema_name, "table": args.table},
        max_rows=args.max_rows,
    )
    return _result_payload(_execute(settings, snapshot, query), tool="describe")


def _query(
    settings: Settings,
    snapshot: TaskDataSources,
    args: argparse.Namespace,
    project: str,
    default: str | None = None,
) -> QueryResult:
    source = _source(snapshot, args.datasource, default)
    parameters: dict[str, str] = {}
    for item in args.param or []:
        key, separator, value = item.partition("=")
        if not separator or not key.strip():
            raise _ToolError("--param 必须使用 key=value 形式。")
        parameters[key.strip()] = value
    query = DataQuery(
        name=args.name, purpose=args.purpose or "核对异常相关的业务数据。",
        datasource_id=source.datasource_id, project_id=project,
        sql=args.sql, parameters=parameters, max_rows=args.max_rows,
    )
    return _execute(settings, snapshot, query)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ACE controlled read-only database tool")
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--binding", required=True)
    parser.add_argument("--audit", required=True)
    parser.add_argument("--used-names")
    parser.add_argument("--max-queries", type=int, default=20)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("sources")
    tables = sub.add_parser("tables")
    tables.add_argument("--project")
    tables.add_argument("--datasource")
    tables.add_argument("--schema")
    tables.add_argument("--like", help="SQL LIKE pattern，例如 %%order%%")
    tables.add_argument("--max-rows", type=int, default=DEFAULT_QUERY_MAX_ROWS)

    describe = sub.add_parser("describe")
    describe.add_argument("--project")
    describe.add_argument("--datasource")
    describe.add_argument("--schema")
    describe.add_argument("--table", required=True)
    describe.add_argument("--max-rows", type=int, default=DEFAULT_QUERY_MAX_ROWS)

    query = sub.add_parser("query")
    query.add_argument("--project")
    query.add_argument("--datasource")
    query.add_argument("--name", required=True)
    query.add_argument("--purpose")
    query.add_argument("--sql", required=True)
    query.add_argument("--param", action="append")
    query.add_argument("--max-rows", type=int, default=DEFAULT_QUERY_MAX_ROWS)

    args = parser.parse_args(argv)
    if hasattr(args, "max_rows"):
        args.max_rows = max(1, min(args.max_rows, DEFAULT_QUERY_MAX_ROWS))
    audit_path = Path(args.audit)
    project: str | None = None
    try:
        primary, projects, defaults = _load_catalog(Path(args.binding))
        # 子进程工作目录是目标项目，不能读取该项目的 .env 覆盖宿主配置。
        settings = Settings(_env_file=None, data_dir=Path(args.data_dir))
        records = _read_audit(audit_path)
        if args.command == "sources":
            _json_print(_project_sources(primary, projects, defaults))
            return 0
        project, snapshot = _select_project(primary, projects, args.project)
        project_default = (defaults.get(project) or {}).get("business")
        if args.command == "tables":
            payload = _tables(settings, snapshot, args, project, project_default)
        elif args.command == "describe":
            payload = _describe(settings, snapshot, args, project, project_default)
        else:
            if _query_count(records) >= args.max_queries:
                raise _ToolError(
                    f"本次调查的只读查询额度（{args.max_queries} 条）已用完，请总结已有证据。"
                )
            used_names: set[str] = set()
            if args.used_names:
                try:
                    loaded = json.loads(Path(args.used_names).read_text(encoding="utf-8"))
                    if isinstance(loaded, list):
                        used_names.update(str(item) for item in loaded)
                except (OSError, json.JSONDecodeError):
                    pass
            used_names.update(
                str(item.get("name")) for item in records if item.get("kind") == _QUERY_KIND
            )
            if args.name in used_names:
                raise _ToolError("查询名已被使用；请为本次查询选择唯一的 --name。")
            result = _query(settings, snapshot, args, project, project_default)
            payload = _result_payload(result, tool="query")
            _record(audit_path, {
                "kind": _QUERY_KIND,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "status": "succeeded",
                "tool": "query",
                "project_id": project,
                "name": args.name,
                "purpose": args.purpose or "核对异常相关的业务数据。",
                "datasource_id": args.datasource,
                "source": payload["source"],
                "sql": args.sql,
                "parameters": {
                    key.strip(): value
                    for key, _, value in (item.partition("=") for item in (args.param or []))
                    if key.strip()
                },
                "max_rows": args.max_rows,
                "columns": payload["columns"],
                "rows": payload["rows"],
                "returned_rows": payload["returned_rows"],
                "truncated": payload["truncated"],
                "redacted_columns": payload["redacted_columns"],
            })
        if args.command in {"tables", "describe"}:
            _record(audit_path, {
                "kind": _METADATA_KIND,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "status": "succeeded",
                "tool": args.command,
                "project_id": project,
                "returned_rows": payload.get("returned_rows", 0),
            })
        _json_print(payload)
        return 0
    except Exception as exc:
        detail = " ".join(_redact(exc).split())[:800] or "unknown error"
        if args.command == "query":
            _record(audit_path, {
                "kind": _QUERY_KIND,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "status": "failed",
                "tool": "query",
                "project_id": project,
                "name": args.name,
                "purpose": args.purpose or "核对异常相关的业务数据。",
                "datasource_id": args.datasource,
                "sql": args.sql,
                "parameters": {
                    key.strip(): value
                    for key, _, value in (item.partition("=") for item in (args.param or []))
                    if key.strip()
                },
                "max_rows": args.max_rows,
                "error": detail,
            })
        _json_print({"ok": False, "tool": args.command, "error": detail})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
