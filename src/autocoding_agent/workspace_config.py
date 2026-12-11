"""Persistent non-secret project workspace configuration."""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from autocoding_agent.config import Settings, get_settings
from autocoding_agent.git_version import GitTarget, GitVersionError, GitVersionService
from autocoding_agent.workspace_knowledge import MarkdownKnowledgeService


class WorkspaceConfigError(ValueError):
    """A safe validation or persistence error for the settings UI."""


class WorkspaceConfig(BaseModel):
    """The configured source repository used when a new desktop task starts."""

    model_config = ConfigDict(extra="forbid")

    path: str
    git_remote: str | None = None
    git_branch: str | None = None

    @model_validator(mode="after")
    def complete_git_target(self):
        if bool(self.git_remote) != bool(self.git_branch):
            raise ValueError("Git 远端地址和目标分支必须同时填写")
        return self


class WorkspaceConfigState(BaseModel):
    config: WorkspaceConfig | None = None
    available: bool = False

    @property
    def configured(self) -> bool:
        return self.config is not None and self.available


class WorkspaceProject(WorkspaceConfig):
    """项目身份与路径分离；历史会话始终保留创建时的执行目录。"""

    id: str = Field(
        pattern=r"^ace-[a-zA-Z0-9_-]+$",
        description="稳定项目标识，同时用作各类项目知识文件的目录名",
    )
    name: str = Field(description="界面展示名称，允许修改")
    previous_paths: list[str] = Field(default_factory=list, description="旧会话归属匹配路径")
    migrated: bool = Field(default=False, description="是否来自旧版单工作区配置")
    disabled: bool = Field(default=False, description="迁移后目录不可用而停用；保留历史归属。")

    def owns(self, project: str | None, workspace: str) -> bool:
        if project == self.id:
            return True
        # 新项目 ID 不按目录兜底；仅接收旧版未使用稳定 ID 的会话。
        if project and project.startswith("ace-"):
            return False
        return Path(workspace).resolve() in {
            Path(path).resolve() for path in [self.path, *self.previous_paths]
        }


class AreaProjectBinding(BaseModel):
    """项目在某个区域中的角色；项目身份本身保持全局唯一。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    project_id: str = Field(pattern=r"^ace-[a-zA-Z0-9_-]+$")
    alias: str | None = Field(default=None, max_length=80)
    role: str | None = Field(default=None, max_length=80)
    priority: int = Field(default=0, ge=-100, le=100)
    default_business_source: str | None = None
    default_menu_source: str | None = None


class WorkspaceArea(BaseModel):
    """区域的候选项目池；同一项目可被多个区域绑定。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=r"^ace-area-[a-zA-Z0-9_-]+$")
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=400)
    bindings: list[AreaProjectBinding] = Field(default_factory=list, max_length=100)
    shared_knowledge: bool = True

    @property
    def project_ids(self) -> list[str]:
        return [binding.project_id for binding in self.bindings]


