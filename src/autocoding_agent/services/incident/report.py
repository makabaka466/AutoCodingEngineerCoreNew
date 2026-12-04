"""将结构化异常诊断渲染为桌面、API 与会话历史共用的摘要。"""

from autocoding_agent.model.database.query import QueryObservationStatus
from autocoding_agent.model.incident.decision import (
    IncidentCompletionKind,
    IncidentDecision,
    IncidentStatus,
)
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import RESULT_LABELS
from autocoding_agent.services.database.repair_review import data_repair_text
from autocoding_agent.services.incident.query_report import incident_query_evidence
from autocoding_agent.services.investigation.assessment import clarification_text
from autocoding_agent.services.investigation.entry_verification import entry_text

__all__ = ["format_incident_summary", "incident_query_evidence"]


def format_incident_summary(decision: IncidentDecision, *, compact: bool = False,
                            session: IncidentSession | None = None) -> str:
    """按用户要求的调查深度生成完成消息，避免页面定位任务被扩成完整诊断。"""

    prefix = entry_text(decision.entry)
    prefix = prefix + "\n\n" if prefix else ""
    sources = {}
    if session is not None:
        for row in session.query_observations[session.cycle_query_observation_start:]:
            if (row.stage == "business_data" and row.source
                    and row.status == QueryObservationStatus.SUCCEEDED):
                source = row.source
                sources[source.datasource_id] = f"{source.name}（{source.environment}）"
    scope = "已查询数据源：" + "、".join(sources.values()) + "\n" if sources else ""
    if decision.status != IncidentStatus.COMPLETED:
        return scope + prefix + (clarification_text(decision)
                         if decision.status == IncidentStatus.NEEDS_INPUT else decision.message)
    if decision.completion_kind == IncidentCompletionKind.PAGE_LOCATION:
        page = decision.page
        if page is None:  # 正常情况下已被宿主校验拦截，这里只做防御性兜底。
            return decision.message
        source_paths = "\n".join(f"- {item}" for item in page.source_paths)
        return (
            f"页面定位\n{decision.message}\n\n"
            f"代码位置\n{source_paths}\n\n"
            f"定位依据\n{page.explanation}"
        )
    trace = session.trace if session else None
    lines = []
    historical = bool(trace and trace.root_cause and trace.direct_basis == "historical_write")
    if decision.assessment and not historical and not (session and session.trace_closed_by_user):
        lines.append(RESULT_LABELS[decision.assessment.result])
    if not trace or decision.message.strip() not in {trace.direct_cause, trace.root_cause}:
        lines.append(decision.message)
    if trace and trace.cause_status == "local_confirmed" and trace.root_cause:
        lines.append(f"本地根因：{trace.root_cause}")
        if decision.assessment and decision.assessment.reason.strip() not in {
            trace.direct_cause, trace.root_cause, decision.message.strip(),
        }:
            lines.append(f"判定依据：{decision.assessment.reason}")
    elif trace and (trace.root_cause or session.trace_closed_by_user):
        lines.append(f"直接原因：{trace.direct_cause}")
        if trace.root_cause and (
            trace.cause_status == "upstream_confirmed" or trace.root_cause != trace.direct_cause
        ):
            label = "写入来源" if historical else "上游根因"
            lines.append(f"{label}：{trace.root_cause}")
    elif decision.diagnosis and decision.diagnosis.strip() != decision.message.strip():
        lines.append(f"原因：{decision.diagnosis}")
    if trace and trace.root_cause and trace.gap_resolution:
        resolved = trace.gap_resolution
        location = resolved.reference + (f" · {resolved.column}" if resolved.column else "")
        lines.append(f"上轮疑点的核实依据：{location}，{resolved.reason}")
    summary = "\n".join(lines)
    if decision.assessment and decision.assessment.missing:
        summary += "\n证据缺口：" + "；".join(decision.assessment.missing)
    if not compact and not trace and decision.assessment and decision.assessment.causal_chain:
        summary += "\n因果链：" + " → ".join(decision.assessment.causal_chain)
    rendered = scope + ("" if compact else prefix) + f"异常总结\n{summary}"
    if decision.recommended_actions:
        actions = "\n".join(f"{n}. {action}" for n, action in enumerate(
            decision.recommended_actions, start=1,
        ))
        rendered += "\n\n解决方案\n" + actions
    if decision.impact:
        rendered += "\n\n影响范围\n" + decision.impact
    if decision.assessment and decision.assessment.verification_pending:
        rendered += "\n\n待验证\n" + "\n".join(f"- {item}"
            for item in decision.assessment.verification_pending)
    if decision.data_repair is not None:
        rendered += ("\n\n数据修复草案（未执行）\n" + decision.data_repair.summary if compact
                     else "\n\n" + data_repair_text(decision.data_repair))
    return rendered
