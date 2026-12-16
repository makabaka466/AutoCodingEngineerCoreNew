"""开发决策校验：限制模型输出的权限和文件范围，关联证据后形成可展示的结论。"""

from pathlib import Path, PureWindowsPath

from autocoding_agent.model.approval.proposal import ApprovalRequest, ApprovalScope
from autocoding_agent.model.development.decision import AgentDecision, AgentStatus
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.investigation.assessment import ResultKind, WorkflowAssessment
from autocoding_agent.model.runtime.turn import AgentMode
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressEvent, ProgressPhase, ProgressWorkflow
from autocoding_agent.services.approval.snapshot import report_text
from autocoding_agent.services.database.repair_review import bind_data_repair, data_repair_text
from autocoding_agent.services.database.task_access import TaskDatabaseAccess
from autocoding_agent.services.investigation.assessment import (
    assessment_progress_text,
    bind_assessment,
    clarification_text,
    defer_unresolved_questions,
)
from autocoding_agent.services.task.progress import ProgressSink, emit_progress


class PolicyViolation(RuntimeError):
    pass


def normalize_decision(
    session: AgentSession, decision: AgentDecision, mode: AgentMode,
    *, command_id: str, run_id: str,
) -> AgentDecision:
    # Inspect 模式没有 Edit/Write/Bash 权限，因此模型返回的 changed_files 只能是
    # 对前一轮修改的历史复述，不能证明本轮发生了写入。续接“验证未运行”等场景时，
    # DeepSeek/Claude 可能合理地带回该历史字段。宿主丢弃它并留下审计事件，真实改动
    # 仍由 Implement 阶段的 Git 快照与 Artifact 判定，不能因模型字段绕过只读边界。
    if mode == AgentMode.INSPECT and decision.changed_files:
        reported_count = len(decision.changed_files)
        decision.changed_files = []
        session.events.append(
            AgentEvent(
                type=EventType.DECISION_REPAIRED,
                message=(
                    "Cleared historical changed_files reported during a read-only "
                    "inspect turn."
                ),
                actor="host",
                command_id=command_id,
                correlation_id=run_id,
                data={
                    "repair": "clear_inspect_changed_files",
                    "reported_count": reported_count,
                    "workflow": "development",
                },
            )
        )
    return defer_unresolved_questions(decision)


def close_query_budget(decision: AgentDecision) -> AgentDecision:
    """查询预算关闭后整理已有证据；不把宿主预算不足伪装成用户缺少资料。"""

    if decision.status == AgentStatus.QUERY_REQUIRED:
        questions = (
            list(decision.assessment.user_questions)
            if decision.assessment is not None else []
        )
        if questions:
            decision = decision.model_copy(update={
                "status": AgentStatus.NEEDS_INPUT,
                "queries": [],
                "message": (
                    "本轮只读查询额度已用完，已保留已有调查证据。"
                    "仍存在只能由你决定的业务选择："
                    + "；".join(questions[:3])
                ),
            })
            if decision.assessment is not None:
                decision.assessment.phase = ProgressPhase.WAITING_INPUT
        else:
            decision = decision.model_copy(update={
                "status": AgentStatus.COMPLETED,
                "queries": [],
                "message": (
                    "本轮只读查询额度已用完，ACE 已保留已有证据并整理当前结论；"
                    "未完成的数据核对属于系统查询限制，不代表缺少你的输入，"
                    "证据缺口已在评估中列明。"
                ),
            })
            if decision.assessment is not None:
                decision.assessment.phase = ProgressPhase.COMPLETED
    if decision.assessment is None:
        decision.assessment = WorkflowAssessment(
            phase=ProgressPhase.ANALYZING_REQUEST,
            reason="调查查询额度已达上限，保留已有证据并明确内部能力限制。",
            missing=["受本轮只读查询额度限制，仍有事实未完成数据核对。"],
        )
    decision.assessment.result = ResultKind.PARTIAL
    return decision