class WorkspaceConfigStore:
    """Atomically store a validated workspace path outside the project repository."""

    def __init__(self, data_dir: str | Path) -> None:
        self.path = Path(data_dir).expanduser().resolve() / "workspace" / "project.json"

    def load(self) -> WorkspaceConfigState:
        if self.path.with_name("projects.json").is_file():
            projects = self.list_projects()
            config = projects[0] if projects else None
            return WorkspaceConfigState(
                config=config, available=bool(config and Path(config.path).is_dir()),
            )
        if not self.path.is_file():
            return WorkspaceConfigState()
        try:
            config = WorkspaceConfig.model_validate_json(
                self.path.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise WorkspaceConfigError(f"项目路径配置文件无效：{exc}") from exc
        candidate = Path(config.path).expanduser()
        return WorkspaceConfigState(config=config, available=candidate.is_dir())

    def save(
        self, workspace: str | Path, git_remote: str | None = None,
        git_branch: str | None = None,
    ) -> WorkspaceConfigState:
        if self.path.with_name("projects.json").is_file():
            projects = self.list_projects()
            current = projects[0] if projects else None
            project = self.save_project(
                current.name if current else Path(workspace).name, workspace,
                git_remote, git_branch, project_id=current.id if current else None,
            )
            return WorkspaceConfigState(config=project, available=True)
        config = self._validated_config(workspace, git_remote, git_branch)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(
                json.dumps(config.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError as exc:
            raise WorkspaceConfigError(f"无法保存项目路径配置：{exc}") from exc
        finally:
            temporary.unlink(missing_ok=True)
        return WorkspaceConfigState(config=config, available=True)

    def list_projects(self) -> list[WorkspaceProject]:
        catalog = self.path.with_name("projects.json")
        if catalog.is_file():
            try:
                return TypeAdapter(list[WorkspaceProject]).validate_json(
                    catalog.read_text(encoding="utf-8")
                )
            except (OSError, ValueError) as exc:
                raise WorkspaceConfigError(f"项目配置文件无效：{exc}") from exc
        legacy = self.load().config
        if legacy is None:
            return []
        projects = [WorkspaceProject(
            **legacy.model_dump(), id=f"ace-{uuid4().hex}",
            name=Path(legacy.path).name or "默认项目", migrated=True,
        )]
        self._save_projects(projects)
        return projects

    def save_project(
        self, name: str, workspace: str | Path, git_remote: str | None = None,
        git_branch: str | None = None, *, project_id: str | None = None,
    ) -> WorkspaceProject:
        name = name.strip()
        if not name or len(name) > 80 or any(ord(char) < 32 for char in name):
            raise WorkspaceConfigError("项目名称须为 1–80 个字符，不能包含控制字符。")
        config = self._validated_config(workspace, git_remote, git_branch)
        canonical = Path(config.path)
        projects = self.list_projects()
        current = next((item for item in projects if item.id == project_id), None)
        if project_id and current is None:
            raise WorkspaceConfigError("待修改的项目不存在，请刷新配置。")
        for item in projects:
            if item.id == project_id:
                continue
            if item.name.casefold() == name.casefold():
                raise WorkspaceConfigError("项目名称已存在。")
            if canonical in {Path(p).resolve() for p in [item.path, *item.previous_paths]}:
                raise WorkspaceConfigError("该路径已归属其他项目，不能重复绑定。")
        previous = list(current.previous_paths) if current else []
        if current and current.path != str(canonical) and current.path not in previous:
            previous.append(current.path)
        project = WorkspaceProject(
            id=current.id if current else f"ace-{uuid4().hex}", name=name,
            **config.model_dump(),
            previous_paths=previous, migrated=current.migrated if current else False,
        )
        projects = [project if item.id == project.id else item for item in projects]
        if current is None:
            projects.append(project)
        self._save_projects(projects)
        return project

    @staticmethod
    def _validated_config(
        workspace: str | Path, git_remote: str | None, git_branch: str | None,
    ) -> WorkspaceConfig:
        """旧接口与项目维护共用目录和 Git 校验，保持原有调用契约。"""
        if not str(workspace).strip():
            raise WorkspaceConfigError("请先选择项目代码根目录。")
        try:
            canonical = Path(workspace).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise WorkspaceConfigError(f"项目路径不存在或无法访问：{exc}") from exc
        if not canonical.is_dir():
            raise WorkspaceConfigError("项目路径必须是一个可访问的目录。")
        config = WorkspaceConfig(
            path=str(canonical), git_remote=git_remote or None,
            git_branch=git_branch or None,
        )
        if config.git_remote:
            try:
                GitVersionService(GitTarget(
                    canonical, config.git_remote, config.git_branch or "",
                ))
            except GitVersionError as exc:
                raise WorkspaceConfigError(str(exc)) from exc
        return config

    def _save_projects(self, projects: list[WorkspaceProject]) -> None:
        catalog = self.path.with_name("projects.json")
        catalog.parent.mkdir(parents=True, exist_ok=True)
        temporary = catalog.with_name(f".{catalog.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(
                json.dumps([p.model_dump() for p in projects], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, catalog)
        finally:
            temporary.unlink(missing_ok=True)

    def _areas_catalog(self) -> Path:
        return self.path.with_name("areas.json")

    def list_areas(self) -> list[WorkspaceArea]:
        catalog = self._areas_catalog()
        if not catalog.is_file():
            return []
        try:
            return TypeAdapter(list[WorkspaceArea]).validate_json(
                catalog.read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise WorkspaceConfigError(f"区域配置文件无效：{exc}") from exc

    def save_area(
        self, name: str, project_ids: list[str], description: str = "",
        *, area_id: str | None = None,
        bindings: list[AreaProjectBinding] | None = None,
    ) -> WorkspaceArea:
        """保存区域绑定；同一项目可保留在多个区域，删除区域不影响项目。"""
        name = name.strip()
        if not name or len(name) > 80 or any(ord(char) < 32 for char in name):
            raise WorkspaceConfigError("区域名称须为 1–80 个字符，不能包含控制字符。")
        description = description.strip()
        if len(description) > 400:
            raise WorkspaceConfigError("区域说明不能超过 400 个字符。")
        ordered = list(dict.fromkeys(project_ids))
        if not ordered:
            raise WorkspaceConfigError("区域至少绑定一个项目。")
        known = {project.id for project in self.list_projects()}
        unknown = [project_id for project_id in ordered if project_id not in known]
        if unknown:
            raise WorkspaceConfigError("区域包含不存在的项目，请刷新配置。")
        areas = self.list_areas()
        current = next((area for area in areas if area.id == area_id), None)
        if area_id and current is None:
            raise WorkspaceConfigError("待修改的区域不存在，请刷新配置。")
        if any(area.id != area_id and area.name.casefold() == name.casefold() for area in areas):
            raise WorkspaceConfigError("区域名称已存在。")
        previous = {binding.project_id: binding for binding in current.bindings} if current else {}
        supplied = {binding.project_id: binding for binding in (bindings or [])}
        if set(supplied) - set(ordered):
            raise WorkspaceConfigError("区域项目角色包含已解绑的项目，请刷新后重试。")
        area_bindings = [
            supplied[project_id].model_copy(update={"project_id": project_id})
            if project_id in supplied
            else previous.get(project_id, AreaProjectBinding(project_id=project_id))
            for project_id in ordered
        ]
        area = WorkspaceArea(
            id=current.id if current else f"ace-area-{uuid4().hex}",
            name=name, description=description, bindings=area_bindings,
            shared_knowledge=current.shared_knowledge if current else True,
        )
        areas = [area if item.id == area.id else item for item in areas]
        if current is None:
            areas.append(area)
        self._save_areas(areas)
        return area

    def delete_area(self, area_id: str) -> None:
        areas = self.list_areas()
        remaining = [area for area in areas if area.id != area_id]
        if len(remaining) == len(areas):
            raise WorkspaceConfigError("待删除的区域不存在，请刷新配置。")
        self._save_areas(remaining)

    def areas_for_project(self, project_id: str) -> list[WorkspaceArea]:
        return [area for area in self.list_areas() if project_id in area.project_ids]

    def area_roots(self, area_id: str) -> list[Path]:
        """区域授权的只读根目录；供 Runtime 的 --add-dir 和搜索边界使用。"""
        roots: list[Path] = []
        for project in self.area_projects(area_id):
            root = Path(project.path).expanduser().resolve()
            if root not in roots:
                roots.append(root)
        return roots

    def area_projects(self, area_id: str) -> list[WorkspaceProject]:
        """按绑定优先级返回候选项目；缺失的项目被跳过，不阻断其余候选。"""
        area = next((item for item in self.list_areas() if item.id == area_id), None)
        if area is None:
            raise WorkspaceConfigError("待查看的区域不存在，请刷新配置。")
        projects = {project.id: project for project in self.list_projects()}
        ordered = sorted(area.bindings, key=lambda item: (-item.priority, item.project_id))
        return [
            projects[binding.project_id] for binding in ordered
            if binding.project_id in projects and not projects[binding.project_id].disabled
        ]

    def resolve_area_selection(
        self, area_id: str, preferred_project_ids: list[str] | None = None,
    ) -> tuple[list[WorkspaceProject], list[str]]:
        """返回候选项目（按优先级）和用户勾选的优先项目；空偏好原样保留。"""
        projects = self.area_projects(area_id)
        if not projects:
            raise WorkspaceConfigError("区域没有可用的项目，请刷新项目配置。")
        members = {project.id for project in projects}
        selected = list(dict.fromkeys(preferred_project_ids or []))
        unknown = [project_id for project_id in selected if project_id not in members]
        if unknown:
            raise WorkspaceConfigError("勾选的项目不属于该区域，请刷新后重试。")
        return projects, selected

    def available_area_projects(self, area_id: str) -> list[WorkspaceProject]:
        """候选可用性只按项目目录是否存在判断；知识或数据源缺失不阻断调查。"""
        return [
            project for project in self.area_projects(area_id)
            if Path(project.path).expanduser().is_dir()
        ]

    def _save_areas(self, areas: list[WorkspaceArea]) -> None:
        catalog = self._areas_catalog()
        catalog.parent.mkdir(parents=True, exist_ok=True)
        temporary = catalog.with_name(f".{catalog.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(
                json.dumps([area.model_dump() for area in areas], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, catalog)
        finally:
            temporary.unlink(missing_ok=True)


class WorkspaceConfigService:
    """Small facade shared by the desktop client and system settings window."""

    def __init__(
        self,
        settings: Settings | None = None,
        store: WorkspaceConfigStore | None = None,
        knowledge: MarkdownKnowledgeService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.store = store or WorkspaceConfigStore(self.settings.data_dir)
        self.knowledge = knowledge or MarkdownKnowledgeService()

    def list_projects(self) -> list[WorkspaceProject]:
        projects = self.store.list_projects()
        for project in projects:
            self.knowledge.ensure_project(
                project.id, legacy_name=project.name if project.migrated else None,
            )
        return projects

    def save_project(
        self, name: str, workspace: str | Path, git_remote: str | None = None,
        git_branch: str | None = None, *, project_id: str | None = None,
    ) -> WorkspaceProject:
        project = self.store.save_project(
            name, workspace, git_remote, git_branch, project_id=project_id,
        )
        self.knowledge.ensure_project(project.id)
        return project

    def list_areas(self) -> list[WorkspaceArea]:
        return self.store.list_areas()

    def save_area(
        self, name: str, project_ids: list[str], description: str = "",
        *, area_id: str | None = None,
        bindings: list[AreaProjectBinding] | None = None,
    ) -> WorkspaceArea:
        return self.store.save_area(
            name, project_ids, description, area_id=area_id, bindings=bindings,
        )

    def delete_area(self, area_id: str) -> None:
        self.store.delete_area(area_id)

    def areas_for_project(self, project_id: str) -> list[WorkspaceArea]:
        return self.store.areas_for_project(project_id)

    def area_projects(self, area_id: str) -> list[WorkspaceProject]:
        return self.store.area_projects(area_id)

    def resolve_area_selection(
        self, area_id: str, preferred_project_ids: list[str] | None = None,
    ) -> tuple[list[WorkspaceProject], list[str]]:
        return self.store.resolve_area_selection(area_id, preferred_project_ids)

    def available_area_projects(self, area_id: str) -> list[WorkspaceProject]:
        return self.store.available_area_projects(area_id)

    def area_roots(self, area_id: str) -> list[Path]:
        return self.store.area_roots(area_id)

    def inspect(self) -> WorkspaceConfigState:
        return self.store.load()

    def save(
        self, workspace: str | Path, git_remote: str | None = None,
        git_branch: str | None = None,
    ) -> WorkspaceConfigState:
        return self.store.save(workspace, git_remote, git_branch)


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


def resolve_area_start(
    workspace: str | Path,
    area_id: str | None,
    preferred_project_ids: list[str] | None,
    candidate_project_ids: list[str] | None,
    authorized_roots: list[str] | None,
    project_roots: dict[str, str] | None,
    data_dir: Path | None,
) -> tuple[str, list[str], list[str] | None, list[str], dict[str, str]]:
    """统一解析区域启动范围；主项目只由用户选择的工作目录决定。"""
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
        if not root_map and data_dir is not None:
            # 按路径反查项目，避免用候选顺序猜测目录归属。
            configured = WorkspaceConfigStore(data_dir).list_projects()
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
    if data_dir is None:
        raise ValueError("无法解析区域：缺少服务数据目录。")
    projects, preferred = WorkspaceConfigStore(data_dir).resolve_area_selection(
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
