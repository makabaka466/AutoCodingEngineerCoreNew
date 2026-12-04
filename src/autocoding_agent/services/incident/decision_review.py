"""诊断决策与本轮实际操作关联，并区分可调查的数据事实与用户澄清。"""

from autocoding_agent.model.incident.decision import IncidentDecision, IncidentStatus
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressEvent, ProgressWorkflow
from autocoding_agent.services.database.repair_review import bind_data_repair
from autocoding_agent.services.database.task_access import TaskDatabaseAccess
from autocoding_agent.services.incident.entry_review import EntryReview
from autocoding_agent.services.investigation.assessment import (
    assessment_progress_text,
    bind_assessment,
)
from autocoding_agent.services.task.progress import ProgressSink, emit_progress


def record_assessment(
    session: IncidentSession, decision: IncidentDecision, access: TaskDatabaseAccess,
    command_id: str, progress_sink: ProgressSink | None, *, root_already_bound: bool = False,
) -> None:
    # 关联本轮真实操作证据，保守确定结果等级并记录公开推进依据。
    supplied_assessment = decision.assessment is not None
    entry = decision.entry
    # 已确认的根因由 record_trace 在同一轮按项目、阶段和来源核验并绑定证据。
    # 普通评估继续使用原有校验；避免二次绑定将同名菜单查询误写入报告。
    if not root_already_bound:
        decision.assessment = bind_assessment(
            session, decision, mode="inspect",
            business_source=entry.data_source if entry and entry.kind == "data" else None,
        )
    if entry and entry.kind == "data" and entry.state == "confirmed":
        for item in entry.evidence:
            if (item.kind == "code" and not item.verified
                    and len(decision.assessment.missing) < 6):
                gap = f"源码关联待核验：{item.reference}"
                if gap not in decision.assessment.missing:
                    decision.assessment.missing.append(gap)
    if decision.data_repair is not None:
        decision.data_repair = bind_data_repair(
            session, decision.data_repair, access,
        )
    session.events.append(
        AgentEvent(
            type=EventType.DECISION_RECORDED,
            message="Recorded the model's stage advancement and evidence references.",
            actor="model",
            command_id=command_id,
            data={"assessment": decision.assessment.model_dump(mode="json")},
        )
    )
    # 对仍要执行宿主服务的决定，先向界面展示阶段和证据缺口。
    if supplied_assessment and decision.status in {
        IncidentStatus.QUERY_REQUIRED,
        IncidentStatus.HERMES_SKILL_REQUIRED,
    }:
        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.INCIDENT,
                decision.assessment.phase,
                task_id=session.id,
                assessment_summary=assessment_progress_text(decision.assessment),
                active=decision.status
                in {IncidentStatus.QUERY_REQUIRED, IncidentStatus.HERMES_SKILL_REQUIRED},
            ),
        )


def database_fact_source(
    session: IncidentSession, decision: IncidentDecision, entry_review: EntryReview,
    access: TaskDatabaseAccess,
) -> str | None:
    """仅对已绑定且可查证的库返回来源，其他情况沿用本轮诊断决定。"""
    entry = decision.entry
    binding = session.database_binding
    if not binding:
        return None
    if (decision.status == IncidentStatus.NEEDS_INPUT and not entry_review.conflict_deferred
            and entry and entry.state != "excluded" and not entry.conflicts
            and (decision.clarification_kind == "database_fact" or (
                decision.clarification_kind is None and entry.kind == "data"
                and entry.data_object and entry.data_source
            ))
            and (entry.kind == "data" or entry.state == "confirmed")
            and access.available(session)):
        source_id = entry.data_source or binding.binding.default_for("business_data")
        if source_id in binding.binding.source_ids:
            return source_id
    return None
