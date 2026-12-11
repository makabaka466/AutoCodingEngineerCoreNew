"""将当前诊断引用与宿主的业务查询审计、脱敏快照逐条对齐，供桌面和 API 使用。"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from html import escape

from autocoding_agent.model.database.query import QueryEvidenceSnapshot, QuerySource
from autocoding_agent.model.incident.decision import IncidentCompletionKind, IncidentStatus
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.services.investigation.assessment import cycle_events


def matches_query_audit(sample: QueryEvidenceSnapshot, row: dict, source_id: str | None) -> bool:
    """报告展示与历史写入核验共用同一套样本来源检查。"""
    source = sample.source.model_dump(mode="json") if sample.source else None
    return bool(sample.sql_fingerprint and sample.sql_fingerprint == row.get("sql_fingerprint")
                and sample.datasource_id == source_id and source == row.get("source")
                and sample.returned_rows == row.get("returned_rows")
                and sample.truncated == row.get("truncated", False))


def _binding_for_project(session: IncidentSession, project_id: str | None):
    """按查询行自己的项目校验来源；旧任务没有项目时回退主绑定。"""
    if project_id:
        bindings = getattr(session, "project_bindings", {}) or {}
        if project_id in bindings:
            return bindings[project_id]
        if project_id == session.project:
            return session.database_binding
        return None
    return session.database_binding


def bound_query_evidence(
    session: IncidentSession, *, completed_event: AgentEvent | None = None,
) -> Iterator[tuple[str, dict, QueryEvidenceSnapshot | None]]:
    """枚举本轮成功执行的业务查询，分别核验执行事实、结论引用和有界样本。"""
    cycle = session.cycle_number
    repair_names: set[str] = set()
    repair_source = None
    data_entry_source = None
    cited = set()
    archived = {}
    legacy_keys = set()
    binding = session.database_binding
    if (
        not getattr(session, "project_bindings", None)
        and binding and session.project and binding.project != session.project
    ):
        return
    if completed_event is None:
        decision = session.last_decision
        if decision and decision.completion_kind != IncidentCompletionKind.DIAGNOSIS:
            return
        if decision and decision.entry and decision.entry.kind == "data":
            data_entry_source = decision.entry.data_source
        trace = session.trace
        references = trace.evidence + trace.root_evidence if trace else []
        if decision and decision.assessment:
            references.extend(decision.assessment.evidence)
        complete = (session.status == IncidentStatus.COMPLETED and decision is not None
                    and decision.status == IncidentStatus.COMPLETED)
        if complete:
            cited = {(ref.event_id, ref.reference) for ref in references
                     if ref.kind == "query" and ref.verified and ref.event_id}
        plan = decision.data_repair if complete else None
        if plan and plan.source and binding:
            source_id = plan.source.datasource_id
            bound = binding.sources.get(source_id)
            if (bound and source_id == plan.datasource_id
                    and source_id in binding.binding.source_ids
                    and plan.source.model_dump() == bound.model_dump(
                        include=set(QuerySource.model_fields)
                    )
                    and plan.dialect == bound.database_type):
                repair_names = set(plan.evidence_queries)
                repair_source = plan.source.model_dump(mode="json")
        events = cycle_events(session)
    else:
        # 只相信本任务事件库中的完成事件；引用生效范围截止到该报告落盘时。
        start = 0
        for index, event in enumerate(session.events):
            if event.type == EventType.TASK_REOPENED:
                start = index + 1
            if event.id == completed_event.id:
                break
        else:
            return
        cycle = event.data.get("cycle_number")
        if (event.type != EventType.TASK_COMPLETED or event.actor != "host"
                or type(cycle) is not int or not 1 <= cycle < session.cycle_number):
            return
        refs = event.data.get("query_evidence_refs")
        if not isinstance(refs, list):
            return
        for ref in refs:
            if not (isinstance(ref, dict) and isinstance(ref.get("event_id"), str)
                    and isinstance(ref.get("query_name"), str)):
                continue
            key = (ref["event_id"], ref["query_name"])
            if "cited" not in ref:
                # 旧报告只记录收录项，没有区分手动收束带入的查询与结论引用。
                legacy_keys.add(key)
            elif type(ref["cited"]) is bool:
                archived[(*key, ref.get("datasource_id"))] = ref["cited"]
        events = session.events[start:index]
    repair_matches = defaultdict(list)
    audits = defaultdict(list)
    sources = defaultdict(set)
    for event in events:
        if (event.type != EventType.DATABASE_QUERIES_EXECUTED or event.actor != "host"
                or event.data.get("query_stage") != "business_data"
                or event.data.get("cycle_number", cycle) != cycle):
            continue
        event_queries = event.data.get("queries")
        if not isinstance(event_queries, list):
            continue
        for row in event_queries:
            if not isinstance(row, dict) or not isinstance(row.get("source") or {}, dict):
                continue
            name = row.get("query_name", row.get("name"))
            if (not isinstance(name, str) or not name
                    or row.get("status", "succeeded") != "succeeded"
                    or row.get("catalog_info") is not None or row.get("stage") == "page_lookup"):
                continue
            source = row.get("source") or {}
            source_id = source.get("datasource_id") or row.get("datasource_id")
            sources[name].add((source_id, source.get("environment")))
            audits[event.id, name, source_id].append(row)
            if name in repair_names and source == repair_source:
                repair_matches[name].append((event.id, name, source_id))
    scoped_repair_keys = {matches[0] for matches in repair_matches.values() if len(matches) == 1}
    snapshots = defaultdict(list)
    for saved in session.query_evidence:
        if saved.cycle_number == cycle:
            snapshots[saved.event_id, saved.query_name, saved.datasource_id].append(saved)
    for key, matches in audits.items():
        event_id, name, source_id = key
        if len(matches) != 1:
            continue
        row = matches[0]
        if row.get("datasource_id") and row["datasource_id"] != source_id:
            continue
        row_project = row.get("project_id") or session.project
        project_binding = _binding_for_project(session, row_project)
        if project_binding:
            bound = project_binding.sources.get(source_id)
            if not bound or source_id not in project_binding.binding.source_ids:
                continue
            reported_source = row.get("source") or {}
            if any(reported_source[k] != getattr(bound, k)
                   for k in QuerySource.model_fields if k in reported_source):
                continue
        if completed_event is None:
            # 名称歧义影响结论引用；每次宿主执行仍有自己的事件和数据源。
            is_cited = key in scoped_repair_keys or (
                (event_id, name) in cited and len(sources[name]) == 1
                and (not data_entry_source or data_entry_source == source_id)
            )
        elif key in archived:
            is_cited = archived[key]
        elif (event_id, name) in legacy_keys and len(sources[name]) == 1:
            is_cited = None
        else:
            continue
        candidates = snapshots[key]
        saved = candidates[0] if len(candidates) == 1 else None
        if saved is not None and not matches_query_audit(saved, row, source_id):
            saved = None
        yield event_id, {**row, "cited": is_cited}, saved


def incident_query_evidence(
    session: IncidentSession, *, completed_event: AgentEvent | None = None,
    include_uncited: bool = True, include_definitions: bool = True,
) -> list[dict]:
    """API 和桌面共用的执行清单，cited 表明查询是否被结论引用。"""
    records = []
    for event_id, audit, snapshot in bound_query_evidence(session, completed_event=completed_event):
        if not include_uncited and audit["cited"] is False:
            continue
        if not include_definitions and audit.get("definition_info") is not None:
            continue
        source = audit.get("source") or {}
        records.append({
            "event_id": event_id, "query_name": audit.get("query_name", audit.get("name")),
            "cited": audit["cited"],
            "source": {key: source[key] for key in (
                "datasource_id", "name", "environment", "schema_name", "database_type"
            ) if key in source} or None,
            "datasource_id": source.get("datasource_id") or audit.get("datasource_id"),
            "project_id": audit.get("project_id") or (
                snapshot.project_id if snapshot is not None else None
            ),
            "returned_rows": audit.get("returned_rows"), "truncated": audit.get("truncated", False),
            "sample": snapshot.model_dump(mode="json", include={
                "columns", "rows", "redacted_columns", "sample_truncated",
            }) if snapshot is not None else None,
        })
    return records


def _cell_text(value: object, *, compact: bool = False) -> str:
    """保留 NULL、空串、换行与管道符之间的区别，避免值被识别为新的 Markdown 行或列。"""
    if value is None:
        return "NULL"
    if value == "":
        return "（空字符串）"
    clean = re.sub(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]", " ↵ ", str(value))
    if compact and len(clean) > 32:
        clean = clean[:31] + "…"
    return escape(clean, quote=False).replace("|", "&#124;").replace("\t", "⇥")


def format_query_evidence(records: list[dict], *, expanded: bool) -> str:
    """生成仅用于界面展示的表格。摘要保留首尾样本，详情可逐行核对已保存的数据。"""
    if not expanded:
        records = [record for record in records if record.get("cited") is not False]
    if not records:
        return ""
    sections = ["数据库查询证据"]
    for record in records:
        source = record["source"] or {}
        place = source.get("name") or record["datasource_id"] or "任务配置的数据源"
        if source.get("environment"):
            place += f"（{source['environment']}）"
        if record.get("project_id"):
            place = f"{record['project_id']} · {place}"
        count = record["returned_rows"]
        usage = {True: "结论引用", False: "仅执行", None: "历史报告收录"}[record.get("cited")]
        info = f"查询 {record['query_name']} · {place} · {usage}"
        sample = record["sample"]
        if count is not None and (count or sample is None):
            info += f" · 返回 {count} 行"
        if record["truncated"]:
            info += "（查询结果已截断）"
        sections.append(" ".join(info.splitlines()))
        if sample is None:
            sections.append("仅保留查询记录，未留存本次证据明细。")
            continue
        if not count:
            sections.append("本次查询返回 0 行。")
            continue
        rows = list(enumerate(sample["rows"], 1))
        columns = sample["columns"]
        selected = rows if expanded or len(rows) <= 3 else [*rows[:2], rows[-1]]
        visible = columns if expanded else columns[:4]
        if not visible or not rows:
            sections.append("本次查询有返回记录，未留存可展示的行或列。")
        # 宽表拆为多段并重复行号，保留窄桌面上的行列关系。
        for start in range(0, len(visible), 4):
            group = visible[start:start+4]
            sections.append("| 行 | " + " | ".join(_cell_text(c) for c in group) + " |")
            sections.append("| " + " | ".join(["---"] * (len(group) + 1)) + " |")
            for index, row in selected:
                cells = [_cell_text(row[column], compact=not expanded) if column in row
                         else "（未留存）" for column in group]
                sections.append(f"| {index} | " + " | ".join(cells) + " |")
            sections.append("")
        if sample["sample_truncated"]:
            sections.append(f"保存的样本已截限，共 {len(rows)} 行、{len(columns)} 列。")
        if not expanded and rows:
            sections.append("完整样本见“查看诊断详情”。")
        if sample["redacted_columns"]:
            sections.append("已脱敏字段：" + "、".join(" ".join(str(c).splitlines())
                                                 for c in sample["redacted_columns"]))
    return "\n".join(sections).strip()
