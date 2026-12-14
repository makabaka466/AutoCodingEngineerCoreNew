"""Concrete handlers for the three currently executable task states."""

from __future__ import annotations

from dataclasses import replace

from autocoding_agent.core.handlers.base import HandlerContext, HandlerResult, StateHandler
from autocoding_agent.core.models import AgentMode
from autocoding_agent.core.state_machine.models import TaskState
from autocoding_agent.services.development.verification import run_approved_checks


class InspectHandler(StateHandler):
    state = TaskState.INSPECTING
    mode = AgentMode.INSPECT


class ImplementHandler(StateHandler):
    state = TaskState.IMPLEMENTING
    mode = AgentMode.IMPLEMENT


class VerifyHandler(StateHandler):
    state = TaskState.VERIFYING
    mode = AgentMode.VERIFY

    def execute(self, context: HandlerContext) -> HandlerResult:
        """只把执行结果附加到本次模型输入，测试输出不写进用户对话。"""
        results = run_approved_checks(
            context, self.policy.validation_rules(),
            timeout=getattr(getattr(self.runtime, "settings", None), "claude_timeout_seconds", 600),
        )
        return super().execute(replace(context, user_message=context.user_message + results))


class RecoveryHandlerUnavailable(RuntimeError):
    """Recovery execution is deliberately deferred until side effects can be reconciled."""


class RecoveryHandler:
    state = TaskState.RECOVERY_REQUIRED

    @staticmethod
    def execute(_context: object) -> None:
        raise RecoveryHandlerUnavailable(
            "Recovery requires a host-generated side-effect report before runtime resume."
        )
