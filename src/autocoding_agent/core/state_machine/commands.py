"""兼容旧导入路径，复用同一份实现与类型。"""

from autocoding_agent.model.task.state import AgentCommand, CommandReceipt
from autocoding_agent.services.task.command_receipts import (
    command_already_completed,
    complete_command,
)

__all__ = [
    "AgentCommand",
    "CommandReceipt",
    "command_already_completed",
    "complete_command",
]
