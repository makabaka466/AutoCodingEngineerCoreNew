"""核验已发生的数据变更。写入能力、同案操作和某一次具体变更分别取证。"""

import re
from pathlib import Path

from autocoding_agent.model.database.query import QueryEvidenceSnapshot
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import WorkflowEvidence
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.task.event import EventType
from autocoding_agent.services.incident.query_report import (
    bound_query_evidence,
    matches_query_audit,
)
from autocoding_agent.services.incident.write_coverage import covers_target_rows
from autocoding_agent.services.investigation.assessment import cycle_events


def reviewed_writer_target(session: IncidentSession) -> dict[str, str] | None:
    """从宿主审计恢复当前周期的写入调查目标，重开周期后重新判断。"""
    for event in reversed(session.events):
        if event.type == EventType.TASK_REOPENED:
            break
        target = event.data.get("writer_target")
        if (event.type in {EventType.POLICY_REPAIR_REQUESTED, EventType.DECISION_RECORDED}
                and event.actor == "host" and isinstance(target, dict)
                and isinstance(target.get("source"), str)
                and isinstance(target.get("object"), str)):
            return target
    return None


def matches_writer_target(entry: InvestigationEntry | None, target: dict[str, str]) -> bool:
    return bool(entry and entry.kind == "data" and entry.data_source == target["source"]
                and entry.data_object
                and entry.data_object.replace("[", "").replace("]", "").casefold()
                == target["object"].replace("[", "").replace("]", "").casefold())


def writer_review_required(session: IncidentSession, decision: IncidentDecision) -> bool:
    if decision.trace and decision.trace.direct_basis == "historical_write":
        return True
    # 入口复核后不能靠把 historical_write 改回普通 database_state 自动完成。
    target = reviewed_writer_target(session)
    return bool(target and matches_writer_target(decision.entry, target))


def supports_field_mismatch(session: IncidentSession, decision: IncidentDecision,
                            refs: list[WorkflowEvidence]) -> bool:
    """兼容把读写键不匹配标为 function 的决策。只在引用中定位字段，不能用来指认历史操作。"""
    trace = decision.trace
    explanation = trace.direct_cause + "\n" + (trace.root_cause or "")
    if not re.search(r"匹配|对齐|比对|过滤|筛选|查不到|取不到|\bmatch", explanation, re.I):
        return False
    fields = set(re.findall(r"\b([a-zA-Z_]\w*)\.([a-zA-Z_]\w*)\b", explanation, re.ASCII))
    if any(not ref.verified for ref in refs):
        return False
    sources = {ref.source_path for ref in refs if ref.kind == "code"}
    if len(sources) < 2:
        return False
    query_refs = {(ref.event_id, ref.reference) for ref in refs if ref.kind == "query"}
    if trace.direct_basis == "database_state":
        samples = [s for _, _, s in bound_query_evidence(session)
                   if s and s.datasource_id and (s.event_id, s.query_name) in query_refs]
        if len({s.datasource_id for s in samples}) != 1:
            return False
        fields = {(s.source_object or "", col) for s in samples
                  for col in s.columns if col not in s.redacted_columns
                  and re.search(r"\b" + re.escape(col) + r"\b", explanation, re.I | re.ASCII)
                  and any(row.get(col) is not None for row in s.rows)}
        # 这个兼容分支仅确认已查询到的行。说明中若指认了具体日期的旧数据，
        # 至少要能在携带该字段的实际样本中找到该日期；否则交还模型区分旧行来源。
        date = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
        claimed = {tuple(map(int, parts)) for parts in date.findall(explanation)}
        observed = {tuple(map(int, parts)) for s in samples for row in s.rows
                    if any(row.get(field) is not None and field not in s.redacted_columns
                           for _, field in fields)
                    for col, value in row.items() if col not in s.redacted_columns
                    and isinstance(value, str) for parts in date.findall(value)}
        if not claimed.issubset(observed):
            return False
    root = Path(session.workspace).resolve()
    # 只读已通过本轮指纹校验的引用文件；没有下列定位也可以用正常 trace 解释源码。
    locators = {}
    for table, field in fields:
        name = re.escape(field)
        assignment = re.compile(rf"\.\b{name}\b\s*=(?!=)", re.I)
        predicate = re.compile(rf"(?:\b(?:where|and|select)\b.*?\b{name}\b\s*=|"
                               rf"\b{name}\b\s*==)", re.I)
        locators[table, field] = (assignment, predicate, set(), set())
    for source in sources:
        path = (root / source).resolve()
        if not path.is_relative_to(root):
            continue
        try:
            if path.stat().st_size > 4 * 1024 * 1024:
                continue
            code = path.read_text(encoding="utf-8-sig", errors="replace")
        except (ValueError, OSError):
            continue
        lines = re.sub(r"/\*.*?\*/|<!--.*?-->", "", code, flags=re.S).splitlines()
        lines = [s for s in lines if not s.lstrip().startswith(("//", "#", "--", "'"))]
        for (table, _), (assignment, predicate, writer, reader) in locators.items():
            table_name = table.rsplit(".", 1)[-1].casefold()
            if (not table_name or any(table_name in s.casefold() for s in lines)) and any(
                assignment.search(s) for s in lines
            ):
                writer.add(source)
            if any(predicate.search(s) for s in lines):
                reader.add(source)
            if any(a != b for a in writer for b in reader):
                return True
    return False


