"""开发与异常流程共用的命令重试和终结回执。保存时机由各自的流程决定。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from autocoding_agent.model.task.state import AgentCommand, CommandReceipt

if TYPE_CHECKING:
    from autocoding_agent.model.development.session import AgentSession
    from autocoding_agent.model.incident.session import IncidentSession


def command_already_completed(
    session: AgentSession | IncidentSession, command_id: str | None,
) -> bool:
    if command_id is None:
        return False
    if any(receipt.command_id == command_id for receipt in session.command_receipts):
        return True
    if any(event.command_id == command_id for event in session.events):
        raise ValueError(
            f"Command {command_id} started previously but has no terminal receipt. "
            "Inspect task recovery state instead of replaying it."
        )
    return False


def complete_command(session: AgentSession | IncidentSession, command: AgentCommand) -> None:
    decision = session.last_decision
    if decision is None or session.status is None:
        raise ValueError(f"Command {command.id} did not produce a durable outcome.")
    if any(receipt.command_id == command.id for receipt in session.command_receipts):
        return
    session.command_receipts.append(CommandReceipt(
        command_id=command.id,
        task_id=session.id,
        command_type=command.type,
        outcome_status=session.status.value,
        outcome_message=decision.message,
        task_state=session.task_state,
        completed_version=session.version,
    ))
