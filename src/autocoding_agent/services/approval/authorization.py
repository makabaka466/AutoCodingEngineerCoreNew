"""把审批快照中的写入范围投影为可执行的工具授权规则。"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from autocoding_agent.model.approval.snapshot import (
    ApprovalSnapshot,
    ApprovedChange,
)

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:/")
_PERMISSION_SPECIAL = set("*?[]\\")


def permission_path(target: Path) -> str:
    """生成精确锚定的 Claude Code 绝对路径模式，避免同名子目录误匹配。

    Windows 绝对模式使用 `//c/...` 小写盘符形式；POSIX 使用 `//` 开头的绝对路径。
    路径中可能被权限规则当作通配符的字符使用反斜杠转义。
    """

    posix = target.resolve().as_posix()
    if _WINDOWS_DRIVE.match(posix):
        spec = f"//{posix[0].lower()}/{posix[3:]}"
    else:
        spec = "//" + posix.lstrip("/")
    return "".join(
        f"\\{character}" if character in _PERMISSION_SPECIAL else character
        for character in spec
    )


def _rule_path(
    workspace: Path,
    project_roots: dict[str, str] | None,
    project_id: str | None,
    relative: str,
) -> str | None:
    root = (project_roots or {}).get(project_id or "")
    base = Path(root).resolve() if root else workspace.resolve()
    target = (base / relative).resolve()
    try:
        target.relative_to(base)
        if project_id and not root:
            return None
    except ValueError:
        return None
    return permission_path(target)


def planned_changes(snapshot: ApprovalSnapshot) -> tuple[ApprovedChange, ...]:
    """统一新旧审批快照的改动清单表示。"""

    if snapshot.planned_changes:
        return snapshot.planned_changes
    return tuple(ApprovedChange(path=path) for path in snapshot.planned_paths)


def approved_write_rules(
    snapshot: ApprovalSnapshot,
    workspace: str,
    project_roots: dict[str, str] | None = None,
    *,
    only_changes: Iterable[ApprovedChange] | None = None,
) -> tuple[str, ...]:
    """仅为可写清单中的文件生成精确 Edit/Write 规则，不放开其他路径。"""

    workspace_path = Path(workspace)
    changes = planned_changes(snapshot)
    if only_changes is not None:
        allowed_keys = {
            (item.project_id, item.path) for item in only_changes
        }
        changes = tuple(
            item for item in changes if (item.project_id, item.path) in allowed_keys
        )
    rules: list[str] = []
    for change in changes:
        spec = _rule_path(
            workspace_path, project_roots, change.project_id, change.path,
        )
        if spec is None:
            continue
        for tool in ("Edit", "Write"):
            rule = f"{tool}({spec})"
            if rule not in rules:
                rules.append(rule)
    return tuple(rules)


def _normalize_reference(reference: str) -> str:
    value = reference.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.casefold()


def is_approved_write(snapshot: ApprovalSnapshot, path: str) -> bool:
    """核对目标路径是否位于审批清单内，供工具执行前的宿主复核使用。"""

    normalized = _normalize_reference(path)
    return any(
        _normalize_reference(item.path) == normalized
        for item in planned_changes(snapshot)
    )
