"""供开发与异常流程共用的 Runtime 生命周期记账组件。

本模块只负责机械性的生命周期工作：创建 Run、记录可观测活动、投影安全进度并结束 Run。
所有领域决策仍由两个 Engine 分别负责。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection
from datetime import datetime
from pathlib import Path
from typing import Protocol

from autocoding_agent.core.search_policy import search_policy_repair_prompt
from autocoding_agent.model.common import utc_now
from autocoding_agent.model.conversation.message import ChatMessage, MessageRole
from autocoding_agent.model.investigation.assessment import CallSummary
from autocoding_agent.model.runtime.activity import (
    RunStatus,
    RuntimeActivity,
    RuntimeEventKind,
    RuntimeRunRecord,
)
from autocoding_agent.model.runtime.turn import AgentUsage
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressWorkflow
from autocoding_agent.model.task.state import TaskState
from autocoding_agent.ports.runtime import RuntimeInterruptedError, RuntimePolicyBlockedError
from autocoding_agent.services.approval.snapshot import normalized_path
from autocoding_agent.services.investigation.assessment import read_fingerprint
from autocoding_agent.services.investigation.project_scope import ProjectScope
from autocoding_agent.services.task.progress import (
    ProgressProjector,
    ProgressSink,
    emit_progress,
)


class RuntimeAggregate(Protocol):
    """Runtime 生命周期记账所需的最小会话字段集合。"""

    id: str
    task_state: TaskState
    runtime_session_id: str | None
    runs: list[RuntimeRunRecord]
    events: list[AgentEvent]
    messages: list[ChatMessage]
    updated_at: datetime


SessionSaver = Callable[[RuntimeAggregate], None]
ErrorFactory = Callable[[str], Exception]


class RuntimeLifecycle:
    """记录一个工作流的 Runtime Run，但不接管其业务循环。"""

    def __init__(
        self,
        *,
        workflow: ProgressWorkflow,
        owner_id: str,
        save: SessionSaver,
        error_factory: ErrorFactory = ValueError,
        record_test_commands: bool = False,
        stop_requested: Callable[[str], bool] | None = None,
    ) -> None:
        self.workflow = workflow
        self.owner_id = owner_id
        self.save = save
        self.error_factory = error_factory
        self.record_test_commands = record_test_commands
        self.stop_requested = stop_requested or (lambda task_id: False)

    def record_search_repair(
        self, session: RuntimeAggregate, run: RuntimeRunRecord, error: RuntimePolicyBlockedError,
        *, command_id: str, repair_round: int,
    ) -> str:
        """落盘本次受限搜索的纠正记录，交给原流程继续同一轮只读调查。"""
        session.events.append(AgentEvent(
            type=EventType.POLICY_REPAIR_REQUESTED, actor="host", command_id=command_id,
            correlation_id=run.id,
            message="Requested one bounded correction after a blocked source search.",
            data={"policy": error.policy, "operation": error.operation, "reason": error.reason,
                  "repair_round": repair_round, "workflow": self.workflow.value},
        ))
        session.messages.append(ChatMessage(
            role=MessageRole.SYSTEM,
            content=(
                "ACE 拦截了一次范围不合规的源码搜索，未采纳该次搜索结果；"
                "正在自动要求 Agent 缩小范围后继续调查。"
                if self.workflow == ProgressWorkflow.INCIDENT else
                "ACE blocked one out-of-policy source search and accepted no results; it is "
                "asking the Agent to retry with a narrower read-only search."
            ),
        ))
        session.updated_at = utc_now()
        self.save(session)
        return search_policy_repair_prompt(error.operation, error.reason)

    def start(
        self,
        session: RuntimeAggregate,
        *,
        mode: str,
        command_id: str | None,
    ) -> RuntimeRunRecord:
        """在外部进程启动前创建可持久化的 Run 记录。"""

        run = RuntimeRunRecord(
            task_id=session.id,
            state=session.task_state,
            mode=mode,
            owner_id=self.owner_id,
            owner_pid=os.getpid(),
            runtime_session_id=None if mode == "vision" else session.runtime_session_id,
        )
        session.runs.append(run)
        session.events.append(
            AgentEvent(
                type=EventType.RUNTIME_STARTED,
                message=f"Started {self.workflow.value} Runtime run in {mode} mode.",
                actor="host",
                command_id=command_id,
                correlation_id=run.id,
                data={
                    "run_id": run.id,
                    "state": run.state.value,
                    "mode": run.mode,
                    "workflow": self.workflow.value,
                    "model": (getattr(session, "vision_model", "") if mode == "vision"
                              else getattr(session, "reasoning_model", "")),
                },
            )
        )
        return run

    def record_activity(
        self,
        session: RuntimeAggregate,
        run: RuntimeRunRecord,
        activity: RuntimeActivity,
        *,
        command_id: str | None,
        mode: str,
        progress_sink: ProgressSink | None,
        attachment_paths: Collection[str] = (),
        writable_paths: Collection[tuple[str | None, str]] | None = None,
    ) -> None:
        """持久化一条已脱敏的 Runtime 活动，并按需发布 UI 进度。"""

        if activity.run_id != run.id or run.status != RunStatus.STARTED:
            raise self.error_factory("Runtime activity does not belong to the active run.")
        if activity.data.get("runtime_pid"):
            run.runtime_pid = int(activity.data["runtime_pid"])
        run.heartbeat_at = max(run.heartbeat_at, activity.created_at)
        run.activity_ids.append(activity.id)
        event_type = {
            RuntimeEventKind.TOOL_STARTED: EventType.TOOL_STARTED,
            RuntimeEventKind.TOOL_FINISHED: EventType.TOOL_FINISHED,
        }.get(activity.kind, EventType.RUNTIME_ACTIVITY)
        event = AgentEvent(
            type=event_type,
            message=activity.summary,
            actor="runtime",
            command_id=command_id,
            correlation_id=run.id,
            data={
                "activity_id": activity.id,
                "run_id": run.id,
                "kind": activity.kind.value,
                "tool_name": activity.tool_name,
                "tool_use_id": activity.tool_use_id,
                "workflow": self.workflow.value,
                **activity.data,
            },
            created_at=activity.created_at,
        )
        session.events.append(event)
        # 成功读取时仅保存源码指纹；后续引用必须仍对应同一内容，绝不存储文件正文。
        if (
            activity.kind == RuntimeEventKind.TOOL_FINISHED
            and (activity.tool_name or "").casefold() in {"read", "write", "edit"}
            and not activity.data.get("is_error", True)
            and hasattr(session, "workspace")
        ):
            scope = ProjectScope.from_session(session)
            path = str(activity.data.get("path") or "")
            root = scope.root_for_project(activity.data.get("project_id")) or scope.primary_root
            reference = path if Path(path).is_absolute() else str(Path(root) / path)
            fingerprint = read_fingerprint(scope.roots, reference)
            if fingerprint:
                event.data["content_sha256"] = fingerprint
        approval = getattr(session, "approved_execution", None)
        if (mode == "implement" and approval is not None
                and activity.kind == RuntimeEventKind.TOOL_STARTED
                and (activity.tool_name or "").casefold() in {"edit", "write"}):
            raw = str(activity.data.get("path") or "")
            scope = ProjectScope.from_session(session)
            project_id = activity.data.get("project_id")
            root = scope.root_for_project(project_id) or scope.primary_root
            if not project_id and Path(raw).is_absolute():
                try:
                    entry, _ = scope.entry_for_path(raw)
                except ValueError:
                    entry = None
                if entry is not None:
                    project_id, root = entry.project_id, entry.root
            path = normalized_path(root, raw)
            if writable_paths is None:
                allowed = {
                    (item.project_id, item.path) for item in approval.planned_changes
                }
                permitted = (
                    (project_id, path) in allowed
                    if allowed else path in approval.planned_paths
                )
            else:
                allowed_pairs = {
                    (item_project, item_path)
                    for item_project, item_path in writable_paths
                }
                legacy_paths = {
                    item_path for item_project, item_path in allowed_pairs
                    if item_project is None
                }
                permitted = bool(path) and (
                    (project_id, path) in allowed_pairs
                    or path in legacy_paths
                )
            if not path or not permitted:
                # stdout事件并非同步许可握手：可能已写入，先保留事件再停止后续执行并核对。
                event.data["scope_violation"] = True
                self.save(session)
                raise RuntimePolicyBlockedError(
                    "发现审批范围外或已完成的写操作，已请求停止后续执行，需核对文件实际状态。",
                    policy="approved_file_scope", operation=activity.tool_name or "write",
                    reason="写入路径不属于本轮可写范围（已完成、只读核对或未批准）。",
                )

        if self.record_test_commands:
            self._record_completed_test(session, run, activity, command_id, event.id)
        self.save(session)

        # 只读运行可取消；写入/验证运行等待调用结束，避免在副作用中途强杀。
        if mode in {"inspect", "vision"} and self.stop_requested(session.id):
            raise RuntimeInterruptedError("用户已请求停止，已保存当前执行记录。")

        progress = ProgressProjector.from_runtime(
            activity,
            workflow=self.workflow,
            task_id=session.id,
            mode=mode,
            attachment_paths=attachment_paths,
        )
        if progress is not None:
            emit_progress(progress_sink, progress)

    def finish(
        self,
        session: RuntimeAggregate,
        run: RuntimeRunRecord,
        *,
        status: RunStatus,
        reason: str | None,
        command_id: str | None,
        runtime_session_id: str | None = None,
        call_summary: CallSummary | None = None,
        model_message: str | None = None,
        usage: AgentUsage | None = None,
    ) -> None:
        """把已启动 Run 转为唯一且不可改写的终态，并生成对应事件。"""

        if run.status != RunStatus.STARTED:
            raise self.error_factory(f"Runtime run {run.id} already has a terminal result.")
        now = utc_now()
        run.status = status
        run.heartbeat_at = now
        run.completed_at = now
        run.terminal_reason = " ".join((reason or "").split())[:500] or None
        run.runtime_session_id = runtime_session_id or run.runtime_session_id
        event_type = {
            RunStatus.COMPLETED: EventType.RUNTIME_COMPLETED,
            RunStatus.FAILED: EventType.RUNTIME_FAILED,
            RunStatus.INTERRUPTED: EventType.RUNTIME_INTERRUPTED,
        }[status]
        session.events.append(
            AgentEvent(
                type=event_type,
                message=f"{self.workflow.value.capitalize()} Runtime run {status.value}.",
                actor="host",
                command_id=command_id,
                correlation_id=run.id,
                data={
                    "run_id": run.id,
                    "mode": run.mode,
                    "model": (getattr(session, "vision_model", "") if run.mode == "vision"
                              else getattr(session, "reasoning_model", "")),
                    "duration_ms": max(0, int((now - run.started_at).total_seconds() * 1000)),
                    "usage": usage.model_dump() if usage else {},
                    "call_number": len(session.runs),
                    "call_summary": call_summary.model_dump() if call_summary else None,
                    "model_message": None if call_summary else (model_message or "")[:300],
                    "terminal_reason": run.terminal_reason,
                    "workflow": self.workflow.value,
                },
            )
        )

    @staticmethod
    def _record_completed_test(
        session: RuntimeAggregate,
        run: RuntimeRunRecord,
        activity: RuntimeActivity,
        command_id: str | None,
        causation_id: str,
    ) -> None:
        if not (
            activity.kind == RuntimeEventKind.TOOL_FINISHED
            and (activity.tool_name or "").casefold() == "bash"
            and not bool(activity.data.get("is_error"))
            and is_test_command(str(activity.data.get("command") or ""))
        ):
            return
        code = activity.data.get("exit_code")
        succeeded = code == 0 if type(code) is int else None
        session.events.append(
            AgentEvent(
                type=EventType.TEST_EXECUTED,
                message="The Runtime completed a recognized test command.",
                actor="runtime",
                command_id=command_id,
                correlation_id=run.id,
                causation_id=causation_id,
                data={
                    "run_id": run.id,
                    "tool_use_id": activity.tool_use_id,
                    "command": activity.data.get("command"),
                    "project_id": activity.data.get("project_id"),
                    "exit_code": code,
                    "succeeded": succeeded,
                    "host_verified": succeeded is True,
                },
            )
        )


def merge_usage(current: AgentUsage, new: AgentUsage) -> AgentUsage:
    """把另一次 Runtime 调用的用量累加到当前轮次。"""

    return AgentUsage(
        input_tokens=current.input_tokens + new.input_tokens,
        output_tokens=current.output_tokens + new.output_tokens,
        cache_read_tokens=current.cache_read_tokens + new.cache_read_tokens,
        cost_usd=(current.cost_usd or 0) + (new.cost_usd or 0),
        duration_ms=(current.duration_ms or 0) + (new.duration_ms or 0),
        turns=(current.turns or 0) + (new.turns or 0),
    )


def is_test_command(command: str) -> bool:
    """识别常见验证命令，用于生成宿主可核验的测试审计事件。"""

    normalized = " ".join(command.casefold().split())
    markers = (
        "pytest",
        "python -m unittest",
        "dotnet test",
        "npm test",
        "npm run test",
        "pnpm test",
        "yarn test",
        "cargo test",
        "go test",
        "mvn test",
        "mvnw test",
        "gradle test",
        "gradlew test",
    )
    return any(marker in normalized for marker in markers)
