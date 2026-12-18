"""开发主流程：只读调查、方案审批、实施、验证和任务恢复。"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from autocoding_agent.adapters.capability_store import CapabilityStore
from autocoding_agent.adapters.execution_scheduler import (
    ExecutionScheduler,
    exclusive_task,
    scheduled_turn,
)
from autocoding_agent.config import get_settings
from autocoding_agent.core.artifacts.recorder import ArtifactRecorder
from autocoding_agent.core.audit.recorder import DecisionRecorder
from autocoding_agent.core.command_policy import (
    command_policy_repair_prompt,
    command_policy_wrapup_prompt,
)
from autocoding_agent.core.decision_policy import (
    decision_pause_message,
    decision_repair_prompt,
)
from autocoding_agent.core.handlers import (
    HandlerContext,
    HandlerRegistry,
    ImplementHandler,
    InspectHandler,
    VerifyHandler,
)
from autocoding_agent.core.policies import ExecutionPolicy
from autocoding_agent.core.search_policy import (
    MAX_COMMAND_REPAIR_ROUNDS,
    MAX_REPAIR_ROUNDS_PER_RUN,
    MAX_SEARCH_REPAIR_ROUNDS,
    search_policy_pause_message,
    search_policy_repair_prompt,
)
from autocoding_agent.core.state_machine.machine import AgentStateMachine, StaleTaskVersion
from autocoding_agent.incident_attachments import (
    IncidentAttachmentError,
    message_with_attachments,
    validate_attachments,
)
from autocoding_agent.knowledge_rag.models import KnowledgeDomain
from autocoding_agent.knowledge_rag.ports import KnowledgeRetriever
from autocoding_agent.model.approval.proposal import ApprovalScope
from autocoding_agent.model.audit.decision import ChangeExplanation
from autocoding_agent.model.common import utc_now
from autocoding_agent.model.conversation.message import (
    ChatMessage,
    MessageAttachment,
    MessageRole,
)
from autocoding_agent.model.development.decision import AgentDecision, AgentStatus
from autocoding_agent.model.development.outcome import AgentOutcome
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import (
    RESULT_LABELS,
    ResultKind,
)
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.runtime.activity import RunStatus, RuntimeRunRecord
from autocoding_agent.model.runtime.turn import AgentMode
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressEvent, ProgressPhase, ProgressWorkflow
from autocoding_agent.model.task.recovery import RecoveryAction
from autocoding_agent.model.task.state import AgentCommand, AgentCommandType, TaskState
from autocoding_agent.ports.database import DatabaseReader, QueryStageError
from autocoding_agent.ports.hermes_skills import HermesSkillService
from autocoding_agent.ports.runtime import (
    AgentRuntime,
    RuntimeInterruptedError,
    RuntimePolicyBlockedError,
)
from autocoding_agent.ports.session_store import SessionStore
from autocoding_agent.services.approval.completeness import incremental_proposal
from autocoding_agent.services.approval.review import (
    record_approval_gaps,
    validate_pending_approval,
)
from autocoding_agent.services.approval.snapshot import (
    approval_changes,
    approval_file_changes,
    continuation_file_changes,
    report_text,
    snapshot_approval,
)
from autocoding_agent.services.database.db_tool_audit import ingest_db_tool_audit
from autocoding_agent.services.database.db_tool_rules import (
    implementation_tool_rules,
    investigation_tool_rules,
)
from autocoding_agent.services.database.db_toolkit import database_toolkit
from autocoding_agent.services.database.task_access import TaskDatabaseAccess
from autocoding_agent.services.development.decisions import (
    PolicyViolation,
    assess_decision,
    close_query_budget,
    normalize_decision,
    validate_decision,
    validate_remediation_proposal,
)
from autocoding_agent.services.development.execution_recovery import (
    continuation_instruction,
    reconciliation_instruction,
    writable_changes,
)
from autocoding_agent.services.development.implementation_audit import ImplementationAudit
from autocoding_agent.services.development.progress import evidence_progress
from autocoding_agent.services.development.prompting import (
    build_phase_prompt,
    clarification_reply,
)
from autocoding_agent.services.development.queries import DevelopmentQueries
from autocoding_agent.services.development.requirement_review import (
    evaluate_requirement_review,
    requirement_context,
)
from autocoding_agent.services.investigation.assessment import (
    assessment_progress_text,
    requirement_confirmation_needed,
    requirement_confirmation_text,
)
from autocoding_agent.services.investigation.attachments import (
    image_dirs,
)
from autocoding_agent.services.investigation.attachments import (
    image_paths as session_image_paths,
)
from autocoding_agent.services.investigation.clarification import (
    Classification,
    GapKind,
    classify_questions,
    technical_gap_repair_prompt,
)
from autocoding_agent.services.investigation.entry_verification import (
    accept_entry,
    entry_repair_prompt,
    entry_verification_gaps,
)
from autocoding_agent.services.investigation.path_resolution import validate_user_source_paths
from autocoding_agent.services.investigation.project_paths import session_roots
from autocoding_agent.services.investigation.project_scope import (
    ProjectScope,
    scope_mounts,
    scope_prompt,
    update_preferred_projects,
    write_scope_mounts,
)
from autocoding_agent.services.investigation.vision import (
    VisionInvestigation,
    reasoning_history,
    verified_images,
)
from autocoding_agent.services.knowledge.hermes_consultation import (
    HermesConsultationCoordinator,
)
from autocoding_agent.services.knowledge.retrieval import retrieve_knowledge_context
from autocoding_agent.services.model_runtime.lifecycle import RuntimeLifecycle, merge_usage
from autocoding_agent.services.task.command_receipts import (
    command_already_completed,
    complete_command,
)
from autocoding_agent.services.task.progress import ProgressSink, emit_progress
from autocoding_agent.services.task.recovery_context import (
    RECOVERY_CHOICES,
    recovery_context,
    unread_materials,
)
from autocoding_agent.services.task.recovery_policy import (
    RecoveryDecisionAction,
)
from autocoding_agent.services.task.recovery_policy import (
    evaluate as evaluate_recovery,
)
from autocoding_agent.services.task.stop_control import StopControl
from autocoding_agent.skills import SkillRegistry

logger = logging.getLogger("autocoding_agent.core.engine")


def _safe_ingest_audit(session, audit_path: Path, command_id: str) -> None:
    """回填后清理审计文件；回填失败时保留文件，避免丢掉已经执行的查询证据。"""

    try:
        ingest_db_tool_audit(session, audit_path, command_id)
    except Exception:
        logger.exception(
            "db_tool_audit_ingest_failed session_id=%s command_id=%s",
            getattr(session, "id", ""),
            command_id,
        )
        return
    try:
        audit_path.unlink(missing_ok=True)
    except OSError:
        logger.warning(
            "db_tool_audit_cleanup_failed session_id=%s path=%s",
            getattr(session, "id", ""),
            audit_path.name,
        )


class AgentEngine:
    """编排一段可审计的软件开发对话。

    主流程：
    1. 根据 inspect、implement 或 verify 模式进入对应状态；
    2. 准备项目知识，并在实施前按需保存代码基线；
    3. 在可持久化的 Runtime Run 中执行当前状态 Handler；
    4. 校验并记录模型的结构化决策；
    5. 按模型请求调用受限的 Hermes 或只读 SQL 等宿主能力；
    6. 等待用户补充/审批、进入下一次模型调用，或者持久化完成结果。

    Runtime 记账和知识检索由共享组件处理；本类只保留审批、修改和恢复等开发领域决策。
    """

    def __init__(
        self,
        runtime: AgentRuntime,
        sessions: SessionStore,
        capabilities: CapabilityStore,
        skills: SkillRegistry,
        policy: ExecutionPolicy,
        model: str,
        state_machine: AgentStateMachine | None = None,
        handlers: HandlerRegistry | None = None,
        decision_recorder: DecisionRecorder | None = None,
        artifact_recorder: ArtifactRecorder | None = None,
        database: DatabaseReader | None = None,
        database_reference: str | None = None,
        max_query_rounds: int = 3,
        max_query_repair_rounds: int = 1,
        max_live_db_queries: int = 20,
        max_replan_rounds: int = 2,
        owner_id: str | None = None,
        knowledge_retriever: KnowledgeRetriever | None = None,
        hermes_skills: HermesSkillService | None = None,
        max_hermes_skill_rounds: int = 1,
        source_incident_current: Callable[[AgentSession], bool] | None = None,
        *,
        database_access: TaskDatabaseAccess | None = None,
        vision_model: str = "",
        scheduler: ExecutionScheduler | None = None,
        stop_control: StopControl | None = None,
    ) -> None:
        if max_query_rounds < 1 or max_query_rounds > 5:
            raise ValueError("max_query_rounds must be between 1 and 5")
        if max_query_repair_rounds < 0 or max_query_repair_rounds > 3:
            raise ValueError("max_query_repair_rounds must be between 0 and 3")
        if max_live_db_queries < 1 or max_live_db_queries > 100:
            raise ValueError("max_live_db_queries must be between 1 and 100")
        if max_replan_rounds < 1 or max_replan_rounds > 10:
            raise ValueError("max_replan_rounds must be between 1 and 10")
        if max_hermes_skill_rounds < 1 or max_hermes_skill_rounds > 2:
            raise ValueError("max_hermes_skill_rounds must be between 1 and 2")
        self.runtime = runtime
        self.sessions = sessions
        self.capabilities = capabilities
        self.skills = skills
        self.policy = policy
        self.model = model
        self.vision_model = vision_model.strip()
        self.state_machine = state_machine or AgentStateMachine()
        self.handlers = handlers or HandlerRegistry(
            [
                InspectHandler(runtime, policy),
                ImplementHandler(runtime, policy),
                VerifyHandler(runtime, policy),
            ]
        )
        self.decision_recorder = decision_recorder or DecisionRecorder()
        self.artifact_recorder = artifact_recorder
        self.database = database
        self.database_reference = database_reference
        self.database_access = (database_access if database_access is not None
                                else TaskDatabaseAccess(None, database, database_reference))
        self.scheduler = scheduler
        # 兼容直接用旧 SQLite 仓储构造引擎的调用者；应用工厂显式注入停止标记存储。
        self.stop_control = stop_control if stop_control is not None else getattr(
            sessions, "database", None,
        )
        self.max_query_rounds = max_query_rounds
        self.max_query_repair_rounds = max_query_repair_rounds
        self.max_live_db_queries = max_live_db_queries
        self.max_replan_rounds = max_replan_rounds
        self.owner_id = owner_id or str(uuid4())
        self.runtime_lifecycle = RuntimeLifecycle(
            workflow=ProgressWorkflow.DEVELOPMENT,
            owner_id=self.owner_id,
            save=self.sessions.save,
            error_factory=PolicyViolation,
            record_test_commands=True,
            stop_requested=self._stop_requested,
        )
        self.knowledge_retriever = knowledge_retriever
        self.hermes = HermesConsultationCoordinator(hermes_skills, artifact_recorder)
        self.max_hermes_skill_rounds = max_hermes_skill_rounds
        self.source_incident_current = source_incident_current

    @exclusive_task
    def start(
        self,
        workspace: str | Path,
        message: str,
        project: str | None = None,
        *,
        source_incident: IncidentSession | None = None,
        source_incident_key: str | None = None,
        source_incident_revision: int | None = None,
        source_solution_number: int | None = None,
        source_entry: InvestigationEntry | None = None,
        session_id: str | None = None,
        progress_sink: ProgressSink | None = None,
        attachments: list[MessageAttachment] | None = None,
        area_id: str | None = None,
        preferred_project_ids: list[str] | None = None,
        candidate_project_ids: list[str] | None = None,
        project_roots: dict[str, str] | None = None,
        authorized_roots: list[str] | None = None,
        touched_project_ids: list[str] | None = None,
        expanded_project_ids: list[str] | None = None,
        approved_write_project_ids: list[str] | None = None,
        project_labels: dict[str, dict[str, str | None]] | None = None,
    ) -> AgentOutcome:
        canonical = Path(workspace).expanduser().resolve(strict=True)
        if not canonical.is_dir():
            raise ValueError(f"Workspace is not a directory: {canonical}")
        roots = [
            str(Path(item).expanduser().resolve())
            for item in (authorized_roots or [canonical])
        ]
        if area_id and str(canonical) not in roots:
            raise ValueError("区域开发任务的工作目录必须包含在授权根中。")
        if not source_incident_key:
            validate_user_source_paths(roots, message)
        if not message.strip():
            raise ValueError("Task message cannot be empty.")
        attachments = validate_attachments(attachments or [])
        session = AgentSession(
            reasoning_model=self.model,
            vision_model=self.vision_model,
            id=session_id or str(uuid4()),
            workspace=str(canonical),
            goal=message.strip(),
            project=project.strip() if project and project.strip() else None,
            area_id=area_id.strip() if area_id and area_id.strip() else None,
            candidate_project_ids=list(dict.fromkeys(candidate_project_ids or [])),
            preferred_project_ids=list(dict.fromkeys(preferred_project_ids or [])),
            project_roots={
                str(pid): str(Path(root).expanduser().resolve())
                for pid, root in (project_roots or {}).items() if pid and root
            },
            authorized_roots=roots,
            touched_project_ids=list(dict.fromkeys(touched_project_ids or [])),
            expanded_project_ids=list(dict.fromkeys(expanded_project_ids or [])),
            approved_write_project_ids=list(dict.fromkeys(approved_write_project_ids or [])),
            project_labels=dict(project_labels or {}),
            database_reference=self.database_reference,
            cycle_objective=message.strip(),
            source_incident_key=source_incident_key,
            source_incident_revision=source_incident_revision,
            source_solution_number=source_solution_number,
            investigation_entry=(source_entry.model_copy(deep=True, update={
                "state": "candidate", "evidence": [],
                "reason": "来自诊断交接的入口，修改审批前需重新核对当前源码和数据。",
            }) if source_entry else None),
        )
        session.events.append(
            AgentEvent(
                type=EventType.TASK_CREATED,
                message="Created software-development task.",
                actor="user",
                command_id=(
                    command := AgentCommand(
                        task_id=session.id,
                        type=AgentCommandType.CREATE_TASK,
                        expected_version=session.version,
                    )
                ).id,
                data={
                    "state": session.task_state.value,
                    "version": session.version,
                    "owner_id": self.runtime_lifecycle.owner_id,
                    "owner_pid": os.getpid(),
                },
            )
        )
        self.database_access.bind(session)
        if source_incident is not None:
            self.database_access.validate_handoff(source_incident, session)
            if session.vision_model:
                # 只继承本次诊断可追溯的图证，保留原始读取事件编号，不能伪造开发 Read。
                proofs = verified_images(source_incident)
                session.image_evidence = [
                    e.model_copy(deep=True, update={"cycle_number": session.cycle_number})
                    for e in proofs
                ]
                if proofs:
                    session.events[0].data["incident_image_refs"] = {
                        e.read_event_id: e.sha256 for e in proofs
                    }
        self.sessions.create(session)
        return self._run_command(
            session, message.strip(), AgentMode.INSPECT, command, progress_sink, attachments
        )

    @exclusive_task
    def send(
        self,
        session_id: str,
        message: str,
        command_id: str | None = None,
        *,
        progress_sink: ProgressSink | None = None,
        attachments: list[MessageAttachment] | None = None,
    ) -> AgentOutcome:
        session = self.sessions.load(session_id)
        if command_already_completed(session, command_id):
            return self._to_outcome(session)
        if not message.strip():
            raise ValueError("Message cannot be empty.")
        if session.task_state == TaskState.CANCELLED:
            raise ValueError("This task was cancelled and cannot be reopened.")
        validate_user_source_paths(session_roots(session), message)
        attachments = validate_attachments(attachments or [])
        if session.awaiting_requirement_confirmation:
            # 用户回复“继续”或直接指出要修改的需求点都视为已走过一次需求确认。
            session.requirements_confirmed = True
            session.awaiting_requirement_confirmation = False
        # 等待审批时收到普通回复，表示用户正在修改原要求，而不是默认批准。
        session.pending_approval = None
        command = AgentCommand(
            id=command_id or str(uuid4()),
            task_id=session.id,
            type=AgentCommandType.SUBMIT_USER_INPUT,
            expected_version=session.version,
        )
        if session.task_state == TaskState.COMPLETED:
            self._reopen_completed_cycle(session, message.strip(), command)
        return self._run_command(
            session, message.strip(), AgentMode.INSPECT, command, progress_sink, attachments
        )

    @exclusive_task
    def update_project_scope(
        self,
        session_id: str,
        preferred_project_ids: list[str],
    ) -> AgentOutcome:
        """对话中调整区域优先项目；不改主项目、区域根目录或已批准写范围。"""
        session = self.sessions.load(session_id)
        if any(run.status == RunStatus.STARTED for run in session.runs):
            raise ValueError("任务正在执行，结束后再调整项目选择。")
        changed = update_preferred_projects(session, preferred_project_ids)
        if not changed:
            return self._to_outcome(session)
        if session.pending_approval is not None or session.pending_approval_snapshot is not None:
            session.pending_approval = None
            session.pending_approval_snapshot = None
            message = (
                "项目范围已调整，原待审方案已失效；本次未执行修改或验证。"
                "点击继续任务，ACE 将按新范围只读核对并重新生成方案。"
            )
            session.last_decision = AgentDecision(
                status=AgentStatus.FAILED, message=message,
            )
            session.status = session.last_decision.status
            session.messages.append(
                ChatMessage(role=MessageRole.ASSISTANT, content=message)
            )
            if session.task_state in {
                TaskState.WAITING_MODIFY_APPROVAL, TaskState.WAITING_VERIFY_APPROVAL,
            }:
                self.state_machine.transition(
                    session,
                    TaskState.PAUSED,
                    reason=message,
                    actor="user",
                    expected_version=session.version,
                )
        session.updated_at = utc_now()
        self.sessions.save(session)
        return self._to_outcome(session)

    @staticmethod
    def _reopen_completed_cycle(
        session: AgentSession,
        message: str,
        command: AgentCommand,
    ) -> None:
        previous_cycle = session.cycle_number
        previous_analysis = (session.task_analysis.model_dump(mode="json")
                             if session.task_analysis else None)
        session.task_analysis = None
        session.implementation_report = None
        session.requirements_confirmed = False
        session.awaiting_requirement_confirmation = False
        session.cycle_number += 1
        session.cycle_objective = message
        session.cycle_query_observation_start = len(session.query_observations)
        session.cycle_hermes_observation_start = len(session.hermes_skill_observations)
        session.query_rounds = 0
        session.replan_rounds = 0
        session.budget_extensions = {}
        session.status = None
        session.last_decision = None
        session.pending_approval = None
        session.capability_document = None
        session.events.append(
            AgentEvent(
                type=EventType.TASK_REOPENED,
                message="Reopened the completed conversation for a new work cycle.",
                actor=command.actor,
                command_id=command.id,
                data={
                    "previous_analysis": previous_analysis,
                    "from_cycle": previous_cycle,
                    "to_cycle": session.cycle_number,
                },
            )
        )

    @exclusive_task
    def approve(
        self,
        session_id: str,
        command_id: str | None = None,
        *,
        progress_sink: ProgressSink | None = None,
        expected_version: int | None = None,
    ) -> AgentOutcome:
        session = self.sessions.load(session_id)
        if command_already_completed(session, command_id):
            return self._to_outcome(session)
        if expected_version is not None and session.version != expected_version:
            raise StaleTaskVersion("方案已更新，请刷新并审阅当前方案后再批准。")
        if not self._remediation_source_current(session):
            raise ValueError("诊断依据已更新，原审批失效；请从最新诊断重新进入异常处理。")
        approval = session.pending_approval
        if approval is None:
            raise ValueError("This session has no pending approval request.")
        entry_issues = validate_pending_approval(session, approval)
        command = AgentCommand(
            id=command_id or str(uuid4()),
            task_id=session.id,
            type=AgentCommandType.GRANT_APPROVAL,
            expected_version=session.version,
        )
        differences = entry_issues + approval_changes(
            session, approval, session.pending_approval_snapshot,
        )
        if differences:
            session.pending_approval = None
            session.pending_approval_snapshot = None
            return self._pause_at_boundary(session, command, message=(
                "审批依据已失效，本次未执行修改或验证。\n"
                + "\n".join(f"- {item}" for item in differences)
                + "\n点击继续任务，ACE 将只读核对并重新生成待审方案，无需重复输入原需求。"
            ))
        session.approved_execution = session.pending_approval_snapshot
        session.pending_approval_snapshot = None
        session.pending_approval = None
        if session.area_id:
            workspace = str(Path(session.workspace).resolve())
            primary = next(
                (project_id for project_id, root in session.project_roots.items()
                 if str(Path(root).resolve()) == workspace),
                None,
            )
            if primary is None:
                raise ValueError("区域开发缺少可写主项目，无法开放写入。")
            planned = list(session.approved_execution.planned_projects)
            unknown = [item for item in planned if item not in session.project_roots]
            if unknown:
                raise ValueError("审批包含未授权的项目，请重新生成方案。")
            if planned or not session.approved_write_project_ids:
                # 每次修改审批都按当前方案重算写范围；验证审批保留实施阶段范围。
                writable = list(dict.fromkeys([primary, *planned]))
                session.approved_write_project_ids = writable
                session.events.append(AgentEvent(
                    type=EventType.PROJECT_ATTRIBUTED,
                    actor="user",
                    command_id=command.id,
                    message="审批确认可写项目；未列入方案的项目保持只读。",
                    data={"action": "write_scope_approved", "project_ids": writable},
                ))
        mode = AgentMode.IMPLEMENT if approval.scope == ApprovalScope.MODIFY else AgentMode.VERIFY
        # 写/验证阶段复用 inspect 的运行时会话，模型无需重新 Read 已核对过的文件；
        # 审批 JSON 与当前任务理解已包含目标和约束。历史截图仍按路径挂载，
        # 模型需要某个视觉细节时自行 Read 原图。
        prior_images = () if session.vision_model else session_image_paths(session)
        image_note = ""
        if prior_images:
            image_note = (
                "\nPrior screenshots may still be relevant. Re-read them with Read only if a "
                "visual detail affects the change:\n"
                + "\n".join(f"- {path}" for path in prior_images)
            )
        multi_project = len(session.approved_execution.planned_projects) > 1
        message = (
            f"The user approved the requested {approval.scope.value} scope for this task. "
            "Continue from the reviewed proposal and the current repository state. Execute only "
            "the exact proposal and actions the user reviewed. If additional files or "
            "incompatible API/method changes are needed, stop and propose them for review. "
            "Do not execute data repair SQL.\n"
            + (
                "This approval spans several projects. Verify each changed project's build or "
                "tests separately and report results per project; a project without evidence "
                "remains unverified.\n" if multi_project else ""
            )
            + approval.model_dump_json(exclude_none=True)
            + "\n\n"
            + requirement_context(session.approved_execution)
            + image_note
        )
        return self._run_command(session, message, mode, command, progress_sink)

    @exclusive_task
    def reject(
        self,
        session_id: str,
        reason: str = "",
        command_id: str | None = None,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        session = self.sessions.load(session_id)
        if command_already_completed(session, command_id):
            return self._to_outcome(session)
        approval = session.pending_approval
        if approval is None:
            raise ValueError("This session has no pending approval request.")
        expected_state = (
            TaskState.WAITING_MODIFY_APPROVAL
            if approval.scope == ApprovalScope.MODIFY
            else TaskState.WAITING_VERIFY_APPROVAL
        )
        if session.task_state != expected_state:
            raise ValueError(
                f"The saved approval does not match task state {session.task_state.value}."
            )
        command = AgentCommand(
            id=command_id or str(uuid4()),
            task_id=session.id,
            type=AgentCommandType.REJECT_APPROVAL,
            expected_version=session.version,
        )
        session.pending_approval = None
        detail = f" Reason: {reason.strip()}" if reason.strip() else ""
        message = (
            f"The user declined the requested {approval.scope.value} scope.{detail} "
            "Continue without that permission and provide the best truthful alternative."
        )
        return self._run_command(session, message, AgentMode.INSPECT, command, progress_sink)

    def _remediation_source_current(self, session: AgentSession) -> bool:
        """在审批与执行边界核对诊断快照；已发生的副作用留给恢复流程核对。"""
        if session.source_incident_revision is None:
            return True  # 历史任务没有快照版本，保留原恢复/审批机制。
        current = self.source_incident_current
        if current is not None and current(session):
            return True
        session.pending_approval = None
        session.pending_approval_snapshot = None
        session.approved_execution = None
        session.messages.append(ChatMessage(
            role=MessageRole.SYSTEM,
            content="诊断依据已变更，原方案及审批已失效；保留已执行记录，不自动回滚。",
        ))
        self.sessions.save(session)
        return False

    def _activity_sink(self, session, run, command_id, mode, image_paths,
                       progress_sink, writable_paths):
        def sink(activity):
            self.runtime_lifecycle.record_activity(
                session,
                run,
                activity,
                command_id=command_id,
                mode=mode.value,
                attachment_paths=image_paths,
                progress_sink=progress_sink,
                writable_paths=writable_paths,
            )
        return sink

    def _emit_auto_recovery(
        self,
        session: AgentSession,
        command_id: str,
        run_id: str,
        *,
        action: str,
        kind: str,
        reason: str,
        extra: dict[str, object] | None = None,
        progress_sink: ProgressSink | None = None,
    ) -> None:
        """记录自动恢复决策，便于界面展示过程详情且不把可恢复问题当失败。"""

        action_labels = {
            "auto_correct": "正在纠正工具使用方式",
            "reconcile": "正在只读核对已执行内容",
            "continue_approved": "正在原审批范围内继续剩余修改",
        }
        session.events.append(AgentEvent(
            type=EventType.AUTO_RECOVERY_STARTED,
            message=f"ACE selected automatic recovery: {action}.",
            actor="host",
            command_id=command_id,
            correlation_id=run_id,
            data={
                "action": action,
                "kind": kind,
                "reason": reason,
                **(extra or {}),
            },
        ))
        session.messages.append(ChatMessage(
            role=MessageRole.SYSTEM,
            content=f"ACE 自动恢复：{action_labels.get(action, action)}。{reason}",
        ))
        progress_event = ProgressEvent.for_phase(
            ProgressWorkflow.DEVELOPMENT,
            ProgressPhase.RECOVERING,
            task_id=session.id,
            detail=reason,
        )
        progress_event.label = {
            "auto_correct": "正在调整调查方式",
            "reconcile": "正在核对修改结果",
            "continue_approved": "正在继续剩余修改",
        }.get(action, "正在自动恢复")
        emit_progress(progress_sink, progress_event)
        session.updated_at = utc_now()
        self.sessions.save(session)

    def _pause_at_boundary(
        self, session: AgentSession, command: AgentCommand, *, message: str | None = None,
    ) -> AgentOutcome:
        budget_pause = message is not None
        message = message or ("任务已暂停，已保存对话与执行记录。"
                   "继续时先核对当前状态，不重复执行已确认完成的操作。")
        session.last_decision = AgentDecision(status=AgentStatus.FAILED, message=message)
        session.status = session.last_decision.status
        session.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=message))
        self.state_machine.transition(
            session, TaskState.PAUSED, reason=message, actor="host" if budget_pause else "user",
            command_id=command.id, expected_version=session.version,
        )
        complete_command(session, command)
        self.sessions.save(session)
        return self._to_outcome(session)

    def request_stop(self, session_id: str) -> None:
        """停止请求只写控制记录，工作线程负责保存最终暂停状态。"""
        session = self.sessions.load(session_id)
        if self.state_machine.is_terminal(session.task_state):
            return
        if self.stop_control is None:
            raise ValueError("当前存储不支持持久化停止请求。")
        self.stop_control.request_stop(session_id)

    def _stop_requested(self, session_id: str) -> bool:
        return self.stop_control is not None and self.stop_control.stop_requested(session_id)

    @exclusive_task
    def resume(
        self,
        session_id: str,
        action: RecoveryAction | str = RecoveryAction.READ_ONLY_INSPECT,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        selected = RecoveryAction(action)
        if selected == RecoveryAction.CANCEL:
            return self.cancel(session_id, progress_sink=progress_sink)
        session = self.sessions.load(session_id)
        if session.task_state not in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}:
            raise ValueError(f"Task state {session.task_state.value} does not require recovery.")
        if self.stop_control is not None:
            self.stop_control.clear_stop(session_id)
        if selected == RecoveryAction.REPLAN:
            command = AgentCommand(
                task_id=session.id,
                type=AgentCommandType.RESUME_TASK,
                expected_version=session.version,
            )
            self.state_machine.transition(
                session,
                TaskState.REPLANNING,
                reason="The user chose to discard the interrupted plan and investigate again.",
                actor=command.actor,
                command_id=command.id,
                expected_version=command.expected_version,
            )
            self.sessions.save(session)
        label, instruction = RECOVERY_CHOICES["development", selected]
        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.DEVELOPMENT,
                ProgressPhase.RECOVERING,
                task_id=session_id,
            ),
        )
        # 使用恢复入口读取的版本，不能重新 load 后把重复点击变成新一轮对话。
        session.pending_approval = None
        command = AgentCommand(
            task_id=session.id, type=AgentCommandType.RESUME_TASK,
            expected_version=session.version,
            payload={"recovery_instruction": instruction},
        )
        return self._run_command(session, label, AgentMode.INSPECT, command, progress_sink)

    @exclusive_task
    def pause(self, session_id: str) -> AgentOutcome:
        session = self.sessions.load(session_id)
        if self.state_machine.is_terminal(session.task_state):
            raise ValueError("A terminal task cannot be paused.")
        if any(run.status == RunStatus.STARTED for run in session.runs):
            raise ValueError("An active Runtime run must finish or be interrupted before pause.")
        command = AgentCommand(
            task_id=session.id,
            type=AgentCommandType.PAUSE_TASK,
            expected_version=session.version,
        )
        self.state_machine.transition(
            session,
            TaskState.PAUSED,
            reason="The user paused the task at a durable boundary.",
            actor=command.actor,
            command_id=command.id,
            expected_version=command.expected_version,
        )
        session.updated_at = utc_now()
        complete_command(session, command)
        self.sessions.save(session)
        return self._to_outcome(session)

    @exclusive_task
    def cancel(
        self,
        session_id: str,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        session = self.sessions.load(session_id)
        if self.state_machine.is_terminal(session.task_state):
            raise ValueError("The task is already complete or cancelled.")
        if any(run.status == RunStatus.STARTED for run in session.runs):
            raise ValueError("An active Runtime run must finish or be interrupted before cancel.")
        command = AgentCommand(
            task_id=session.id,
            type=AgentCommandType.CANCEL_TASK,
            expected_version=session.version,
        )
        decision = AgentDecision(
            status=AgentStatus.FAILED,
            message="The task was cancelled by the user.",
            reason="The user explicitly chose not to continue this task.",
        )
        session.status = decision.status
        session.last_decision = decision
        session.pending_approval = None
        session.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=decision.message))
        self.decision_recorder.record(
            session,
            decision,
            model=session.reasoning_model or self.model,
            runtime_session_id=session.runtime_session_id,
            command_id=command.id,
            actor="user",
        )
        self.state_machine.transition(
            session,
            TaskState.CANCELLED,
            reason=decision.reason,
            actor=command.actor,
            command_id=command.id,
            expected_version=command.expected_version,
        )
        session.updated_at = utc_now()
        complete_command(session, command)
        self.sessions.save(session)
        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.DEVELOPMENT,
                ProgressPhase.FAILED,
                task_id=session.id,
                active=False,
            ),
        )
        return self._to_outcome(session)

    def get_session(self, session_id: str) -> AgentSession:
        return self.sessions.load(session_id)

    def list_sessions(self) -> list[AgentSession]:
        return self.sessions.list()

    def outcome(self, session_id: str) -> AgentOutcome:
        return self._to_outcome(self.sessions.load(session_id))

    def explain_change(self, session_id: str, path: str) -> ChangeExplanation:
        return self.decision_recorder.explain_change(self.sessions.load(session_id), path)

    @scheduled_turn
    def _run_command(
        self,
        session: AgentSession,
        user_message: str,
        mode: AgentMode,
        command: AgentCommand,
        progress_sink: ProgressSink | None = None,
        attachments: list[MessageAttachment] | None = None,
    ) -> AgentOutcome:
        """执行一个具备幂等语义的用户命令，并持久化最终命令回执。"""

        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.DEVELOPMENT,
                ProgressPhase.PREPARING_CONTEXT,
                task_id=session.id,
            ),
        )
        try:
            self._execute(session, user_message, mode, command, progress_sink, attachments)
        except Exception:
            emit_progress(
                progress_sink,
                ProgressEvent.for_phase(
                    ProgressWorkflow.DEVELOPMENT,
                    ProgressPhase.FAILED,
                    task_id=session.id,
                    active=False,
                ),
            )
            raise
        complete_command(session, command)
        self.sessions.save(session)
        self._emit_outcome_progress(session, progress_sink)
        return self._to_outcome(session)

    def _retrieve_knowledge(
        self,
        session: AgentSession,
        query: str,
        mode: AgentMode,
        command_id: str,
        progress_sink: ProgressSink | None = None,
    ) -> str:
        if mode != AgentMode.INSPECT or self.knowledge_retriever is None:
            return ""
        return retrieve_knowledge_context(
            self.knowledge_retriever,
            session,
            query,
            domain=KnowledgeDomain.DEVELOPMENT,
            workflow=ProgressWorkflow.DEVELOPMENT,
            command_id=command_id,
            progress_sink=progress_sink,
        )

    def _execute(
        self,
        session: AgentSession,
        user_message: str,
        mode: AgentMode,
        command: AgentCommand,
        progress_sink: ProgressSink | None = None,
        attachments: list[MessageAttachment] | None = None,
    ) -> AgentOutcome:
        """推进一次开发对话，直到得到可持久化、可向用户展示的结果。"""

        if mode == AgentMode.INSPECT:
            # 普通回复、拒绝和恢复都撤销执行授权；历史快照仍在Artifact和事件中。
            session.pending_approval_snapshot = None
            session.approved_execution = None

        # 第 1 步：先进入本轮已授权的模式，再允许 Runtime 或宿主执行任何操作。
        self._enter_mode_state(session, mode, command)
        if not any(event.command_id == command.id and event.data.get("scheduled")
                   for event in session.events[-4:]):
            session.messages.append(ChatMessage(
                role=MessageRole.USER, content=user_message, attachments=attachments or [],
            ))
            session.events.append(
                AgentEvent(
                    type=EventType.TURN_STARTED,
                    message=f"Started {mode.value} turn.",
                    data={"mode": mode.value, "owner_id": self.runtime_lifecycle.owner_id,
                          "owner_pid": os.getpid()},
                )
            )
        session.updated_at = utc_now()
        self.sessions.save(session)

        # 第 2 步：实施轮次必须先保存修改前证据，之后才允许启动写操作。
        if mode == AgentMode.IMPLEMENT and self.artifact_recorder is not None:
            try:
                self.artifact_recorder.record_baseline(session, command.id)
                self.sessions.save(session)
            except Exception as exc:
                return self._fail(
                    session,
                    "The host could not capture a pre-implementation baseline, so the "
                    f"authorized write turn was not started: {exc}",
                    command.id,
                )

        # 第 3 步：在主循环外准备有界的项目知识、能力文档和 RAG 上下文。
        # 能力目录位于目标工作区之外，只在没有写入/命令工具的只读轮次中挂载；
        # 后续恢复轮次仍可使用之前已经读取到的上下文。
        readable_capability_dir = (
            str(self.capabilities.prepare(session.workspace, session.project))
            if mode == AgentMode.INSPECT else None
        )
        attachments = attachments or []
        if command.type == AgentCommandType.RESUME_TASK:
            user_message = command.payload["recovery_instruction"] + recovery_context(session)
            if session.vision_model:
                unread, attachments = unread_materials(session, attachments)
                if unread:
                    user_message += "\n已保存、待调查的用户材料：\n" + unread
        runtime_message = user_message
        if command.type == AgentCommandType.SUBMIT_USER_INPUT:
            runtime_message = clarification_reply(session, user_message)
        vision = VisionInvestigation(
            session, self.runtime, self.runtime_lifecycle, command.id, progress_sink,
        )
        images = [item for item in attachments if item.kind == "image"]
        if session.vision_model:
            attachments = [item for item in attachments if item.kind != "image"]
        try:
            vision.prepare(images)
            pending_message = message_with_attachments(runtime_message, attachments)
            pending_message += vision.brief(images, allow_review=mode == AgentMode.INSPECT)
        except RuntimeInterruptedError:
            return self._pause_at_boundary(session, command)
        except RuntimePolicyBlockedError as exc:
            return self._pause_at_boundary(session, command, message=str(exc))
        except IncidentAttachmentError as exc:
            return self._fail(session, str(exc), command.id)
        if (session.area_id and mode != AgentMode.INSPECT
                and not session.approved_write_project_ids):
            raise ValueError("区域开发写入需要阶段 9 的多项目审批范围；当前只能只读预览。")
        attachment_dirs = tuple(dict.fromkeys(str(Path(item.path).parent) for item in attachments))
        if not session.vision_model and mode in {AgentMode.IMPLEMENT, AgentMode.VERIFY}:
            attachment_dirs = tuple(dict.fromkeys(
                (*attachment_dirs, *image_dirs(session)),
            ))[:5]
        scope = ProjectScope.from_session(session)
        if mode == AgentMode.INSPECT:
            additional_scope, root_projects, mounted_roots = scope_mounts(
                session, scope, list(attachment_dirs), [],
            )
        else:
            additional_scope, root_projects, mounted_roots = write_scope_mounts(
                session, scope, session.approved_write_project_ids, list(attachment_dirs),
            )
        additional_dirs = tuple(additional_scope)
        image_paths = tuple(item.path for item in attachments if item.kind == "image")
        knowledge_context = self._retrieve_knowledge(
            session,
            user_message,
            mode,
            command.id,
            progress_sink,
        )
        implementation_audit = ImplementationAudit(self.sessions, self.artifact_recorder)
        queries = DevelopmentQueries(
            database_access=self.database_access, sessions=self.sessions,
            state_machine=self.state_machine, stop_requested=self._stop_requested,
            max_query_rounds=self.max_query_rounds,
            max_query_repair_rounds=self.max_query_repair_rounds,
        )
        # 每条命令各自拥有独立的 SQL 纠错额度，不因上一次命令耗尽而永久失效。
        session.query_repair_rounds = 0
        # 模型调用预算只在证据确有新增时延长；重复读取同一内容不算进展。
        runtime_settings = getattr(self.runtime, "settings", None) or get_settings()
        previous_evidence_progress = evidence_progress(session)
        hermes_skill_rounds = 0
        repair_rounds: dict[str, int] = {}
        command_repair_rounds = 0
        bash_disabled = False
        entry_repair_used = False
        entry_repair_rounds = 0
        entry_repair_progress: frozenset[tuple[str, str]] = frozenset()
        technical_clarification_rounds = 0
        approval_repair_rounds = 0
        budget_closure_requested = False
        repair_progress_state = evidence_progress(session)
        recovery_rounds = 0
        read_only_recovery = False
        max_implement_recovery_rounds = 3

        # 第 4 步：每次循环只对应一次可审计的 Runtime 调用。宿主服务可以返回证据并触发
        # 下一次模型调用，但每次调用边界都会单独记录，不会被隐藏。
        while True:
            if not self._remediation_source_current(session):
                return self._pause_at_boundary(session, command)
            if mode in {AgentMode.IMPLEMENT, AgentMode.VERIFY} and session.approved_execution:
                if mode == AgentMode.IMPLEMENT and recovery_rounds:
                    differences = continuation_file_changes(
                        session, session.approved_execution, session.implementation_report,
                    )
                else:
                    differences = approval_file_changes(session, session.approved_execution)
                if differences:
                    session.approved_execution = None
                    return self._pause_at_boundary(session, command, message=(
                        "执行前文件依据发生变化，尚未启动本轮操作。\n"
                        + "\n".join(f"- {item}" for item in differences)
                        + "\n请点击继续任务，先只读核对并重新审阅方案。"
                    ))
            existing_runtime_session_id = session.runtime_session_id
            run = self.runtime_lifecycle.start(
                session,
                mode=mode.value,
                command_id=command.id,
            )
            new_session_id = None
            if existing_runtime_session_id is None:
                # 启动前先保存预分配的 Claude 会话 ID，避免超时后把可能产生副作用的首轮
                # 错误地当成新会话再次执行。
                new_session_id = run.id
                session.runtime_session_id = new_session_id
            self.sessions.save(session)
            emit_progress(
                progress_sink,
                ProgressEvent.for_phase(
                    ProgressWorkflow.DEVELOPMENT,
                    {
                        AgentMode.INSPECT: ProgressPhase.ANALYZING_REQUEST,
                        AgentMode.IMPLEMENT: ProgressPhase.MODIFYING_CODE,
                        AgentMode.VERIFY: ProgressPhase.VERIFYING_CHANGE,
                    }[mode],
                    task_id=session.id,
                ),
            )
            try:
                if self._stop_requested(session.id):
                    raise RuntimeInterruptedError("用户已请求停止，尚未启动下一次执行。")
                database_context = (
                    self.database_access.context(session) if mode == AgentMode.INSPECT
                    else "Database queries are only available during inspection."
                )
                handler = self.handlers.for_state(session.task_state)
                with ExitStack() as stack:
                    # 只在只读调查阶段提供受控的 ace-db 工具；写阶段不注入数据库能力。
                    excluded_tools = ("Bash",) if bash_disabled else ()
                    if read_only_recovery:
                        excluded_tools = tuple(dict.fromkeys((*excluded_tools, "Edit", "Write")))
                    remaining_queries = 0 if budget_closure_requested or bash_disabled else max(
                        0, self.max_live_db_queries - session.db_tool_query_calls,
                    )
                    toolkit = stack.enter_context(database_toolkit(
                        session,
                        getattr(self.runtime, "settings", None) or get_settings(),
                        max_queries=remaining_queries,
                    )) if mode == AgentMode.INSPECT else None
                    if toolkit is not None:
                        # 先注册回填：Runtime 在成功查询后异常退出也必须保留证据。
                        stack.callback(
                            _safe_ingest_audit, session, toolkit.audit_path, command.id,
                        )
                    extra_tools = (
                        () if bash_disabled or toolkit is None else toolkit.allowed_tools
                    )
                    tool_rules = ""
                    database_available = False
                    allowed_rules = tuple(
                        rule for rule in (
                            *self.policy.profile(mode).allowed_tools, *extra_tools,
                        )
                        if rule.split("(", 1)[0].strip() not in excluded_tools
                    )
                    if mode == AgentMode.INSPECT:
                        database_available = False if bash_disabled else (
                            toolkit is not None or self.database_access.available(session)
                        )
                        tool_rules = investigation_tool_rules(
                            session, allowed_rules, remaining_queries,
                            database_available=database_available,
                        )
                    elif mode == AgentMode.IMPLEMENT:
                        tool_rules = implementation_tool_rules(allowed_rules)
                    if read_only_recovery:
                        tool_rules += (
                            "\n## Read-only reconciliation\n"
                            "This turn verifies already executed edits. Do not edit any file. "
                            "Use only read-only tools and report accurately whether each "
                            "approved requirement is satisfied.\n"
                        )
                    writable_turn_changes = None
                    writable_turn_paths = None
                    if mode == AgentMode.IMPLEMENT and session.approved_execution is not None:
                        if read_only_recovery:
                            writable_turn_changes = ()
                        else:
                            scoped_report = (
                                session.implementation_report
                                if session.implementation_report is not None
                                and session.implementation_report.snapshot_id
                                == session.approved_execution.id
                                else None
                            )
                            writable_turn_changes = writable_changes(
                                session.approved_execution, scoped_report,
                            )
                        writable_turn_paths = tuple(
                            (item.project_id, item.path)
                            for item in writable_turn_changes
                        )
                    handler_result = handler.execute(
                        HandlerContext(
                            session_id=session.id,
                            model_override=session.reasoning_model or None,
                            model_call_offset=vision.calls,
                            cost_offset_usd=vision.cost,
                            approved_execution=session.approved_execution,
                            writable_changes=writable_turn_changes,
                            runtime_session_id=existing_runtime_session_id,
                            workspace=session.workspace,
                            user_message=pending_message,
                            history=tuple(reasoning_history(session)),
                            system_prompt=build_phase_prompt(
                                session, mode, self.skills, readable_capability_dir,
                                database_context, self.hermes.catalog_prompt(), knowledge_context,
                                database_available=database_available and remaining_queries > 0,
                            ) + scope_prompt(session) + tool_rules,
                            capability_dir=readable_capability_dir,
                            additional_dirs=additional_dirs, attachment_paths=image_paths,
                            workspace_roots=tuple(mounted_roots),
                            root_projects=root_projects,
                            project_roots=dict(session.project_roots),
                            new_session_id=new_session_id,
                            run_id=run.id,
                            runtime_event_sink=self._activity_sink(
                                session, run, command.id, mode, image_paths,
                                progress_sink, writable_turn_paths,
                            ),
                            environment=toolkit.environment if toolkit is not None else {},
                            extra_allowed_tools=extra_tools,
                            excluded_tools=excluded_tools,
                        )
                    )
                result = handler_result.runtime
                vision.account(result.usage)
            except Exception as exc:
                # 第 5 步：先把本次 Run 记为终态，再根据失败类型选择有界搜索纠正、
                # 写入/验证恢复，或者普通只读调查失败。
                budget_exhausted = (
                    isinstance(exc, RuntimePolicyBlockedError)
                    and exc.policy in {
                        "source_search_budget", "model_call_budget", "tool_output_budget",
                    }
                )
                run_status = (
                    RunStatus.INTERRUPTED
                    if isinstance(exc, RuntimeInterruptedError) or budget_exhausted
                    else RunStatus.FAILED
                )
                self.runtime_lifecycle.finish(
                    session,
                    run,
                    status=run_status,
                    reason=str(exc),
                    command_id=command.id,
                )
                self.sessions.save(session)
                if budget_exhausted and mode == AgentMode.INSPECT:
                    extension_limit = getattr(
                        runtime_settings, "agent_model_call_extensions", 0,
                    )
                    cost_only = (
                        exc.policy == "model_call_budget" and exc.operation == "model_cost"
                    )
                    used_extensions = session.budget_extensions.get(exc.policy, 0)
                    if (not cost_only and used_extensions < extension_limit):
                        progress = evidence_progress(session)
                        if (progress and previous_evidence_progress
                                and progress != previous_evidence_progress):
                            session.budget_extensions[exc.policy] = used_extensions + 1
                            if exc.policy == "model_call_budget":
                                vision.calls = 0  # 仅延长次数，费用继续累计。
                            previous_evidence_progress = progress
                            event_policy = (
                                "model_call_budget_extension"
                                if exc.policy == "model_call_budget"
                                else f"{exc.policy}_extension"
                            )
                            budget_label = {
                                "model_call_budget": "模型调用预算",
                                "source_search_budget": "源码调查预算",
                                "tool_output_budget": "工具输出预算",
                            }.get(exc.policy, "调查预算")
                            session.events.append(
                                AgentEvent(
                                    type=EventType.POLICY_REPAIR_REQUESTED,
                                    message=(
                                        f"Extended the {exc.policy} because evidence advanced."
                                    ),
                                    actor="host",
                                    command_id=command.id,
                                    correlation_id=run.id,
                                    data={
                                        "policy": event_policy,
                                        "extension": session.budget_extensions[exc.policy],
                                        "workflow": "development",
                                    },
                                )
                            )
                            pending_message = (
                                f"本轮{budget_label}已按调查进展自动延长。继续使用已有证据调查，"
                                "不要重复读取或查询已经核对过的内容。"
                            )
                            session.updated_at = utc_now()
                            self.sessions.save(session)
                            continue
                    # 不自动开新轮绕过总预算；继续入口会核对已保存的证据及文件指纹。
                    # 写阶段可能已产生文件变更，仍交给下面的恢复路径处理。
                    return self._pause_at_boundary(session, command, message=str(exc))
                if (
                    isinstance(exc, RuntimePolicyBlockedError)
                    and mode == AgentMode.INSPECT
                    and exc.policy == "bounded_command"
                ):
                    # 被拦截的命令未执行，属于可自动纠正的工具错误，不能暂停整轮对话。
                    if bash_disabled:
                        return self._pause_at_boundary(
                            session, command,
                            message=(
                                "ACE 本轮已关闭 Bash，但运行仍请求被拦截的命令，已保存任务进展。"
                            ),
                        )
                    if exc.retryable and command_repair_rounds < MAX_COMMAND_REPAIR_ROUNDS:
                        command_repair_rounds += 1
                        event_message = (
                            "Requested one bounded correction after a blocked Bash command."
                        )
                        agent_note = (
                            "ACE blocked one Bash command outside the read-only allowlist and "
                            "accepted no results; it is asking the Agent to use an allowed "
                            "read-only command."
                        )
                        pending_message = command_policy_repair_prompt(
                            exc.reason, exc.operation_detail
                        )
                        bash_disabled_now = False
                    else:
                        bash_disabled = True
                        event_message = (
                            "Disabled Bash after repeated blocked commands; continuing to a "
                            "structured decision."
                        )
                        agent_note = (
                            "ACE blocked repeated Bash commands outside the read-only allowlist; "
                            "Bash is disabled for the rest of this turn and the Agent must finish "
                            "with Read, Glob and Grep or ask the user."
                        )
                        pending_message = command_policy_wrapup_prompt(
                            exc.reason, exc.operation_detail
                        )
                        bash_disabled_now = True
                    session.events.append(
                        AgentEvent(
                            type=EventType.POLICY_REPAIR_REQUESTED,
                            message=event_message,
                            actor="host",
                            command_id=command.id,
                            correlation_id=run.id,
                            data={
                                "policy": exc.policy,
                                "operation": exc.operation,
                                "reason": exc.reason,
                                "repair_round": command_repair_rounds + (
                                    1 if bash_disabled_now else 0
                                ),
                                "bash_disabled": bash_disabled_now,
                                "workflow": "development",
                            },
                        )
                    )
                    session.messages.append(
                        ChatMessage(role=MessageRole.SYSTEM, content=agent_note)
                    )
                    session.updated_at = utc_now()
                    self.sessions.save(session)
                    continue
                current_repair_progress = evidence_progress(session)
                repair_progressed = (
                    bool(current_repair_progress)
                    and current_repair_progress != repair_progress_state
                )
                is_repair_candidate = (
                    isinstance(exc, RuntimePolicyBlockedError)
                    and mode == AgentMode.INSPECT
                    and exc.retryable
                )
                repair_policy = exc.policy if is_repair_candidate else ""
                standard_repair = (
                    is_repair_candidate
                    and repair_rounds.get(repair_policy, 0) < MAX_SEARCH_REPAIR_ROUNDS
                    and sum(repair_rounds.values()) < MAX_REPAIR_ROUNDS_PER_RUN
                )
                progress_repair = (
                    is_repair_candidate
                    and repair_progressed
                    and repair_rounds.get(repair_policy, 0) < 3
                    and sum(repair_rounds.values()) < MAX_REPAIR_ROUNDS_PER_RUN + 2
                )
                repair_allowed = is_repair_candidate and (standard_repair or progress_repair)
                if repair_allowed:
                    if repair_progressed:
                        repair_progress_state = current_repair_progress
                    repair_rounds[exc.policy] = repair_rounds.get(exc.policy, 0) + 1
                    if exc.policy == "invalid_decision":
                        event_message = (
                            "Requested one correction after an invalid structured decision."
                        )
                        agent_note = (
                            "ACE rejected the previous decision because its structure did not "
                            "match the contract; it is asking the Agent to resubmit a corrected "
                            "decision."
                        )
                        pending_message = decision_repair_prompt(exc.reason)
                    else:
                        event_message = (
                            "Requested one bounded correction after a blocked source search."
                        )
                        agent_note = (
                            "ACE blocked one out-of-policy source search and accepted no results; "
                            "it is asking the Agent to retry with a narrower read-only search."
                        )
                        pending_message = search_policy_repair_prompt(
                            exc.operation, exc.reason
                        )
                    session.events.append(
                        AgentEvent(
                            type=EventType.POLICY_REPAIR_REQUESTED,
                            message=event_message,
                            actor="host",
                            command_id=command.id,
                            correlation_id=run.id,
                            data={
                                "policy": exc.policy,
                                "operation": exc.operation,
                                "reason": exc.reason,
                                "repair_round": repair_rounds[exc.policy],
                                "workflow": "development",
                            },
                        )
                    )
                    session.messages.append(
                        ChatMessage(role=MessageRole.SYSTEM, content=agent_note)
                    )
                    session.updated_at = utc_now()
                    self.sessions.save(session)
                    continue
                if isinstance(exc, RuntimePolicyBlockedError) and mode == AgentMode.INSPECT:
                    if exc.policy == "invalid_decision":
                        pause = decision_pause_message(exc.reason)
                    else:
                        pause = search_policy_pause_message(exc.operation, exc.reason)
                    return self._pause_at_boundary(session, command, message=pause)
                if mode == AgentMode.IMPLEMENT:
                    previous_requirements = (
                        session.implementation_report.requirements
                        if session.implementation_report is not None
                        and session.approved_execution is not None
                        and session.implementation_report.snapshot_id
                        == session.approved_execution.id
                        else ()
                    )
                    implementation_audit.record_check(
                        session, command.id, interrupted=True,
                        requirement_outcomes=previous_requirements,
                    )
                    implementation_audit.capture_after_failure(session, command.id)
                    report = session.implementation_report
                    if isinstance(exc, RuntimeInterruptedError):
                        if self._stop_requested(session.id):
                            return self._pause_at_boundary(session, command)
                        return self._require_recovery(session, str(exc), run, command.id)
                    if (isinstance(exc, RuntimePolicyBlockedError)
                            and exc.policy in {
                                "source_search_budget", "model_call_budget", "tool_output_budget",
                            }):
                        # 预算类限制沿用保守恢复入口，保留已发生的写入证据。
                        return self._require_recovery(session, str(exc), run, command.id)
                    if not isinstance(
                        exc, (RuntimePolicyBlockedError, RuntimeInterruptedError),
                    ):
                        # 非策略类运行崩溃保留人工恢复入口，避免对未知进程状态自动重放。
                        return self._require_recovery(session, str(exc), run, command.id)
                    recovery = evaluate_recovery(
                        session, mode, exc, report,
                        stop_requested=self._stop_requested(session.id),
                        progress=evidence_progress(session),
                        max_rounds=max_implement_recovery_rounds,
                        rounds=recovery_rounds,
                    )
                    if (recovery.action == RecoveryDecisionAction.AUTO_CORRECT
                            and recovery_rounds < max_implement_recovery_rounds):
                        recovery_rounds += 1
                        # 只读核对轮的格式纠正继承只读限制，不重新授予写权限。
                        if (isinstance(exc, RuntimePolicyBlockedError)
                                and exc.policy == "approved_file_scope"):
                            blocked = report.blocked_write_paths if report else ()
                            remaining = (
                                writable_changes(session.approved_execution, report)
                                if session.approved_execution is not None else ()
                            )
                            remaining_labels = [
                                f"{item.project_id}:{item.path}" if item.project_id
                                else item.path
                                for item in remaining
                            ]
                            pending_message = (
                                "ACE 阻止了本轮对已完成、锁定或只读范围文件的写入："
                                + ("、".join(blocked) if blocked else "不可写目标")
                                + "。请只继续以下仍可写的文件："
                                + ("、".join(remaining_labels) if remaining_labels else "（无）")
                                + "。不得重复修改已完成文件或扩大到审批范围外。"
                            )
                        elif (isinstance(exc, RuntimePolicyBlockedError)
                                and exc.policy == "bounded_command"):
                            if (not bash_disabled and exc.retryable
                                    and command_repair_rounds < MAX_COMMAND_REPAIR_ROUNDS):
                                command_repair_rounds += 1
                                pending_message = command_policy_repair_prompt(
                                    exc.reason, exc.operation_detail,
                                )
                            else:
                                bash_disabled = True
                                pending_message = command_policy_wrapup_prompt(
                                    exc.reason, exc.operation_detail,
                                )
                        elif (isinstance(exc, RuntimePolicyBlockedError)
                              and exc.policy in {"bounded_source_search", "source_search_budget"}):
                            pending_message = search_policy_repair_prompt(
                                exc.operation, exc.reason,
                            )
                        elif (isinstance(exc, RuntimePolicyBlockedError)
                              and exc.policy == "invalid_decision"):
                            pending_message = decision_repair_prompt(exc.reason)
                        else:
                            pending_message = (
                                "上一步执行中断且尚未观察到写入。沿用原任务、原审批方案和已有证据"
                                "继续执行；不要重新调查或重新生成方案。\n\n"
                                + (reconciliation_instruction(
                                    session.approved_execution, report,
                                ) if session.approved_execution else "")
                            )
                        self._emit_auto_recovery(
                            session, command.id, run.id, action="auto_correct",
                            kind=recovery.kind.value, reason=recovery.reason,
                            extra={"recovery_round": recovery_rounds},
                            progress_sink=progress_sink,
                        )
                        continue
                    if (recovery.action == RecoveryDecisionAction.RECONCILE
                            and recovery_rounds < max_implement_recovery_rounds
                            and session.approved_execution is not None):
                        recovery_rounds += 1
                        read_only_recovery = True
                        pending_message = reconciliation_instruction(
                            session.approved_execution, report,
                        )
                        self._emit_auto_recovery(
                            session, command.id, run.id, action="reconcile",
                            kind=recovery.kind.value, reason=recovery.reason,
                            extra={"recovery_round": recovery_rounds, "read_only": True},
                            progress_sink=progress_sink,
                        )
                        continue
                    if (recovery.action == RecoveryDecisionAction.CONTINUE_APPROVED
                            and recovery_rounds < max_implement_recovery_rounds
                            and session.approved_execution is not None):
                        recovery_rounds += 1
                        read_only_recovery = False
                        pending_message = continuation_instruction(
                            session.approved_execution, report,
                        )
                        self._emit_auto_recovery(
                            session, command.id, run.id, action="continue_approved",
                            kind=recovery.kind.value, reason=recovery.reason,
                            extra={"recovery_round": recovery_rounds},
                            progress_sink=progress_sink,
                        )
                        continue
                    if recovery.action == RecoveryDecisionAction.STOP:
                        return self._pause_at_boundary(session, command)
                    if report and (report.out_of_scope_paths or report.unattributed_paths):
                        return self._require_recovery(session, str(exc), run, command.id)
                    if recovery.action == RecoveryDecisionAction.PAUSE:
                        return self._pause_at_boundary(
                            session, command,
                            message=recovery.reason + (
                                "\n\n" + report_text(report) if report else ""
                            ),
                        )
                    return self._require_recovery(session, str(exc), run, command.id)
                if mode == AgentMode.VERIFY:
                    return self._require_recovery(
                        session,
                        str(exc),
                        run,
                        command.id,
                    )
                if isinstance(exc, RuntimeInterruptedError):
                    return self._pause_at_boundary(session, command)
                return self._fail(session, str(exc), command.id)

            # 一个通过校验的 Runtime 决策表示上一次纠错链已经结束；后续独立调查轮次
            # 可以重新获得一次有界纠正机会。
            repair_rounds = {}
            command_repair_rounds = 0
            bash_disabled = False

            self.runtime_lifecycle.finish(
                session,
                run,
                status=RunStatus.COMPLETED,
                reason=None,
                command_id=command.id,
                runtime_session_id=result.runtime_session_id,
                call_summary=result.decision.call_summary, model_message=result.decision.message,
                usage=result.usage,
            )
            self.sessions.save(session)
            was_read_only_recovery = read_only_recovery
            read_only_recovery = False

            if mode == AgentMode.IMPLEMENT:
                reconciled: tuple[str, ...] = ()
                requirement_outcomes = ()
                if session.approved_execution is not None:
                    requirement_eval = evaluate_requirement_review(
                        session, session.approved_execution, command.id, run.id,
                        result.decision,
                        strict_missing=True,
                    )
                    reconciled = requirement_eval.confirmed_paths
                    requirement_outcomes = requirement_eval.outcomes
                implementation_audit.record_check(
                    session, command.id, reported_paths=result.decision.changed_files,
                    confirmed_paths=reconciled,
                    requirement_outcomes=requirement_outcomes,
                )
                report = session.implementation_report
                if report and report.out_of_scope_paths:
                    implementation_audit.capture_after_failure(session, command.id)
                    # TODO(9.8.16): 范围外写入目前只阻断不恢复；待接入 Git 后按审批
                    # 指纹 checkout 恢复被改文件，确保被拒绝文件的字节保持原值。
                    return self._require_recovery(
                        session, "实施结果包含范围外操作或尚未核实的文件。", run, command.id,
                    )
                if report and report.unattributed_paths:
                    implementation_audit.capture_after_failure(session, command.id)
                    return self._require_recovery(
                        session, "实施范围出现无法归属的外部文件变化，需先核对。",
                        run, command.id,
                    )
                if report and report.unverified_paths:
                    if (not was_read_only_recovery
                            and recovery_rounds < max_implement_recovery_rounds
                            and session.approved_execution is not None):
                        recovery_rounds += 1
                        read_only_recovery = True
                        pending_message = reconciliation_instruction(
                            session.approved_execution, report,
                        )
                        self._emit_auto_recovery(
                            session, command.id, run.id, action="reconcile",
                            kind="approved_implementation_interrupted",
                            reason="实施写入结果尚未核实，先只读核对。",
                            extra={"recovery_round": recovery_rounds, "read_only": True},
                            progress_sink=progress_sink,
                        )
                        continue
                    return self._require_recovery(
                        session, "实施结果包含尚未核实的文件。", run, command.id,
                    )

            if mode == AgentMode.IMPLEMENT and self.artifact_recorder is not None:
                try:
                    implementation_audit.capture_changes(session, command.id)
                except Exception as exc:
                    return self._require_recovery(
                        session,
                        "The implementation Runtime returned, but the host could not capture "
                        f"the resulting workspace evidence: {exc}",
                        run,
                        command.id,
                    )
            result.decision = normalize_decision(
                session, result.decision, mode, command_id=command.id, run_id=run.id,
            )
            try:
                validate_decision(result.decision, mode)
                if session.source_incident_key and result.decision.approval:
                    validate_remediation_proposal(result.decision.approval)
            except Exception as exc:
                if mode in {AgentMode.IMPLEMENT, AgentMode.VERIFY}:
                    return self._require_recovery(
                        session,
                        str(exc),
                        run,
                        command.id,
                    )
                return self._fail(session, str(exc), command.id)

            # 第 6 步：只接受通过契约校验的结构化决策，并持久化其理由和证据。
            if not self._remediation_source_current(session):
                return self._pause_at_boundary(session, command)
            decision = result.decision
            if (
                mode == AgentMode.IMPLEMENT
                and session.approved_execution is not None
                and session.implementation_report is not None
                and session.implementation_report.snapshot_id == session.approved_execution.id
                and decision.status in {AgentStatus.COMPLETED, AgentStatus.APPROVAL_REQUIRED}
                and not self._stop_requested(session.id)
                and not (
                    decision.approval is not None
                    and decision.approval.scope == ApprovalScope.MODIFY
                )
            ):
                report = session.implementation_report
                requirements = report.requirements
                if requirements:
                    uncertain = [
                        item for item in requirements if item.status == "uncertain"
                    ]
                    unfinished = [
                        item for item in requirements
                        if item.status in {"pending", "partial"}
                    ]
                    if uncertain:
                        reasons = "；".join(
                            f"{item.change_id}:{item.reason or item.remaining or '无法确认'}"
                            for item in uncertain[:3]
                        )
                        if (
                            not was_read_only_recovery
                            and recovery_rounds < max_implement_recovery_rounds
                        ):
                            recovery_rounds += 1
                            session.runtime_session_id = result.runtime_session_id
                            session.last_usage = merge_usage(session.last_usage, result.usage)
                            read_only_recovery = True
                            pending_message = reconciliation_instruction(
                                session.approved_execution, report,
                            )
                            self._emit_auto_recovery(
                                session, command.id, run.id, action="reconcile",
                                kind="requirement_uncertain",
                                reason="需求落实状态需要读取证据确认，先只读核对。",
                                extra={"recovery_round": recovery_rounds, "read_only": True},
                                progress_sink=progress_sink,
                            )
                            continue
                        return self._require_recovery(
                            session, "需求落实状态无法确认：" + reasons, run, command.id,
                        )
                    if unfinished:
                        if (
                            recovery_rounds < max_implement_recovery_rounds
                            and writable_changes(session.approved_execution, report)
                        ):
                            recovery_rounds += 1
                            session.runtime_session_id = result.runtime_session_id
                            session.last_usage = merge_usage(session.last_usage, result.usage)
                            read_only_recovery = False
                            pending_message = continuation_instruction(
                                session.approved_execution, report,
                            )
                            self._emit_auto_recovery(
                                session, command.id, run.id, action="continue_approved",
                                kind="implementation_remaining_requirements",
                                reason="仍有未落实的审批需求，继续原授权范围内的可写文件。",
                                extra={"recovery_round": recovery_rounds},
                                progress_sink=progress_sink,
                            )
                            continue
                        return self._pause_at_boundary(
                            session, command,
                            message=(
                                "仍有未落实的审批需求，已保存当前修改。\n\n"
                                + report_text(report)
                            ),
                        )
                elif report.unchanged_paths:
                    # 兼容没有逐需求清单的历史快照报告。
                    if recovery_rounds < max_implement_recovery_rounds:
                        recovery_rounds += 1
                        session.runtime_session_id = result.runtime_session_id
                        session.last_usage = merge_usage(session.last_usage, result.usage)
                        pending_message = continuation_instruction(
                            session.approved_execution, report,
                        )
                        self._emit_auto_recovery(
                            session, command.id, run.id, action="continue_approved",
                            kind="approved_implementation_interrupted",
                            reason="仍有批准文件尚未完成，继续原授权范围内的剩余修改。",
                            extra={"recovery_round": recovery_rounds},
                            progress_sink=progress_sink,
                        )
                        continue
                    return self._pause_at_boundary(
                        session, command,
                        message=(
                            "仍有批准文件尚未完成，已保存当前修改。\n\n"
                            + report_text(report)
                        ),
                    )
            if (
                mode == AgentMode.IMPLEMENT
                and session.approved_execution is not None
                and decision.approval is not None
                and decision.approval.scope == ApprovalScope.MODIFY
            ):
                incremental = incremental_proposal(
                    session.approved_execution, decision.approval,
                    session.implementation_report,
                )
                if incremental is not None:
                    decision.approval = incremental
                    decision.message += (
                        "\n本次审批仅包含新增或变化的修改范围；"
                        "已批准且未变化的部分无需重复审阅。"
                    )
            if mode == AgentMode.INSPECT and vision.wants_review(decision):
                session.runtime_session_id = result.runtime_session_id
                session.last_usage = merge_usage(session.last_usage, result.usage)
                try:
                    pending_message = vision.review(decision.image_review)
                except RuntimeInterruptedError:
                    return self._pause_at_boundary(session, command)
                except RuntimePolicyBlockedError as exc:
                    return self._pause_at_boundary(session, command, message=str(exc))
                continue
            if decision.assessment and decision.assessment.analysis is not None:
                session.task_analysis = decision.assessment.analysis.model_copy(deep=True)
            if budget_closure_requested:
                decision = close_query_budget(decision)
            if decision.entry is not None:
                decision.entry = accept_entry(session, decision.entry)
            if (mode == AgentMode.INSPECT and session.investigation_entry is not None
                    and session.investigation_entry.state != "confirmed"
                    and decision.status == AgentStatus.APPROVAL_REQUIRED):
                checked = session.investigation_entry
                # 入口未核验是宿主内部证据缺口：交回模型补读已有源码、改选既有目标，
                # 或由模型自行向用户提问；宿主不代模型生成入口确认问题。
                session.runtime_session_id = result.runtime_session_id
                session.last_usage = merge_usage(session.last_usage, result.usage)
                current_entry_progress = evidence_progress(session)
                entry_progressed = (
                    bool(current_entry_progress)
                    and current_entry_progress != entry_repair_progress
                )
                if entry_repair_used and not (entry_progressed and entry_repair_rounds < 3):
                    return self._pause_at_boundary(session, command, message=(
                        "当前阻塞：ACE 尚未完成入口证据核验，修改方案暂未进入审批。\n"
                        + "\n".join(entry_verification_gaps(checked))
                        + "\n无需重复说明需求。可点击继续任务，让 ACE 核对这些记录。"
                    ))
                entry_repair_used = True
                entry_repair_rounds += 1
                entry_repair_progress = current_entry_progress
                pending_message = entry_repair_prompt(checked)
                session.events.append(AgentEvent(
                    type=EventType.POLICY_REPAIR_REQUESTED,
                    message="正在补齐入口证据关联，尚未执行修改。",
                    command_id=command.id, correlation_id=run.id,
                    data={"policy": "investigation_entry", "repair_round": entry_repair_rounds,
                          "missing": entry_verification_gaps(checked)},
                ))
                emit_progress(progress_sink, ProgressEvent.for_phase(
                    ProgressWorkflow.DEVELOPMENT, ProgressPhase.VERIFYING_PAGE,
                    task_id=session.id,
                    detail="正在核对已有读取记录和缺失证据，无需重复说明需求。",
                ))
                self.sessions.save(session)
                continue
            assess_decision(session, decision, mode, self.database_access, progress_sink)
            if (mode == AgentMode.INSPECT
                    and decision.status == AgentStatus.NEEDS_INPUT
                    and technical_clarification_rounds < 1):
                questions = list(
                    decision.assessment.user_questions
                    if decision.assessment is not None else [],
                )
                classification = classify_questions(questions) if questions else None
                if classification is None and decision.message:
                    request_phrases = (
                        "请补充现场日志", "请提供现场日志", "补充现场日志",
                        "请提供异常记录", "补充异常记录", "请提供截图",
                        "请上传截图", "请上传页面截图", "请补充现场",
                    )
                    lowered = decision.message.casefold()
                    if any(phrase in lowered for phrase in request_phrases):
                        questions = [decision.message]
                        classification = Classification(GapKind.TECHNICAL, "要求用户补充技术材料。")
                if classification is not None and classification.kind == GapKind.TECHNICAL:
                    technical_clarification_rounds += 1
                    session.runtime_session_id = result.runtime_session_id
                    session.last_usage = merge_usage(session.last_usage, result.usage)
                    pending_message = technical_gap_repair_prompt(questions)
                    session.last_decision = None
                    session.status = None
                    session.pending_approval = None
                    session.events.append(AgentEvent(
                        type=EventType.POLICY_REPAIR_REQUESTED,
                        message="技术缺口应由 ACE 自主补齐，已交回模型继续调查。",
                        actor="host",
                        command_id=command.id,
                        correlation_id=run.id,
                        data={
                            "policy": "technical_clarification",
                            "repair_round": technical_clarification_rounds,
                            "questions": questions[:3],
                        },
                    ))
                    session.messages.append(ChatMessage(
                        role=MessageRole.SYSTEM,
                        content=(
                            "ACE 判断该问题属于技术缺口，"
                            "正在自行补齐证据，不要求用户补充资料。"
                        ),
                    ))
                    self.sessions.save(session)
                    continue
            # 上一次确认不能代替本轮新出现的业务选择，也不把已答复的旧问题再次发给用户。
            analysis = decision.assessment.analysis if decision.assessment else None
            if analysis is None and not session.requirements_confirmed:
                analysis = session.task_analysis
            if (
                requirement_confirmation_needed(analysis, confirmed=session.requirements_confirmed)
                and decision.status in {AgentStatus.APPROVAL_REQUIRED, AgentStatus.NEEDS_INPUT}
            ):
                extra_questions = (
                    decision.assessment.user_questions
                    if decision.assessment is not None else ()
                )
                decision.status = AgentStatus.NEEDS_INPUT
                decision.approval = None
                decision.data_repair = None
                decision.options = []
                decision.message = requirement_confirmation_text(
                    analysis, extra_questions,
                )
                if decision.assessment is not None:
                    decision.assessment.phase = ProgressPhase.WAITING_INPUT
                    decision.assessment.result = ResultKind.UNSPECIFIED
                session.awaiting_requirement_confirmation = True
            session.runtime_session_id = result.runtime_session_id
            session.last_usage = merge_usage(session.last_usage, result.usage)
            session.events.append(
                AgentEvent(
                    type=EventType.RUNTIME_FINISHED,
                    message="Claude Code returned a validated decision.",
                    data={"status": decision.status.value},
                )
            )
            # 先核对候选方案，只有可执行的范围才进入公开审批与方案归档。
            approval_snapshot = (
                snapshot_approval(session, decision.approval) if decision.approval else None
            )
            if approval_snapshot is not None and approval_snapshot.issues:
                previous_gaps = next((
                    event for event in reversed(session.events)
                    if event.type == EventType.POLICY_REPAIR_REQUESTED
                    and event.command_id == command.id
                    and event.data.get("policy") == "approval_readiness"
                ), None)
                progressed = (
                    previous_gaps is None
                    or set(approval_snapshot.issues)
                    != set(previous_gaps.data.get("missing") or [])
                )
                can_retry = (
                    (
                        mode == AgentMode.INSPECT
                        or (
                            mode == AgentMode.IMPLEMENT
                            and decision.approval is not None
                            and decision.approval.scope == ApprovalScope.MODIFY
                        )
                    )
                    and approval_repair_rounds < 3
                    and progressed
                )
                pending_message = record_approval_gaps(
                    session, approval_snapshot, can_retry=can_retry, command_id=command.id,
                    run_id=run.id,
                )
                if not can_retry:
                    return self._pause_at_boundary(session, command, message=pending_message)
                approval_repair_rounds += 1
                self.sessions.save(session)
                emit_progress(progress_sink, ProgressEvent.for_phase(
                    ProgressWorkflow.DEVELOPMENT, ProgressPhase.PLANNING_CHANGE,
                    task_id=session.id, detail="正在补齐方案执行依据，核对通过后提交审批。",
                ))
                continue
            decision_record = self.decision_recorder.record(
                session,
                decision,
                model=session.reasoning_model or self.model,
                runtime_session_id=result.runtime_session_id,
                command_id=command.id,
            )
            # 第 7 步：Hermes 和 SQL 都是宿主控制的证据分支。结果必须返回主模型继续判断，
            # 两者都不能绕过主模型静默完成任务。
            if self._stop_requested(session.id):
                session.messages.append(ChatMessage(
                    role=MessageRole.ASSISTANT, content=decision.message,
                ))
                return self._pause_at_boundary(session, command)
            if decision.status == AgentStatus.HERMES_SKILL_REQUIRED:
                if hermes_skill_rounds >= self.max_hermes_skill_rounds:
                    return self._fail(
                        session,
                        "The model repeatedly requested Hermes after the bounded consultation "
                        "budget was exhausted.",
                        command.id,
                    )
                request = decision.hermes_skill
                if request is None:
                    return self._fail(
                        session,
                        "The model requested Hermes without a structured skill request.",
                        command.id,
                    )
                hermes_skill_rounds += 1
                pending_message = self.hermes.consult_for_turn(
                    session, request, command_id=command.id,
                    workflow=self.runtime_lifecycle.workflow, progress_sink=progress_sink,
                )
                session.last_decision = None
                session.status = None
                session.pending_approval = None
                session.updated_at = utc_now()
                self.sessions.save(session)
                continue

            session.last_decision = decision
            session.status = decision.status
            session.pending_approval = decision.approval
            session.pending_approval_snapshot = approval_snapshot
            session.messages.append(
                ChatMessage(
                    role=MessageRole.ASSISTANT,
                    content=(
                        "Agent formed a bounded read-only query plan. The host is executing it "
                        "automatically; the user does not need to run SQL."
                        if decision.status == AgentStatus.QUERY_REQUIRED
                        else decision.message
                    ),
                )
            )
            if self.artifact_recorder is not None:
                try:
                    self.artifact_recorder.record_decision_artifacts(
                        session,
                        decision,
                        decision_record,
                        mode,
                        command.id,
                    )
                except Exception as exc:
                    if mode in {AgentMode.IMPLEMENT, AgentMode.VERIFY}:
                        return self._require_recovery(
                            session,
                            f"The host could not archive the model decision safely: {exc}",
                            run,
                            command.id,
                        )
                    return self._fail(
                        session,
                        f"The host could not archive the model decision safely: {exc}",
                        command.id,
                    )
            self._transition_for_decision(session, decision, mode, command.id)
            session.updated_at = utc_now()

            if decision.status == AgentStatus.QUERY_REQUIRED:
                try:
                    pending_message, budget_closure_requested = queries.run(
                        session, decision, command, progress_sink,
                    )
                except RuntimeInterruptedError:
                    return self._pause_at_boundary(session, command)
                except QueryStageError as exc:
                    return self._fail(session, str(exc), command.id)
                continue

            # 第 8 步：形成用户可见决策后结束本条命令；若任务完成，则尽力保存可复用能力
            # 和最终报告，保存失败会留痕但不会伪造任务结果。
            self._append_status_event(session, decision)
            if decision.status == AgentStatus.COMPLETED:
                emit_progress(
                    progress_sink,
                    ProgressEvent.for_phase(
                        ProgressWorkflow.DEVELOPMENT,
                        ProgressPhase.SAVING_CAPABILITY,
                        task_id=session.id,
                    ),
                )
                self._record_capability(session, decision)
                if self.artifact_recorder is not None:
                    try:
                        self.artifact_recorder.record_final_report(
                            session,
                            decision,
                            decision_record,
                            command.id,
                        )
                    except Exception as exc:
                        session.events.append(
                            AgentEvent(
                                type=EventType.ARTIFACT_FAILED,
                                message=(f"Task completed, but final report storage failed: {exc}"),
                                actor="host",
                                command_id=command.id,
                                data={"artifact_type": "final_report"},
                            )
                        )
            session.updated_at = utc_now()
            self.sessions.save(session)
            return self._to_outcome(session)

    def _record_capability(self, session: AgentSession, decision: AgentDecision) -> None:
        try:
            receipt = self.capabilities.record(session, decision, self.model)
            session.capability_document = receipt.document_path
            session.events.append(
                AgentEvent(
                    type=EventType.CAPABILITY_SAVED,
                    message="Saved reusable development capability knowledge.",
                    data={
                        "path": receipt.document_path,
                        "created": receipt.created,
                        "cycle_number": session.cycle_number,
                    },
                )
            )
        except Exception as exc:
            # 能力沉淀属于次要产物：保存失败不能把已经成功的软件任务改判为失败。
            session.events.append(
                AgentEvent(
                    type=EventType.CAPABILITY_FAILED,
                    message=f"Task completed, but capability storage failed: {exc}",
                )
            )

    def _fail(
        self,
        session: AgentSession,
        message: str,
        command_id: str | None = None,
    ) -> AgentOutcome:
        decision = AgentDecision(status=AgentStatus.FAILED, message=message or "Unknown error")
        session.last_decision = decision
        session.status = decision.status
        session.pending_approval = None
        session.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=decision.message))
        self.decision_recorder.record(
            session,
            decision,
            model=session.reasoning_model or self.model,
            runtime_session_id=session.runtime_session_id,
            command_id=command_id,
            actor="host",
        )
        session.events.append(AgentEvent(type=EventType.TASK_FAILED, message=decision.message))
        self.state_machine.transition(
            session,
            TaskState.FAILED,
            reason=message or "The task failed with an unknown error.",
            command_id=command_id,
            expected_version=session.version,
        )
        session.updated_at = utc_now()
        self.sessions.save(session)
        return self._to_outcome(session)

    def _require_recovery(
        self,
        session: AgentSession,
        message: str,
        run: RuntimeRunRecord,
        command_id: str,
    ) -> AgentOutcome:
        detail = " ".join((message or "未知运行异常").split())[:800]
        decision = AgentDecision(
            status=AgentStatus.FAILED,
            message=(
                f"执行需要核对：{detail}\n\n"
                "已保存当前记录和已有修改。点击继续任务后先只读检查，不自动重放写入或回滚。"
                + ("\n\n" + report_text(session.implementation_report)
                   if run.mode == "implement" and session.implementation_report else "")
            ),
            reason=detail,
        )
        session.last_decision = decision
        session.status = decision.status
        session.pending_approval = None
        session.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=decision.message))
        self.decision_recorder.record(
            session,
            decision,
            model=session.reasoning_model or self.model,
            runtime_session_id=run.runtime_session_id or session.runtime_session_id,
            command_id=command_id,
            actor="host",
        )
        if self.artifact_recorder is not None:
            try:
                self.artifact_recorder.record_recovery_report(session, run, command_id)
            except Exception as exc:
                session.events.append(
                    AgentEvent(
                        type=EventType.ARTIFACT_FAILED,
                        message=f"Recovery report storage failed: {exc}",
                        actor="host",
                        command_id=command_id,
                        data={"artifact_type": "recovery_report"},
                    )
                )
        self.state_machine.transition(
            session,
            TaskState.RECOVERY_REQUIRED,
            reason=decision.message,
            actor="host",
            command_id=command_id,
            expected_version=session.version,
        )
        session.events.append(
            AgentEvent(
                type=EventType.RECOVERY_REQUIRED,
                message=decision.message,
                actor="host",
                command_id=command_id,
                correlation_id=run.id,
                data={"run_id": run.id, "mode": run.mode},
            )
        )
        session.updated_at = utc_now()
        self.sessions.save(session)
        return self._to_outcome(session)

    def _enter_mode_state(
        self,
        session: AgentSession,
        mode: AgentMode,
        command: AgentCommand,
    ) -> None:
        target = {
            AgentMode.INSPECT: TaskState.INSPECTING,
            AgentMode.IMPLEMENT: TaskState.IMPLEMENTING,
            AgentMode.VERIFY: TaskState.VERIFYING,
        }[mode]
        self.state_machine.transition(
            session,
            target,
            reason=f"Started an authorized {mode.value} runtime turn.",
            actor=command.actor,
            command_id=command.id,
            expected_version=command.expected_version,
        )

    def _transition_for_decision(
        self,
        session: AgentSession,
        decision: AgentDecision,
        mode: AgentMode,
        command_id: str,
    ) -> None:
        if decision.status == AgentStatus.NEEDS_INPUT:
            target = TaskState.WAITING_INPUT
            reason = "The model needs one additional user input before continuing."
        elif decision.status == AgentStatus.QUERY_REQUIRED:
            target = TaskState.QUERYING_DATA
            reason = "The model requested a bounded read-only database query plan."
        elif decision.status == AgentStatus.APPROVAL_REQUIRED:
            if decision.approval is None:
                raise PolicyViolation("The approval decision has no approval payload.")
            if decision.approval.scope == ApprovalScope.MODIFY:
                target = TaskState.WAITING_MODIFY_APPROVAL
                reason = "The proposed repository changes require user approval."
            else:
                target = TaskState.WAITING_VERIFY_APPROVAL
                reason = "The proposed validation commands require user approval."
        elif decision.status == AgentStatus.COMPLETED:
            target = TaskState.COMPLETED
            reason = "The model returned a validated completed decision."
        elif mode == AgentMode.VERIFY and session.replan_rounds < self.max_replan_rounds:
            session.replan_rounds += 1
            target = TaskState.REPLANNING
            reason = (
                "Verification failed. The task must investigate and produce a newly approved "
                f"plan (replan round {session.replan_rounds}/{self.max_replan_rounds})."
            )
        else:
            target = TaskState.FAILED
            reason = (
                "Verification exceeded the bounded replan limit. " + decision.message
                if mode == AgentMode.VERIFY
                else decision.message or "The model returned a failed decision."
            )
        self.state_machine.transition(
            session,
            target,
            reason=reason,
            actor=(
                "model"
                if decision.status in {AgentStatus.COMPLETED, AgentStatus.FAILED}
                else "host"
            ),
            command_id=command_id,
            expected_version=session.version,
        )

    @staticmethod
    def _append_status_event(session: AgentSession, decision: AgentDecision) -> None:
        if decision.status == AgentStatus.FAILED and session.task_state == TaskState.REPLANNING:
            event_type = EventType.VERIFICATION_FAILED
        else:
            event_type = {
                AgentStatus.NEEDS_INPUT: EventType.INPUT_REQUIRED,
                AgentStatus.APPROVAL_REQUIRED: EventType.APPROVAL_REQUIRED,
                AgentStatus.COMPLETED: EventType.TASK_COMPLETED,
                AgentStatus.FAILED: EventType.TASK_FAILED,
            }[decision.status]
        session.events.append(
            AgentEvent(
                type=event_type,
                message=decision.message,
                data={
                    "status": decision.status,
                    "cycle_number": session.cycle_number,
                },
            )
        )

    @staticmethod
    def _emit_outcome_progress(
        session: AgentSession,
        progress_sink: ProgressSink | None,
    ) -> None:
        phase = {
            AgentStatus.NEEDS_INPUT: ProgressPhase.WAITING_INPUT,
            AgentStatus.APPROVAL_REQUIRED: ProgressPhase.WAITING_APPROVAL,
            AgentStatus.COMPLETED: ProgressPhase.COMPLETED,
            AgentStatus.FAILED: ProgressPhase.FAILED,
        }.get(session.status, ProgressPhase.FAILED)
        assessment = session.last_decision.assessment if session.last_decision else None
        event = ProgressEvent.for_phase(
            ProgressWorkflow.DEVELOPMENT,
            phase,
            task_id=session.id,
            active=False,
            assessment_summary=assessment_progress_text(assessment),
        )
        if phase == ProgressPhase.COMPLETED and assessment:
            event.label = RESULT_LABELS[assessment.result]
        emit_progress(progress_sink, event)

    @staticmethod
    def _to_outcome(session: AgentSession) -> AgentOutcome:
        decision = session.last_decision
        if decision is None or session.status is None:
            raise ValueError(f"Session {session.id} has not produced an outcome yet.")
        return AgentOutcome(
            version=session.version,
            entry=session.investigation_entry,
            session_id=session.id,
            workspace=session.workspace,
            status=session.status,
            assessment=decision.assessment,
            task_state=session.task_state,
            cycle_number=session.cycle_number,
            message=decision.message,
            evidence=decision.evidence,
            next_actions=decision.next_actions,
            approval=session.pending_approval,
            changed_files=decision.changed_files,
            test_summary=decision.test_summary,
            capability_document=session.capability_document,
            query_observations=session.query_observations[session.cycle_query_observation_start :],
            hermes_skill_observations=session.hermes_skill_observations[
                session.cycle_hermes_observation_start :
            ],
            usage=session.last_usage,
            events=session.events,
        )
