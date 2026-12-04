"""校验待审批的开发方案，保留证据缺口并形成只读补查或暂停的提示。"""

from autocoding_agent.model.approval.proposal import ApprovalRequest, ApprovalScope
from autocoding_agent.model.approval.snapshot import ApprovalSnapshot
from autocoding_agent.model.conversation.message import ChatMessage, MessageRole
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.state import TaskState
from autocoding_agent.services.development.decisions import validate_remediation_proposal
from autocoding_agent.services.investigation.entry_verification import accept_entry


def validate_pending_approval(session: AgentSession, approval: ApprovalRequest) -> list[str]:
    """审批类型与任务状态不符时拒绝授权；文件和入口漂移交给主流程处理。"""
    if (session.last_decision and session.last_decision.assessment
            and session.last_decision.assessment.user_questions):
        raise ValueError("仍有未澄清的业务问题，请先回答并重新生成方案，不能直接批准。")
    entry_issues = []
    if approval.scope == ApprovalScope.MODIFY and session.investigation_entry is not None:
        entry = accept_entry(session, session.investigation_entry)
        if entry.state != "confirmed":
            entry_issues.append("入口证据已失效，请重新分析并生成修改方案后再审批。")
    if approval.scope == ApprovalScope.MODIFY and approval.proposal is None:
        raise ValueError(
            "This saved approval predates change proposals. Send a revised instruction so "
            "the Agent can inspect the current code and present a proposal first."
        )
    if session.source_incident_key:
        validate_remediation_proposal(approval)
    expected_state = (
        TaskState.WAITING_MODIFY_APPROVAL
        if approval.scope == ApprovalScope.MODIFY
        else TaskState.WAITING_VERIFY_APPROVAL
    )
    if session.task_state != expected_state:
        raise ValueError(
            f"The saved approval does not match task state {session.task_state.value}."
        )
    return entry_issues


def record_approval_gaps(
    session: AgentSession, approval_snapshot: ApprovalSnapshot, *,
    can_retry: bool, command_id: str, run_id: str,
) -> str:
    """撤销候选方案，记录可审计缺口；返回接下来交给模型或用户的信息。"""
    gaps = "\n".join(f"- {item}" for item in approval_snapshot.issues)
    session.pending_approval = None
    session.pending_approval_snapshot = None
    session.events.append(AgentEvent(
        type=EventType.POLICY_REPAIR_REQUESTED,
        message="候选方案未通过执行前提校验，尚未提交用户审批。",
        command_id=command_id, correlation_id=run_id,
        data={
            "policy": "approval_readiness", "missing": list(approval_snapshot.issues),
        },
    ))
    if not can_retry:
        return (
            "方案尚未满足执行前提，已保存调查进展：\n" + gaps
            + "\n可点击继续任务，让 ACE 只读核对上述问题后再提交方案。"
        )
    pending_message = (
        "ACE 的候选方案校验未通过：\n" + gaps
        + "\n请在当前只读范围内补齐明确的目标文件路径，或重新读取变化的依据文件。"
        "仅核对列出的缺口，不扩大源码搜索范围，不编辑文件或运行验证命令。"
        "解决后重新提交完整方案。若需要用户决定，请提出具体问题并返回 needs_input。"
    )
    session.messages.append(ChatMessage(
        role=MessageRole.SYSTEM, content=pending_message,
    ))
    session.last_decision = None
    session.status = None
    return pending_message
