"""异常主流程：定位入口、收集只读证据、澄清和交付诊断方案。"""

from __future__ import annotations

import logging
import os
import re
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from autocoding_agent.adapters.execution_scheduler import (
    ExecutionScheduler,
    QueuedTaskStopped,
    exclusive_task,
    scheduled_turn,
)
from autocoding_agent.config import get_settings
from autocoding_agent.core.artifacts.recorder import ArtifactRecorder
from autocoding_agent.core.command_policy import (
    command_policy_repair_prompt,
    command_policy_wrapup_prompt,
)
from autocoding_agent.core.decision_policy import (
    decision_pause_message,
    decision_repair_prompt,
)
from autocoding_agent.core.search_policy import (
    MAX_COMMAND_REPAIR_ROUNDS,
    MAX_REPAIR_ROUNDS_PER_RUN,
    MAX_SEARCH_REPAIR_ROUNDS,
    search_policy_pause_message,
    search_policy_repair_prompt,
)
from autocoding_agent.core.state_machine.machine import AgentStateMachine, StaleTaskVersion
from autocoding_agent.incident.capability_store import IncidentCapabilityStore
from autocoding_agent.incident.ports import IncidentSessionStore
from autocoding_agent.incident_attachments import (
    IncidentAttachmentError,
    message_with_attachments,
    validate_attachments,
)
from autocoding_agent.knowledge_rag.models import KnowledgeDomain
from autocoding_agent.knowledge_rag.ports import KnowledgeRetriever
from autocoding_agent.model.common import utc_now
from autocoding_agent.model.conversation.message import (
    ChatMessage,
    MessageAttachment,
    MessageRole,
)
from autocoding_agent.model.incident.decision import (
    IncidentCompletionKind,
    IncidentDecision,
    IncidentStatus,
)
from autocoding_agent.model.incident.outcome import IncidentOutcome
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import (
    RESULT_LABELS,
    ResultKind,
    WorkflowAssessment,
)
from autocoding_agent.model.runtime.activity import RunStatus
from autocoding_agent.model.runtime.turn import AgentMode
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressEvent, ProgressPhase, ProgressWorkflow
from autocoding_agent.model.task.recovery import RecoveryAction
from autocoding_agent.model.task.state import AgentCommand, AgentCommandType, TaskState
from autocoding_agent.ports.database import DatabaseReader, QueryStageError
from autocoding_agent.ports.hermes_skills import HermesSkillService
from autocoding_agent.ports.runtime import (
    RuntimeInterruptedError,
    RuntimePolicyBlockedError,
    RuntimeTurnTimeoutError,
)
from autocoding_agent.ports.structured_runtime import StructuredRuntime
from autocoding_agent.services.database.task_access import TaskDatabaseAccess
from autocoding_agent.services.incident.closing_review import (
    pending_closing_queries,
    review_closing_queries,
)
from autocoding_agent.services.incident.completion import record_outcome
from autocoding_agent.services.incident.continuation import (
    completed_cycle_context,
    continuation_answer,
    record_reinvestigation,
    reinvestigation_reason,
    reopen_completed_cycle,
    unread_incident_materials,
)
from autocoding_agent.services.incident.db_tool_audit import ingest_db_tool_audit
from autocoding_agent.services.incident.decision_review import (
    database_fact_source,
    record_assessment,
)
from autocoding_agent.services.incident.entry_review import (
    WRITE_EVIDENCE_GAP,
    WRITE_REVIEW_HINT,
    defer_unresolved_page_conflict,
    record_page_review,
    restore_verified_page,
    review_entry,
    separate_related_pages,
    validate_decision,
)
from autocoding_agent.services.incident.image_evidence import record_image_evidence
from autocoding_agent.services.incident.model_turn import IncidentModelTurns
from autocoding_agent.services.incident.queries import IncidentQueries
from autocoding_agent.services.incident.report import (
    format_incident_summary,
    incident_query_evidence,
)
from autocoding_agent.services.incident.session_brief import (
    image_evidence_brief,
    incident_round_brief,
    recovered_query_brief,
)
from autocoding_agent.services.incident.tracing import (
    MAX_TRACE_MODEL_FOLLOWUPS,
    MAX_WRITE_REPAIR_ROUNDS,
    batch_writer_question,
    check_trace_request,
    direct_solution,
    open_trace_question,
    record_trace,
    request_finish_trace,
    supported_write_claim,
    trace_progress,
)
from autocoding_agent.services.incident.write_claim import (
    FUNCTION_EVIDENCE_GAP,
    pending_write_evidence,
    public_write_claim,
    publishable_facts,
)
from autocoding_agent.services.incident.write_origin import (
    matches_writer_target,
    reviewed_writer_target,
)
from autocoding_agent.services.investigation.assessment import assessment_progress_text
from autocoding_agent.services.investigation.entry_verification import (
    entry_repair_prompt,
    entry_verification_gaps,
)
from autocoding_agent.services.investigation.path_resolution import (
    absolute_paths_in_text,
    validate_user_source_paths,
)
from autocoding_agent.services.investigation.project_paths import session_roots
from autocoding_agent.services.investigation.project_scope import update_preferred_projects
from autocoding_agent.services.investigation.vision import VisionInvestigation
from autocoding_agent.services.knowledge.business_flow import business_flow_context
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
)
from autocoding_agent.services.task.stop_control import StopControl

logger = logging.getLogger("autocoding_agent.incident.engine")

# 用户明确要求继续追查上游时，方案优先的查询门控让路。
_ROOT_CAUSE_REQUEST = re.compile(
    r"继续追查|继续调查|继续排查|追根因|根因|上游|root cause|upstream", re.I,
)


