"""Platform-neutral facade for incident investigation."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from autocoding_agent.adapters.claude_code import ClaudeCodeRuntime
from autocoding_agent.adapters.execution_scheduler import ExecutionScheduler, QueuedTaskStopped
from autocoding_agent.adapters.hermes_skills import build_configured_hermes_service
from autocoding_agent.adapters.sqlite_database import SQLiteDatabaseReader
from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.adapters.task_artifact_store import TaskArtifactStore
from autocoding_agent.adapters.workspace_snapshot import GitWorkspaceObserver
from autocoding_agent.config import Settings, get_settings
from autocoding_agent.core.artifacts.models import ArtifactRecord
from autocoding_agent.core.artifacts.recorder import ArtifactRecorder
from autocoding_agent.core.session_history import SessionSummary, project_summaries
from autocoding_agent.core.state_machine.machine import AgentStateMachine
from autocoding_agent.git_version import GitTarget, GitVersionService
from autocoding_agent.incident.capability_store import IncidentCapabilityStore
from autocoding_agent.incident.flow import IncidentEngine
from autocoding_agent.incident.recovery import IncidentRecoveryManager
from autocoding_agent.knowledge_rag.ports import KnowledgeRetriever
from autocoding_agent.knowledge_rag.service import build_configured_rag_service
from autocoding_agent.model.conversation.message import MessageAttachment
from autocoding_agent.model.incident.outcome import IncidentOutcome
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.runtime.activity import RuntimeRunRecord
from autocoding_agent.model.task.event import AgentEvent
from autocoding_agent.model.task.recovery import RecoveryAction, RecoveryScanResult
from autocoding_agent.observability import configure_file_logging
from autocoding_agent.ports.database import DatabaseReader
from autocoding_agent.ports.hermes_skills import HermesSkillService
from autocoding_agent.ports.structured_runtime import StructuredRuntime
from autocoding_agent.services.database.datasource import DataSourceService
from autocoding_agent.services.database.task_access import TaskDatabaseAccess
from autocoding_agent.services.investigation.path_resolution import validate_user_source_paths
from autocoding_agent.services.investigation.project_scope import restrict_to_projects
from autocoding_agent.services.task.progress import ProgressSink
from autocoding_agent.workspace_config import WorkspaceConfigStore, WorkspaceProject
from autocoding_agent.workspace_knowledge import PROJECT_KNOWLEDGE_ROOT


def _ordered_candidates(
    root: str,
    root_map: dict[str, str],
    preferred: list[str] | None,
    candidates: list[str],
) -> list[str]:
    """主项目目录对应项目在首位，其次用户勾选的优先项目，再按区域顺序。"""
    primary = next(
        (project_id for project_id, path in root_map.items() if path == root), None,
    )
    ordered: list[str] = []
    for project_id in (primary, *(preferred or []), *candidates):
        if project_id and project_id in root_map and project_id not in ordered:
            ordered.append(project_id)
    return ordered


class IncidentApplication:
    """Stable entry point for CLI, a future desktop view, and DingTalk."""

    def __init__(
        self,
        engine: IncidentEngine,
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

    def sync_git(self, workspace: str | Path, *, session_id: str | None = None,
                 progress_sink: ProgressSink | None = None) -> str:
        root = str(Path(workspace).resolve())
        target = self._git_targets.get(root)
        if target is None and self._data_dir is not None:
            config = next((item for item in WorkspaceConfigStore(self._data_dir).list_projects()
                           if str(Path(item.path).resolve()) == root), None)
            if config and str(Path(config.path).resolve()) == root and config.git_remote:
                target = GitTarget(Path(root), config.git_remote, config.git_branch or "")
        if target is None:
            raise ValueError("请先在项目配置中填写 Git 远端地址和目标分支。")
        with self._engine.scheduler.acquire(
            "incident", session_id or str(uuid4()), workspace, write=True,
            progress_sink=progress_sink,
            stop_requested=(
                (lambda: self._engine._stop_requested(session_id)) if session_id else None
            ),
        ):
            return GitVersionService(target).sync()

    def _resolve_area_start(
        self,
        workspace: str | Path,
        area_id: str | None,
        preferred_project_ids: list[str] | None,
        candidate_project_ids: list[str] | None,
        authorized_roots: list[str] | None,
        project_roots: dict[str, str] | None,
    ) -> tuple[str, list[str], list[str] | None, list[str], dict[str, str]]:
        """选定主工作目录、只读根、候选项目及项目根映射；主项目只由用户选择决定。"""
        root = str(Path(workspace).resolve())
        if not area_id:
            return root, [root], preferred_project_ids, [], {}
        if authorized_roots:
            roots = [str(Path(item).expanduser().resolve()) for item in authorized_roots]
            if root not in roots:
                raise ValueError("工作目录不属于已授权的区域项目。")
            supplied = list(dict.fromkeys(candidate_project_ids or []))
            root_map = {
                str(project_id): str(Path(item).expanduser().resolve())
                for project_id, item in (project_roots or {}).items()
                if project_id and item and str(Path(item).expanduser().resolve()) in roots
            }
            if not root_map and self._data_dir is not None:
                # 按路径反查项目，避免用候选顺序猜测目录归属。
                configured = WorkspaceConfigStore(self._data_dir).list_projects()
                root_map = {
                    project.id: str(Path(project.path).expanduser().resolve())
                    for project in configured
                    if str(Path(project.path).expanduser().resolve()) in roots
                }
            candidates = [
                project_id for project_id in supplied
                if project_id in root_map and root_map[project_id] in roots
            ]
            ordered = _ordered_candidates(root, root_map, preferred_project_ids, candidates)
            return root, roots, preferred_project_ids, ordered, root_map
        if self._data_dir is None:
            raise ValueError("无法解析区域：缺少服务数据目录。")
        projects, preferred = WorkspaceConfigStore(self._data_dir).resolve_area_selection(
            area_id, preferred_project_ids,
        )
        roots = [str(Path(project.path).expanduser().resolve()) for project in projects]
        if root not in roots:
            raise ValueError("工作目录不属于所选区域。")
        root_map = {
            project.id: root_value
            for project, root_value in zip(projects, roots, strict=True)
        }
        candidates = _ordered_candidates(
            root, root_map, preferred, [project.id for project in projects],
        )
        return root, roots, preferred, candidates, root_map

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
    ) -> IncidentOutcome:
        session_id = session_id or str(uuid4())
        root, roots, preferred, candidates, root_map = self._resolve_area_start(
            workspace, area_id, preferred_project_ids, candidate_project_ids,
            authorized_roots, project_roots,
        )
        if area_id:
            primary_project = next(
                (project_id for project_id, path in root_map.items() if path == root),
                None,
            )
            if project and project in root_map and primary_project and (
                project != primary_project
            ):
                raise ValueError("所选项目与工作目录不属于同一项目。")
            project = project or primary_project
        project_labels: dict[str, dict[str, str | None]] = {}
        if area_id and self._data_dir is not None:
            try:
                area = next(
                    (item for item in WorkspaceConfigStore(self._data_dir).list_areas()
                     if item.id == area_id),
                    None,
                )
                for binding in area.bindings if area else []:
                    project_labels[binding.project_id] = {
                        "alias": binding.alias, "role": binding.role,
                    }
            except Exception:
                project_labels = {}
        configured = root in self._git_targets
        if not configured and self._data_dir is not None:
            configured = any(
                item.git_remote and str(Path(item.path).resolve()) == root
                for item in WorkspaceConfigStore(self._data_dir).list_projects()
            )
        if configured and not area_id:
            # 区域任务可能按用户线索扩展区域外项目，路径校验在扩展后由引擎统一执行。
            validate_user_source_paths(roots, problem + "\n" + (page_hint or ""))
            try:
                self.sync_git(root, session_id=session_id, progress_sink=progress_sink)
            except QueuedTaskStopped:
                pass  # 保存任务与附件后由调度入口暂停，不丢失排队输入。
        return self._engine.start(
            root,
            problem,
            page_hint,
            session_id=session_id,
            project=project,
            source=source,
            external_reference=external_reference,
            attachments=attachments,
            progress_sink=progress_sink,
            area_id=area_id,
            preferred_project_ids=preferred,
            candidate_project_ids=candidates,
            authorized_roots=roots,
            project_roots=root_map,
            allowed_project_ids=allowed_project_ids,
            project_labels=project_labels,
        )

    def restrict_scope(self, session_id: str, allowed_project_ids: list[str]) -> None:
        """续聊、恢复和重试前按当前权限收缩范围；主项目被撤销时拒绝执行。"""
        session = self._engine.sessions.load(session_id)
        if restrict_to_projects(session, allowed_project_ids):
            self._engine.sessions.save(session)

    def send(
        self,
        session_id: str,
        message: str,
        command_id: str | None = None,
        attachments: list[MessageAttachment] | None = None,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> IncidentOutcome:
        return self._engine.send(
            session_id,
            message,
            command_id,
            attachments,
            progress_sink=progress_sink,
        )

    def request_finish_trace(
        self, session_id: str, *, expected_cycle: int | None = None,
        expected_version: int | None = None,
    ) -> None:
        self._engine.request_finish_trace(
            session_id, expected_cycle=expected_cycle, expected_version=expected_version,
        )

    def finish_trace(
        self, session_id: str, *, command_id: str | None = None, expected_cycle: int | None = None,
        expected_version: int | None = None, progress_sink: ProgressSink | None = None,
    ) -> IncidentOutcome:
        return self._engine.finish_trace(
            session_id, command_id=command_id, expected_cycle=expected_cycle,
            expected_version=expected_version, progress_sink=progress_sink,
        )

    def request_stop(self, session_id: str) -> None:
        """记录可恢复停止请求，不取消任务或撤销已完成的操作。"""
        self._engine.request_stop(session_id)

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
        return self._engine.resume(
            session_id, action, message=message, attachments=attachments, command_id=command_id,
            expected_version=expected_version, progress_sink=progress_sink,
        )

    def cancel(
        self,
        session_id: str,
        *,
        progress_sink: ProgressSink | None = None,
    ) -> IncidentOutcome:
        return self._engine.cancel(session_id, progress_sink=progress_sink)

    def outcome(self, session_id: str) -> IncidentOutcome:
        return self._engine.outcome(session_id)

    def get_session(self, session_id: str) -> IncidentSession:
        return self._engine.get_session(session_id)

    def list_project_history(self, project: WorkspaceProject) -> list[SessionSummary]:
        return project_summaries(self._engine.sessions, project)

    def list_sessions(self) -> list[IncidentSession]:
        return self._engine.list_sessions()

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


def build_incident_application(
    settings: Settings | None = None,
    runtime: StructuredRuntime | None = None,
    database: DatabaseReader | None = None,
    sqlite_path: str | Path | None = None,
    database_reference: str | None = None,
    knowledge_retriever: KnowledgeRetriever | None = None,
    hermes_skills: HermesSkillService | None = None,
    git_targets: dict[str, GitTarget] | None = None,
    project_roots: dict[str, str] | None = None,
) -> IncidentApplication:
    configured = settings or get_settings()
    configured.data_dir.mkdir(parents=True, exist_ok=True)
    log_path = configure_file_logging(configured.data_dir)
    sessions = SQLiteIncidentStore(configured.data_dir)
    state_machine = AgentStateMachine()
    artifact_recorder = ArtifactRecorder(
        TaskArtifactStore(configured.data_dir),
        GitWorkspaceObserver(),
    )
    owner_id = str(uuid4())
    recovery_scan = IncidentRecoveryManager(sessions, state_machine).reconcile(
        current_owner_id=owner_id,
        lease_seconds=configured.runtime_lease_seconds,
    )
    selected_path = sqlite_path or configured.incident_sqlite_path
    selected_reference = database_reference or (
        str(Path(selected_path).expanduser().resolve()) if selected_path is not None else None
    )
    selected_database = database
    if selected_database is None and selected_path is not None:
        selected_database = SQLiteDatabaseReader(
            selected_path,
            max_rows=configured.database_max_rows,
            query_timeout_seconds=configured.database_query_timeout_seconds,
        )
    engine = IncidentEngine(
        runtime=runtime or ClaudeCodeRuntime(configured),
        sessions=sessions,
        database=selected_database,
        max_page_query_rounds=configured.incident_max_page_query_rounds,
        max_business_query_rounds=configured.incident_max_business_query_rounds,
        max_query_repair_rounds=configured.incident_max_query_repair_rounds,
        compact_phase_prompts=configured.compact_phase_prompts,
        database_reference=selected_reference,
        capabilities=IncidentCapabilityStore(
            configured.data_dir,
            knowledge_root=PROJECT_KNOWLEDGE_ROOT / "incident",
        ),
        model=configured.claude_model,
        state_machine=state_machine,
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
        artifact_recorder=artifact_recorder,
        max_hermes_skill_rounds=configured.hermes_skill_max_rounds,
        scheduler=ExecutionScheduler(configured.data_dir, configured.max_concurrent_tasks),
        database_access=TaskDatabaseAccess(
            DataSourceService(configured), selected_database, selected_reference,
        ),
        stop_control=sessions.database,
        project_registry=project_roots if project_roots is not None else {
            project.id: str(Path(project.path).resolve())
            for project in WorkspaceConfigStore(configured.data_dir).list_projects()
        },
    )
    return IncidentApplication(engine, log_path, recovery_scan, configured.data_dir, git_targets)
