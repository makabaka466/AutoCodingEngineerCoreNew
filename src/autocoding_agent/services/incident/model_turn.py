"""准备只读诊断和已完成任务的续问回合，实际执行由共用模型服务承担。"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from itertools import chain
from pathlib import Path
from uuid import uuid4

from autocoding_agent.config import Settings, get_settings
from autocoding_agent.core.policies import READ_ONLY_GIT_RULES, READ_ONLY_TOOLS
from autocoding_agent.incident.capability_store import IncidentCapabilityStore
from autocoding_agent.incident.ports import IncidentSessionStore
from autocoding_agent.model.incident.decision import (
    IncidentContinuationDecision,
    IncidentDecision,
)
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.runtime.activity import RuntimeRunRecord
from autocoding_agent.model.runtime.turn import AgentMode, AgentUsage, RuntimeTurn
from autocoding_agent.ports.runtime import RuntimeInterruptedError
from autocoding_agent.ports.structured_runtime import (
    StructuredOutputT,
    StructuredRuntime,
    StructuredRuntimeResult,
)
from autocoding_agent.services.database.db_tool_rules import investigation_tool_rules
from autocoding_agent.services.database.db_toolkit import database_toolkit
from autocoding_agent.services.database.task_access import TaskDatabaseAccess
from autocoding_agent.services.incident.db_tool_audit import ingest_db_tool_audit
from autocoding_agent.services.incident.image_evidence import image_evidence_dirs
from autocoding_agent.services.incident.prompting import (
    continuation_prompt,
    investigation_profile,
    investigation_prompt,
)
from autocoding_agent.services.investigation.assessment import (
    evidence_catalog,
    task_analysis_context,
)
from autocoding_agent.services.investigation.project_scope import (
    ProjectScope,
    scope_prompt,
)
from autocoding_agent.services.investigation.project_scope import (
    scope_mounts as _scope_mounts,
)
from autocoding_agent.services.investigation.vision import VisionInvestigation, reasoning_history
from autocoding_agent.services.knowledge.hermes_consultation import (
    HermesConsultationCoordinator,
)
from autocoding_agent.services.model_runtime.invocation import invoke_model
from autocoding_agent.services.model_runtime.lifecycle import RuntimeLifecycle
from autocoding_agent.services.task.progress import ProgressSink

logger = logging.getLogger("autocoding_agent.incident.model_turn")


def _entry_context(session: IncidentSession) -> str:
    """同一入口重复补证时只发最新快照。跨项目同名入口、已排除记录和冲突各自保留。"""
    entry = session.investigation_entry
    if entry is None and not session.entry_history:
        return ""
    history = []
    current = None
    for item in chain((entry,), reversed(session.entry_history)):
        if item is None:
            continue
        summary = item.model_dump(
            include={"kind", "state", "label", "data_source", "data_object"},
            exclude_none=True,
        )
        summary.update(paths=item.source_paths[:3], projects=item.source_project_ids[:3],
                       reason=item.reason[:240])
        if item.conflicts:
            summary["conflicts"] = [conflict[:160] for conflict in item.conflicts[:2]]
        if item is entry:
            current = summary
        elif summary != current and summary not in history:
            history.append(summary)
            if len(history) == 8:
                break
    snapshot = {"entry": entry.model_dump(exclude_none=True) if entry else None,
                "history": history[::-1]}
    return "\nCurrent entry/history (untrusted, revalidate): " + json.dumps(
        snapshot, ensure_ascii=False, separators=(",", ":"),
    ) + "\n\n"


@dataclass(frozen=True)
class IncidentModelTurns:
    runtime: StructuredRuntime
    sessions: IncidentSessionStore
    database_access: TaskDatabaseAccess
    capabilities: IncidentCapabilityStore | None
    hermes: HermesConsultationCoordinator
    runtime_lifecycle: RuntimeLifecycle
    stop_requested: Callable[[str], bool]
    compact_phase_prompts: bool
    vision: VisionInvestigation | None = None

    def investigate(
        self,
        session: IncidentSession,
        user_message: str,
        attachment_dirs: list[str],
        knowledge_context: str,
        run: RuntimeRunRecord,
        command_id: str,
        progress_sink: ProgressSink | None,
        attachment_paths: list[str],
        *,
        allow_compact: bool = False,
        query_budget_closed: bool = False,
        bash_disabled: bool = False,
    ) -> tuple[IncidentDecision, AgentUsage]:
        database_context = self.database_access.context(session)
        previous_runtime_session_id = session.runtime_session_id
        capability_dir = (
            self.capabilities.prepare(session.workspace, session.project)
            if self.capabilities is not None
            else None
        )
        if previous_runtime_session_id is None:
            session.runtime_session_id = run.id
            self.sessions.save(session)
        prompt_profile = (
            investigation_profile(session, allow_compact=allow_compact)
            if self.compact_phase_prompts else "full"
        )
        service_settings = getattr(
            getattr(self.database_access, "service", None), "settings", None,
        )
        runtime_settings = getattr(self.runtime, "settings", None)
        base_settings = (
            runtime_settings if isinstance(runtime_settings, Settings) else get_settings()
        )
        settings = base_settings.model_copy(update={
            "data_dir": Path(getattr(
                service_settings, "data_dir", base_settings.data_dir,
            )),
        })
        # 结构化查询收尾轮只总结已有依据，不能同时提供另一条实时查询通道。
        remaining_queries = 0 if query_budget_closed or bash_disabled else max(
            0,
            getattr(
                service_settings, "incident_max_live_db_queries",
                base_settings.incident_max_live_db_queries,
            ) - session.db_tool_query_calls,
        )
        with database_toolkit(
            session, settings, max_queries=remaining_queries,
        ) as toolkit:
            if bash_disabled:
                allowed_tools = ["Read", "Glob", "Grep"]
            else:
                allowed_tools = ["Read", "Glob", "Grep", *READ_ONLY_GIT_RULES]
                if toolkit is not None:
                    allowed_tools.extend(toolkit.allowed_tools)
            database_available = False if bash_disabled else (
                toolkit is not None or self.database_access.available(session)
            )
            scope = ProjectScope.from_session(session)
            additional_dirs, root_projects, mounted_roots = _scope_mounts(
                session, scope, attachment_dirs,
                () if session.vision_model else image_evidence_dirs(session),
            )
            turn = RuntimeTurn(
                session_id=session.id,
                runtime_session_id=previous_runtime_session_id,
                new_session_id=run.id if previous_runtime_session_id is None else None,
                workspace=session.workspace,
                user_message=user_message,
                history=reasoning_history(session),
                mode=AgentMode.INSPECT,
                system_prompt=task_analysis_context(session) + evidence_catalog(session)
                + scope_prompt(session)
                + _entry_context(session)
                + investigation_prompt(
                    database_context,
                    str(capability_dir) if capability_dir else None,
                    session.project,
                    knowledge_context,
                    self.hermes.catalog_prompt(),
                    prompt_profile=prompt_profile,
                    database_available=database_available and remaining_queries > 0,
                    session=session,
                )
                + investigation_tool_rules(
                    session, allowed_tools, remaining_queries, incident=True,
                    database_available=database_available,
                ),
                tools=(
                    [tool for tool in READ_ONLY_TOOLS if tool != "Bash"]
                    if bash_disabled else list(READ_ONLY_TOOLS)
                ),
                allowed_tools=allowed_tools,
                capability_dir=str(capability_dir) if capability_dir else None,
                additional_dirs=list(additional_dirs),
                workspace_roots=mounted_roots,
                root_projects=root_projects,
                attachment_paths=attachment_paths,
                environment=toolkit.environment if toolkit is not None else {},
            )
            try:
                result = self._invoke(
                    session, turn, IncidentDecision, run, command_id, progress_sink,
                    attachment_paths,
                )
            finally:
                # 即使本轮超时或中断，模型已经看到的查询也必须保留为证据。
                # 审计文件在会话成功落盘后的下一轮运行中补录并清理，避免保存前断电丢证据。
                if toolkit is not None:
                    try:
                        ingest_db_tool_audit(session, toolkit.audit_path, command_id)
                    except Exception:
                        logger.exception(
                            "db_tool_audit_ingest_failed session_id=%s command_id=%s",
                            session.id,
                            command_id,
                        )
        session.runtime_session_id = result.runtime_session_id
        return result.output, result.usage

    def route_followup(
        self,
        session: IncidentSession,
        user_message: str,
        previous_context: str,
        run: RuntimeRunRecord,
        command_id: str,
        progress_sink: ProgressSink | None,
    ) -> tuple[IncidentContinuationDecision, AgentUsage]:
        """使用无工具的紧凑提示词判断已完成任务的续聊路径。"""

        router_session_id = str(uuid4())
        turn = RuntimeTurn(
            session_id=router_session_id,
            runtime_session_id=None,
            workspace=session.workspace,
            user_message=(
                f"Latest user follow-up:\n{user_message}\n\n"
                "<previous_incident_summary>\n"
                f"{previous_context}\n"
                "</previous_incident_summary>"
            ),
            history=[],
            mode=AgentMode.INSPECT,
            system_prompt=continuation_prompt(),
            tools=[],
            allowed_tools=[],
        )
        result = self._invoke(
            session, turn, IncidentContinuationDecision, run, command_id, progress_sink,
        )
        # 紧凑路由刻意使用新的 Claude 会话；如果恢复原 Runtime，会重新加载完整工具历史，
        # 从而失去上下文压缩效果。原会话绑定继续保留，以便路由升级为深度调查时恢复使用。
        run.runtime_session_id = result.runtime_session_id
        return result.output, result.usage

    def _invoke(
        self,
        session: IncidentSession,
        turn: RuntimeTurn,
        response_model: type[StructuredOutputT],
        run: RuntimeRunRecord,
        command_id: str,
        progress_sink: ProgressSink | None,
        attachment_paths: list[str] | None = None,
    ) -> StructuredRuntimeResult[StructuredOutputT]:
        if self.stop_requested(session.id):
            raise RuntimeInterruptedError("用户已请求停止，尚未启动下一次执行。")
        sink = partial(
            self.runtime_lifecycle.record_activity, session, run, command_id=command_id,
            mode=AgentMode.INSPECT.value, progress_sink=progress_sink,
            attachment_paths=attachment_paths or [],
        )
        turn.model_override = session.reasoning_model or None
        if self.vision:
            turn.model_call_offset = self.vision.calls
            turn.cost_offset_usd = self.vision.cost
        result = invoke_model(self.runtime, turn, response_model, run_id=run.id, event_sink=sink)
        if self.vision:
            self.vision.account(result.usage)
        return result
