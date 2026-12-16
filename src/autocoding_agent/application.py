"""Platform-independent application facade used by CLI, UI, and future adapters."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import uuid4

from autocoding_agent.adapters.capability_store import CapabilityStore
from autocoding_agent.adapters.claude_code import ClaudeCodeRuntime
from autocoding_agent.adapters.execution_scheduler import ExecutionScheduler, QueuedTaskStopped
from autocoding_agent.adapters.hermes_skills import build_configured_hermes_service
from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.adapters.sqlite_task_store import SQLiteTaskStore
from autocoding_agent.adapters.task_artifact_store import TaskArtifactStore
from autocoding_agent.adapters.workspace_snapshot import GitWorkspaceObserver
from autocoding_agent.config import Settings, get_settings
from autocoding_agent.core.artifacts.models import ArtifactRecord
from autocoding_agent.core.artifacts.recorder import ArtifactRecorder
from autocoding_agent.core.policies import ExecutionPolicy
from autocoding_agent.core.recovery.manager import RecoveryManager
from autocoding_agent.core.session_history import SessionSummary, project_summaries
from autocoding_agent.core.state_machine.machine import AgentStateMachine
from autocoding_agent.development.flow import AgentEngine
from autocoding_agent.git_version import GitTarget, GitVersionService
from autocoding_agent.knowledge_rag.ports import KnowledgeRetriever
from autocoding_agent.knowledge_rag.service import build_configured_rag_service
from autocoding_agent.model.audit.decision import ChangeExplanation
from autocoding_agent.model.conversation.message import MessageAttachment
from autocoding_agent.model.development.outcome import AgentOutcome
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.runtime.activity import RuntimeRunRecord
from autocoding_agent.model.task.event import AgentEvent
from autocoding_agent.model.task.recovery import RecoveryAction, RecoveryScanResult
from autocoding_agent.observability import configure_file_logging
from autocoding_agent.ports.database import DatabaseReader
from autocoding_agent.ports.hermes_skills import HermesSkillService
from autocoding_agent.ports.runtime import AgentRuntime
from autocoding_agent.services.database.datasource import DataSourceService
from autocoding_agent.services.database.task_access import TaskDatabaseAccess
from autocoding_agent.services.handoff.remediation import (
    remediation_brief,
    validate_remediation,
)
from autocoding_agent.services.investigation.path_resolution import validate_user_source_paths
from autocoding_agent.services.investigation.project_scope import restrict_to_projects
from autocoding_agent.services.task.progress import ProgressSink
from autocoding_agent.skills import SkillRegistry
from autocoding_agent.workspace_config import (
    WorkspaceConfigStore,
    WorkspaceProject,
    resolve_area_start,
)
from autocoding_agent.workspace_knowledge import PROJECT_KNOWLEDGE_ROOT


class AgentApplication:
    """The stable API every delivery platform calls."""

    def __init__(
        self,
        engine: AgentEngine,
        log_path: Path | None = None,
        recovery_scan: RecoveryScanResult | None = None,
        data_dir: Path | None = None,
        git_targets: dict[str, GitTarget] | None = None,
    ) -> None:
        self._engine = engine
        self.log_path = log_path
        self.recovery_scan = recovery_scan or RecoveryScanResult()
        self._data_dir = data_dir
        self._git_targets = git_targets or {}
        if data_dir is not None and getattr(engine, "scheduler", None) is None:
            engine.scheduler = ExecutionScheduler(data_dir)

    def git(self, workspace: str | Path) -> GitVersionService | None:
        root = str(Path(workspace).resolve())
        target = self._git_targets.get(root)
        if target is None and self._data_dir is not None:
            config = next((item for item in WorkspaceConfigStore(self._data_dir).list_projects()
                           if str(Path(item.path).resolve()) == root), None)
            if config and str(Path(config.path).resolve()) == root and config.git_remote:
                target = GitTarget(Path(root), config.git_remote, config.git_branch or "")
        return GitVersionService(target) if target else None

    def sync_git(self, workspace: str | Path, *, session_id: str | None = None,
                 progress_sink: ProgressSink | None = None) -> str:
        service = self.git(workspace)
        if service is None:
            raise ValueError("请先在项目配置中填写 Git 远端地址和目标分支。")
        with self._engine.scheduler.acquire(
            "development", session_id or str(uuid4()), workspace, write=True,
            progress_sink=progress_sink,
            stop_requested=(
                (lambda: self._engine._stop_requested(session_id)) if session_id else None
            ),
        ):
            return service.sync()

    @staticmethod
    def _area_publish_projects(session) -> list[tuple[str, str]]:
        snapshot = getattr(session, "approved_execution", None)
        report = getattr(session, "implementation_report", None)
        if snapshot is not None and snapshot.planned_projects:
            project_ids = list(snapshot.planned_projects)
        elif report is not None and report.project_changed_paths:
            project_ids = list(report.project_changed_paths)
        else:
            project_ids = list(session.approved_write_project_ids)
        return [
            (project_id, str(Path(session.project_roots.get(project_id) or "")))
            for project_id in project_ids
            if session.project_roots.get(project_id)
        ]

    def _area_preview(self, session) -> dict:
        """区域任务按项目分别预览；一个指纹覆盖所有项目的待推送状态。"""
        previews = []
        for project_id, root in self._area_publish_projects(session):
            service = self.git(root)
            if service is None:
                previews.append({
                    "project_id": project_id, "root": root, "files": [],
                    "fingerprint": None, "status": "no_remote",
                })
                continue
            with self._engine.scheduler.acquire("git", str(uuid4()), root, write=True):
                # TODO(9.8.19): preview 在已推送且工作区干净时会抛 GitVersionError，导致
                # 其余项目无法重试。应改为每项目返回状态（已推送/待推送/失败），由发布
                # 协调层跳过已推送项目、单独重试失败项目，并持久化项目级发布结果。
                preview = service.preview()
            previews.append({
                "project_id": project_id, "root": root,
                "files": preview["files"], "fingerprint": preview["fingerprint"],
                "remote": preview["remote"], "branch": preview["branch"],
                "status": "ready",
            })
        ready = [item for item in previews if item["status"] == "ready"]
        if not ready:
            raise ValueError("获批项目均未配置 Git 远端。")
        combined = hashlib.sha256(json.dumps(
            [(item["project_id"], item["fingerprint"]) for item in previews],
            sort_keys=True,
        ).encode()).hexdigest()
        return {
            "branch": ready[0]["branch"], "remote": ready[0]["remote"],
            "head": "", "fingerprint": combined,
            "files": [
                f"{item['project_id']}:{path}"
                for item in previews for path in item["files"]
            ],
            "projects": previews,
            "pending_push": False,
        }

    def git_preview(self, session_id: str) -> dict:
        session = self.get_session(session_id)
        if session.area_id and session.approved_write_project_ids:
            return self._area_preview(session)
        service = self.git(session.workspace)
        if service is None:
            raise ValueError("当前项目未配置 Git 远端。")
        with self._engine.scheduler.acquire("git", str(uuid4()), session.workspace, write=True):
            return service.preview()

    def git_publish(self, session_id: str, summary: str, fingerprint: str) -> dict:
        with self._engine.scheduler.reserve("development", session_id):
            session = self.get_session(session_id)
            if session.task_state.value != "completed":
                raise ValueError("开发任务完成后才能提交和推送。")
            if session.area_id and session.approved_write_project_ids:
                return self._area_publish(session, session_id, summary, fingerprint)
            service = self.git(session.workspace)
            if service is None:
                raise ValueError("当前项目未配置 Git 远端。")
            with self._engine.scheduler.acquire(
                "development", session_id, session.workspace, write=True,
            ):
                return service.publish(summary, fingerprint)

    def _area_publish(
        self, session, session_id: str, summary: str, fingerprint: str,
    ) -> dict:
        preview = self._area_preview(session)
        if fingerprint != preview["fingerprint"]:
            raise ValueError("待提交文件已变化，请重新查看修改清单。")
        changed = (
            session.implementation_report.project_changed_paths
            if session.implementation_report is not None else {}
        )
        if not changed:
            raise ValueError("缺少按项目的执行核对，拒绝提交。")
        published, failed, skipped = [], [], []
        for item in preview["projects"]:
            project_id = item["project_id"]
            if item["status"] != "ready":
                skipped.append({"project_id": project_id, "reason": "未配置 Git 远端"})
                continue
            service = self.git(item["root"])
            reviewed = {path.casefold(): path for path in item["files"]}
            approved_files = [
                reviewed[path.casefold()]
                for path in changed.get(project_id, ())
                if path.casefold() in reviewed
            ]
            if not approved_files:
                skipped.append({"project_id": project_id, "reason": "本任务没有已核对的文件"})
                continue
            with self._engine.scheduler.acquire(
                "development", session_id, item["root"], write=True,
            ):
                try:
                    result = service.publish(
                        summary, item["fingerprint"], files=approved_files,
                    )
                except Exception as exc:
                    failed.append({"project_id": project_id, "error": str(exc)})
                    continue
            published.append({
                "project_id": project_id, "commit": result["commit"],
                "branch": result["branch"], "remote": result["remote"],
            })
        if not published:
            raise ValueError("没有项目可提交：" + json.dumps(
                failed + skipped, ensure_ascii=False,
            ))
        return {
            "commit": published[0]["commit"],
            "branch": published[0]["branch"],
            "remote": published[0]["remote"],
            "summary": summary,
            "projects": published,
            "failed": failed,
            "skipped": skipped,
            "partial": bool(failed or skipped),
        }

    def start_incident_remediation(
        self,
        incident: IncidentSession,
        *,
        session_id: str | None = None,
        solution_number: int | None = None,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        """用户手动交接已完成诊断；复用只读调查和显式修改审批，不继承写权限。"""
        validate_remediation(incident, solution_number)
        git = self.git(incident.workspace)
        if git is not None:
            self.sync_git(incident.workspace)
        key = f"{incident.id}:{incident.cycle_number}"
        # 同一诊断轮次重复点击/重启后都回到已有任务，不重复创建或自动批准。
        with self._engine.scheduler.reserve("remediation", key):
            for session in self.list_sessions():
                if session.source_incident_key == key:
                    if (solution_number is not None
                            and solution_number != session.source_solution_number):
                        raise ValueError(
                            f"本轮已有处理任务。请在已有任务中提出改按方案 {solution_number} 处理。"
                        )
                    return self.outcome(session.id)
            return self._engine.start(
                incident.workspace,
                remediation_brief(incident, solution_number),
                incident.project,
                source_incident=incident,
                source_incident_key=key,
                source_solution_number=solution_number,
                source_entry=incident.investigation_entry,
                source_incident_revision=(
                    incident.revision if incident.investigation_entry else None
                ),
                session_id=session_id,
                progress_sink=progress_sink,
                area_id=incident.area_id,
                preferred_project_ids=incident.preferred_project_ids,
                candidate_project_ids=incident.candidate_project_ids,
                project_roots=incident.project_roots,
                authorized_roots=incident.authorized_roots,
                touched_project_ids=incident.touched_project_ids,
                expanded_project_ids=incident.expanded_project_ids,
                approved_write_project_ids=[],
                project_labels=incident.project_labels,
            )

    def start(
        self,
        workspace: str | Path,
        message: str,
        project: str | None = None,
        *,
        session_id: str | None = None,
        attachments: list[MessageAttachment] | None = None,
        progress_sink: ProgressSink | None = None,
        area_id: str | None = None,
        preferred_project_ids: list[str] | None = None,
        candidate_project_ids: list[str] | None = None,
        project_roots: dict[str, str] | None = None,
        authorized_roots: list[str] | None = None,
        touched_project_ids: list[str] | None = None,
        expanded_project_ids: list[str] | None = None,
        approved_write_project_ids: list[str] | None = None,
    ) -> AgentOutcome:
        session_id = session_id or str(uuid4())
        if area_id:
            root, roots, preferred, candidates, root_map = resolve_area_start(
                workspace, area_id, preferred_project_ids, candidate_project_ids,
                authorized_roots, project_roots, self._data_dir,
            )
            workspace, authorized_roots = root, roots
            preferred_project_ids, candidate_project_ids = preferred, candidates
            project_roots = root_map
        git = self.git(workspace)
        if git is not None:
            validate_user_source_paths(authorized_roots or workspace, message)
            try:
                self.sync_git(workspace, session_id=session_id, progress_sink=progress_sink)
            except QueuedTaskStopped:
                # 仍创建原任务并保存输入，调度入口会消费停止意图，模型不会执行。
                pass
        return self._engine.start(
            workspace,
            message,
            project,
            session_id=session_id,
            progress_sink=progress_sink,
            attachments=attachments,
            area_id=area_id,
            preferred_project_ids=preferred_project_ids,
            candidate_project_ids=candidate_project_ids,
            project_roots=project_roots,
            authorized_roots=authorized_roots,
            touched_project_ids=touched_project_ids,
            expanded_project_ids=expanded_project_ids,
            approved_write_project_ids=approved_write_project_ids,
        )

    def restrict_scope(self, session_id: str, allowed_project_ids: list[str]) -> None:
        """续聊/恢复前按当前权限收缩范围；主项目被撤销时拒绝执行。"""
        session = self._engine.sessions.load(session_id)
        if restrict_to_projects(session, allowed_project_ids):
            self._engine.sessions.save(session)

    def update_project_scope(
        self, session_id: str, preferred_project_ids: list[str],
    ) -> AgentOutcome:
        return self._engine.update_project_scope(session_id, preferred_project_ids)

    def send(
        self,
        session_id: str,
        message: str,
        command_id: str | None = None,
        *,
        attachments: list[MessageAttachment] | None = None,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        return self._engine.send(
            session_id,
            message,
            command_id,
            progress_sink=progress_sink,
            attachments=attachments,
        )

    def approve(
        self,
        session_id: str,
        command_id: str | None = None,
        *,
        expected_version: int | None = None,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        return self._engine.approve(
            session_id,
            command_id,
            expected_version=expected_version,
            progress_sink=progress_sink,
        )

    def reject(
        self,
        session_id: str,
        reason: str = "",
        command_id: str | None = None,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        return self._engine.reject(
            session_id,
            reason,
            command_id,
            progress_sink=progress_sink,
        )

    def request_stop(self, session_id: str) -> None:
        """记录可恢复停止请求，不取消任务或撤销已完成的操作。"""
        self._engine.request_stop(session_id)

    def resume(
        self,
        session_id: str,
        action: RecoveryAction | str = RecoveryAction.READ_ONLY_INSPECT,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        return self._engine.resume(session_id, action, progress_sink=progress_sink)

    def pause(self, session_id: str) -> AgentOutcome:
        return self._engine.pause(session_id)

    def cancel(
        self,
        session_id: str,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> AgentOutcome:
        return self._engine.cancel(session_id, progress_sink=progress_sink)

    def outcome(self, session_id: str) -> AgentOutcome:
        return self._engine.outcome(session_id)

    def get_session(self, session_id: str) -> AgentSession:
        return self._engine.get_session(session_id)

    def list_project_history(self, project: WorkspaceProject) -> list[SessionSummary]:
        return project_summaries(self._engine.sessions, project)

    def list_sessions(self) -> list[AgentSession]:
        return self._engine.list_sessions()

    def explain_change(self, session_id: str, path: str) -> ChangeExplanation:
        return self._engine.explain_change(session_id, path)

    def events(self, session_id: str, *, after_sequence: int | None = None,
               limit: int = 200) -> list[AgentEvent]:
        if after_sequence is None:
            return self._engine.get_session(session_id).events
        return self._engine.sessions.list_events(
            session_id, after_sequence=after_sequence, limit=limit,
        )

    def artifacts(self, session_id: str) -> list[ArtifactRecord]:
        return self._engine.get_session(session_id).artifacts

    def runs(self, session_id: str) -> list[RuntimeRunRecord]:
        return self._engine.get_session(session_id).runs


def build_application(
    settings: Settings | None = None,
    runtime: AgentRuntime | None = None,
    database: DatabaseReader | None = None,
    database_reference: str | None = None,
    knowledge_retriever: KnowledgeRetriever | None = None,
    hermes_skills: HermesSkillService | None = None,
    git_targets: dict[str, GitTarget] | None = None,
) -> AgentApplication:
    configured = settings or get_settings()
    configured.data_dir.mkdir(parents=True, exist_ok=True)
    log_path = configure_file_logging(configured.data_dir)
    sessions = SQLiteTaskStore(configured.data_dir)
    state_machine = AgentStateMachine()
    artifact_recorder = ArtifactRecorder(
        TaskArtifactStore(configured.data_dir),
        GitWorkspaceObserver(),
    )
    owner_id = str(uuid4())
    recovery_scan = RecoveryManager(
        sessions,
        state_machine,
        artifact_recorder,
    ).reconcile(
        current_owner_id=owner_id,
        lease_seconds=configured.runtime_lease_seconds,
    )
    incident_sessions = SQLiteIncidentStore(configured.data_dir)

    def source_incident_current(session: AgentSession) -> bool:
        # 只读校验；拒绝已重开、被否认或无法读取的诊断，不影响普通开发任务。
        try:
            incident_id, cycle = (session.source_incident_key or "").rsplit(":", 1)
            incident = incident_sessions.load(incident_id)
            return (incident.cycle_number == int(cycle) and incident.can_remediate
                    and incident.revision == session.source_incident_revision)
        except (ValueError, FileNotFoundError):
            return False

    engine = AgentEngine(
        source_incident_current=source_incident_current,
        runtime=runtime or ClaudeCodeRuntime(configured),
        sessions=sessions,
        capabilities=CapabilityStore(
            configured.data_dir,
            knowledge_root=PROJECT_KNOWLEDGE_ROOT / "development",
        ),
        skills=SkillRegistry(compact_phase_prompts=configured.compact_phase_prompts),
        policy=ExecutionPolicy(),
        model=configured.claude_model,
        vision_model=configured.vision_model,
        state_machine=state_machine,
        artifact_recorder=artifact_recorder,
        database=database,
        database_reference=database_reference,
        max_query_rounds=configured.database_max_query_rounds,
        max_query_repair_rounds=configured.development_max_query_repair_rounds,
        max_live_db_queries=configured.development_max_live_db_queries,
        max_replan_rounds=configured.agent_max_replan_rounds,
        owner_id=owner_id,
        knowledge_retriever=(
            knowledge_retriever
            if knowledge_retriever is not None
            else build_configured_rag_service(configured)
        ),
        hermes_skills=(
            hermes_skills
            if hermes_skills is not None
            else build_configured_hermes_service(configured)
        ),
        max_hermes_skill_rounds=configured.hermes_skill_max_rounds,
        scheduler=ExecutionScheduler(configured.data_dir, configured.max_concurrent_tasks),
        database_access=TaskDatabaseAccess(
            DataSourceService(configured), database, database_reference,
        ),
        stop_control=sessions.database,
    )
    return AgentApplication(engine, log_path, recovery_scan, configured.data_dir, git_targets)