def assess_decision(
    session: AgentSession, decision: AgentDecision, mode: AgentMode,
    database_access: TaskDatabaseAccess, progress_sink: ProgressSink | None,
) -> None:
    supplied_assessment = decision.assessment is not None
    claimed_result = decision.assessment.result if supplied_assessment else ResultKind.UNSPECIFIED
    decision.assessment = bind_assessment(session, decision, mode=mode.value)
    if (mode == AgentMode.VERIFY and decision.status == AgentStatus.COMPLETED
            and claimed_result in {ResultKind.VERIFIED, ResultKind.UNSPECIFIED}
            and decision.assessment.result != ResultKind.VERIFIED):
        # 公开回复和详情必须与核验后的等级一致，不能把模型的“全部通过”保留在首屏。
        gaps = decision.assessment.missing + decision.assessment.verification_pending
        summary = "修改尚未完成验证。"
        if gaps:
            summary += "\n" + "\n".join(f"- {gap}" for gap in gaps)
        decision.message = decision.test_summary = summary
        decision.assessment.reason = "本轮尚未确认所有修改均已通过验证。"
    if mode == AgentMode.IMPLEMENT and session.implementation_report:
        report = session.implementation_report
        decision.message += "\n\n" + report_text(report)
        if report.unchanged_paths or report.reported_only_paths:
            decision.assessment.result = ResultKind.PARTIAL
    if decision.status == AgentStatus.NEEDS_INPUT:
        decision.message = clarification_text(decision)
    if decision.data_repair is not None:
        decision.data_repair = bind_data_repair(
            session, decision.data_repair, database_access,
        )
        if decision.status != AgentStatus.NEEDS_INPUT:
            decision.message += "\n\n" + data_repair_text(decision.data_repair)
    if supplied_assessment and decision.status in {
        AgentStatus.QUERY_REQUIRED, AgentStatus.HERMES_SKILL_REQUIRED
    }:
        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.DEVELOPMENT,
                decision.assessment.phase,
                task_id=session.id,
                assessment_summary=assessment_progress_text(decision.assessment),
                active=decision.status
                in {AgentStatus.QUERY_REQUIRED, AgentStatus.HERMES_SKILL_REQUIRED},
            ),
        )


def validate_remediation_proposal(approval: ApprovalRequest) -> None:
    """异常处理必须交付完整可审阅方案，旧快照也不能绕过此检查。"""
    if approval.scope != ApprovalScope.MODIFY:
        return
    proposal = approval.proposal
    if (
        proposal is None
        or not proposal.impact
        or not proposal.validation
        or any(not change.path for change in proposal.changes)
    ):
        raise PolicyViolation(
            "异常处理方案必须列明文件、修改前后、目标效果、影响和验证计划；请补充方案后再批准。"
        )

def validate_decision(decision: AgentDecision, mode: AgentMode) -> None:
    if decision.status == AgentStatus.QUERY_REQUIRED and mode != AgentMode.INSPECT:
        raise PolicyViolation("Database queries are only available during inspect mode.")
    if decision.status == AgentStatus.HERMES_SKILL_REQUIRED and mode != AgentMode.INSPECT:
        raise PolicyViolation("Hermes skills are only available during inspect mode.")
    approval = decision.approval
    if (
        approval is not None
        and approval.scope == ApprovalScope.MODIFY
        and approval.proposal is None
    ):
        raise PolicyViolation(
            "A modify approval must include the change proposal shown to the user."
        )
    proposal_paths = (
        [item.path for item in approval.proposal.changes]
        if approval is not None and approval.proposal is not None
        else []
    )
    for candidate in [
        *decision.changed_files,
        *[item.path for item in decision.evidence],
        *proposal_paths,
    ]:
        if not candidate:
            continue
        path = Path(candidate)
        windows_path = PureWindowsPath(candidate)
        if (
            path.is_absolute()
            or path.drive
            or path.root
            or windows_path.drive
            or windows_path.root
            or ".." in path.parts
            or ".." in windows_path.parts
        ):
            raise PolicyViolation(f"Model returned an out-of-workspace path: {candidate}")
