"""实施后的文件与产物核对。中断后的证据采集不能掩盖原始运行异常。"""

from dataclasses import dataclass

from autocoding_agent.core.artifacts.recorder import ArtifactRecorder
from autocoding_agent.model.approval.snapshot import ImplementationReport
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.ports.session_store import SessionStore
from autocoding_agent.services.approval.snapshot import audit_implementation


@dataclass(frozen=True)
class ImplementationAudit:
    sessions: SessionStore
    artifact_recorder: ArtifactRecorder | None

    def record_check(
        self, session: AgentSession, command_id: str, *,
        reported_paths: list[str] | tuple[str, ...] = (), interrupted: bool = False,
        confirmed_paths: list[str] | tuple[str, ...] = (),
        requirement_outcomes: list | tuple = (),
    ) -> None:
        """以授权时的文件指纹核对实际结果，非Git项目也不依赖模型自报。"""
        snapshot = session.approved_execution
        if snapshot is None:
            return
        try:
            session.implementation_report = audit_implementation(
                session, snapshot, command_id,
                reported_paths=reported_paths, interrupted=interrupted,
                confirmed_paths=confirmed_paths,
                requirement_outcomes=requirement_outcomes,
            )
        except Exception:
            # 核对自身失败也不能盖掉原始运行异常或把写入结果当成已知。
            session.implementation_report = ImplementationReport(
                snapshot_id=snapshot.id, command_id=command_id,
                unverified_paths=snapshot.planned_paths, interrupted=interrupted,
                limitations=("宿主未能完成实施核对，继续前需要只读检查。",),
            )
        session.events.append(AgentEvent(
            type=EventType.IMPLEMENTATION_RECONCILED,
            message="宿主已对照本次审批范围核对文件结果；不代表功能验证通过。",
            command_id=command_id,
            data={
                "approval_snapshot": snapshot.model_dump(mode="json"),
                "report": session.implementation_report.model_dump(mode="json"),
            },
        ))
        self.sessions.save(session)

    def capture_after_failure(
        self,
        session: AgentSession,
        command_id: str,
    ) -> None:
        if self.artifact_recorder is None:
            return
        try:
            self.capture_changes(session, command_id)
        except Exception as exc:
            session.events.append(
                AgentEvent(
                    type=EventType.ARTIFACT_FAILED,
                    message=f"Could not capture workspace evidence after Runtime failure: {exc}",
                    actor="host",
                    command_id=command_id,
                    data={"artifact_type": "changes_patch"},
                )
            )

    def capture_changes(
        self,
        session: AgentSession,
        command_id: str,
    ) -> None:
        if self.artifact_recorder is None:
            return
        context, changes = self.artifact_recorder.record_post_implementation(
            session,
            command_id,
        )
        baseline_status = next(
            (item for item in reversed(session.artifacts) if item.type.value == "baseline_status"),
            None,
        )
        baseline_patch = next(
            (item for item in reversed(session.artifacts) if item.type.value == "baseline_patch"),
            None,
        )
        changed = (
            baseline_status is None
            or baseline_patch is None
            or baseline_status.sha256 != context.sha256
            or baseline_patch.sha256 != changes.sha256
        )
        if changed:
            session.events.append(
                AgentEvent(
                    type=EventType.CODE_MODIFIED,
                    message="The host observed workspace changes during the authorized turn.",
                    actor="host",
                    command_id=command_id,
                    data={
                        "context_artifact_id": context.id,
                        "changes_artifact_id": changes.id,
                        "related_paths": changes.related_paths,
                        "baseline_was_dirty": changes.metadata.get("baseline_was_dirty", False),
                        "attribution": changes.metadata.get("attribution"),
                    },
                )
            )
        self.sessions.save(session)
