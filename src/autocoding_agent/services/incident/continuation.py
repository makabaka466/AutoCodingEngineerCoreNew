"""已完成诊断续问：归档上一轮、核对旧证据能否沿用，并记录重新调查的依据。"""

from __future__ import annotations

import json

from autocoding_agent.incident_attachments import IncidentAttachmentError, validate_attachments
from autocoding_agent.model.conversation.message import ChatMessage, MessageAttachment, MessageRole
from autocoding_agent.model.incident.decision import (
    IncidentCompletionKind,
    IncidentContinuationDecision,
    IncidentContinuationStatus,
    IncidentDecision,
    IncidentStatus,
)
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.runtime.activity import RunStatus, RuntimeRunRecord
from autocoding_agent.model.runtime.turn import AgentUsage
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.state import AgentCommand
from autocoding_agent.services.model_runtime.lifecycle import RuntimeLifecycle, merge_usage
from autocoding_agent.services.task.recovery_context import public_message_text


def reopen_completed_cycle(
    session: IncidentSession,
    message: str,
    command: AgentCommand,
) -> None:
    previous_cycle = session.cycle_number
    # 复用已有重开事件归档当时可交接的方案。跨轮选择按原编号取原文。
    previous_actions = (list(session.last_decision.recommended_actions)
                        if session.can_remediate else [])
    previous_analysis = (session.task_analysis.model_dump(mode="json")
                         if session.task_analysis else None)
    session.task_analysis = None
    session.trace = None
    session.trace_entry = None
    session.trace_budget_exhausted = False
    session.trace_closed_by_user = False
    session.page_budget_start = 0
    session.business_budget_start = 0
    session.repair_budget_start = 0
    session.cycle_number += 1
    session.cycle_objective = message
    session.cycle_query_observation_start = len(session.query_observations)
    session.cycle_hermes_observation_start = len(session.hermes_skill_observations)
    session.query_rounds = 0
    session.page_query_rounds = 0
    session.business_query_rounds = 0
    session.query_repair_rounds = 0
    session.status = None
    session.last_decision = None
    session.capability_document = None
    session.events.append(
        AgentEvent(
            type=EventType.TASK_REOPENED,
            message="Reopened the completed incident for a new investigation cycle.",
            actor=command.actor,
            command_id=command.id,
            data={
                "previous_analysis": previous_analysis,
                "previous_actions": previous_actions,
                "source_revision": session.revision,
                "from_cycle": previous_cycle,
                "to_cycle": session.cycle_number,
                "workflow": "incident",
            },
        )
    )

def completed_cycle_context(session: IncidentSession) -> str | None:
    """为模型判断续聊路径生成有界的历史证据摘要。"""

    # 新入口任务直接沿原调查处理，避免页面专用路由额外调用或复活旧身份。
    if session.investigation_entry is not None:
        return None
    decision = session.last_decision
    page = session.located_page or (decision.page if decision is not None else None)
    if decision is None or decision.status != IncidentStatus.COMPLETED or page is None:
        return None
    observations = session.query_observations[session.cycle_query_observation_start :]
    payload = {
        "previous_cycle": session.cycle_number,
        "completion_kind": decision.completion_kind.value,
        "page": page.model_dump(mode="json"),
        "conclusion": decision.message,
        "diagnosis": decision.diagnosis,
        "recommended_actions": list(decision.recommended_actions),
        "confidence": decision.confidence,
        "assessment": (
            decision.assessment.model_dump(mode="json") if decision.assessment else None
        ),
        "query_observations": [
            {
                "query_name": item.query_name,
                "purpose": item.purpose,
                "status": item.status.value,
                "stage": item.stage,
                "returned_rows": item.returned_rows,
                "truncated": item.truncated,
                "error": item.error,
            }
            for item in observations[-10:]
        ],
    }
    return json.dumps(payload, ensure_ascii=False)


def reinvestigation_reason(context: str, route: IncidentContinuationDecision) -> str | None:
    """首先核对旧证据的适用范围，再采用模型给出的升级理由。"""
    previous_kind = json.loads(context).get("completion_kind")
    if not route.reuse_verified_page:
        return "The latest page identity is different or uncertain."
    if (previous_kind == IncidentCompletionKind.PAGE_LOCATION.value
            and route.completion_kind == IncidentCompletionKind.DIAGNOSIS):
        return "Page-location evidence alone cannot explain the cause."
    if route.status == IncidentContinuationStatus.INVESTIGATE:
        return route.message
    return None


