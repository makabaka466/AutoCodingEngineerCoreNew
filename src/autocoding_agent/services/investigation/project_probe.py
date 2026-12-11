"""按候选项目的入口配置生成探测计划；只提供事实，不直接决定项目。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from autocoding_agent.navigation_config import NavigationConfig, load_navigation_config
from autocoding_agent.services.investigation.page_catalog import MenuCatalogConfig


@dataclass(frozen=True)
class ProjectProbe:
    """一个候选项目可用的入口线索；namespace 命中只是候选证据。"""

    project_id: str
    namespace_matches: tuple[str, ...]
    menu_source_ids: tuple[str, ...]
    config: NavigationConfig


@dataclass(frozen=True)
class MenuSourceProbe:
    """同一菜单源只需读取一次；多个项目共享时保留各自配置供核对。"""

    datasource_id: str
    project_ids: tuple[str, ...]
    configs: tuple[MenuCatalogConfig, ...]


class ProjectProbeService:
    """读取候选项目的导航配置并归并菜单源；不执行数据库查询。"""

    def __init__(self, knowledge_root: Path) -> None:
        self.knowledge_root = Path(knowledge_root)

    def plan(self, project_ids: list[str] | tuple[str, ...], clue: str) -> list[ProjectProbe]:
        text = clue.casefold()
        plans: list[ProjectProbe] = []
        seen: set[str] = set()
        for project_id in project_ids:
            if not project_id or project_id in seen:
                continue
            seen.add(project_id)
            try:
                config = load_navigation_config(project_id, self.knowledge_root)
            except ValueError:
                config = NavigationConfig()
            namespaces = tuple(dict.fromkeys(
                rule.namespace_prefix for rule in config.path_mappings
                if rule.namespace_prefix.casefold() in text
            ))
            sources = tuple(dict.fromkeys(
                catalog.datasource_id for catalog in config.catalogs
            ))
            plans.append(ProjectProbe(
                project_id=project_id,
                namespace_matches=namespaces,
                menu_source_ids=sources,
                config=config,
            ))
        return plans

    @staticmethod
    def menu_sources(plans: list[ProjectProbe]) -> list[MenuSourceProbe]:
        grouped: dict[str, list[ProjectProbe]] = {}
        for plan in plans:
            for source_id in plan.menu_source_ids:
                grouped.setdefault(source_id, []).append(plan)
        probes = []
        for source_id, owners in grouped.items():
            configs: list[MenuCatalogConfig] = []
            seen: set[str] = set()
            for plan in owners:
                for catalog in plan.config.catalogs:
                    if catalog.datasource_id != source_id:
                        continue
                    key = catalog.model_dump_json()
                    if key in seen:
                        continue
                    seen.add(key)
                    configs.append(catalog)
            probes.append(MenuSourceProbe(
                datasource_id=source_id,
                project_ids=tuple(dict.fromkeys(plan.project_id for plan in owners)),
                configs=tuple(configs),
            ))
        return probes

    @staticmethod
    def namespace_projects(plans: list[ProjectProbe]) -> list[str]:
        """命名空间精确出现的项目排在前面；调用方仍需用 Read 核验身份。"""
        return [plan.project_id for plan in plans if plan.namespace_matches]
