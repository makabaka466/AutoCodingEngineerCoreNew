"""审批前核对方案清单完整性，并把执行中新增范围转换为增量审批。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from autocoding_agent.model.approval.proposal import (
    ApprovalRequest,
    ApprovalScope,
    ChangeProposal,
    ProposedChange,
)
from autocoding_agent.model.approval.snapshot import (
    ApprovalSnapshot,
    ImplementationReport,
)
from autocoding_agent.services.investigation.project_scope import ProjectScope

_PATH_PATTERN = re.compile(
    r"(?<![\w/\\])(?:[A-Za-z]:[\\/])?(?:[\w.\-]+[\\/])*[\w.\-]+"
    r"\.(?:cs|resx|csproj|vb|xaml|py|sql|ts|tsx|js|jsx|java|go|rs|json|xml|md)\b",
    re.IGNORECASE,
)
_READ_ONLY_HINTS = ("只读", "参考", "read-only", "readonly", "reference", "不修改", "保持不变")


def _normalized(reference: str) -> str:
    value = reference.strip().strip("`'\"()[]{}，,。；;")
    value = value.replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.casefold()


def _family_key(path: str) -> str:
    name = Path(path.replace("\\", "/")).name.casefold()
    for suffix in (
        ".designer.cs", ".designer.vb", ".resx", ".xaml", ".cs", ".vb",
        ".csproj", ".vbproj",
    ):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


def _change_texts(proposal: ChangeProposal) -> list[str]:
    texts: list[str] = [proposal.summary, proposal.expected_result]
    texts.extend(proposal.impact)
    for change in proposal.changes:
        texts.extend((change.area, change.current, change.proposed))
    return texts


def _mentioned_paths(proposal: ChangeProposal) -> list[tuple[str, bool]]:
    mentions: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for text in _change_texts(proposal):
        for match in _PATH_PATTERN.finditer(text):
            raw = match.group(0)
            key = _normalized(raw)
            if key in seen:
                continue
            seen.add(key)
            window_start = max(0, match.start() - 24)
            prefix = text[window_start:match.start()].casefold()
            read_only = any(hint.casefold() in prefix for hint in _READ_ONLY_HINTS)
            mentions.append((raw, read_only))
    return mentions


def _project_roots(scope: ProjectScope):
    return [(entry.project_id, Path(entry.root)) for entry in scope.entries]


def proposal_completeness_issues(session: Any, proposal: ChangeProposal) -> list[str]:
    """检查清单遗漏的配套/提及文件；结论只影响审批前补正，不擅自扩大授权。"""

    issues: list[str] = []
    scope = ProjectScope.from_session(session)
    planned: set[tuple[str | None, str]] = set()
    planned_families: dict[str, tuple[str, Path]] = {}
    for change in proposal.changes:
        if not change.path:
            continue
        normalized = _normalized(change.path)
        planned.add((change.project_id, normalized))
        root = scope.root_for_project(change.project_id) or scope.primary_root
        target = Path(root) / change.path
        planned_families.setdefault(_family_key(change.path), (change.project_id, target))

    def planned_any(normalized_or_name: str) -> bool:
        key = _normalized(normalized_or_name)
        if any(key == path for _, path in planned):
            return True
        name = Path(key).name
        return any(Path(path).name == name for _, path in planned)

    # 1. 同目录已存在的配套文件（例如 .Designer.cs / .resx）不能遗漏。
    for change in proposal.changes:
        if not change.path or not change.path.casefold().endswith(".cs"):
            continue
        if change.path.casefold().endswith(".designer.cs"):
            continue
        root = scope.root_for_project(change.project_id) or scope.primary_root
        target = Path(root) / change.path
        base = target.name[: -len(".cs")]
        for suffix in (".Designer.cs", ".resx"):
            companion = target.with_name(base + suffix)
            if not companion.is_file():
                continue
            relative = companion.relative_to(Path(root)).as_posix()
            if not planned_any(relative):
                issues.append(
                    f"方案修改「{change.path}」，但同目录已有配套文件「{relative}」未列入修改清单。"
                )

    # 2. 方案文字提到的文件：同族配套文件或尚不存在的新文件必须结构化列项。
    new_planned_exists = False
    for change in proposal.changes:
        if not change.path:
            continue
        root = scope.root_for_project(change.project_id) or scope.primary_root
        if not (Path(root) / change.path).is_file():
            new_planned_exists = True
            break
    for raw, read_only in _mentioned_paths(proposal):
        normalized = _normalized(raw)
        if planned_any(normalized) or read_only:
            continue
        family = _family_key(raw)
        name = Path(normalized).name
        if family in planned_families and "." in name:
            planned_owner, _ = planned_families[family]
            if not planned_any(normalized):
                issues.append(
                    f"方案描述提到的配套文件「{raw}」未列入结构化修改清单。"
                )
            continue
        # 检查该路径是否已存在于任一授权项目。
        existing = _locate_mention(scope, raw)
        if existing is None:
            # 尚不存在的新文件（例如新增 Designer.cs/.resx）：不能只写在描述里。
            if not normalized.endswith((".csproj", ".vbproj")):
                issues.append(
                    f"方案描述提到拟创建文件「{raw}」，但未列入结构化修改清单。"
                )
            continue
        if normalized.endswith((".csproj", ".vbproj")) and new_planned_exists:
            issues.append(
                f"方案新增了源文件，但描述提到的项目文件「{raw}」未列入修改清单。"
            )
    return list(dict.fromkeys(issues))


def _locate_mention(scope: ProjectScope, reference: str) -> Path | None:
    candidate = Path(reference.replace("\\", "/")).expanduser()
    for _, root in _project_roots(scope):
        target = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        try:
            if target.is_file() and target.is_relative_to(root):
                return target
        except OSError:
            continue
    return None


def incremental_proposal(
    previous: ApprovalSnapshot,
    approval: ApprovalRequest,
    report: ImplementationReport | None,
) -> ApprovalRequest | None:
    """执行中需要扩大范围时，只展示新增文件及仍未完成的旧批准项。"""

    if approval.scope != ApprovalScope.MODIFY or approval.proposal is None:
        return None
    try:
        old_approval = ApprovalRequest.model_validate_json(previous.approval_json)
    except Exception:
        old_approval = None
    old_changes = (
        old_approval.proposal.changes
        if old_approval is not None and old_approval.proposal is not None
        else []
    )
    old_by_key: dict[tuple[str | None, str], ProposedChange] = {}
    for change in old_changes:
        if change.path:
            old_by_key[(change.project_id, _normalized(change.path))] = change
    for change in previous.planned_changes:
        old_by_key.setdefault(
            (change.project_id, _normalized(change.path)),
            ProposedChange(
                path=change.path, project_id=change.project_id,
                area=change.path, current="已批准修改", proposed="按原批准方案完成",
            ),
        )

    changed: set[tuple[str | None, str]] = set()
    if report is not None:
        changed.update(
            (None if project == "primary" else project, _normalized(path))
            for project, paths in report.project_changed_paths.items()
            for path in paths
        )

    new_changes: list[ProposedChange] = []
    new_keys: set[tuple[str | None, str]] = set()
    for change in approval.proposal.changes:
        key = (change.project_id, _normalized(change.path or ""))
        if key in old_by_key:
            continue  # 已在原审批范围内，不需要重复审批。
        new_changes.append(change)
        new_keys.add(key)
    if not new_changes:
        return None

    # 原审批中尚未完成的文件继续保留在合并后的授权范围内。
    carried = [
        change for key, change in old_by_key.items()
        if key not in changed and key not in new_keys
    ]
    proposal = ChangeProposal(
        summary="增量审批：" + approval.proposal.summary,
        changes=[*carried, *new_changes],
        expected_result=approval.proposal.expected_result,
        impact=approval.proposal.impact,
        validation=approval.proposal.validation,
        preview_markdown=approval.proposal.preview_markdown,
    )
    return ApprovalRequest(
        scope=approval.scope,
        reason=approval.reason,
        proposed_actions=approval.proposed_actions,
        proposal=proposal,
    )