def record_reinvestigation(
    session: IncidentSession,
    route: IncidentContinuationDecision,
    reason: str,
    *,
    user_message: str,
    command_id: str,
    run: RuntimeRunRecord,
    usage: AgentUsage,
    lifecycle: RuntimeLifecycle,
) -> str:
    """结束独立的续问回合并留存升级依据，返回下一轮完整调查使用的输入。"""
    if not route.reuse_verified_page:
        session.located_page = None
    lifecycle.finish(
        session,
        run,
        status=RunStatus.COMPLETED,
        reason=None,
        command_id=command_id,
        runtime_session_id=run.runtime_session_id,
        call_summary=route.call_summary, model_message=route.message,
    )
    session.last_usage = merge_usage(session.last_usage, usage)
    session.events.append(
        AgentEvent(
            type=EventType.RUNTIME_FINISHED,
            message=(
                "Full incident investigation is required after compact routing."
            ),
            actor="model",
            command_id=command_id,
            correlation_id=run.id,
            data={
                "status": IncidentContinuationStatus.INVESTIGATE.value,
                "model_status": route.status.value,
                "reuse_verified_page": route.reuse_verified_page,
                "host_escalated": (
                    route.status == IncidentContinuationStatus.ANSWER
                ),
                "reason": reason,
                "prompt_profile": "continuation_compact",
                "workflow": "incident",
            },
        )
    )
    session.messages.append(
        ChatMessage(
            role=MessageRole.SYSTEM,
            content=(
                "该追问需要补充证据或重新核对，正在进入完整"
                "只读调查；仅在确认同一页面时复用定位证据。"
            ),
        )
    )
    return (
        "Continue with a full read-only investigation for the user's latest "
        "follow-up. Reuse the verified page when still relevant, but verify "
        "new facts. Latest user follow-up:\n"
        f"{user_message}\n\nInvestigation reason: {reason}"
    )


def continuation_answer(
    session: IncidentSession,
    route: IncidentContinuationDecision,
) -> IncidentDecision:
    page = session.located_page
    if page is None or (
        route.completion_kind == IncidentCompletionKind.DIAGNOSIS and route.diagnosis is None
    ):
        raise ValueError(
            "A compact continuation answer requires the previously verified page and "
            "an evidence-based diagnosis when the completion kind is diagnosis."
        )
    return IncidentDecision(
        status=IncidentStatus.COMPLETED,
        reuse_verified_page=True,
        completion_kind=route.completion_kind,
        message=route.message,
        page=page,
        diagnosis=route.diagnosis,
        recommended_actions=route.recommended_actions,
        confidence=route.confidence,
        assessment=route.assessment,
        call_summary=route.call_summary,
    )


def unread_incident_materials(
    session: IncidentSession, current_attachments: list[MessageAttachment],
) -> tuple[str, list[MessageAttachment]]:
    """取出已保存但此周期还未收到模型决定的材料。当前用户消息已另行入库。"""
    boundary = next((event.created_at for event in reversed(session.events)
                     if event.type in {EventType.RUNTIME_FINISHED, EventType.TASK_REOPENED}), None)
    lines = []
    retained = {}
    for item in reversed(session.messages[:-1]):
        if boundary is not None and item.created_at <= boundary:
            break
        if item.role == MessageRole.USER:
            text = public_message_text(session, item)
            if text not in {"继续", "重新调查"} and item is not session.messages[0]:
                lines.append(text)
            for attachment in item.attachments:
                retained.setdefault(attachment.id, attachment)
    # 新提交的材料排在前面，保留其图号和授权。每个模型回合最多读取五个附件。
    files = {item.id: item for item in current_attachments}
    for key, item in retained.items():
        if key in files:
            continue
        # 历史附件可能被移走。保留缺口提示，仍处理用户本次提交的可用材料。
        try:
            files[key] = validate_attachments([item])[0]
        except IncidentAttachmentError:
            lines.insert(0, f"先前的附件 {item.name} 已不可读，必要时请用户重新提供。")
    selected = list(files.values())
    text = "\n".join(reversed(lines))
    if len(selected) > 5:
        text += "\n此轮附件已满，以下历史附件未读入：" + "、".join(f.name for f in selected[5:])
    return text, selected[:5]
