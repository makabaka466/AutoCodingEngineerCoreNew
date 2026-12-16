"""把审批快照中的写入范围投影为可执行的工具授权规则。"""

from __future__ import annotations

from pathlib import Path

from autocoding_agent.model.approval.snapshot import ApprovalSnapshot


def _rule_path(
    workspace: Path,
    project_roots: dict[str, str] | None,
    project_id: str | None,
    relative: str,
) -> str:
    root = (project_roots or {}).get(project_id or "")
    base = Path(root).resolve() if root else workspace.resolve()
    target = (base / relative).resolve()
    try:
        return target.relative_to(workspace.resolve()).as_posix()
    except ValueError:
        # 授权根外的项目无法用相对路径表示；双斜线表示 Claude Code 绝对路径规则。
        return "//" + target.as_posix().lstrip("/")


def approved_write_rules(
    snapshot: ApprovalSnapshot,
    workspace: str,
    project_roots: dict[str, str] | None = None,
) -> tuple[str, ...]:
    """仅为审批清单中的文件生成 Edit/Write 规则，不放开整个工作区写入。"""

    workspace_path = Path(workspace)
    rules: list[str] = []
    for change in snapshot.planned_changes:
        spec = _rule_path(
            workspace_path, project_roots, change.project_id, change.path,
        )
        for tool in ("Edit", "Write"):
            rule = f"{tool}({spec})"
            if rule not in rules:
                rules.append(rule)
    if not rules and snapshot.planned_paths:
        for relative in snapshot.planned_paths:
            spec = _rule_path(workspace_path, project_roots, None, relative)
            for tool in ("Edit", "Write"):
                rule = f"{tool}({spec})"
                if rule not in rules:
                    rules.append(rule)
    return tuple(rules)


def is_approved_write(snapshot: ApprovalSnapshot, path: str) -> bool:
    """核对目标路径是否位于审批清单内，供工具执行前的宿主复核使用。"""

    normalized = path.replace("\\", "/").lstrip("./").casefold()
    planned = {
        item.path.replace("\\", "/").lstrip("./").casefold()
        for item in snapshot.planned_changes
    } or {
        item.replace("\\", "/").lstrip("./").casefold()
        for item in snapshot.planned_paths
    }
    return normalized in planned
