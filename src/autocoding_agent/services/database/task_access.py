"""根据任务绑定选择只读数据源，兼容旧任务连接与菜单目录查询。"""

from __future__ import annotations

import json
from pathlib import Path

from autocoding_agent.database_prompt import compact_database_context
from autocoding_agent.model.database.query import (
    DataQuery,
    QueryObservationStatus,
    QueryResult,
    QuerySource,
)
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.services.database.datasource import DataSourceService
from autocoding_agent.workspace_config import WorkspaceConfigStore
from autocoding_agent.workspace_knowledge import PROJECT_KNOWLEDGE_ROOT


def _binding_for(session, project_id: str | None):
    bindings = getattr(session, "project_bindings", {}) or {}
    if project_id:
        return bindings.get(project_id)
    return session.database_binding


def query_source(session, query: DataQuery) -> QuerySource | None:
    """失败查询也保留尝试使用的来源；未授权的 ID 不伪造来源记录。"""
    snapshot = _binding_for(session, getattr(query, "project_id", None))
    source = snapshot.sources.get(query.datasource_id) if snapshot is not None else None
    return QuerySource.model_validate(source.model_dump()) if source is not None else None


class TaskDatabaseAccess:
    """两个工作流共享的入口；不在引擎全局切换连接，避免任务之间串库。"""

    def __init__(self, service, legacy, reference, *, knowledge_root: Path | None = None) -> None:
        self.service: DataSourceService | None = service
        self.legacy = legacy
        self.reference = reference
        self.knowledge_root = knowledge_root or PROJECT_KNOWLEDGE_ROOT

    def _area_defaults(
        self, session, project_id: str, snapshot,
    ) -> dict[str, str | None]:
        """区域绑定覆盖项目默认源；覆盖值必须属于该项目已有数据源。"""
        defaults = {
            "business": snapshot.binding.business_default,
            "menu": snapshot.binding.menu_default,
        }
        area_id = getattr(session, "area_id", None)
        settings = getattr(self.service, "settings", None)
        data_dir = getattr(settings, "data_dir", None)
        if not area_id or not data_dir:
            return defaults
        try:
            area = next(
                (item for item in WorkspaceConfigStore(data_dir).list_areas()
                 if item.id == area_id),
                None,
            )
        except Exception:
            return defaults
        binding = next(
            (item for item in (area.bindings if area else []) if item.project_id == project_id),
            None,
        )
        if binding is None:
            return defaults
        for key, value in (
            ("business", binding.default_business_source),
            ("menu", binding.default_menu_source),
        ):
            if value and value in snapshot.binding.source_ids:
                defaults[key] = value
        return defaults

    def _authorized(self, session, project_id: str) -> bool:
        """项目根不在授权集合时不得绑定或查询该项目的数据源。"""
        roots = getattr(session, "project_roots", {}) or {}
        authorized = {
            str(Path(root).expanduser().resolve())
            for root in (getattr(session, "authorized_roots", []) or [])
        }
        root = roots.get(project_id)
        if not root or not authorized:
            # 旧的单项目任务允许没有根映射，跨区项目必须仍有明确的授权目录。
            if project_id != session.project and (roots or authorized):
                return False
            return project_id not in (getattr(session, "expanded_project_ids", None) or [])
        return str(Path(root).expanduser().resolve()) in authorized

    def _snapshot(self, session, project_id: str):
        """单个项目的数据源故障不阻断其他项目，也不阻断只读源码调查。"""
        if project_id and not self._authorized(session, project_id):
            return None, None
        try:
            snapshot = self.service.snapshot(project_id)
        except Exception:
            return None, None
        if snapshot is None or not snapshot.binding.source_ids:
            return snapshot, None
        return snapshot, self._area_defaults(session, project_id, snapshot)

    def bind(self, session) -> None:
        if self.service is not None:
            primary = session.project or ""
            candidates = dict.fromkeys([
                primary,
                *(getattr(session, "candidate_project_ids", None) or []),
                *(getattr(session, "expanded_project_ids", None) or []),
            ])
            bindings = {}
            defaults_by_project: dict[str, dict[str, str | None]] = {}
            for project_id in candidates:
                snapshot, project_defaults = self._snapshot(session, project_id)
                if project_id == primary:
                    session.database_binding = snapshot
                if project_id and snapshot is not None and snapshot.binding.source_ids:
                    bindings[project_id] = snapshot
                    if project_defaults is not None:
                        defaults_by_project[project_id] = project_defaults
            if hasattr(session, "project_bindings"):
                session.project_bindings = bindings
            if hasattr(session, "query_defaults"):
                session.query_defaults = defaults_by_project
        if session.database_binding is not None:
            session.database_reference = None

    def validate_handoff(self, incident: IncidentSession, session) -> None:
        """创建开发任务前核对诊断实际查过的来源，其他项目缺库不影响只读交接。"""
        observations = incident.query_observations[incident.cycle_query_observation_start:]
        used = {
            (row.project_id or incident.project,
             row.source.datasource_id if row.source else row.datasource_id)
            for row in observations if row.status == QueryObservationStatus.SUCCEEDED
        }
        for project_id, source_id in used:
            previous = self.binding_for(incident, project_id)
            current = self.binding_for(session, project_id)
            if source_id is None:
                # 旧的单连接查询没有数据源 ID，只能核对原有连接引用和绑定。
                matches = previous == current and (
                    incident.database_reference == session.database_reference
                )
            else:
                matches = (
                    previous is not None and current is not None
                    and previous.project == current.project == project_id
                    and source_id in previous.binding.source_ids
                    and source_id in current.binding.source_ids
                    and source_id in previous.sources
                    and bool(previous.fingerprints.get(source_id))
                    and previous.sources.get(source_id) == current.sources.get(source_id)
                    and previous.fingerprints.get(source_id) == current.fingerprints.get(source_id)
                )
            if not matches or self.defaults_for(incident, project_id) != self.defaults_for(
                session, project_id,
            ):
                raise ValueError(
                    f"诊断项目 {project_id or '主项目'} 的数据源 {source_id or '原连接'} "
                    "或默认配置已变化或不可用，请重新核对项目和数据库环境后再交接。"
                )

    def bind_project(self, session, project_id: str) -> None:
        """跨区扩展时按项目补绑数据源；没有绑定不阻断源码读取。"""
        if self.service is None or not project_id:
            return
        snapshot, defaults = self._snapshot(session, project_id)
        if snapshot is not None and snapshot.binding.source_ids and hasattr(
            session, "project_bindings",
        ):
            session.project_bindings[project_id] = snapshot
            if defaults is not None and hasattr(session, "query_defaults"):
                session.query_defaults[project_id] = defaults

    def defaults_for(self, session, project_id: str | None) -> dict[str, str | None]:
        configured = (getattr(session, "query_defaults", {}) or {}).get(project_id or "")
        if configured:
            return configured
        snapshot = self.binding_for(session, project_id)
        if snapshot is None:
            return {}
        return {
            "business": snapshot.binding.business_default,
            "menu": snapshot.binding.menu_default,
        }

    def binding_for(self, session, project_id: str | None = None):
        """按项目返回冻结绑定；旧任务只有主项目绑定时仍可兼容。"""
        if project_id:
            binding = (getattr(session, "project_bindings", {}) or {}).get(project_id)
            if binding is not None:
                return binding
            return session.database_binding if project_id == session.project else None
        return session.database_binding

    def available(self, session) -> bool:
        if any(
            snapshot.binding.source_ids
            for snapshot in (getattr(session, "project_bindings", {}) or {}).values()
        ):
            return True
        if session.database_binding is not None:
            return bool(session.database_binding.binding.source_ids)
        return self.legacy is not None

    def context(self, session) -> str:
        bindings = {
            project_id: snapshot
            for project_id, snapshot in (getattr(session, "project_bindings", {}) or {}).items()
            if snapshot.binding.source_ids
        }
        if not bindings and session.database_binding is not None:
            bindings = {session.project or "": session.database_binding}
        if not bindings:
            return compact_database_context(
                configured=self.legacy is not None, reference=self.reference,
            )
        if len(bindings) == 1:
            project_id, snapshot = next(iter(bindings.items()))
            defaults = self.defaults_for(session, project_id)
            return (
                "Only these project-bound read-only datasources are authorized. Select "
                "datasource_id using subproject, purpose and the user's environment; ask when "
                "ambiguous. "
                "Environment labels are user configuration, not independently verified deployment. "
                "Use each source's database_type: sqlserver means T-SQL "
                "(TOP, sys/INFORMATION_SCHEMA); "
                "oracle means Oracle SQL (ROWNUM, ALL_TAB_COLUMNS/USER_TAB_COLUMNS, dual). "
                "Never mix dialects. Oracle uses :name binds, not @name or ?. "
                "Use parameterized :name values. Qualify tables with the "
                "configured schema after checking source code. "
                "Schema is context, not a security boundary. "
                "Menu and business evidence may use different sources. Defaults apply only when no "
                "datasource_id is supplied. Never infer business DB from menu DB.\n"
                + json.dumps({
                    "sources": [source.model_dump() for source in snapshot.sources.values()],
                    "menu_default": defaults.get("menu"),
                    "business_default": defaults.get("business"),
                }, ensure_ascii=False)
            )
        return (
            "Only these project-bound read-only datasources are authorized. Select project_id and "
            "datasource_id using the clue, project role and environment; never borrow another "
            "project's default database. Each project keeps its own dialect, schema and defaults. "
            "Use parameterized :name binds; Oracle uses :name, not @name or ?. "
            "Menu and business evidence may use different sources. Never infer business DB from "
            "menu DB.\n"
            + json.dumps({
                "projects": [
                    {
                        "project_id": project_id,
                        "sources": [
                            source.model_dump() for source in snapshot.sources.values()
                        ],
                        "menu_default": self.defaults_for(session, project_id).get("menu"),
                        "business_default": self.defaults_for(session, project_id).get(
                            "business",
                        ),
                    }
                    for project_id, snapshot in bindings.items()
                ],
            }, ensure_ascii=False)
        )

    def execute(
        self, session, query: DataQuery, stage: str | None = None, *, stop_requested=None,
    ) -> QueryResult:
        project_id = getattr(query, "project_id", None)
        binding = self.binding_for(session, project_id)
        if binding is not None and query.datasource_id is None:
            menu_stage = query.query_kind == "menu_catalog" or stage == "page_lookup"
            key = "menu" if menu_stage else "business"
            default = self.defaults_for(session, project_id or session.project).get(key)
            query.datasource_id = default or binding.binding.default_for(stage)
        if (binding is None and project_id and getattr(session, "source_incident_key", None)
                and project_id in (session.candidate_project_ids + session.expanded_project_ids)):
            raise ValueError(
                f"交接任务缺少项目 {project_id} 的数据源快照，请核对库和环境后从新一轮诊断交接。"
            )
        if query.procedure and binding is None:
            raise ValueError("读取过程定义需要项目绑定的 SQL Server 数据源")
        if query.query_kind == "menu_catalog":
            if stage not in {None, "page_lookup"}:
                raise ValueError("目录请求必须使用 page_lookup，不能代替业务数据查询")
            return self._menu_catalog(
                session, query, stop_requested, binding=binding, project_id=project_id,
            )
        if binding is not None:
            if self.service is None:
                raise ValueError("项目数据源服务不可用")
            return self.service.execute(
                binding, query, stage, stop_requested=stop_requested,
            )
        if project_id:
            raise ValueError("该项目未绑定只读数据源")
        if self.legacy is None:
            raise ValueError("当前任务未配置只读数据源")
        if query.datasource_id is not None:
            raise ValueError("旧单连接任务不能选择项目数据源，请新建任务")
        if session.database_reference != self.reference:
            raise ValueError("任务原有数据库连接已变化，请恢复原配置或新建任务")
        return self.legacy.execute(query)

    def _menu_catalog(
        self, session, query: DataQuery, stop_requested, *,
        binding=None, project_id: str | None = None,
    ) -> QueryResult:
        """宿主加载指定项目的显式配置；目录只给候选，不替模型决定入口。"""
        from autocoding_agent.navigation_config import load_navigation_config
        from autocoding_agent.services.investigation.page_catalog import MenuCatalogService
        from autocoding_agent.services.investigation.path_resolution import (
            resolve_navigation_path,
        )

        snapshot = binding or session.database_binding
        project = project_id or session.project
        if self.service is None or snapshot is None or not project:
            raise ValueError("完整目录需要项目绑定的数据源，请配置后新建任务")
        source_id = query.datasource_id or self.defaults_for(
            session, project,
        ).get("menu") or snapshot.binding.menu_default
        if source_id is None:
            raise ValueError("请指定菜单数据源或设置项目菜单默认库")
        if source_id not in snapshot.binding.source_ids:
            raise ValueError("目录数据源不属于当前项目")
        configured = load_navigation_config(project, self.knowledge_root)
        matches = [item for item in configured.catalogs if item.datasource_id == source_id
                   or (item.datasource_id == "menu_default"
                       and source_id == self.defaults_for(session, project).get("menu"))]
        if len(matches) != 1:
            raise ValueError("请在项目入口 MD 的 ace-navigation 中配置唯一匹配的目录 SQL")
        config = matches[0].model_copy(update={"datasource_id": source_id})
        query.datasource_id = source_id
        query.project_id = project
        catalog = MenuCatalogService(self.service.settings.data_dir).load(
            session, config, self, project_id=project, binding=snapshot,
            refresh=query.refresh_catalog, stop_requested=stop_requested,
        )
        roots = getattr(session, "project_roots", {}) or {}
        workspace = roots.get(project) or session.workspace
        rows = []
        for row in catalog.rows:
            resolved = resolve_navigation_path(
                workspace, row["menu_path"], configured.path_mappings,
            )
            rows.append({
                **row,
                "project_id": project,
                "candidate_paths": resolved.candidate_paths,
                "path_notes": resolved.conflicts or resolved.missing,
            })
        return QueryResult(
            query_name=query.name,
            source=QuerySource.model_validate(snapshot.sources[source_id].model_dump()),
            columns=[
                "project_id", "menu_id", "menu_name", "menu_path",
                "candidate_paths", "path_notes",
            ],
            rows=rows, returned_rows=len(rows), truncated=not catalog.complete,
            catalog_info=catalog.model_dump(mode="json", exclude={"rows"}),
        )
