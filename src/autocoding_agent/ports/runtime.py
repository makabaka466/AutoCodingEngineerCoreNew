"""Model runtime ports."""

from collections.abc import Callable
from typing import Protocol

from autocoding_agent.model.runtime.activity import RuntimeActivity
from autocoding_agent.model.runtime.result import RuntimeResult
from autocoding_agent.model.runtime.turn import RuntimeTurn

RuntimeEventSink = Callable[[RuntimeActivity], None]


class RuntimeInterruptedError(RuntimeError):
    """The host intentionally interrupted an active Runtime process."""


class RuntimeTurnTimeoutError(RuntimeError):
    """The runtime exceeded the configured deadline for one model turn."""


class RuntimePolicyBlockedError(RuntimeError):
    """A Runtime operation was stopped at a host policy boundary."""

    def __init__(
        self,
        message: str,
        *,
        policy: str,
        operation: str,
        reason: str,
        retryable: bool = False,
        operation_detail: str = "",
    ) -> None:
        super().__init__(message)
        self.policy = policy
        self.operation = operation
        self.reason = reason
        self.retryable = retryable
        self.operation_detail = operation_detail


class AgentRuntime(Protocol):
    def run(self, turn: RuntimeTurn) -> RuntimeResult:
        """Execute one model turn and return a validated decision."""

        ...


class ObservableAgentRuntime(AgentRuntime, Protocol):
    def run_observed(
        self,
        turn: RuntimeTurn,
        run_id: str,
        event_sink: RuntimeEventSink,
    ) -> RuntimeResult: ...

    def interrupt(self, run_id: str) -> bool: ...
