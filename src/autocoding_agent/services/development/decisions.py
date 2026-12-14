"""开发决策校验：限制模型输出的权限和文件范围，关联证据后形成可展示的结论。"""

from pathlib import Path, PureWindowsPath

from autocoding_agent.model.approval.proposal import ApprovalRequest, ApprovalScope
from autocoding_agent.model.development.decision import AgentDecision, AgentStatus
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.investigation.assessment import ResultKind, WorkflowAssessment
from autocoding_agent.model.investigation.entry import InvestigationEntry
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


def bind_answered_entry(decision: AgentDecision, asked: InvestigationEntry) -> str | None:
    """只把明确的入口答复绑定到本次待审方案，后续仍须用真实读取记录核验。"""
    if decision.status != AgentStatus.APPROVAL_REQUIRED:
        return None
    current = decision.entry or asked
    same_identity = (
        current.kind == asked.kind and current.label == asked.label
        and set(current.source_paths) == set(asked.source_paths)
        and current.data_source == asked.data_source and current.data_object == asked.data_object
    )
    if not same_identity:
        if current.state == "confirmed":
            decision.entry = current.model_copy(update={
                "state": "candidate", "conflicts": [*current.conflicts[:5],
                    f"本轮用户确认的入口为“{asked.label}”，需核对方案为何更换目标。"],
            })
        return None
    if current.conflicts or current.state == "excluded":
        return None
    # 不允许模型通过漏报原来的 Designer/路由等引用绕过文件指纹核对。
    references = {}
    for ref in [*asked.evidence, *current.evidence]:
        key = ref.source_path.replace("\\", "/").casefold() if ref.kind == "code" else ref.reference
        references[ref.kind, key] = ref
    if len(references) > 12:
        return ("两轮入口依据合计超过 12 项，当前无法完整核对。"
                "请继续只读调查，重新整理能直接定位入口的依据后再提交方案。")
    decision.entry = current.model_copy(update={
        "state": "confirmed", "evidence": list(references.values()),
        "reason": f"用户已在入口确认问题中明确选择“{asked.label}”。",
    })
    return None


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
    if decision.status == AgentStatus.QUERY_REQUIRED:
        decision = AgentDecision(
            status=AgentStatus.NEEDS_INPUT,
            message="本轮查询额度已用完，请补充现场日志或异常记录以继续调查。",
            evidence=decision.evidence,
        )
    if decision.assessment is None:
        decision.assessment = WorkflowAssessment(
            phase=ProgressPhase.ANALYZING_REQUEST,
            reason="查询额度已耗尽，保留已有调查结果并明确证据缺口。",
            missing=["需要补充现场证据或在下一轮继续调查。"],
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
