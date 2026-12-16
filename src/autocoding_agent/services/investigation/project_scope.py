"""任务范围：候选项目、规范根目录与证据归属的唯一解析入口。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from autocoding_agent.model.task.event import AgentEvent, EventType

_MAX_ADDITIONAL_DIRS = 5
_FULL_MOUNT_LIMIT = 4


class AmbiguousProjectPath(ValueError):
    """同名相对路径存在于多个候选项目，宿主不替模型选择。"""


class ScopeRevoked(ValueError):
    """任务的主项目已被撤销访问权，本轮不得继续执行。"""


@dataclass(frozen=True)
class ScopeEntry:
    project_id: str | None
    root: str


@dataclass(frozen=True)
class LocatedPath:
    entry: ScopeEntry
    path: Path
    relative: str


@dataclass(frozen=True)
class ProjectScope:
    """primary_root 只用于启动进程；其余根目录同样可读。"""

    primary_root: str
    entries: tuple[ScopeEntry, ...]

    @classmethod
    def from_session(cls, session: Any) -> ProjectScope:
        workspace = str(Path(session.workspace).expanduser().resolve())
        roots = list(dict.fromkeys(
            str(Path(root).expanduser().resolve())
            for root in getattr(session, "authorized_roots", []) or []
            if root
        ))
        # 授权根是唯一入口；候选项目不能凭 project_roots 重新加入已撤销的目录。
        if roots:
            authorized = set(roots)
            if workspace not in authorized:
                workspace = roots[0]
        else:
            roots = [workspace]
            authorized = {workspace}
        project_roots = {
            project_id: str(Path(root).expanduser().resolve())
            for project_id, root in (getattr(session, "project_roots", {}) or {}).items()
            if project_id and root and str(Path(root).expanduser().resolve()) in authorized
        }
        by_root = {root: project_id for project_id, root in project_roots.items()}
        candidates = list(getattr(session, "candidate_project_ids", []) or [])
        ordered: list[ScopeEntry] = [ScopeEntry(by_root.get(workspace), workspace)]
        seen = {workspace}
        for project_id in candidates:
            root = project_roots.get(project_id)
            if root is None or root in seen or root not in authorized:
                continue
            ordered.append(ScopeEntry(project_id, root))
            seen.add(root)
        for root in roots:
            if root in seen:
                continue
            ordered.append(ScopeEntry(by_root.get(root), root))
            seen.add(root)
        return cls(primary_root=workspace, entries=tuple(ordered))

    @property
    def roots(self) -> tuple[str, ...]:
        return tuple(entry.root for entry in self.entries)

    @property
    def additional_roots(self) -> tuple[str, ...]:
        return tuple(
            entry.root for entry in self.entries if entry.root != self.primary_root
        )

    def root_for_project(self, project_id: str | None) -> str | None:
        if not project_id:
            return None
        return next(
            (entry.root for entry in self.entries if entry.project_id == project_id), None,
        )

    def project_for_root(self, root: str) -> str | None:
        resolved = str(Path(root).expanduser().resolve())
        return next(
            (entry.project_id for entry in self.entries if entry.root == resolved), None,
        )

    def entry_for_root(self, root: str) -> ScopeEntry | None:
        resolved = str(Path(root).expanduser().resolve())
        return next((entry for entry in self.entries if entry.root == resolved), None)

    def entry_for_project(self, project_id: str | None) -> ScopeEntry | None:
        if not project_id:
            return None
        return next(
            (entry for entry in self.entries if entry.project_id == project_id), None,
        )

    def locate_for_project(self, project_id: str, reference: str) -> LocatedPath | None:
        """在指定项目内解析引用；同名文件不再视为歧义，但仍不得越出该项目根。"""
        entry = self.entry_for_project(project_id)
        if entry is None:
            return None
        candidate = Path(reference).expanduser()
        target = candidate.resolve() if candidate.is_absolute() else (
            Path(entry.root) / candidate
        ).resolve()
        if not target.is_relative_to(Path(entry.root)):
            return None
        return LocatedPath(
            entry=entry, path=target,
            relative=target.relative_to(Path(entry.root)).as_posix(),
        )

    def absolute(self, entry: ScopeEntry, relative: str) -> Path:
        return (Path(entry.root) / relative).resolve()

    def locate(self, reference: str) -> LocatedPath | None:
        """解析模型引用；相对路径同名候选多于一个时抛 AmbiguousProjectPath。"""
        candidate = Path(reference).expanduser()
        if candidate.is_absolute():
            resolved = candidate.resolve()
            matched = self._longest_entry(resolved)
            if matched is None:
                return None
            entry, relative = matched
            return LocatedPath(entry=entry, path=resolved, relative=relative)
        matches: list[LocatedPath] = []
        for entry in self.entries:
            target = (Path(entry.root) / candidate).resolve()
            if target.is_file() and target.is_relative_to(Path(entry.root)):
                matches.append(LocatedPath(
                    entry=entry, path=target, relative=target.relative_to(entry.root).as_posix(),
                ))
        if len(matches) > 1:
            raise AmbiguousProjectPath("同名相对路径存在于多个项目，请提供绝对路径或项目名。")
        return matches[0] if matches else None

    def entry_for_path(self, path: str | Path) -> tuple[ScopeEntry, str]:
        """按最长根归属路径；嵌套项目不会被外层主项目吞并。"""
        resolved = Path(path).expanduser().resolve()
        matched = self._longest_entry(resolved)
        if matched is None:
            raise ValueError("路径不在任何授权项目内。")
        return matched

    def _longest_entry(self, path: Path) -> tuple[ScopeEntry, str] | None:
        matched: tuple[ScopeEntry, str] | None = None
        for entry in self.entries:
            root = Path(entry.root)
            if path.is_relative_to(root):
                relative = path.relative_to(root).as_posix()
                if matched is None or len(root.parts) > len(Path(matched[0].root).parts):
                    matched = (entry, relative)
        return matched


def update_preferred_projects(session: Any, preferred_project_ids: list[str] | None) -> bool:
    """调整区域任务的重点项目顺序；不改变区域根目录、主项目或写权限。"""
    if not getattr(session, "area_id", None):
        raise ValueError("只有区域任务支持调整项目选择。")
    roots = [
        str(Path(root).expanduser().resolve())
        for root in (getattr(session, "authorized_roots", []) or [])
        if root
    ]
    authorized = set(roots)
    project_roots = {
        project_id: str(Path(root).expanduser().resolve())
        for project_id, root in (getattr(session, "project_roots", {}) or {}).items()
        if project_id and root and (
            not authorized or str(Path(root).expanduser().resolve()) in authorized
        )
    }
    candidates = [
        project_id for project_id in (getattr(session, "candidate_project_ids", []) or [])
        if project_id in project_roots
    ] or list(project_roots)
    allowed = set(candidates)
    selected = list(dict.fromkeys(preferred_project_ids or []))
    unknown = [project_id for project_id in selected if project_id not in allowed]
    if unknown:
        raise ValueError("勾选的项目不属于当前区域任务，请刷新后重试。")
    previous = list(getattr(session, "preferred_project_ids", []) or [])
    if selected == previous:
        return False
    session.preferred_project_ids = selected
    session.events.append(AgentEvent(
        type=EventType.PROJECT_SCOPE_UPDATED,
        actor="user",
        message="用户调整了优先项目；仅影响后续轮次的调查顺序，不扩大写权限。",
        data={"from": previous, "to": selected, "area_id": session.area_id},
    ))
    return True


def restrict_to_projects(session: Any, allowed_project_ids: list[str] | set[str]) -> bool:
    """每轮执行前把任务范围收缩到当前用户仍可访问的项目；只缩不扩。"""
    allowed = {project_id for project_id in allowed_project_ids if project_id}
    if not allowed:
        raise ScopeRevoked("当前用户已无权访问该区域项目。")
    project_roots = {
        project_id: str(Path(root).expanduser().resolve())
        for project_id, root in (getattr(session, "project_roots", {}) or {}).items()
        if project_id and root
    }
    if not project_roots:
        return False
    workspace = str(Path(session.workspace).expanduser().resolve())
    primary_project = next(
        (project_id for project_id, root in project_roots.items() if root == workspace),
        None,
    )
    if primary_project is not None and primary_project not in allowed:
        raise ScopeRevoked("当前用户已无权访问任务主项目。")
    if (
        session.project and session.project in project_roots
        and session.project not in allowed
    ):
        raise ScopeRevoked("当前用户已无权访问任务主项目。")
    kept = {project_id: root for project_id, root in project_roots.items()
            if project_id in allowed}
    kept_roots = set(kept.values())
    authorized = [
        root for root in (getattr(session, "authorized_roots", []) or [])
        if root in kept_roots
    ]
    if workspace not in authorized and primary_project is None:
        authorized.insert(0, workspace)
    changed = (
        kept != project_roots
        or authorized != list(getattr(session, "authorized_roots", []) or [])
    )
    session.project_roots = kept
    session.authorized_roots = authorized
    session.candidate_project_ids = [
        project_id for project_id in (getattr(session, "candidate_project_ids", []) or [])
        if project_id in allowed
    ]
    session.preferred_project_ids = [
        project_id for project_id in (getattr(session, "preferred_project_ids", []) or [])
        if project_id in allowed
    ]
    session.expanded_project_ids = [
        project_id for project_id in (getattr(session, "expanded_project_ids", []) or [])
        if project_id in allowed
    ]
    if hasattr(session, "allowed_project_ids"):
        session.allowed_project_ids = [
            project_id
            for project_id in (getattr(session, "allowed_project_ids", []) or [])
            if project_id in allowed
        ]
    if hasattr(session, "project_bindings"):
        session.project_bindings = {
            project_id: snapshot
            for project_id, snapshot in (session.project_bindings or {}).items()
            if project_id in allowed
        }
    if hasattr(session, "query_defaults"):
        session.query_defaults = {
            project_id: defaults
            for project_id, defaults in (session.query_defaults or {}).items()
            if project_id in allowed
        }
    return changed


def scope_mounts(
    session: Any,
    scope: ProjectScope,
    attachment_dirs: list[str],
    image_dirs: list[str],
) -> tuple[list[str], dict[str, str], list[str]]:
    """附件目录优先保留；区域项目按 ≤4 全量挂载，超出时优先项目在前。"""
    reserved = list(dict.fromkeys((*attachment_dirs, *image_dirs)))
    area_entries = [
        entry for entry in scope.entries if entry.root != scope.primary_root
    ]
    def _priority(tag: str) -> set[str]:
        return {
            root for root in (
                scope.root_for_project(project_id)
                for project_id in (getattr(session, f"{tag}_project_ids", []) or [])
            ) if root
        }

    preferred = _priority("preferred")
    touched = _priority("touched") | _priority("expanded")

    def _rank(entry: ScopeEntry) -> tuple[int, int]:
        # 优先项目在前；调查中已涉及或已扩展的项目其次，避免后续线索无根可读。
        return (
            0 if entry.root in preferred else 1 if entry.root in touched else 2,
            entry.root,
        )

    if len(area_entries) > _FULL_MOUNT_LIMIT:
        area_entries = sorted(area_entries, key=_rank)
    budget = max(0, _MAX_ADDITIONAL_DIRS - len(reserved))
    selected = area_entries[:budget]
    omitted = area_entries[budget:]
    additional = list(dict.fromkeys(
        (*[entry.root for entry in selected], *reserved),
    ))[:_MAX_ADDITIONAL_DIRS]
    mounted = [scope.primary_root, *[entry.root for entry in selected]]
    root_projects = {
        entry.root: entry.project_id
        for entry in scope.entries
        if entry.project_id and entry.root in mounted
    }
    if omitted:
        session.events.append(AgentEvent(
            type=EventType.PROJECT_SCOPE_MOUNTED,
            actor="host",
            message="已挂载优先项目根；其余候选可按线索继续追加。",
            data={
                "mounted_project_ids": [
                    entry.project_id for entry in scope.entries
                    if entry.project_id and entry.root in mounted
                ],
                "omitted_project_ids": [
                    entry.project_id for entry in omitted if entry.project_id
                ],
                "omitted_roots": len(omitted),
            },
        ))
    return additional, root_projects, mounted


def write_scope_mounts(
    session: Any,
    scope: ProjectScope,
    approved_project_ids: list[str],
    attachment_dirs: list[str],
) -> tuple[list[str], dict[str, str], list[str]]:
    """写阶段只挂载主项目与获批项目；获批项目优先占用有限挂载名额。"""
    approved = set(approved_project_ids)
    entries = [
        entry for entry in scope.entries
        if entry.root == scope.primary_root or entry.project_id in approved
    ]
    reserved = list(dict.fromkeys(attachment_dirs))
    selected = [
        entry for entry in entries if entry.root != scope.primary_root
    ][:_MAX_ADDITIONAL_DIRS]
    remaining = max(0, _MAX_ADDITIONAL_DIRS - len(selected))
    additional = list(dict.fromkeys(
        (*[entry.root for entry in selected], *reserved[:remaining]),
    ))[:_MAX_ADDITIONAL_DIRS]
    mounted = [scope.primary_root, *[entry.root for entry in selected]]
    root_projects = {
        entry.root: entry.project_id
        for entry in entries
        if entry.project_id and entry.root in mounted
    }
    omitted = [entry for entry in entries if entry.root not in mounted]
    if omitted:
        session.events.append(AgentEvent(
            type=EventType.PROJECT_SCOPE_MOUNTED,
            actor="host",
            message="写阶段挂载名额不足；未挂载的获批项目本轮不可写。",
            data={
                "mounted_project_ids": [
                    entry.project_id for entry in entries if entry.root in mounted
                ],
                "omitted_project_ids": [
                    entry.project_id for entry in omitted if entry.project_id
                ],
                "phase": "write",
            },
        ))
    return additional, root_projects, mounted


def scope_prompt(session: Any) -> str:
    """给模型的紧凑区域索引；优先项目只影响顺序，不限制读取。"""
    area_id = getattr(session, "area_id", None)
    if not area_id:
        return ""
    scope = ProjectScope.from_session(session)
    preferred = set(getattr(session, "preferred_project_ids", []) or [])
    touched = set(getattr(session, "touched_project_ids", []) or [])
    expanded = set(getattr(session, "expanded_project_ids", []) or [])
    lines: list[str] = []
    for entry in scope.entries:
        tags = []
        if entry.root == scope.primary_root:
            tags.append("primary")
        if entry.project_id in preferred:
            tags.append("preferred")
        if entry.project_id in touched:
            tags.append("touched")
        if entry.project_id in expanded:
            tags.append("expanded")
        labels = (getattr(session, "project_labels", {}) or {}).get(
            entry.project_id or "",
        ) or {}
        if labels.get("role"):
            tags.append(f"role: {labels['role']}")
        label = labels.get("alias") or Path(entry.root).name or entry.project_id or "workspace"
        suffix = f" [{', '.join(tags)}]" if tags else ""
        lines.append(f"- {entry.project_id or 'workspace'} ({label}){suffix}")
    return (
        "\n<project_scope>\n"
        f"area: {area_id}\n"
        "preferred changes investigation order only. Only roots mounted for this run can be "
        "read directly; if a needed project is absent, report the scope limit instead of "
        "guessing. Writes still require an approved proposal per project and file; all "
        "authorized projects may be proposed, not only the primary project. Cite project_id "
        "and a project-relative path. A same-named file in another project is a different "
        "file; never substitute it.\n"
        + "\n".join(lines) + "\n</project_scope>\n"
    )
