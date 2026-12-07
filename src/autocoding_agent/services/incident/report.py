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
    historical = bool(trace and trace.root_cause and trace.direct_basis == "historical_write")
    blocks: list[str] = []
    if decision.assessment and not historical and not (session and session.trace_closed_by_user):
        blocks.append(f"结果等级：{RESULT_LABELS[decision.assessment.result]}")

    conclusion = decision.message.strip()
    direct = (
        trace.direct_cause.strip() if trace and trace.direct_cause
        else (decision.diagnosis or "").strip()
    )
    blocks.append("## 结论\n" + conclusion)
    if direct:
        blocks.append("## 直接原因\n" + direct)
    if trace and trace.root_cause:
        root = trace.root_cause.strip()
        if root and root not in {conclusion, direct}:
            label = "写入来源" if historical else "上游根因"
            blocks.append(f"## {label}\n{root}")
    actions = list(decision.recommended_actions)
    if not actions and trace and trace.direct_actions:
        actions = [
            f"{item.target}：{item.action}。预期效果：{item.expected}"
            for item in trace.direct_actions
        ]
    if actions:
        steps = "\n".join(f"{n}. {action}" for n, action in enumerate(actions, start=1))
        blocks.append("## 解决方案\n" + steps)
    chain = list(decision.assessment.causal_chain) if decision.assessment else []
    if not chain and trace:
        if trace.root_cause and trace.root_cause != trace.direct_cause:
            chain = [trace.direct_cause, trace.root_cause]
        elif trace.direct_cause:
            chain = [trace.direct_cause]
    if chain:
        blocks.append("## 因果链\n" + " → ".join(chain))
    refs = []
    if decision.assessment:
        refs = [item.reference for item in decision.assessment.evidence if item.verified]
    if not refs and trace:
        refs = [item.reference for item in trace.evidence if item.verified]
    refs = list(dict.fromkeys(refs))
    if refs:
        shown = "\n".join(f"- {ref}" for ref in refs[:5])
        if len(refs) > 5:
            shown += f"\n- …等 {len(refs)} 项，见诊断详情"
        blocks.append("## 依据\n" + shown)
    missing = list(decision.assessment.missing) if decision.assessment else []
    if not missing and trace and trace.next_step:
        missing = [trace.next_step]
    if missing:
        blocks.append("## 未核实\n" + "\n".join(f"- {item}" for item in missing[:5]))
    if trace and trace.root_cause and trace.gap_resolution:
        resolved = trace.gap_resolution
        location = resolved.reference + (f" · {resolved.column}" if resolved.column else "")
        blocks.append(f"## 上轮疑点核实\n{location}，{resolved.reason}")
    if decision.impact:
        blocks.append("## 影响范围\n" + decision.impact)
    if decision.assessment and decision.assessment.verification_pending:
        blocks.append("## 待验证\n" + "\n".join(
            f"- {item}" for item in decision.assessment.verification_pending
        ))
    rendered = scope + ("" if compact else prefix) + "\n\n".join(blocks)
    if decision.data_repair is not None:
        rendered += ("\n\n数据修复草案（未执行）\n" + decision.data_repair.summary if compact
                     else "\n\n" + data_repair_text(decision.data_repair))
    return rendered