class IncidentEngine:
    """编排一段只读、以证据为基础的异常处理对话。

    主流程：
    1. 把用户描述和可选截图记录为当前对话轮次；
    2. 检索有界项目知识，并开启一个可审计的 Runtime Run；
    3. 让模型在源码搜索策略约束下定位并阅读页面代码；
    4. 仅由宿主执行模型明确请求的有界只读 SQL；
    5. 把 SQL 证据返回同一调查循环，由模型继续诊断；
    6. 根据证据追问一个关键问题、咨询 Hermes、安全失败或持久化最终结论。

    Runtime 生命周期和知识检索与开发流程共用；本类只保留页面身份、查询阶段和诊断规则等
    异常领域决策。
    """

    def __init__(
        self,
        runtime: StructuredRuntime,
        sessions: IncidentSessionStore,
        database: DatabaseReader | None,
        max_page_query_rounds: int = 2,
        max_business_query_rounds: int = 2,
        max_query_repair_rounds: int = 1,
        database_reference: str | None = None,
        capabilities: IncidentCapabilityStore | None = None,
        model: str = "unknown",
        state_machine: AgentStateMachine | None = None,
        owner_id: str | None = None,
        knowledge_retriever: KnowledgeRetriever | None = None,
        hermes_skills: HermesSkillService | None = None,
        artifact_recorder: ArtifactRecorder | None = None,
        max_hermes_skill_rounds: int = 1,
        compact_phase_prompts: bool = True,
        *,
        database_access: TaskDatabaseAccess | None = None,
        vision_model: str = "",
        scheduler: ExecutionScheduler | None = None,
        stop_control: StopControl | None = None,
        project_registry: dict[str, str] | None = None,
    ) -> None:
        if max_page_query_rounds < 1 or max_page_query_rounds > 5:
            raise ValueError("max_page_query_rounds must be between 1 and 5")
        if max_business_query_rounds < 1 or max_business_query_rounds > 5:
            raise ValueError("max_business_query_rounds must be between 1 and 5")
        if max_query_repair_rounds < 0 or max_query_repair_rounds > 3:
            raise ValueError("max_query_repair_rounds must be between 0 and 3")
        if max_hermes_skill_rounds < 1 or max_hermes_skill_rounds > 2:
            raise ValueError("max_hermes_skill_rounds must be between 1 and 2")
        self.runtime = runtime
        self.sessions = sessions
        self.database = database
        self.max_page_query_rounds = max_page_query_rounds
        self.max_business_query_rounds = max_business_query_rounds
        self.max_query_repair_rounds = max_query_repair_rounds
        self.database_reference = database_reference
        self.database_access = (database_access if database_access is not None
                                else TaskDatabaseAccess(None, database, database_reference))
        self.scheduler = scheduler
        # 兼容直接用旧 SQLite 仓储构造引擎的调用者；应用工厂显式注入停止标记存储。
        self.stop_control = stop_control if stop_control is not None else getattr(
            sessions, "database", None,
        )
        self.capabilities = capabilities
        self.model = model
        self.vision_model = vision_model.strip()
        self.state_machine = state_machine or AgentStateMachine()
        self.owner_id = owner_id or str(uuid4())
        self.runtime_lifecycle = RuntimeLifecycle(
            workflow=ProgressWorkflow.INCIDENT,
            owner_id=self.owner_id,
            save=self.sessions.save,
            stop_requested=self._stop_requested,
        )
        self.project_registry = {
            str(project_id): str(Path(root).expanduser().resolve())
            for project_id, root in (project_registry or {}).items()
            if project_id and root
        }
        self._ingested_audits: dict[str, set[str]] = {}
        self.knowledge_retriever = knowledge_retriever
        self.artifact_recorder = artifact_recorder
        self.hermes = HermesConsultationCoordinator(hermes_skills, artifact_recorder)
        self.max_hermes_skill_rounds = max_hermes_skill_rounds
        self.compact_phase_prompts = compact_phase_prompts

    def _expand_cross_area(self, session: IncidentSession, text: str) -> None:
        """按用户线索只追加一个已登记且调用人可读的区域外项目。"""
        if not self.project_registry:
            return
        allowed = set(getattr(session, "allowed_project_ids", []) or [])
        if not allowed:
            return
        known = set(session.candidate_project_ids) | set(session.expanded_project_ids)
        if session.project:
            known.add(session.project)
        lowered = text.casefold()
        mentioned_paths: set[str] = set()
        for path in absolute_paths_in_text(text):
            try:
                mentioned_paths.add(os.path.normcase(str(path.resolve())))
            except (OSError, RuntimeError):
                continue
        additions: list[tuple[str, str]] = []
        for project_id, root in self.project_registry.items():
            if project_id in known or project_id not in allowed:
                continue
            root_path = Path(root)
            root_value = str(root_path.resolve())
            root_norm = os.path.normcase(root_value)
            path_mentioned = any(
                norm == root_norm or norm.startswith(root_norm + os.sep)
                for norm in mentioned_paths
            )
            name_mentioned = len(project_id) >= 4 and project_id.casefold() in lowered
            if not (path_mentioned or name_mentioned):
                continue
            if root_value not in session.authorized_roots:
                session.authorized_roots.append(root_value)
            session.project_roots[project_id] = root_value
            session.expanded_project_ids.append(project_id)
            self.database_access.bind_project(session, project_id)
            additions.append((project_id, root_value))
        for project_id, root_value in additions:
            session.events.append(AgentEvent(
                type=EventType.PROJECT_SCOPE_EXPANDED,
                actor="host",
                message="按用户线索扩展只读范围到区域外项目。",
                data={"project_id": project_id, "root": root_value},
            ))
            session.events.append(AgentEvent(
                type=EventType.CROSS_AREA_READ,
                actor="host",
                message="区域外项目已加入只读挂载；未开放该区域其他项目。",
                data={
                    "project_id": project_id, "root": root_value,
                    "reason": "user_clue",
                },
            ))

    @exclusive_task
    def start(
        self,
        workspace: str | Path,
        problem: str,
        page_hint: str | None = None,
        *,
        session_id: str | None = None,
        project: str | None = None,
        source: str = "manual",
        external_reference: str | None = None,
        attachments: list[MessageAttachment] | None = None,
        progress_sink: ProgressSink | None = None,
        area_id: str | None = None,
        preferred_project_ids: list[str] | None = None,
        candidate_project_ids: list[str] | None = None,
        authorized_roots: list[str] | None = None,
        project_roots: dict[str, str] | None = None,
        allowed_project_ids: list[str] | None = None,
        project_labels: dict[str, dict[str, str | None]] | None = None,
    ) -> IncidentOutcome:
        canonical = Path(workspace).expanduser().resolve(strict=True)
        if not canonical.is_dir():
            raise ValueError(f"Workspace is not a directory: {canonical}")
        if not problem.strip():
            raise ValueError("Problem description cannot be empty.")
        roots = [
            str(Path(item).expanduser().resolve())
            for item in (authorized_roots or [canonical])
        ]
        if area_id and str(canonical) not in roots:
            raise ValueError("区域会话的工作目录必须包含在授权根中。")
        root_projects = {
            str(project_id): str(Path(root).expanduser().resolve())
            for project_id, root in (project_roots or {}).items()
            if project_id and root and str(Path(root).expanduser().resolve()) in roots
        }
        if not root_projects and candidate_project_ids and len(candidate_project_ids) == len(roots):
            root_projects = dict(zip(candidate_project_ids, roots, strict=True))
        # 只有拥有授权根的项目才进入候选；不能凭项目列表绑定未授权目录的数据源。
        scoped_candidates = [
            project_id for project_id in (candidate_project_ids or [])
            if project_id in root_projects
        ] if root_projects else []
        validated_attachments = validate_attachments(attachments or [])
        session = IncidentSession(
            reasoning_model=self.model if self.model != "unknown" else "",
            vision_model=self.vision_model,
            trace_contract_version=getattr(self.runtime, "incident_trace_version", 0),
            entry_contract_version=getattr(self.runtime, "investigation_entry_version", 0),
            id=session_id or str(uuid4()),
            workspace=str(canonical),
            problem=problem.strip(),
            project=project.strip() if project and project.strip() else None,
            authorized_roots=roots,
            area_id=area_id.strip() if area_id and area_id.strip() else None,
            preferred_project_ids=list(dict.fromkeys(preferred_project_ids or [])),
            candidate_project_ids=list(dict.fromkeys(scoped_candidates)),
            project_roots=root_projects,
            project_labels=dict(project_labels or {}),
            allowed_project_ids=list(dict.fromkeys(
                allowed_project_ids if allowed_project_ids is not None
                else list(self.project_registry)
            )),
            page_hint=page_hint.strip() if page_hint and page_hint.strip() else None,
            database_reference=self.database_reference,
            source=source.strip() or "manual",
            external_reference=external_reference,
            cycle_objective=problem.strip(),
        )
        session.events.append(
            AgentEvent(
                type=EventType.TASK_CREATED,
                message="Created incident investigation task.",
                actor="user",
                data={"state": TaskState.CREATED.value, "workflow": "incident"},
            )
        )
        self.database_access.bind(session)
        self._expand_cross_area(session, problem + "\n" + (page_hint or ""))
        validate_user_source_paths(session_roots(session), problem + "\n" + (page_hint or ""))
        self.sessions.create(session)
        command = AgentCommand(
            task_id=session.id,
            type=AgentCommandType.CREATE_TASK,
            expected_version=session.version,
        )
        message = f"Problem:\n{session.problem}"
        if session.page_hint:
            message += f"\n\nPage hint:\n{session.page_hint}"
        return self._execute(
            session,
            message,
            command,
            validated_attachments,
            progress_sink,
        )

    @exclusive_task
    def send(
        self,
        session_id: str,
        message: str,
        command_id: str | None = None,
        attachments: list[MessageAttachment] | None = None,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> IncidentOutcome:
        session = self.sessions.load(session_id)
        if command_already_completed(session, command_id):
            return self._to_outcome(session)
        if not message.strip():
            raise ValueError("Message cannot be empty.")
        if session.task_state == TaskState.CANCELLED:
            raise ValueError("This incident was cancelled and cannot be reopened.")
        if session.task_state in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}:
            raise ValueError("This incident is paused. Choose an explicit recovery action.")
        self._expand_cross_area(session, message)
        validate_user_source_paths(session_roots(session), message)
        command = AgentCommand(
            id=command_id or str(uuid4()),
            task_id=session.id,
            type=AgentCommandType.SUBMIT_USER_INPUT,
            expected_version=session.version,
        )
        self._ingest_pending_db_audits(session, command.id)
        continuation_context: str | None = None
        if session.task_state == TaskState.COMPLETED:
            continuation_context = completed_cycle_context(session)
            reopen_completed_cycle(session, message.strip(), command)
        return self._execute(
            session,
            message.strip(),
            command,
            validate_attachments(attachments or []),
            progress_sink,
            continuation_context=(continuation_context if not attachments else None),
        )

    @exclusive_task
    def update_project_scope(
        self,
        session_id: str,
        preferred_project_ids: list[str],
    ) -> IncidentOutcome:
        """对话中调整区域优先项目；不放宽只读根目录或区域外扩展权限。"""
        session = self.sessions.load(session_id)
        if any(run.status == RunStatus.STARTED for run in session.runs):
            raise ValueError("任务正在执行，结束后再调整项目选择。")
        if update_preferred_projects(session, preferred_project_ids):
            session.updated_at = utc_now()
            self.sessions.save(session)
        return self._to_outcome(session)

    # 部分旧调用者通过引擎归档上一轮解决方案。
    _reopen_completed_cycle = staticmethod(reopen_completed_cycle)

    def _pause_at_boundary(
        self, session: IncidentSession, command: AgentCommand, *, message: str | None = None,
        budget: bool = False, assessment: WorkflowAssessment | None = None,
    ) -> IncidentOutcome:
        if session.can_finish_trace and self._finish_requested(session):
            return self._complete_direct(session, command)
        session.trace_budget_exhausted = budget
        if budget:
            message = message or "本轮调查预算已用完，已保存进度和证据，可继续调查。"
            if assessment is None:
                assessment = WorkflowAssessment(
                    phase=ProgressPhase.RECOVERING, reason="预算已用完，保存事实后等待用户继续。",
                    evidence=list(session.trace.evidence) if session.trace else [],
                )
            assessment.result = ResultKind.PARTIAL
        host_pause = message is not None
        message = message or ("任务已暂停，已保存对话与执行记录。"
                   "继续时先核对当前状态，不重复执行已确认完成的操作。")
        if host_pause and session.can_finish_trace and session.trace.direct_cause not in message:
            message = f"已核实的直接原因：{session.trace.direct_cause}\n\n{message}"
        session.last_decision = IncidentDecision(
            status=IncidentStatus.FAILED, message=message, assessment=assessment,
        )
        session.status = session.last_decision.status
        session.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=message))
        if session.task_state != TaskState.PAUSED:
            self.state_machine.transition(
                session, TaskState.PAUSED, reason=message, actor="host" if host_pause else "user",
                command_id=command.id, expected_version=session.version,
            )
        complete_command(session, command)
        self.sessions.save(session)
        return self._to_outcome(session)

    def _finish_requested(self, session: IncidentSession) -> bool:
        check = getattr(self.sessions, "trace_finish_requested", None)
        return bool(check and check(session.id, session.cycle_number))

    def request_finish_trace(self, session_id, *, expected_cycle=None, expected_version=None):
        request_finish_trace(
            self.sessions, self.stop_control, session_id, expected_cycle=expected_cycle,
            expected_version=expected_version,
        )

    @exclusive_task
    def finish_trace(
        self, session_id: str, *, command_id: str | None = None, expected_cycle: int | None = None,
        expected_version: int | None = None, progress_sink: ProgressSink | None = None,
    ) -> IncidentOutcome:
        session = self.sessions.load(session_id)
        if command_already_completed(session, command_id):
            return self._to_outcome(session)
        check_trace_request(session, expected_cycle, expected_version)
        command = AgentCommand(
            id=command_id or str(uuid4()), task_id=session.id,
            type=AgentCommandType.SUBMIT_USER_INPUT, expected_version=session.version,
        )
        if session.task_state == TaskState.PAUSED and self.stop_control:
            self.stop_control.clear_stop(session_id)
        return self._complete_direct(session, command, progress_sink, acquire_slot=True)

    def _complete_direct(self, session, command, progress_sink=None, *, acquire_slot=False):
        try:
            decision = direct_solution(session)
        except ValueError:
            return self._invalidate_direct(
                session, command, "直接原因的证据已经变化，已撤销旧结论。请继续核查。",
            )
        records = pending_closing_queries(session, decision)
        if session.task_state != TaskState.INSPECTING:
            self.state_machine.transition(
                session, TaskState.INSPECTING, reason="按已核验事实整理方案。",
                command_id=command.id, expected_version=session.version,
            )
        if records:
            # 运行中的调查已占用执行名额；独立的结束命令仅在需要调用模型时排队。
            def stopped():
                return self._stop_requested(session.id) and not self._finish_requested(session)

            try:
                slot = (self.scheduler.acquire("incident", session.id, session.workspace,
                                               progress_sink=progress_sink, stop_requested=stopped)
                        if acquire_slot and self.scheduler and any(r["sample"] for r in records)
                        else nullcontext())
                with slot:
                    if stopped():
                        raise RuntimeInterruptedError("收尾前已请求停止。")
                    conflict = review_closing_queries(
                        self.runtime, self.runtime_lifecycle, session, command.id, decision,
                        records, progress_sink,
                        finishing_active_turn=self._finish_requested(session),
                    )
                if stopped():
                    raise RuntimeInterruptedError("收尾时已请求停止。")
            except (RuntimeInterruptedError, QueuedTaskStopped):
                return self._pause_at_boundary(session, command,
                                               message="收尾已停止，调查进度已保存。")
            if conflict:
                facts = (
                    publishable_facts(session, session.last_decision.assessment, limit=3)
                    if session.last_decision else []
                )
                progress = (
                    "新增业务数据与原直接原因不一致，原结论已撤回，未提交给开发。\n"
                    + ("已确认事实：" + "；".join(facts) + "\n" if facts else "")
                    + "新增观察与仍不确定：" + conflict + "\n"
                    + "本轮的只读查询记录和脱敏样本已保留，可在诊断详情核对。"
                    "可继续只读调查，或补充现场信息后重新生成结论。"
                )
                return self._invalidate_direct(session, command, progress)
            try:
                # 收尾/排队期间，其他窗口可能改了当初核验过的源码。
                direct_solution(session)
            except ValueError:
                return self._invalidate_direct(
                    session, command, "收尾期间直接原因的证据已变化，请重新核查。",
                )
        session.trace = decision.trace
        session.investigation_entry = session.trace_entry
        session.trace_closed_by_user = True
        session.trace_budget_exhausted = False
        session.status, session.last_decision = decision.status, decision
        session.messages.append(ChatMessage(role=MessageRole.USER, content="结束追查并生成方案"))
        session.messages.append(ChatMessage(
            role=MessageRole.ASSISTANT, content=format_incident_summary(decision, session=session),
        ))
        self._transition_for_decision(session, decision, command.id)
        record_outcome(session, decision, self.capabilities, session.reasoning_model or self.model,
                       command.id, progress_sink)
        complete_command(session, command)
        self.sessions.save(session)
        self._emit_outcome_progress(session, progress_sink)
        return self._to_outcome(session)

    def _invalidate_direct(self, session, command, message):
        """撤销发生冲突的直接结论，使已发出的收束意图不能再次交接旧方案。"""
        session.trace = None
        session.trace_entry = None
        session.trace_budget_exhausted = False
        session.events.append(AgentEvent(
            type=EventType.DECISION_REPAIRED, actor="host", command_id=command.id,
            message=message, data={"policy": "trace_invalidated",
                                   "cycle_number": session.cycle_number},
        ))
        return self._pause_at_boundary(session, command, message=message)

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

    def _ingest_pending_db_audits(self, session, command_id: str) -> None:
        """恢复前补录持久审计中已执行但未回填的查询；查询名唯一可幂等去重。"""
        service = getattr(self.database_access, "service", None)
        data_dir = getattr(getattr(service, "settings", None), "data_dir", None)
        if not data_dir:
            return
        directory = Path(data_dir) / "runtime" / "db-audit"
        if not directory.is_dir():
            return
        ingested: set[str] = set()
        for path in sorted(directory.glob(f"{session.id}-*.jsonl")):
            try:
                ingest_db_tool_audit(session, path, command_id)
                ingested.add(str(path))
            except Exception:
                logger.exception("db_audit_recovery_failed session_id=%s", session.id)
        self._ingested_audits[session.id] = ingested

    def _cleanup_db_audits(self, session) -> None:
        """会话成功落盘后只删除已确认回填的审计；失败文件保留供下一轮补录。"""
        ingested = self._ingested_audits.pop(session.id, set())
        for path_str in ingested:
            Path(path_str).unlink(missing_ok=True)

    @exclusive_task
    def resume(
        self,
        session_id: str,
        action: RecoveryAction | str = RecoveryAction.READ_ONLY_INSPECT,
        *,
        message: str = "",
        attachments: list[MessageAttachment] | None = None,
        command_id: str | None = None,
        expected_version: int | None = None,
        progress_sink: ProgressSink | None = None,
    ) -> IncidentOutcome:
        selected = RecoveryAction(action)
        session = self.sessions.load(session_id)
        if command_already_completed(session, command_id):
            return self._to_outcome(session)
        if expected_version is not None and expected_version != session.version:
            raise StaleTaskVersion("诊断状态版本已变化，请刷新后继续。")
        supplement = message.strip()
        if selected == RecoveryAction.CANCEL:
            if supplement or attachments:
                raise ValueError("取消调查时不能提交补充材料。")
            return self.cancel(session_id, progress_sink=progress_sink)
        if session.task_state not in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}:
            raise ValueError(
                f"Incident state {session.task_state.value} does not require recovery."
            )
        self._expand_cross_area(session, supplement)
        validate_user_source_paths(session_roots(session), supplement)
        validated_attachments = validate_attachments(attachments or [])
        command = AgentCommand(
            id=command_id or str(uuid4()),
            task_id=session.id,
            type=AgentCommandType.RESUME_TASK,
            expected_version=session.version,
        )
        self._ingest_pending_db_audits(session, command.id)
        if session.can_finish_trace and self._finish_requested(session):
            return self._complete_direct(session, command, progress_sink, acquire_slot=True)
        if session.trace_budget_exhausted:
            session.page_budget_start = session.page_query_rounds
            session.business_budget_start = session.business_query_rounds
            session.repair_budget_start = session.query_repair_rounds
        session.trace_budget_exhausted = False
        if self.stop_control is not None:
            self.stop_control.clear_stop(session_id)
        if selected == RecoveryAction.REPLAN:
            self.state_machine.transition(
                session,
                TaskState.REPLANNING,
                reason="The user chose to restart the read-only incident investigation.",
                actor=command.actor,
                command_id=command.id,
                expected_version=command.expected_version,
            )
            self.sessions.save(session)
            command = command.model_copy(update={"expected_version": session.version})
        label, instruction = RECOVERY_CHOICES["incident", selected]
        command.payload["recovery_instruction"] = instruction
        command.payload["has_supplement"] = bool(supplement)
        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.INCIDENT,
                ProgressPhase.RECOVERING,
                task_id=session.id,
            ),
        )
        return self._execute(
            session, supplement or label, command, validated_attachments, progress_sink,
        )

    @exclusive_task
    def cancel(
        self,
        session_id: str,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> IncidentOutcome:
        session = self.sessions.load(session_id)
        if self.state_machine.is_terminal(session.task_state):
            raise ValueError("The incident is already complete or cancelled.")
        if any(run.status == RunStatus.STARTED for run in session.runs):
            raise ValueError("An active incident Runtime must end before cancellation.")
        command = AgentCommand(
            task_id=session.id,
            type=AgentCommandType.CANCEL_TASK,
            expected_version=session.version,
        )
        decision = IncidentDecision(
            status=IncidentStatus.FAILED,
            message="The incident investigation was cancelled by the user.",
        )
        session.status = decision.status
        session.last_decision = decision
        session.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=decision.message))
        session.events.append(
            AgentEvent(
                type=EventType.TASK_FAILED,
                message=decision.message,
                actor="user",
                command_id=command.id,
                data={"cancelled": True, "workflow": "incident"},
            )
        )
        self.state_machine.transition(
            session,
            TaskState.CANCELLED,
            reason=decision.message,
            actor=command.actor,
            command_id=command.id,
            expected_version=command.expected_version,
        )
        complete_command(session, command)
        self.sessions.save(session)
        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.INCIDENT,
                ProgressPhase.FAILED,
                task_id=session.id,
                active=False,
            ),
        )
        return self._to_outcome(session)

    def outcome(self, session_id: str) -> IncidentOutcome:
        return self._to_outcome(self.sessions.load(session_id))

    def get_session(self, session_id: str) -> IncidentSession:
        return self.sessions.load(session_id)

    def list_sessions(self) -> list[IncidentSession]:
        return self.sessions.list()

    @scheduled_turn
    def _execute(
        self,
        session: IncidentSession,
        user_message: str,
        command: AgentCommand,
        attachments: list[MessageAttachment] | None = None,
        progress_sink: ProgressSink | None = None,
        continuation_context: str | None = None,
    ) -> IncidentOutcome:
        """推进一次异常对话，直到补充信息、失败或诊断结果被可靠保存。"""

        # 统一附件输入，后续消息封装和目录授权都使用这份列表。
        attachments = attachments or []
        # 兼容旧版本快照：当时可能把等待确认的候选写入了已验证缓存。
        # 进入新命令前撤销该绑定，不能让新的显式复用标志替旧候选补办确认。
        if (
            session.located_page is not None
            and session.last_decision is not None
            and session.last_decision.status == IncidentStatus.NEEDS_INPUT
            and session.last_decision.page is not None
            and not (
                session.investigation_entry
                and session.investigation_entry.state == "confirmed"
                and session.investigation_entry.source_paths == session.located_page.source_paths
            )
        ):
            session.located_page = None
            session.events.append(
                AgentEvent(
                    type=EventType.DECISION_REPAIRED,
                    message="Discarded a legacy page binding that was still awaiting confirmation.",
                    actor="host",
                    command_id=command.id,
                    data={"repair": "discard_unconfirmed_legacy_page", "workflow": "incident"},
                )
            )
        # 第 1 步：模型读取上下文前，先持久化本轮消息和附件身份信息。
        emit_progress(
            progress_sink,
            ProgressEvent.for_phase(
                ProgressWorkflow.INCIDENT,
                ProgressPhase.PREPARING_CONTEXT,
                task_id=session.id,
            ),
        )
        # 先进入只读调查状态，并校验用户命令对应的状态版本。
        self.state_machine.transition(
            session,
            TaskState.INSPECTING,
            reason="Started an authorized read-only incident investigation turn.",
            actor=command.actor,
            command_id=command.id,
            expected_version=command.expected_version,
        )
        # 保存用户原始输入和附件身份，供历史展示与恢复使用。
        if not any(event.command_id == command.id and event.data.get("scheduled")
                   for event in session.events[-4:]):
            session.messages.append(
                ChatMessage(
                    role=MessageRole.USER,
                    content=user_message,
                    attachments=attachments,
                )
            )
            session.events.append(
                AgentEvent(
                    type=EventType.TURN_STARTED,
                    message="Started incident inspect turn.",
                    actor="host",
                    command_id=command.id,
                    data={
                        "mode": AgentMode.INSPECT.value,
                        "owner_id": self.runtime_lifecycle.owner_id,
                        "owner_pid": os.getpid(),
                        "workflow": "incident",
                        "attachment_count": len(attachments),
                        "attachment_names": [item.name for item in attachments],
                    },
                )
            )
        # 用户消息与恢复指令分开。入口纠正逻辑也能识别本次提交的新线索。
        external_message = user_message
        # Claude 恢复自己的会话；宿主改写过的现场问题只存在于 ACE 对话里。
        previous = session.last_decision
        if (command.type == AgentCommandType.SUBMIT_USER_INPUT and previous
                and previous.status == IncidentStatus.NEEDS_INPUT and previous.question
                and len(session.messages) >= 2
                and session.messages[-2].role == MessageRole.ASSISTANT
                and previous.question in session.messages[-2].content):
            user_message = (f"上一条展示给用户的问题：{previous.question}\n"
                            f"用户对该问题的回复：{user_message}")
        if command.type == AgentCommandType.RESUME_TASK:
            external_message = user_message if command.payload.get("has_supplement") else ""
            user_message = command.payload["recovery_instruction"]
            if external_message:
                user_message += "\n本次用户补充：\n" + external_message
            unread, attachments = unread_incident_materials(session, attachments)
            if unread:
                user_message += "\n已保存、待调查的用户材料：\n" + unread
                external_message = "\n".join(filter(None, (unread, external_message)))
        # pending_message 是下一次模型调用的输入；后续可替换为查询结果或纠错提示。
        images = [item for item in attachments if item.kind == "image"]
        vision = VisionInvestigation(
            session, self.runtime, self.runtime_lifecycle, command.id, progress_sink,
        )
        if session.vision_model:
            attachments = [item for item in attachments if item.kind != "image"]
        try:
            vision.prepare(images)
            pending_message = message_with_attachments(user_message, attachments)
            pending_message += vision.brief(images)
        except RuntimeInterruptedError:
            return self._pause_at_boundary(session, command)
        except RuntimePolicyBlockedError as exc:
            return self._pause_at_boundary(session, command, budget=True, message=str(exc))
        except IncidentAttachmentError as exc:
            return self._fail(session, str(exc), command)
        if command.type == AgentCommandType.RESUME_TASK:
            pending_message += recovery_context(session, incident=True)
            pending_message += recovered_query_brief(session)
        if session.trace and not session.trace.root_cause:
            if command.type != AgentCommandType.RESUME_TASK:
                pending_message += (
                    "\n宿主已核验直接原因：" + session.trace.direct_cause
                    + "。待核查：" + session.trace.next_step
                    + "。沿用有效证据；新线索与原结论冲突时明确说明。"
                )
            emit_progress(progress_sink, ProgressEvent.for_phase(
                ProgressWorkflow.INCIDENT, ProgressPhase.DIAGNOSING_CAUSE, task_id=session.id,
                trace_cycle=session.cycle_number, detail="正在继续核对原因依据。",
            ))
        if images:
            pending_message += (
                " Cite each 图 number, visible clue and role. Different screenshots may show "
                "different pages. Keep only the primary page in page.source_paths and "
                "entry.source_paths; put other verified pages in related_paths and explain "
                "each role in findings."
            )
        attachment_dirs = list(dict.fromkeys(str(Path(item.path).parent) for item in attachments))
        # 第 2 步：简单续聊使用紧凑路由；新的调查会获得有界 RAG 上下文，
        # 绝不把完整索引语料一次性注入模型。
        knowledge_context = ""
        if continuation_context is None:
            knowledge_context = self._retrieve_knowledge(
                session,
                (external_message or (session.trace.next_step if session.trace else "")
                 or session.cycle_objective or session.problem),
                command.id,
                progress_sink,
            )
        # 这些计数和标记限制本条用户命令内的咨询、纠错和总结机会。
        hermes_skill_rounds = 0
        repair_rounds: dict[str, int] = {}
        command_repair_rounds = 0
        bash_disabled = False
        page_correction_used = False
        entry_repair_used = False
        data_fact_reviewed = False
        trace_rechecks = 0
        write_repair_rounds = 0
        assessment_repair_used = False
        solution_gate_used = False
        previous_trace_progress = None
        model_budget_extensions = 0
        budget_closure_requested = False
        first_investigation_turn = True
        catalog_checked = False
        pending_review = None
        model_turns = IncidentModelTurns(
            vision=vision,
            runtime=self.runtime, sessions=self.sessions, database_access=self.database_access,
            capabilities=self.capabilities, hermes=self.hermes,
            runtime_lifecycle=self.runtime_lifecycle, stop_requested=self._stop_requested,
            compact_phase_prompts=self.compact_phase_prompts,
        )
        queries = IncidentQueries(
            database_access=self.database_access, sessions=self.sessions,
            state_machine=self.state_machine, stop_requested=self._stop_requested,
            max_page_query_rounds=session.page_budget_start + self.max_page_query_rounds,
            max_business_query_rounds=(
                session.business_budget_start + self.max_business_query_rounds
            ),
            max_query_repair_rounds=session.repair_budget_start + self.max_query_repair_rounds,
        )

        # 第 3 步：每次循环对应一个可持久化的 Runtime Run。SQL/Hermes 证据可以触发
        # 下一次模型调用，但每个调用边界都可以审计和回放。
        while True:
            # 模型启动前落盘会话与新 Run，确保中断后能识别执行到哪一步。
            session.updated_at = utc_now()
            self.sessions.save(session)
            # 上一轮查询证据已随会话落盘，此时才允许删除临时审计文件。
            self._cleanup_db_audits(session)
            # 先结束提出复核的推理调用，再启动独立识图。复核中断不会改写上一个调用的终态。
            if pending_review is not None:
                try:
                    pending_message = vision.review(pending_review)
                except RuntimeInterruptedError:
                    return self._pause_at_boundary(session, command)
                except RuntimePolicyBlockedError as exc:
                    return self._pause_at_boundary(session, command, budget=True, message=str(exc))
                pending_review = None
            if continuation_context is None and not catalog_checked:
                catalog_checked = True
                try:
                    pending_message += queries.initial_page_catalog(
                        session, external_message, images, command, progress_sink,
                    )
                except RuntimeInterruptedError:
                    return self._pause_at_boundary(session, command)
            run = self.runtime_lifecycle.start(
                session,
                mode=AgentMode.INSPECT.value,
                command_id=command.id,
            )
            self.sessions.save(session)
            emit_progress(
                progress_sink,
                ProgressEvent.for_phase(
                    ProgressWorkflow.INCIDENT,
                    (
                        ProgressPhase.ANALYZING_IMAGE
                        if images and not session.vision_model
                        else ProgressPhase.ANALYZING_REQUEST
                    ),
                    task_id=session.id,
                    detail=(f"已附加 {len(attachments)} 个附件" if attachments else None),
                ),
            )
            try:
                page_repaired = False
                image_decision = None
                # 已完成任务的续聊先判断：旧证据足够回答，还是需要重新调查。
                if continuation_context is not None:
                    route, usage = model_turns.route_followup(
                        session,
                        pending_message,
                        continuation_context,
                        run,
                        command.id,
                        progress_sink,
                    )
                    previous_context = continuation_context
                    reason = reinvestigation_reason(continuation_context, route)
                    continuation_context = None
                    if reason is not None:
                        pending_message = record_reinvestigation(
                            session, route, reason,
                            user_message=user_message, command_id=command.id,
                            run=run, usage=usage, lifecycle=self.runtime_lifecycle,
                        )
                        if previous_context:
                            # 新周期不复用上一轮完整工具历史；用完成摘要重建上下文。
                            # 独立识图只传已有图证，旧版会话仍按路径复读。
                            pending_message = (
                                image_evidence_brief(
                                    session, reuse_previous=route.reuse_verified_page,
                                )
                                + "<previous_cycle_summary>\n" + previous_context
                                + "\n</previous_cycle_summary>\n\n" + pending_message
                            )
                            session.runtime_session_id = None
                        knowledge_context = self._retrieve_knowledge(
                            session,
                            user_message,
                            command.id,
                            progress_sink,
                        )
                        session.updated_at = utc_now()
                        self.sessions.save(session)
                        continue
                    # 无需新增证据时，将紧凑路由的答案转换为统一诊断决定。
                    decision = continuation_answer(session, route)
                else:
                    # 完整调查调用模型，并仅在明确允许复用时补回已验证页面。
                    decision, usage = model_turns.investigate(
                        session,
                        pending_message,
                        attachment_dirs,
                        knowledge_context,
                        run,
                        command.id,
                        progress_sink,
                        [] if session.vision_model else [item.path for item in images],
                        allow_compact=not first_investigation_turn,
                        query_budget_closed=budget_closure_requested,
                        bash_disabled=bash_disabled,
                    )
                    first_investigation_turn = False
                    if not session.vision_model:
                        image_decision = decision.model_copy(deep=True)
                    if vision.wants_review(decision):
                        self.runtime_lifecycle.finish(
                            session, run, status=RunStatus.COMPLETED, reason=None,
                            runtime_session_id=session.runtime_session_id, command_id=command.id,
                            call_summary=decision.call_summary, usage=usage,
                        )
                        session.last_usage = merge_usage(session.last_usage, usage)
                        pending_review = decision.image_review
                        continue
                    decision, page_repaired = restore_verified_page(session, decision)
                call_summary, model_message = decision.call_summary, decision.message
                claim = (public_write_claim(session, decision)
                         if session.trace_contract_version >= 2 else None)
                analysis = decision.assessment.analysis if decision.assessment else None
                target = (reviewed_writer_target(session)
                          if decision.status == IncidentStatus.COMPLETED else None)
                historical = bool(decision.trace
                                  and decision.trace.direct_basis == "historical_write")
                writer_check = historical or bool(target)
                if target and (not matches_writer_target(decision.entry, target)
                               or decision.completion_kind != IncidentCompletionKind.DIAGNOSIS):
                    # 在新入口写入快照前拦住换目标的完成尝试，保留原调查供恢复。
                    scope_gap = (f"本轮正在追查 {target['object']} 的写入来源。"
                                 "本次提交的调查对象或交付类型已改变，已保存进度。"
                                 "继续调查时请沿原数据对象完成原因诊断。" + WRITE_EVIDENCE_GAP)
                    self.runtime_lifecycle.finish(
                        session, run, status=RunStatus.COMPLETED, reason=None,
                        command_id=command.id, model_message=scope_gap, usage=usage,
                        runtime_session_id=run.runtime_session_id or session.runtime_session_id,
                    )
                    session.last_usage = merge_usage(session.last_usage, usage)
                    return self._pause_at_boundary(session, command, message=scope_gap)
                entry_supplied = decision.entry is not None or bool(
                    decision.page and decision.page.unresolved_conflicts
                )
                entry_review = review_entry(
                    session, decision, images, command.id,
                    page_correction_used=page_correction_used, user_message=external_message,
                    entry_correction_used=entry_repair_used,
                )
                decision = entry_review.decision
                blocked_claim = bool(claim and not supported_write_claim(session, decision, claim))
                writer_question = None
                writer_gap = FUNCTION_EVIDENCE_GAP if claim == "function" else WRITE_EVIDENCE_GAP
                if blocked_claim:
                    link = decision.trace.write_link if decision.trace else None
                    if link and link.operation_effect:
                        writer_gap = (
                            f"请核对本案操作日志的写后值 {link.operation_effect} 与目标状态 "
                            f"{link.state_effect}，并确认两者属于同一条变更。"
                        )
                    if claim == "execution":
                        writer_question = batch_writer_question(session, decision)
                    decision = pending_write_evidence(
                        session, decision, gap=writer_gap, writer_question=writer_question,
                    )
                    if writer_question:
                        # 只更新待核事项。直接原因、其证据和根因等级保持各自的核验结果。
                        session.trace.next_step = writer_question
                        session.trace.field_question = writer_question
                    call_summary, model_message, analysis = None, decision.message, None
                    writer_check = True
            except RuntimePolicyBlockedError as exc:
                # 第 4 步：源码搜索范围过大时，最多自动进行一次有界纠正。
                budget_exhausted = exc.policy in {
                    "source_search_budget", "model_call_budget", "tool_output_budget",
                }
                self.runtime_lifecycle.finish(
                    session,
                    run,
                    status=RunStatus.INTERRUPTED if budget_exhausted else RunStatus.FAILED,
                    reason=str(exc),
                    command_id=command.id,
                )
                if exc.policy == "model_call_budget" and exc.operation != "model_cost":
                    progress = trace_progress(session)
                    runtime_settings = getattr(self.runtime, "settings", None) or get_settings()
                    extension_limit = getattr(
                        runtime_settings, "agent_model_call_extensions",
                        get_settings().agent_model_call_extensions,
                    )
                    if (
                        model_budget_extensions < extension_limit
                        and progress and progress != previous_trace_progress
                    ):
                        model_budget_extensions += 1
                        vision.calls = 0  # 仅延长次数，费用继续累计。
                        previous_trace_progress = progress
                        session.events.append(
                            AgentEvent(
                                type=EventType.POLICY_REPAIR_REQUESTED,
                                message="Extended the model-call budget because evidence advanced.",
                                actor="host",
                                command_id=command.id,
                                correlation_id=run.id,
                                data={
                                    "policy": "model_call_budget_extension",
                                    "extension": model_budget_extensions,
                                    "workflow": "incident",
                                },
                            )
                        )
                        pending_message = (
                            "本轮模型调用预算已按调查进展自动延长。继续使用已有证据调查，"
                            "不要重复读取或查询已经核对过的内容。"
                        )
                        session.updated_at = utc_now()
                        self.sessions.save(session)
                        continue
                if budget_exhausted:
                    return self._pause_at_boundary(
                        session, command, budget=True,
                        message=(
                            str(exc)
                            if exc.policy in {"model_call_budget", "tool_output_budget"}
                            else "本轮源码调查预算已用完，已保存读取和搜索记录。"
                                 "继续时无需重复提供页面路径。"
                        ),
                    )
                if exc.policy == "bounded_command":
                    # 被拦截的命令未执行，属于可自动纠正的工具错误，不能暂停整轮调查。
                    if bash_disabled:
                        return self._pause_at_boundary(
                            session, command,
                            message=(
                                "ACE 本轮已关闭 Bash，但调查仍请求被拦截的命令，已保存调查进展。"
                            ),
                        )
                    if exc.retryable and command_repair_rounds < MAX_COMMAND_REPAIR_ROUNDS:
                        command_repair_rounds += 1
                        event_message = (
                            "Requested one bounded correction after a blocked Bash command."
                        )
                        agent_note = (
                            "ACE 拦截了一条不在只读白名单内的命令，未采纳该次结果；"
                            "正在自动要求 Agent 改用允许的只读命令。"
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
                            "ACE 多次拦截白名单外 Bash 命令，本轮后续已关闭 Bash 工具；"
                            "正在要求 Agent 仅基于已有证据给出决策或向用户确认缺失信息。"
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
                                "workflow": "incident",
                            },
                        )
                    )
                    session.messages.append(
                        ChatMessage(role=MessageRole.SYSTEM, content=agent_note)
                    )
                    session.updated_at = utc_now()
                    self.sessions.save(session)
                    continue
                policy_rounds = repair_rounds.get(exc.policy, 0)
                if (
                    not exc.retryable
                    or policy_rounds >= MAX_SEARCH_REPAIR_ROUNDS
                    or sum(repair_rounds.values()) >= MAX_REPAIR_ROUNDS_PER_RUN
                ):
                    if exc.policy == "invalid_decision":
                        pause = decision_pause_message(exc.reason)
                    else:
                        pause = search_policy_pause_message(exc.operation, exc.reason)
                    return self._pause_at_boundary(session, command, message=pause)
                repair_rounds[exc.policy] = policy_rounds + 1
                if exc.policy == "invalid_decision":
                    event_message = (
                        "Requested one correction after an invalid structured decision."
                    )
                    agent_note = (
                        "ACE 拒绝了上一轮的决策输出：结构不符合契约，未被采纳；"
                        "正在自动要求 Agent 重新提交修正后的决策。"
                    )
                    pending_message = decision_repair_prompt(exc.reason)
                else:
                    event_message = (
                        "Requested one bounded correction after a blocked source search."
                    )
                    agent_note = (
                        "ACE 拦截了一次范围不合规的源码搜索，未采纳该次搜索结果；"
                        "正在自动要求 Agent 缩小范围后继续调查。"
                    )
                    pending_message = search_policy_repair_prompt(exc.operation, exc.reason)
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
                            "workflow": "incident",
                        },
                    )
                )
                session.messages.append(
                    ChatMessage(role=MessageRole.SYSTEM, content=agent_note)
                )
                session.updated_at = utc_now()
                self.sessions.save(session)
                continue
            except (RuntimeInterruptedError, RuntimeTurnTimeoutError) as exc:
                self.runtime_lifecycle.finish(
                    session, run, status=RunStatus.INTERRUPTED, reason=str(exc),
                    command_id=command.id,
                )
                message = None
                if isinstance(exc, RuntimeTurnTimeoutError):
                    message = "本轮只读诊断调用模型超时，调查记录已保存。可手动继续调查。"
                return self._pause_at_boundary(session, command, message=message)
            except Exception as exc:
                self.runtime_lifecycle.finish(
                    session,
                    run,
                    status=RunStatus.FAILED,
                    reason=str(exc),
                    command_id=command.id,
                )
                self.sessions.save(session)
                return self._fail(session, str(exc), command)

            # 一个通过校验的 Runtime 决策表示上一次纠错链已经结束；后续独立模型轮次
            # 可以重新获得一次有界纠正机会。
            repair_rounds = {}
            command_repair_rounds = 0
            bash_disabled = False
            if (decision.assessment is None and not assessment_repair_used
                    and getattr(self.runtime, "incident_assessment_version", 0) >= 1
                    and decision.status == IncidentStatus.COMPLETED
                    and decision.completion_kind == IncidentCompletionKind.DIAGNOSIS):
                # 最终归因需要依据。现场澄清直接展示，避免为补格式而额外调用模型。
                assessment_repair_used = True
                self.runtime_lifecycle.finish(
                    session, run, status=RunStatus.COMPLETED, reason=None,
                    command_id=command.id, model_message="诊断结论正在补齐证据依据。",
                    usage=usage,
                    runtime_session_id=run.runtime_session_id or session.runtime_session_id,
                )
                session.last_usage = merge_usage(session.last_usage, usage)
                session.events.append(AgentEvent(
                    type=EventType.POLICY_REPAIR_REQUESTED,
                    message="Requested a bounded correction for a decision without assessment.",
                    actor="host", command_id=command.id, correlation_id=run.id,
                    data={"policy": "assessment_contract", "repair_round": 1,
                          "workflow": "incident"},
                ))
                session.messages.append(ChatMessage(
                    role=MessageRole.SYSTEM,
                    content="模型回复缺少阶段评估，正在自动补齐一次；不重复已完成的读取或查询。",
                ))
                session.last_decision = None
                session.status = None
                pending_message = (
                    "Your previous structured result omitted assessment. Keep the same status, "
                    "findings and conclusion, and do not repeat reads or queries. Return "
                    "assessment with phase, reason, confirmed, missing, user_questions, "
                    "causal_chain, verification_pending and result. State only evidence you "
                    "actually obtained; use unspecified-level certainty when a gap remains."
                )
                session.updated_at = utc_now()
                self.sessions.save(session)
                continue
            trace_before = session.trace
            trace_accepted = record_trace(
                session, decision, command.id, entry_supplied=entry_supplied,
            )
            field_question = decision.question or (decision.trace and decision.trace.field_question)
            if decision.trace is not None:
                # 仅宿主核验后的引用可进入报告或任务快照。
                decision.trace = session.trace if trace_accepted else None
            root_confirmed = trace_accepted and session.trace.root_cause is not None
            if (historical and not root_confirmed and decision.entry
                    and decision.entry.kind == "data" and decision.entry.state == "confirmed"
                    and decision.entry.data_source
                    and decision.entry.data_object and not reviewed_writer_target(session)):
                # 模型自行识别并开始写入溯源时，同样保留该目标供后续轮次和断点恢复使用。
                session.events.append(AgentEvent(
                    type=EventType.DECISION_RECORDED, actor="host", command_id=command.id,
                    message="已确认本轮追查的数据对象，写入来源仍待核对。",
                    data={"writer_target": {"source": decision.entry.data_source,
                                            "object": decision.entry.data_object}},
                ))
            if root_confirmed and session.trace.direct_basis == "historical_write":
                # 完成消息与过程面板使用同一级别，避免把功能归因显示成一次具体执行。
                call_summary, model_message = None, decision.message
            if (not root_confirmed and (session.trace_contract_version or session.trace)
                    and decision.completion_kind == IncidentCompletionKind.DIAGNOSIS
                    and (decision.status == IncidentStatus.COMPLETED or entry_review.writer_retry)):
                # 调用小结和阶段评估都会进入公开调查记录，二者共同反映宿主实际核验的范围。
                trace = None if entry_review.writer_retry else session.trace
                gap = trace.next_step if trace and trace.next_step else (
                    WRITE_EVIDENCE_GAP if writer_check or entry_review.writer_retry
                    else "核对本次实际触发条件及其证据。"
                )
                call_summary = None
                model_message = "根因尚待核实：" + gap
                analysis = None
                if decision.assessment:
                    decision.assessment.analysis = None
                    decision.assessment.confirmed = [trace.direct_cause[:240]] if trace else []
                    decision.assessment.result = ResultKind.PARTIAL
                    decision.assessment.reason = model_message[:240]
                    decision.assessment.causal_chain = []
                    if gap[:240] not in decision.assessment.missing:
                        decision.assessment.missing = [gap[:240], *decision.assessment.missing[:5]]
                if (trace and trace.next_step and field_question and not budget_closure_requested
                        and decision.clarification_kind not in {"database_fact", "source_fact"}):
                    decision = open_trace_question(decision, trace, field_question)
            if analysis is not None:
                session.task_analysis = analysis.model_copy(deep=True)
            record_assessment(
                session, decision, self.database_access, command.id, progress_sink,
                root_already_bound=root_confirmed,
            )

            record_page_review(
                session, entry_review, page_repaired=page_repaired,
                command_id=command.id, run_id=run.id,
            )
            if image_decision is not None:
                record_image_evidence(session, image_decision, images)

            self.runtime_lifecycle.finish(
                session,
                run,
                status=RunStatus.COMPLETED,
                reason=None,
                command_id=command.id,
                runtime_session_id=run.runtime_session_id or session.runtime_session_id,
                call_summary=call_summary, model_message=model_message, usage=usage,
            )

            # 汇总模型用量和决定摘要；Run 完成不代表整个调查已经结束。
            session.last_usage = merge_usage(session.last_usage, usage)
            session.updated_at = utc_now()
            session.events.append(
                AgentEvent(
                    type=EventType.RUNTIME_FINISHED,
                    message="Incident Runtime returned a validated structured decision.",
                    actor="model",
                    command_id=command.id,
                    correlation_id=run.id,
                    data={"status": decision.status.value, "workflow": "incident"},
                )
            )
            session.events.append(
                AgentEvent(
                    type=EventType.DECISION_RECORDED,
                    message=f"Recorded incident {decision.status.value} decision.",
                    actor="model",
                    command_id=command.id,
                    correlation_id=run.id,
                    data={
                        "decision_type": decision.status.value,
                        "completion_kind": decision.completion_kind.value,
                        "confidence": decision.confidence,
                        "page_paths": (
                            [*decision.page.source_paths, *decision.page.related_paths]
                            if decision.page is not None
                            else []
                        ),
                    },
                )
            )
            if trace_before and session.trace is None:
                self.sessions.save(session)
                emit_progress(progress_sink, ProgressEvent.for_phase(
                    ProgressWorkflow.INCIDENT, ProgressPhase.DIAGNOSING_CAUSE,
                    task_id=session.id, trace_invalidated=True,
                    detail="原直接原因依据已失效，正在核对。",
                ))
            if trace_accepted:
                self.sessions.save(session)
                if session.can_finish_trace:
                    emit_progress(progress_sink, ProgressEvent.for_phase(
                        ProgressWorkflow.INCIDENT, ProgressPhase.DIAGNOSING_CAUSE,
                        task_id=session.id, trace_cycle=session.cycle_number,
                        detail="直接原因已确认，正在核对待查事实。",
                    ))
            if session.can_finish_trace and self._finish_requested(session):
                return self._complete_direct(session, command, progress_sink)
            if budget_closure_requested and not root_confirmed:
                return self._pause_at_boundary(
                    session, command, budget=True, assessment=decision.assessment,
                    message="本轮预算已用完。" + (writer_question or writer_gap)
                    if writer_check else None,
                )
            # 现场问题已经具体到一条候选写入语句；补证后仍停在同一批证据就交给用户。
            ask_about_write = writer_question and previous_trace_progress == trace_progress(session)
            if ((decision.status == IncidentStatus.COMPLETED or (
                    blocked_claim and decision.status == IncidentStatus.NEEDS_INPUT
                    and not ask_about_write))
                    and decision.completion_kind == IncidentCompletionKind.DIAGNOSIS
                    and (session.trace_contract_version or session.trace)
                    and not root_confirmed):
                if self._stop_requested(session.id):
                    return self._pause_at_boundary(session, command)
                progress = trace_progress(session)
                if previous_trace_progress == progress:
                    return self._pause_at_boundary(
                        session, command,
                        message=("本轮未取得可核验的新依据，已保存调查进展。下一步："
                                 + (writer_gap if writer_check else
                                    session.trace.next_step if session.trace else
                                    "核对本次报错的实际触发条件及代码或查询引用。")),
                    )
                previous_trace_progress = progress
                # 提前收束与写入归因退回分别计数：被归因规则退回不占用补证预算。
                if decision.status == IncidentStatus.COMPLETED:
                    if trace_rechecks >= MAX_TRACE_MODEL_FOLLOWUPS:
                        return self._pause_at_boundary(
                            session, command, budget=True,
                            message=("本轮补证预算已用完。" + WRITE_EVIDENCE_GAP
                                     if writer_check else None),
                        )
                    trace_rechecks += 1
                else:
                    if write_repair_rounds >= MAX_WRITE_REPAIR_ROUNDS:
                        return self._pause_at_boundary(
                            session, command,
                            message="写入证据仍不足，已保存调查进展。" + writer_gap,
                        )
                    write_repair_rounds += 1
                pending_message = WRITE_REVIEW_HINT if writer_check else (
                    "区分首次异常与重试症状。仅将已经证实的触发条件写入 trace.direct_cause；"
                    "按用户原问题复核待查事实，仍可自行取证就查询实际报错分支或写入方。"
                    "业务流转文档为空、不相关或不足时先沿本案源码核查；若仅缺现场事实，"
                    "返回 needs_input，用 question 说明需要哪条异常或上游操作。"
                    "已核对的独立上游证据用 upstream_confirmed 和 root_evidence。"
                    "改判 local_confirmed 时填 gap_resolution：原 next_step、消解依据、"
                    "引用的源码路径:行号（数据入口可用查询名和结果字段）。"
                )
                if blocked_claim and claim == "function":
                    pending_message = (
                        "只重新核对写入来源这一项。若问题是页面怎样写入、为何读取键不匹配，"
                        "列出生产和读取分支、涉及的表字段、关联的查询，write_claim 留空。"
                        "结合本案样本说明已能回答的部分；未查到的历史行只列为待查。"
                        "只有指认本案历史记录由某功能写入才声明 function，并引用操作侧证据。"
                        "沿用已读代码和现有查询。"
                    )
                elif blocked_claim:
                    pending_message += (
                        " 先逐行核对行标识、状态、记录产生时间与操作时间。"
                        "早于目标行的日志不能解释该行；"
                        "继续查实际写入目标表的其他路径，包括不写这张日志表的代码。"
                        "已证实的页面拦截条件可作为直接原因。若只有现场能补证，仅询问可区分来源的材料。"
                        "未关联本次变更流水时，不得将操作动机作为澄清选择。"
                    )
                if session.trace:
                    pending_message += " 已确认：" + session.trace.direct_cause
                    pending_message += "；下一步：" + session.trace.next_step
                self.sessions.save(session)
                continue
            source_id = database_fact_source(session, decision, entry_review, self.database_access)
            if source_id:
                question = decision.question or decision.message
                if data_fact_reviewed:
                    return self._pause_at_boundary(session, command, message=(
                        f"已定位待核实的数据问题（数据源 {source_id}）：{question}\n"
                        "本次自动取证未取得足够证据，可继续调查。"
                    ))
                data_fact_reviewed = True
                pending_message = (
                    f"核实绑定数据源 {source_id} 的数据库事实：{question}。"
                    "先复用本周期同一环境、相同条件下的已核实结果。仅有查询名称或行数不足以回答具体取值。"
                    "若仍有业务查询预算，请按需提交 query_required/business_data，"
                    "明确数据源并使用有界只读查询。预算已耗尽时给出部分结论和证据缺口。"
                    "若缺少现场条件、环境或业务选择，请用 "
                    "environment、business_choice 或 other "
                    "标记 clarification_kind，并仅询问该项。"
                )
                session.events.append(AgentEvent(
                    type=EventType.POLICY_REPAIR_REQUESTED, message="由 ACE 核实数据库事实。",
                    command_id=command.id, correlation_id=run.id,
                    data={"policy": "database_fact", "datasource_id": source_id},
                ))
                self.sessions.save(session)
                continue
            if entry_review.retry_entry:
                checked = decision.entry
                gaps = entry_verification_gaps(checked) if checked else ["入口线索待核验。"]
                if entry_repair_used:
                    return self._pause_at_boundary(session, command, message=(
                        "当前阻塞：ACE 尚未完成入口证据核验，暂未形成可信的诊断结论。\n"
                        + "\n".join(gaps)
                        + "\n无需重复说明需求。可点击继续任务，让 ACE 核对这些记录。"
                        + ("\n" + WRITE_EVIDENCE_GAP if entry_review.writer_retry else "")
                    ))
                entry_repair_used = True
                pending_message = entry_review.retry_hint or entry_repair_prompt(checked)
                if len(images) > 1:
                    pending_message += (
                        "\nIdentify the primary page in both entry and page.source_paths. "
                        "Report other pages with image numbers, roles and related_paths. "
                        "Reuse successful reads. Keep actual page identity conflicts explicit."
                    )
                session.events.append(AgentEvent(
                    type=EventType.POLICY_REPAIR_REQUESTED,
                    message="正在补齐入口证据关联，尚未执行该决策的业务查询。",
                    command_id=command.id, correlation_id=run.id,
                    data={"policy": "investigation_entry", "repair_round": 1, "missing": gaps,
                          **({"query_review_source": entry_review.query_review_source,
                              "reviewed_page_paths": checked.source_paths}
                             if entry_review.query_review_source else {}),
                          **({"writer_target": {"source": checked.data_source,
                                               "object": checked.data_object}}
                             if entry_review.writer_retry else {})},
                ))
                emit_progress(progress_sink, ProgressEvent.for_phase(
                    ProgressWorkflow.INCIDENT,
                    ProgressPhase.INSPECTING_CODE if entry_review.retry_hint
                    else ProgressPhase.VERIFYING_PAGE,
                    task_id=session.id, detail="正在核对已有读取记录和缺失证据，无需重复说明需求。",
                ))
                self.sessions.save(session)
                continue
            if entry_review.retry_page:
                # 页面可能已经在工具上下文中核实，仅结构化响应漏填。每个用户命令只补问
                # 模型一次，不执行被拒绝的 SQL，不猜路径，也不立即把格式问题转嫁给用户。
                page_correction_used = True
                pending_message = (
                    "The host could not accept your last decision: page was omitted and no "
                    "explicitly reusable, host-accepted page is available. No business SQL "
                    "from that decision was executed. Correct the structured response using "
                    "the page evidence you already read: include page.name, workspace-relative "
                    "source_paths, matched_evidence, and any page-identity conflicts. A "
                    "reuse_verified_page flag is not a substitute for a newly verified page. "
                    "Do not repeat existing queries or invent paths. If actual identity evidence "
                    "is insufficient, return needs_input with a focused question. Missing "
                    "production evidence belongs in findings/question, not page conflicts."
                )
                session.messages.append(
                    ChatMessage(
                        role=MessageRole.SYSTEM,
                        content=(
                            "Agent 漏填页面证据，正在进行一次有界补全；尚未执行该决策中的业务 SQL。"
                        ),
                    )
                )
                continue
            # 第 6 步：Hermes 只提供候选经验，结果必须返回主模型核验，不能直接形成结论。
            if self._stop_requested(session.id) and not (
                root_confirmed and self._finish_requested(session)
            ):
                session.messages.append(ChatMessage(
                    role=MessageRole.ASSISTANT, content=decision.message,
                ))
                return self._pause_at_boundary(session, command)
            if decision.status == IncidentStatus.HERMES_SKILL_REQUIRED:
                if hermes_skill_rounds >= self.max_hermes_skill_rounds:
                    return self._fail(
                        session,
                        "The model repeatedly requested Hermes after the bounded consultation "
                        "budget was exhausted.",
                        command,
                    )
                request = decision.hermes_skill
                if request is None:
                    return self._fail(
                        session,
                        "The model requested Hermes without a structured skill request.",
                        command,
                    )
                hermes_skill_rounds += 1
                pending_message = self.hermes.consult_for_turn(
                    session, request, command_id=command.id,
                    workflow=self.runtime_lifecycle.workflow, progress_sink=progress_sink,
                )
                session.last_decision = None
                session.status = None
                session.updated_at = utc_now()
                self.sessions.save(session)
                continue

            # 决策里已经写了方案，却仍要查库：先交付方案；继续查需要用户明确要求或具体缺口。
            if (decision.status == IncidentStatus.QUERY_REQUIRED
                    and session.can_finish_trace and decision.recommended_actions
                    and not solution_gate_used
                    and not _ROOT_CAUSE_REQUEST.search(external_message or "")
                    and not (decision.assessment and decision.assessment.missing)):
                solution_gate_used = True
                session.events.append(AgentEvent(
                    type=EventType.POLICY_REPAIR_REQUESTED,
                    message="Requested a solution-first response before another query.",
                    actor="host", command_id=command.id, correlation_id=run.id,
                    data={"policy": "solution_first", "repair_round": 1,
                          "workflow": "incident"},
                ))
                session.messages.append(ChatMessage(
                    role=MessageRole.SYSTEM,
                    content="已有可核验的直接原因，正在要求先交付结论和方案；本次查询未执行。",
                ))
                pending_message = (
                    "You already have a verified direct cause. Return the conclusion and a "
                    "concrete solution now: conclusion, direct cause, numbered solution steps, "
                    "causal chain, verified references and open checks. Do not request another "
                    "query unless the user asked to continue root-cause investigation or you "
                    "name a remaining gap in assessment.missing that would change the conclusion."
                )
                session.last_decision = None
                session.status = None
                session.updated_at = utc_now()
                self.sessions.save(session)
                continue
            # 接受当前决定并转换任务状态；查询决定稍后由宿主自动执行。
            session.last_decision = decision
            session.status = decision.status
            session.messages.append(
                ChatMessage(
                    role=MessageRole.ASSISTANT,
                    content=(
                        "Agent 已形成最小只读查询计划，正在自动核对数据库证据。"
                        if decision.status == IncidentStatus.QUERY_REQUIRED
                        else format_incident_summary(decision, session=session)
                    ),
                )
            )
            self._transition_for_decision(session, decision, command.id)

            # 第 7 步：非查询决策会结束当前命令；若任务完成则沉淀异常能力。
            # 查询决策则进入受保护的只读 SQL 分支。
            if decision.status != IncidentStatus.QUERY_REQUIRED:
                record_outcome(
                    session, decision, self.capabilities, session.reasoning_model or self.model,
                    command.id, progress_sink,
                )
                # 保存命令回执和最终快照，结束本次输入并返回界面结果。
                complete_command(session, command)
                self.sessions.save(session)
                if session.can_finish_trace and self._finish_requested(session):
                    return self.finish_trace(session.id, expected_cycle=session.cycle_number,
                                             progress_sink=progress_sink)
                self._emit_outcome_progress(session, progress_sink)
                return self._to_outcome(session)

            event_start = len(session.events)
            try:
                pending_message, budget_closure_requested = queries.run(
                    session, decision, command, progress_sink,
                )
            except RuntimeInterruptedError:
                return self._pause_at_boundary(session, command)
            except QueryStageError as exc:
                return self._fail(session, str(exc), command)
            # 查询结果已经回灌到 pending_message；下一轮换新会话，避免把本周期
            # 之前的完整工具历史再次读入。brief 保留入口、trace、查询元数据、样本和图证。
            session.runtime_session_id = None
            # 只排除这次计划实际回传的成功批次（含部分成功）。失败和额度耗尽时不推测。
            delivered_event_id = next((
                event.id for event in session.events[event_start:]
                if event.type == EventType.DATABASE_QUERIES_EXECUTED
                and event.actor == "host" and event.command_id == command.id
            ), None)
            pending_message = incident_round_brief(
                session, reason="query round completed", allow_review=not vision.reviewed,
                delivered_event_id=delivered_event_id, assessment=decision.assessment,
                latest_input=(
                    external_message if command.type != AgentCommandType.CREATE_TASK else ""
                ),
                image_ids={image.id for image in images},
            ) + pending_message

    def _transition_for_decision(
        self,
        session: IncidentSession,
        decision: IncidentDecision,
        command_id: str,
    ) -> None:
        target, reason = {
            IncidentStatus.NEEDS_INPUT: (
                TaskState.WAITING_INPUT,
                "The incident Agent needs one focused user input.",
            ),
            IncidentStatus.QUERY_REQUIRED: (
                TaskState.QUERYING_DATA,
                "The incident Agent produced a bounded read-only SQL plan for host execution.",
            ),
            IncidentStatus.COMPLETED: (
                TaskState.COMPLETED,
                (
                    "The incident Agent verified the requested page and source location."
                    if decision.completion_kind == IncidentCompletionKind.PAGE_LOCATION
                    else "The incident Agent returned an evidence-backed diagnosis."
                ),
            ),
            IncidentStatus.FAILED: (
                TaskState.FAILED,
                decision.message or "The incident investigation failed.",
            ),
        }[decision.status]
        self.state_machine.transition(
            session,
            target,
            reason=reason,
            actor=(
                "model"
                if decision.status in {IncidentStatus.COMPLETED, IncidentStatus.FAILED}
                else "host"
            ),
            command_id=command_id,
            expected_version=session.version,
        )

    _separate_related_pages = staticmethod(separate_related_pages)

    def _retrieve_knowledge(
        self,
        session: IncidentSession,
        query: str,
        command_id: str,
        progress_sink: ProgressSink | None = None,
    ) -> str:
        context = retrieve_knowledge_context(
            self.knowledge_retriever,
            session,
            query,
            domain=KnowledgeDomain.INCIDENT,
            workflow=ProgressWorkflow.INCIDENT,
            command_id=command_id,
            progress_sink=progress_sink,
        )
        # 追查上游时才补充涉及项目既有的业务流程与数据流转文档。
        if session.trace is not None:
            projects = list(dict.fromkeys(
                list(session.touched_project_ids)
                or list(session.preferred_project_ids)
                or list(session.candidate_project_ids)
                or ([session.project] if session.project else [])
            ))
            business = business_flow_context(session, projects)
            if business:
                context = f"{context}\n{business}".strip()
        return context

    _restore_verified_page = staticmethod(restore_verified_page)

    _defer_unresolved_page_conflict = staticmethod(defer_unresolved_page_conflict)

    _validate_decision = staticmethod(validate_decision)

    def _fail(
        self,
        session: IncidentSession,
        message: str,
        command: AgentCommand,
    ) -> IncidentOutcome:
        decision = IncidentDecision(
            status=IncidentStatus.FAILED,
            message=message or "Unknown error",
        )
        session.last_decision = decision
        session.status = decision.status
        session.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content=decision.message))
        session.events.append(
            AgentEvent(
                type=EventType.DECISION_RECORDED,
                message="Recorded host incident failure decision.",
                actor="host",
                command_id=command.id,
                data={"decision_type": IncidentStatus.FAILED.value},
            )
        )
        session.events.append(
            AgentEvent(
                type=EventType.TASK_FAILED,
                message=decision.message,
                actor="host",
                command_id=command.id,
                data={"workflow": "incident"},
            )
        )
        self.state_machine.transition(
            session,
            TaskState.FAILED,
            reason=decision.message,
            actor="host",
            command_id=command.id,
            expected_version=session.version,
        )
        session.updated_at = utc_now()
        complete_command(session, command)
        self.sessions.save(session)
        return self._to_outcome(session)

    @staticmethod
    def _emit_outcome_progress(
        session: IncidentSession,
        progress_sink: ProgressSink | None,
    ) -> None:
        phase = {
            IncidentStatus.NEEDS_INPUT: ProgressPhase.WAITING_INPUT,
            IncidentStatus.QUERY_REQUIRED: ProgressPhase.QUERYING_DATABASE,
            IncidentStatus.COMPLETED: ProgressPhase.COMPLETED,
            IncidentStatus.FAILED: ProgressPhase.FAILED,
        }.get(session.status, ProgressPhase.FAILED)
        assessment = session.last_decision.assessment if session.last_decision else None
        event = ProgressEvent.for_phase(
            ProgressWorkflow.INCIDENT,
            phase,
            task_id=session.id,
            active=False,
            assessment_summary=assessment_progress_text(assessment),
        )
        if phase == ProgressPhase.COMPLETED and assessment:
            event.label = RESULT_LABELS[assessment.result]
        emit_progress(progress_sink, event)

    @staticmethod
    def _to_outcome(session: IncidentSession) -> IncidentOutcome:
        decision = session.last_decision
        if decision is None or session.status is None:
            raise ValueError(f"Incident session {session.id} has no outcome yet.")
        return IncidentOutcome(
            session_id=session.id,
            workspace=session.workspace,
            trace=session.trace, trace_budget_exhausted=session.trace_budget_exhausted,
            can_finish_trace=session.can_finish_trace,
            query_evidence=incident_query_evidence(session, include_definitions=False),
            status=session.status,
            assessment=decision.assessment,
            completion_kind=decision.completion_kind,
            task_state=session.task_state,
            cycle_number=session.cycle_number,
            message=format_incident_summary(decision, session=session),
            question=decision.question,
            entry=session.investigation_entry,
            page=decision.page,
            diagnosis=decision.diagnosis,
            findings=decision.findings,
            recommended_actions=decision.recommended_actions,
            confidence=decision.confidence,
            automation_candidate=decision.automation_candidate,
            query_observations=session.query_observations[session.cycle_query_observation_start :],
            hermes_skill_observations=session.hermes_skill_observations[
                session.cycle_hermes_observation_start :
            ],
            capability_document=session.capability_document,
            usage=session.last_usage,
            events=session.events,
            artifacts=session.artifacts,
        )
