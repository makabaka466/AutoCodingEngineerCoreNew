"""根据任务绑定选择只读数据源，兼容旧任务连接与菜单目录查询。"""

from __future__ import annotations

import json
from pathlib import Path

from autocoding_agent.database_prompt import compact_database_context
from autocoding_agent.model.database.query import DataQuery, QueryResult, QuerySource
from autocoding_agent.services.database.datasource import DataSourceService
from autocoding_agent.workspace_knowledge import PROJECT_KNOWLEDGE_ROOT


def query_source(session, query: DataQuery) -> QuerySource | None:
    """失败查询也保留尝试使用的来源；未授权的 ID 不伪造来源记录。"""
    snapshot = session.database_binding
    source = snapshot.sources.get(query.datasource_id) if snapshot is not None else None
    return QuerySource.model_validate(source.model_dump()) if source is not None else None


class TaskDatabaseAccess:
    """两个工作流共享的入口；不在引擎全局切换连接，避免任务之间串库。"""

    def __init__(self, service, legacy, reference, *, knowledge_root: Path | None = None) -> None:
        self.service: DataSourceService | None = service
        self.legacy = legacy
        self.reference = reference
        self.knowledge_root = knowledge_root or PROJECT_KNOWLEDGE_ROOT

    def bind(self, session) -> None:
        if self.service is not None:
            session.database_binding = self.service.snapshot(session.project or "")
        if session.database_binding is not None:
            session.database_reference = None

    def available(self, session) -> bool:
        if session.database_binding is not None:
            return bool(session.database_binding.binding.source_ids)
        return self.legacy is not None

    def context(self, session) -> str:
        snapshot = session.database_binding
        if snapshot is None:
            return compact_database_context(
                configured=self.legacy is not None, reference=self.reference,
            )
        return (
            "Only these project-bound read-only datasources are authorized. Select datasource_id "
            "using subproject, purpose and the user's environment; ask when ambiguous. "
            "Environment labels are user configuration, not independently verified deployment. "
            "Use each source's database_type: sqlserver means T-SQL (TOP, sys/INFORMATION_SCHEMA); "
            "oracle means Oracle SQL (ROWNUM, ALL_TAB_COLUMNS/USER_TAB_COLUMNS, dual). "
            "Never mix dialects. Oracle uses :name binds, not @name or ?. "
            "Use parameterized :name values. Qualify tables with the "
            "configured schema after checking source code. "
            "Schema is context, not a security boundary. "
            "Menu and business evidence may use different sources. Defaults apply only when no "
            "datasource_id is supplied. Never infer business DB from menu DB.\n"
            + json.dumps({
                "sources": [source.model_dump() for source in snapshot.sources.values()],
                "menu_default": snapshot.binding.menu_default,
                "business_default": snapshot.binding.business_default,
            }, ensure_ascii=False)
        )

    def execute(
        self, session, query: DataQuery, stage: str | None = None, *, stop_requested=None,
    ) -> QueryResult:
        if query.procedure and session.database_binding is None:
            raise ValueError("读取过程定义需要项目绑定的 SQL Server 数据源")
        if query.query_kind == "menu_catalog":
            if stage not in {None, "page_lookup"}:
                raise ValueError("目录请求必须使用 page_lookup，不能代替业务数据查询")
            return self._menu_catalog(session, query, stop_requested)
        if session.database_binding is not None:
            if self.service is None:
                raise ValueError("项目数据源服务不可用")
            return self.service.execute(
                session.database_binding, query, stage, stop_requested=stop_requested,
            )
        if self.legacy is None:
            raise ValueError("当前任务未配置只读数据源")
        if query.datasource_id is not None:
            raise ValueError("旧单连接任务不能选择项目数据源，请新建任务")
        if session.database_reference != self.reference:
            raise ValueError("任务原有数据库连接已变化，请恢复原配置或新建任务")
        return self.legacy.execute(query)

    def _menu_catalog(self, session, query: DataQuery, stop_requested) -> QueryResult:
        """宿主加载当前项目显式配置；目录只给候选，不替模型决定入口。"""
        from autocoding_agent.navigation_config import load_navigation_config
        from autocoding_agent.services.investigation.page_catalog import MenuCatalogService
        from autocoding_agent.services.investigation.path_resolution import (
            resolve_navigation_path,
        )

        snapshot = session.database_binding
        if self.service is None or snapshot is None or not session.project:
            raise ValueError("完整目录需要项目绑定的数据源，请配置后新建任务")
        source_id = query.datasource_id or snapshot.binding.menu_default
        if source_id is None:
            raise ValueError("请指定菜单数据源或设置项目菜单默认库")
        if source_id not in snapshot.binding.source_ids:
            raise ValueError("目录数据源不属于当前项目")
        configured = load_navigation_config(session.project, self.knowledge_root)
        matches = [item for item in configured.catalogs if item.datasource_id == source_id
                   or (item.datasource_id == "menu_default"
                       and source_id == snapshot.binding.menu_default)]
        if len(matches) != 1:
            raise ValueError("请在项目入口 MD 的 ace-navigation 中配置唯一匹配的目录 SQL")
        config = matches[0].model_copy(update={"datasource_id": source_id})
        query.datasource_id = source_id
        catalog = MenuCatalogService(self.service.settings.data_dir).load(
            session, config, self, refresh=query.refresh_catalog, stop_requested=stop_requested,
        )
        rows = []
        for row in catalog.rows:
            resolved = resolve_navigation_path(
                session.workspace, row["menu_path"], configured.path_mappings,
            )
            rows.append({**row, "candidate_paths": resolved.candidate_paths,
                         "path_notes": resolved.conflicts or resolved.missing})
        return QueryResult(
            query_name=query.name,
            source=QuerySource.model_validate(snapshot.sources[source_id].model_dump()),
            columns=["menu_id", "menu_name", "menu_path", "candidate_paths", "path_notes"],
            rows=rows, returned_rows=len(rows), truncated=not catalog.complete,
            catalog_info=catalog.model_dump(mode="json", exclude={"rows"}),
        )