def _sample(session: IncidentSession, refs: list[WorkflowEvidence], name: str,
            source_id: str) -> QueryEvidenceSnapshot | None:
    ids = {ref.event_id for ref in refs if ref.verified and ref.kind == "query"
           and ref.reference == name and ref.event_id}
    if len(ids) != 1:
        return None
    samples = [s for s in session.query_evidence if s.event_id in ids and s.query_name == name
               and s.cycle_number == session.cycle_number]
    if len(samples) != 1:
        return None
    sample = samples[0]
    audits = [row for event in cycle_events(session) if event.id in ids
              and event.type == EventType.DATABASE_QUERIES_EXECUTED and event.actor == "host"
              and event.data.get("query_stage") == "business_data"
              for row in event.data.get("queries", [])
              if row.get("name", row.get("query_name")) == name]
    if (len(audits) != 1 or not matches_query_audit(sample, audits[0], source_id)
            or not sample.source_object or not sample.rows or sample.sample_truncated
            or sample.truncated):
        return None
    return sample


def _values(sample: QueryEvidenceSnapshot, column: str, *, key: bool = False) -> set:
    """业务状态可为布尔值；关联标识只接受可完整比较的文本或整数。"""
    if column not in sample.columns or column in sample.redacted_columns:
        return set()
    values = {row.get(column) for row in sample.rows}
    types = (str, int) if key else (str, int, bool, float)
    if any(type(value) not in types or value in ("", "[REDACTED]") for value in values):
        return set()
    return values


def verified_write_link(session: IncidentSession, decision: IncidentDecision,
                        direct: list[WorkflowEvidence], upstream: list[WorkflowEvidence]) -> bool:
    trace, entry = decision.trace, decision.entry
    link = trace.write_link
    if (trace.direct_basis != "historical_write" or trace.cause_status != "upstream_confirmed"
            or not link or link.state_query == link.operation_query or not entry.data_source
            or not any(ref.verified and ref.kind == "code" for ref in direct + upstream)):
        return False
    # 数据证据身份由项目 + 数据源共同确定；主项目只用于定位任务发起位置。
    bindings = dict(session.project_bindings or {})
    if session.database_binding is not None:
        bindings[session.database_binding.project] = session.database_binding
    if not any(entry.data_source in snapshot.binding.source_ids for snapshot in bindings.values()):
        return False
    state = _sample(session, direct, link.state_query, entry.data_source)
    operation = _sample(session, upstream, link.operation_query, entry.data_source)
    if not state or not operation or state.source != operation.source:
        return False
    if state.project_id and operation.project_id and state.project_id != operation.project_id:
        return False
    target = entry.data_object.replace("[", "").replace("]", "").casefold()
    if (state.source_object.casefold() != target
            or target.split(".")[-1] == operation.source_object.casefold().split(".")[-1]):
        return False
    if not all(column.casefold() in {name.casefold() for name in sample.filter_columns}
               for column, sample in ((link.state_key, state), (link.operation_key, operation))):
        return False
    keys = _values(state, link.state_key, key=True)
    if len(keys) != 1 or keys != _values(operation, link.operation_key, key=True):
        return False
    if (link.state_effect == link.state_key or link.operation_fact == link.operation_key
            or not _values(state, link.state_effect)
            or len(_values(operation, link.operation_fact)) != 1):
        return False
    if link.operation_effect and (
        link.operation_effect in {link.operation_key, link.operation_fact, link.operation_time,
                                  link.operation_row_id, link.operation_event}
        or _values(operation, link.operation_effect) != _values(state, link.state_effect)
    ):
        return False
    # 同一个错误 SN 在两张表中也可能有关联。自动结案限于能对回用户材料的业务标识。
    key = str(next(iter(keys)))
    case_key = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(key) + r"(?![A-Za-z0-9_-])")
    objective = session.cycle_objective or session.problem
    if not case_key.search(objective):
        reopened = next((e.created_at for e in reversed(session.events)
                         if e.type == EventType.TASK_REOPENED), None)
        if not any(case_key.search(m.content) for m in session.messages if m.role == "user"
                   and (not reopened or m.created_at >= reopened)):
            return False
    if not covers_target_rows(state, operation, link, session.workspace, direct + upstream):
        return False
    if link.state_event is None and link.operation_event is None:
        return True  # 同一业务键可能保存多次，此时报告只允许归因到写入功能。
    if (not link.state_event or not link.operation_event or len(operation.rows) != 1
            or link.state_event == link.state_key or link.operation_event == link.operation_key):
        return False
    # 能唯一标识变更流水的原字段才能支持精确执行。共用工号、时间或状态值不能代替流水。
    event_id = re.compile(
        r"(?:change|audit|event|operation|transaction|write|mutation)(?:id|no|number|key|seq)$"
        r"|(?:操作|变更|事务|审计)流水(?:号|编号)?$", re.I,
    )
    if not all(event_id.search(col.replace("_", "")) for col in (
        link.state_event, link.operation_event,
    )):
        return False
    ids = _values(state, link.state_event, key=True)
    operation_ids = _values(operation, link.operation_event, key=True)
    return len(ids) == 1 and ids != keys and ids == operation_ids
