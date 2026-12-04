"""历史导入入口，沿用同一组类型和实现。"""

from autocoding_agent.model.task.state import (
    AgentCommand,
    AgentCommandType,
    CommandReceipt,
    FailureClass,
    TaskState,
    TransitionRule,
)

__all__ = [
    "AgentCommand",
    "AgentCommandType",
    "CommandReceipt",
    "FailureClass",
    "TaskState",
    "TransitionRule",
]
