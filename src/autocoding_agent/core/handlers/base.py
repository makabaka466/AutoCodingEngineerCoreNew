"""State-handler contracts that keep runtime execution out of AgentEngine."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from autocoding_agent.core.policies import ExecutionPolicy
from autocoding_agent.model.approval.snapshot import ApprovalSnapshot, ApprovedChange
from autocoding_agent.model.conversation.message import ChatMessage
from autocoding_agent.model.runtime.activity import RuntimeActivity
from autocoding_agent.model.runtime.result import RuntimeResult
from autocoding_agent.model.runtime.turn import AgentMode, RuntimeTurn
from autocoding_agent.model.task.state import TaskState
from autocoding_agent.ports.runtime import AgentRuntime
from autocoding_agent.services.approval.authorization import approved_write_rules
from autocoding_agent.services.model_runtime.invocation import invoke_model


@dataclass(frozen=True)
class HandlerContext:
    session_id: str
    runtime_session_id: str | None
    workspace: str
    user_message: str
    history: tuple[ChatMessage, ...]
    system_prompt: str
    capability_dir: str | None
    additional_dirs: tuple[str, ...] = ()
    workspace_roots: tuple[str, ...] = ()
    root_projects: dict[str, str] | None = None
    project_roots: dict[str, str] | None = None
    run_id: str | None = None
    runtime_event_sink: Callable[[RuntimeActivity], None] | None = None
    attachment_paths: tuple[str, ...] = ()
    new_session_id: str | None = None
    approved_execution: ApprovalSnapshot | None = None
    writable_changes: tuple[ApprovedChange, ...] | None = None
    model_override: str | None = None
    model_call_offset: int = 0
    cost_offset_usd: float = 0
    environment: dict[str, str] = field(default_factory=dict)
    extra_allowed_tools: tuple[str, ...] = ()
    excluded_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class HandlerResult:
    runtime: RuntimeResult
    turn: RuntimeTurn


class StateHandler:
    """Execute one externally meaningful runtime phase without persisting state."""

    state: TaskState
    mode: AgentMode

    def __init__(self, runtime: AgentRuntime, policy: ExecutionPolicy) -> None:
        self.runtime = runtime
        self.policy = policy

    def execute(self, context: HandlerContext) -> HandlerResult:
        profile = self.policy.profile(self.mode)
        excluded = set(context.excluded_tools)
        tools = [tool for tool in profile.tools if tool not in excluded]
        allowed_rules = [
            rule for rule in (*profile.allowed_tools, *context.extra_allowed_tools)
            if rule.split("(", 1)[0].strip() not in excluded
        ]
        if self.mode == AgentMode.IMPLEMENT and context.approved_execution is not None:
            # 审批快照决定精确可写文件；不再下发无路径限制的 Edit/Write。
            allowed_rules = [
                rule for rule in allowed_rules
                if rule not in {"Edit", "Write"}
                and not (rule.startswith(("Edit(", "Write(")))
            ]
            if not excluded.intersection({"Edit", "Write"}):
                allowed_rules += list(approved_write_rules(
                    context.approved_execution, context.workspace,
                    context.project_roots or {},
                    only_changes=context.writable_changes,
                ))
        turn = RuntimeTurn(
            session_id=context.session_id,
            model_override=context.model_override,
            model_call_offset=context.model_call_offset,
            cost_offset_usd=context.cost_offset_usd,
            runtime_session_id=context.runtime_session_id,
            new_session_id=context.new_session_id,
            workspace=context.workspace,
            user_message=context.user_message,
            history=list(context.history),
            mode=self.mode,
            system_prompt=context.system_prompt,
            tools=tools,
            # 宿主注入的工具（如 ace-db）只追加许可规则，不放宽本阶段可用的工具种类。
            allowed_tools=list(dict.fromkeys(allowed_rules)),
            permission_mode=profile.permission_mode,
            capability_dir=context.capability_dir,
            additional_dirs=list(context.additional_dirs),
            workspace_roots=list(context.workspace_roots),
            root_projects=dict(context.root_projects or {}),
            attachment_paths=list(context.attachment_paths),
            environment=dict(context.environment),
        )
        result = invoke_model(
            self.runtime, turn, run_id=context.run_id, event_sink=context.runtime_event_sink,
        )
        return HandlerResult(runtime=result, turn=turn)
