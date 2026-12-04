"""把持久化会话投影为用户能执行的动作；入口不读取文件、不调用模型。"""

from __future__ import annotations

from dataclasses import dataclass

from autocoding_agent.model.approval.proposal import ApprovalScope
from autocoding_agent.model.development.decision import AgentStatus
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.task.state import TaskState


@dataclass(frozen=True)
class WorkflowActions:
    """当前快照允许发起的操作。执行时仍需核对最新版本、证据和权限。"""

    can_send: bool = False
    can_stop: bool = False
    can_resume: bool = False
    can_approve: bool = False
    can_recheck_approval: bool = False
    can_reject: bool = False
    can_remediate: bool = False
    solution_to_recheck: int | None = None
    can_finish_trace: bool = False


def approval_recheck_reasons(session: AgentSession) -> tuple[str, ...]:
    """只检查已保存的审批依据；文件变化在真正执行前由开发引擎核验。"""
    approval = session.pending_approval
    if approval is None:
        return ()
    snapshot = session.pending_approval_snapshot
    issues = list(snapshot.issues) if snapshot else ["历史审批缺少文件依据快照，请重新核对。"]
    if approval.scope == ApprovalScope.MODIFY and approval.proposal is None:
        issues.insert(0, "旧审批缺少修改方案，请重新核对后生成。")
    decision = session.last_decision
    if decision and decision.assessment and decision.assessment.user_questions:
        issues.insert(0, "仍有未澄清的业务问题，请先回答后重新生成方案。")
    return tuple(issues)


def workflow_actions(
    session: AgentSession | IncidentSession | None, *, busy: bool = False,
    task_running: bool = False,
) -> WorkflowActions:
    """区分任务运行、设置等非任务操作和持久化状态，不依赖桌面控件或 HTTP。"""
    can_finish_trace = isinstance(session, IncidentSession) and session.can_finish_trace
    if busy or task_running:
        return WorkflowActions(
            can_stop=task_running, can_finish_trace=task_running and can_finish_trace,
        )
    if session is None or session.task_state == TaskState.CANCELLED:
        return WorkflowActions()
    if session.task_state in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}:
        return WorkflowActions(can_resume=True, can_finish_trace=can_finish_trace)
    if isinstance(session, IncidentSession):
        return WorkflowActions(
            can_send=True, can_remediate=session.can_remediate, can_finish_trace=can_finish_trace,
            solution_to_recheck=session.solution_to_recheck,
        )

    approval = session.pending_approval
    if session.status == AgentStatus.APPROVAL_REQUIRED and approval is not None:
        expected = (TaskState.WAITING_MODIFY_APPROVAL if approval.scope == ApprovalScope.MODIFY
                    else TaskState.WAITING_VERIFY_APPROVAL)
        if session.task_state == expected:
            needs_recheck = bool(approval_recheck_reasons(session))
            return WorkflowActions(
                can_send=True, can_approve=not needs_recheck,
                can_recheck_approval=needs_recheck, can_reject=True,
            )
    return WorkflowActions(can_send=True)
