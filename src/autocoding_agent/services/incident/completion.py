"""结论交付时沉淀能力文档并记录终态事件，命令提交由主流程负责。"""

from autocoding_agent.incident.capability_store import IncidentCapabilityStore
from autocoding_agent.model.conversation.message import ChatMessage, MessageRole
from autocoding_agent.model.incident.decision import IncidentDecision, IncidentStatus
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressEvent, ProgressPhase, ProgressWorkflow
from autocoding_agent.services.incident.query_report import bound_query_evidence
from autocoding_agent.services.task.progress import ProgressSink, emit_progress


def record_outcome(
    session: IncidentSession, decision: IncidentDecision,
    capabilities: IncidentCapabilityStore | None,
    model: str, command_id: str, progress_sink: ProgressSink | None,
) -> None:
    report_metadata = {}
    if decision.status == IncidentStatus.COMPLETED:
        # 完成事件只存引用和消息位置。重开新周期后仍可按原证据还原这份报告。
        references = []
        retained = set()
        for event_id, row, saved in bound_query_evidence(session):
            references.append({
                "event_id": event_id, "query_name": row.get("query_name", row.get("name")),
                "datasource_id": (row.get("source") or {}).get("datasource_id")
                or row.get("datasource_id"), "cited": row["cited"],
            })
            if saved is not None:
                retained.add((saved.event_id, saved.query_name, saved.datasource_id))
        if references:
            index = next((i for i in range(len(session.messages) - 1, -1, -1)
                          if session.messages[i].role == MessageRole.ASSISTANT), None)
            if index is not None:
                report_metadata = {"report_message_index": index, "query_evidence_refs": references}
        session.query_evidence = [
            saved for saved in session.query_evidence if saved.cycle_number != session.cycle_number
            or (saved.event_id, saved.query_name, saved.datasource_id) in retained
        ]
    # 完成调查时追加能力文档；提问和失败不会触发能力沉淀。
    if decision.status == IncidentStatus.COMPLETED and capabilities is not None:
        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.INCIDENT,
                ProgressPhase.SAVING_CAPABILITY,
                task_id=session.id,
            ),
        )
        try:
            receipt = capabilities.record(session, decision, model)
            session.capability_document = receipt.document_path
            session.events.append(
                AgentEvent(
                    type=EventType.CAPABILITY_SAVED,
                    message="Saved reusable incident capability knowledge.",
                    actor="host",
                    command_id=command_id,
                    data={
                        "path": receipt.document_path,
                        "created": receipt.created,
                        "cycle_number": session.cycle_number,
                        "workflow": "incident",
                    },
                )
            )
        except Exception as exc:
            # 能力文档是附属产物，保存失败只留痕，不改判诊断结果。
            session.messages.append(
                ChatMessage(
                    role=MessageRole.SYSTEM,
                    content=f"Incident completed, but capability storage failed: {exc}",
                )
            )
            session.events.append(
                AgentEvent(
                    type=EventType.CAPABILITY_FAILED,
                    message=f"Incident completed, but capability storage failed: {exc}",
                    actor="host",
                    command_id=command_id,
                    data={
                        "cycle_number": session.cycle_number,
                        "workflow": "incident",
                    },
                )
            )
    session.events.append(
        AgentEvent(
            type=(
                EventType.INPUT_REQUIRED
                if decision.status == IncidentStatus.NEEDS_INPUT
                else EventType.TASK_COMPLETED
                if decision.status == IncidentStatus.COMPLETED
                else EventType.TASK_FAILED
            ),
            message=decision.message,
            actor="host",
            command_id=command_id,
            data={
                "status": decision.status.value,
                "workflow": "incident",
                "cycle_number": session.cycle_number,
                **report_metadata,
            },
        )
    )
