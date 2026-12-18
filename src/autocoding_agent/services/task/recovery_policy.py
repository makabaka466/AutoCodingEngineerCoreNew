"""统一判断运行异常的处理方式，避免各阶段各自中断或放大恢复范围。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from autocoding_agent.model.approval.snapshot import ImplementationReport
from autocoding_agent.model.runtime.turn import AgentMode
from autocoding_agent.ports.runtime import (
    RuntimeInterruptedError,
    RuntimePolicyBlockedError,
)


class FailureKind(StrEnum):
    TOOL_ARGUMENT = "tool_argument"
    READ_ONLY_TOOL_UNAVAILABLE = "read_only_tool_unavailable"
    QUERY_FAILURE = "query_failure"
    APPROVED_IMPLEMENTATION_INTERRUPTED = "approved_implementation_interrupted"
    BUSINESS_AMBIGUITY = "business_ambiguity"
    SCOPE_CHANGE = "scope_change"
    SYSTEM_LIMIT = "system_limit"
    USER_STOP = "user_stop"
    UNKNOWN = "unknown"


class RecoveryDecisionAction(StrEnum):
    AUTO_CORRECT = "auto_correct"
    RECONCILE = "reconcile"
    CONTINUE_APPROVED = "continue_approved"
    REQUEST_APPROVAL = "request_approval"
    REQUEST_INPUT = "request_input"
    PAUSE = "pause"
    STOP = "stop"


@dataclass(frozen=True)
class RecoveryDecision:
    kind: FailureKind
    action: RecoveryDecisionAction
    reason: str
    retryable: bool = False
    read_only: bool = False


_BUDGET_POLICIES = {
    "model_call_budget",
    "source_search_budget",
    "tool_output_budget",
}


def _has_writes(report: ImplementationReport | None) -> bool:
    return bool(
        report
        and (
            report.changed_paths
            or report.out_of_scope_paths
            or report.unattributed_paths
            or report.reported_only_paths
            or report.unverified_paths
        )
    )


def _is_complete(report: ImplementationReport | None) -> bool:
    return bool(
        report
        and report.changed_paths
        and not report.unchanged_paths
        and not report.out_of_scope_paths
        and not report.unattributed_paths
        and not report.unverified_paths
        and not report.reported_only_paths
    )


def _implementation_state(report: ImplementationReport | None) -> RecoveryDecision:
    """按已发生的写入分类：未知先只读核对，部分继续原授权，全部完成做功能核对。"""

    if report and report.out_of_scope_paths:
        return RecoveryDecision(
            FailureKind.SCOPE_CHANGE,
            RecoveryDecisionAction.PAUSE,
            "检测到审批范围外的写操作或文件变化，需先人工核对。",
        )
    if report and report.unattributed_paths:
        return RecoveryDecision(
            FailureKind.SCOPE_CHANGE,
            RecoveryDecisionAction.PAUSE,
            "计划内文件发生无法归属的外部变化，需先人工核对。",
        )
    if report and report.unverified_paths:
        return RecoveryDecision(
            FailureKind.APPROVED_IMPLEMENTATION_INTERRUPTED,
            RecoveryDecisionAction.RECONCILE,
            "写入结果尚未确认，先只读核对文件与执行记录。",
            read_only=True,
        )
    if report and report.requirements:
        statuses = [item.status for item in report.requirements]
        if any(status == "uncertain" for status in statuses):
            return RecoveryDecision(
                FailureKind.APPROVED_IMPLEMENTATION_INTERRUPTED,
                RecoveryDecisionAction.RECONCILE,
                "部分需求落实状态无法确认，先只读核对证据。",
                read_only=True,
            )
        if any(status in {"pending", "partial"} for status in statuses):
            return RecoveryDecision(
                FailureKind.APPROVED_IMPLEMENTATION_INTERRUPTED,
                RecoveryDecisionAction.CONTINUE_APPROVED,
                "仍有未落实的审批需求，在原授权内继续剩余修改。",
            )
        if statuses and all(status in {"satisfied", "already_satisfied"} for status in statuses):
            return RecoveryDecision(
                FailureKind.APPROVED_IMPLEMENTATION_INTERRUPTED,
                RecoveryDecisionAction.RECONCILE,
                "需求已声明落实，先核对证据后再确认完成。",
                read_only=True,
            )
    if report and report.changed_paths:
        return RecoveryDecision(
            FailureKind.APPROVED_IMPLEMENTATION_INTERRUPTED,
            RecoveryDecisionAction.RECONCILE,
            "文件已发生变化，先只读核对逐项需求落实情况；文件变化不等于需求完成。",
            read_only=True,
        )
    return RecoveryDecision(
        FailureKind.APPROVED_IMPLEMENTATION_INTERRUPTED,
        RecoveryDecisionAction.AUTO_CORRECT,
        "尚未发生写入，沿用原审批授权继续执行。",
        retryable=True,
    )


def evaluate(
    session: Any,
    mode: AgentMode,
    exception: BaseException,
    execution_report: ImplementationReport | None,
    *,
    stop_requested: bool = False,
    progress: object | None = None,
    max_rounds: int = 3,
    rounds: int = 0,
) -> RecoveryDecision:
    """把一次运行异常映射为单一恢复动作；无法安全自动处理才交由人工。"""

    if stop_requested:
        return RecoveryDecision(
            FailureKind.USER_STOP,
            RecoveryDecisionAction.STOP,
            "用户已主动停止，禁止自动恢复。",
        )

    if mode == AgentMode.IMPLEMENT:
        if isinstance(exception, RuntimePolicyBlockedError):
            if exception.policy == "approved_file_scope":
                report = execution_report
                if report and (
                    report.out_of_scope_paths
                    or report.unattributed_paths
                    or report.unverified_paths
                ):
                    return _implementation_state(report)
                if rounds < max_rounds:
                    return RecoveryDecision(
                        FailureKind.SCOPE_CHANGE,
                        RecoveryDecisionAction.AUTO_CORRECT,
                        "尝试写入已完成、锁定或只读范围的文件已被阻止；继续剩余可写文件。",
                        retryable=True,
                    )
                return RecoveryDecision(
                    FailureKind.SCOPE_CHANGE,
                    RecoveryDecisionAction.PAUSE,
                    "写入范围纠正次数已达上限，保留现有修改等待继续。",
                )
            if exception.policy in {"bounded_command", "bounded_source_search"}:
                if _has_writes(execution_report):
                    decision = _implementation_state(execution_report)
                    if decision.action == RecoveryDecisionAction.AUTO_CORRECT:
                        return RecoveryDecision(
                            FailureKind.TOOL_ARGUMENT,
                            RecoveryDecisionAction.RECONCILE,
                            "已发生写入但结果尚未完整核对。",
                            read_only=True,
                        )
                    return decision
                if rounds >= max_rounds:
                    return RecoveryDecision(
                        FailureKind.TOOL_ARGUMENT,
                        RecoveryDecisionAction.PAUSE,
                        "工具纠正次数已达上限，保留进展等待继续。",
                    )
                return RecoveryDecision(
                    FailureKind.TOOL_ARGUMENT,
                    RecoveryDecisionAction.AUTO_CORRECT,
                    exception.reason or "工具调用不符合当前阶段约束。",
                    retryable=exception.retryable,
                )
            if exception.policy == "invalid_decision":
                if exception.retryable and rounds < max_rounds:
                    return RecoveryDecision(
                        FailureKind.TOOL_ARGUMENT,
                        RecoveryDecisionAction.AUTO_CORRECT,
                        exception.reason,
                        retryable=True,
                    )
                return RecoveryDecision(
                    FailureKind.TOOL_ARGUMENT,
                    RecoveryDecisionAction.PAUSE,
                    exception.reason,
                )
            if exception.policy in _BUDGET_POLICIES:
                if _has_writes(execution_report) and not (
                    execution_report and execution_report.unverified_paths
                ) and not (execution_report and execution_report.out_of_scope_paths):
                    return _implementation_state(execution_report)
                return RecoveryDecision(
                    FailureKind.SYSTEM_LIMIT,
                    RecoveryDecisionAction.PAUSE,
                    exception.reason,
                )
            if exception.policy in {"query_budget", "query_failed"}:
                return RecoveryDecision(
                    FailureKind.QUERY_FAILURE,
                    RecoveryDecisionAction.AUTO_CORRECT,
                    exception.reason,
                    retryable=True,
                )
        if isinstance(exception, RuntimeInterruptedError):
            if _has_writes(execution_report):
                decision = _implementation_state(execution_report)
                if decision.action == RecoveryDecisionAction.AUTO_CORRECT:
                    return RecoveryDecision(
                        FailureKind.APPROVED_IMPLEMENTATION_INTERRUPTED,
                        RecoveryDecisionAction.RECONCILE,
                        "执行中断后需要只读核对当前文件状态。",
                        read_only=True,
                    )
                return decision
            if rounds < max_rounds:
                return RecoveryDecision(
                    FailureKind.APPROVED_IMPLEMENTATION_INTERRUPTED,
                    RecoveryDecisionAction.AUTO_CORRECT,
                    "执行中断前未观察到写入，可沿用原授权继续。",
                    retryable=True,
                )
            return RecoveryDecision(
                FailureKind.SYSTEM_LIMIT,
                RecoveryDecisionAction.PAUSE,
                "执行多次中断，已保存进展。",
            )
        if execution_report and _has_writes(execution_report):
            decision = _implementation_state(execution_report)
            if decision.action == RecoveryDecisionAction.AUTO_CORRECT:
                return RecoveryDecision(
                    FailureKind.UNKNOWN,
                    RecoveryDecisionAction.RECONCILE,
                    "运行异常后需要只读核对当前文件状态。",
                    read_only=True,
                )
            if rounds < max_rounds:
                return decision
            return RecoveryDecision(
                FailureKind.SYSTEM_LIMIT,
                RecoveryDecisionAction.PAUSE,
                "自动恢复次数已达上限，保留已有写入等待继续。",
            )
        if rounds < max_rounds:
            return RecoveryDecision(
                FailureKind.UNKNOWN,
                RecoveryDecisionAction.AUTO_CORRECT,
                str(exception) or "运行异常，沿用原授权重试。",
                retryable=True,
            )
        return RecoveryDecision(
            FailureKind.SYSTEM_LIMIT,
            RecoveryDecisionAction.PAUSE,
            str(exception) or "运行异常，已保存进展。",
        )

    # 调查/验证阶段沿用现有有界纠正逻辑；这里只提供统一分类供调用方查询。
    if isinstance(exception, RuntimePolicyBlockedError):
        return RecoveryDecision(
            FailureKind.TOOL_ARGUMENT,
            RecoveryDecisionAction.AUTO_CORRECT if exception.retryable and rounds < max_rounds
            else RecoveryDecisionAction.PAUSE,
            exception.reason,
            retryable=exception.retryable,
        )
    if isinstance(exception, RuntimeInterruptedError):
        return RecoveryDecision(
            FailureKind.USER_STOP,
            RecoveryDecisionAction.PAUSE,
            "运行被中断。",
        )
    return RecoveryDecision(
        FailureKind.UNKNOWN,
        RecoveryDecisionAction.PAUSE,
        str(exception) or "运行异常。",
    )
