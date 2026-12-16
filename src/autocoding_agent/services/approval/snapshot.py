"""有限文件审批核对，适用于 Git、SVN 和普通目录，不递归扫描代码库。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from autocoding_agent.model.approval.snapshot import (
    ApprovalSnapshot,
    ApprovedChange,
    FileFingerprint,
    ImplementationReport,
)
from autocoding_agent.services.investigation.assessment import (
    cycle_events,
    read_fingerprint,
)
from autocoding_agent.services.investigation.project_scope import (
    AmbiguousProjectPath,
    ProjectScope,
)

if TYPE_CHECKING:
    from autocoding_agent.model.approval.proposal import ApprovalRequest
    from autocoding_agent.model.development.session import AgentSession


MAX_SNAPSHOT_FILES = 128
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalized_path(workspace: str, reference: str) -> str | None:
    """限定为明确工作区内路径；目录或通配表达式不能充当文件授权。"""
    # Runtime用尖括号标记工作区外路径等脱敏内容，不能将其当作相对文件名。
    if not reference.strip() or any(char in reference for char in "*?\0<>"):
        return None
    try:
        root = Path(workspace).resolve()
        target = (root / reference.replace("\\", "/")).resolve()
        if not target.is_relative_to(root) or target == root or target.is_dir():
            return None
        return os.path.normcase(str(target.relative_to(root))).replace("\\", "/")
    except (OSError, ValueError, RuntimeError):
        return None


def _norm_relative(relative: str) -> str:
    return os.path.normcase(relative).replace("\\", "/")


def _label(project_id: str | None, path: str) -> str:
    return f"{project_id}:{path}" if project_id else path


def _change_location(
    scope: ProjectScope, path: str | None, declared: str | None,
) -> tuple[str | None, str, str | None]:
    """返回 (所属项目, 项目内相对路径, 绝对路径)；无法安全归属时给出原因。"""
    raw = (path or "").strip()
    if not raw:
        return None, "", "缺少明确的工作区内文件路径。"
    if any(char in raw for char in "*?\0<>"):
        return None, "", "缺少明确的工作区内文件路径。"
    if declared and scope.entry_for_project(declared) is None:
        return None, "", f"声明的项目 {declared} 不在当前任务范围内。"
    if not declared and not Path(raw).is_absolute():
        # 先做全范围歧义检查：已存在的同名文件分布在多个项目时，宿主不替模型选。
        try:
            located = scope.locate(raw)
        except AmbiguousProjectPath:
            return None, "", "同名文件存在于多个项目，请写明所属项目。"
        if located is not None:
            # 按最长根归属，嵌套项目不会被外层项目吞并。
            owner, relative = scope.entry_for_path(located.path)
            return owner.project_id, _norm_relative(relative), str(located.path)
        # 所有项目都不存在该文件时，落到下方按主根归属（计划新增文件的默认行为）。
    if Path(raw).is_absolute():
        target = Path(raw).expanduser().resolve()
    else:
        entry = scope.entry_for_project(declared) if declared else scope.entry_for_root(
            scope.primary_root,
        )
        if entry is None:
            return None, "", "缺少明确的工作区内文件路径。"
        target = (Path(entry.root) / raw).resolve()
    try:
        owner, relative = scope.entry_for_path(target)
    except ValueError:
        return None, "", "路径不在任何授权项目内。"
    if declared and owner.project_id != declared:
        return None, "", (
            f"声明项目 {declared} 与实际目录属于其他项目 {owner.project_id}。"
        )
    if target.is_dir():
        return None, "", "路径是目录，不能作为文件授权。"
    return owner.project_id, _norm_relative(relative), str(target)


def _fingerprints(
    workspace: str, paths: Iterable[str], project_id: str | None = None,
) -> tuple[FileFingerprint, ...]:
    result: list[FileFingerprint] = []
    remaining = MAX_SNAPSHOT_BYTES
    for path in paths:
        state, sha256 = "unverified", None
        try:
            # 再次解析，防止审阅期间路径被替换为指向工作区外的符号链接。
            normalized = normalized_path(workspace, path)
            target = Path(workspace) / path
            if normalized == path and not target.exists():
                state = "missing"
            elif normalized == path and target.is_file():
                size = target.stat().st_size
                if size <= remaining:
                    remaining -= size
                    sha256 = read_fingerprint(workspace, path)
                    if sha256:
                        state = "present"
        except (OSError, ValueError):
            pass
        result.append(FileFingerprint(
            path=path, project_id=project_id, state=state, sha256=sha256,
        ))
    return tuple(result)


def _context_sha256(session: AgentSession) -> str:
    # 不绑定不断变化的存储版本/运行事件；只绑定审批赖以成立的任务输入和调查上下文。
    fields = {
        "id", "workspace", "project", "goal", "cycle_number", "cycle_objective",
        "source_incident_key", "source_incident_revision", "task_analysis",
        "investigation_entry", "database_binding", "database_reference",
        "area_id", "candidate_project_ids", "preferred_project_ids",
        "project_roots", "authorized_roots", "touched_project_ids",
        "expanded_project_ids", "approved_write_project_ids", "query_defaults",
    }
    context = session.model_dump(mode="json", include=fields)
    context["user_messages"] = [
        item.model_dump(mode="json") for item in session.messages if item.role.value == "user"
    ]
    return _digest(_canonical(context))


def snapshot_approval(session: AgentSession, approval: ApprovalRequest) -> ApprovalSnapshot:
    """在展示待审方案时冻结内容及文件现状；有缺口时保存原因而非默许写入。"""
    planned: dict[tuple[str | None, str], None] = {}
    issues: list[str] = []
    scope = ProjectScope.from_session(session)
    if approval.scope.value == "modify":
        if approval.proposal is None:
            issues.append("修改方案缺少完整的改动内容，请重新生成方案。")
        for change in approval.proposal.changes if approval.proposal else ():
            owner, path, detail = _change_location(scope, change.path, change.project_id)
            if not path:
                issues.append(f"改动项「{change.area}」{detail or '无法安全归属。'}")
                continue
            planned[(owner, path)] = None
        if approval.proposal is not None:
            from autocoding_agent.services.approval.completeness import (
                proposal_completeness_issues,
            )

            issues.extend(proposal_completeness_issues(session, approval.proposal))

    def _root(project_id: str | None) -> str:
        return scope.root_for_project(project_id) or scope.primary_root

    primary = next(
        (entry.project_id for entry in scope.entries if entry.root == scope.primary_root),
        None,
    )
    execution = getattr(session, "approved_execution", None)
    planned_projects = {project for project, _ in planned if project}
    if not planned_projects and execution is not None and execution.planned_projects:
        # 验证审批继承已批准实施的项目范围，避免逐项目验证要求在验证阶段丢失。
        planned_projects = set(execution.planned_projects)
    reads: dict[tuple[str | None, str], str | None] = {}
    for event in cycle_events(session):
        data = event.data
        tool = str(data.get("tool_name", "")).casefold()
        if (event.type.value == "tool_finished" and tool in {"read", "write", "edit"}
                and not data.get("is_error", True)):
            event_project = data.get("project_id") or primary
            if planned_projects and event_project not in planned_projects:
                # 未参与改动的项目读取只作为调查依据，不进入写入审批基线。
                continue
            raw = str(data.get("path") or "")
            path = normalized_path(_root(event_project), raw)
            # 已成功实施的文件使用最新宿主写入指纹；不让先前正常 Read 阻断后续验证。
            if path is not None and (tool == "read" or (event_project, path) in reads):
                reads[(event_project, path)] = data.get("content_sha256")
    # 验证审批继承已批准实施的文件范围，即使旧 Runtime 不提供逐工具事件也能核对。
    # 这里只保存当前基线，绝不扩充验证阶段的写权限。
    inherited = (
        [(item.project_id, item.path) for item in execution.files]
        if approval.scope.value == "verify" and execution is not None else []
    )
    keys = list(dict.fromkeys([*planned, *reads, *inherited]))
    if len(keys) > MAX_SNAPSHOT_FILES:
        issues.append(f"审批涉及文件超过 {MAX_SNAPSHOT_FILES} 个，请拆分方案后审阅。")
    keys = keys[:MAX_SNAPSHOT_FILES]
    grouped: dict[str | None, list[str]] = {}
    for project_id, path in keys:
        grouped.setdefault(project_id, []).append(path)
    files_list: list[FileFingerprint] = []
    for project_id, paths in grouped.items():
        files_list.extend(_fingerprints(_root(project_id), paths, project_id))
    files = tuple(files_list)
    for item in files:
        label = _label(item.project_id, item.path)
        if item.state == "unverified":
            issues.append(f"无法核对文件「{label}」，请缩小范围或重新读取。")
        basis = reads.get((item.project_id, item.path))
        planned_basis = (item.project_id, item.path) in reads
        if planned_basis and (not basis or basis != item.sha256):
            issues.append(f"读取依据「{label}」已变化或缺少指纹，请重新调查。")
    approval_json = _canonical(approval.model_dump(mode="json"))
    return ApprovalSnapshot(
        approval_json=approval_json,
        approval_sha256=_digest(approval_json),
        context_sha256=_context_sha256(session),
        cycle_number=session.cycle_number,
        planned_paths=tuple(dict.fromkeys(path for _, path in planned)),
        planned_changes=tuple(
            ApprovedChange(project_id=project_id, path=path)
            for project_id, path in planned
        ),
        planned_projects=tuple(sorted(planned_projects)),
        files=files,
        issues=tuple(dict.fromkeys(issues)),
    )


def approval_changes(
    session: AgentSession, approval: ApprovalRequest, snapshot: ApprovalSnapshot | None,
) -> list[str]:
    """执行前只核对同一份审批快照；发生变化须重新展示方案，不能自动重签。"""
    if snapshot is None:
        return ["历史审批缺少文件依据快照，请重新生成并审阅方案。"]
    changes = list(snapshot.issues)
    current_approval = _canonical(approval.model_dump(mode="json"))
    if (_digest(snapshot.approval_json) != snapshot.approval_sha256
            or current_approval != snapshot.approval_json):
        changes.append("待审方案内容已变化，请重新生成并审阅方案。")
    if (snapshot.cycle_number != session.cycle_number
            or snapshot.context_sha256 != _context_sha256(session)):
        changes.append("任务需求或调查上下文已变化，请重新分析并审阅方案。")
    changes.extend(approval_file_changes(session, snapshot))
    return list(dict.fromkeys(changes))


def approval_file_changes(session: AgentSession, snapshot: ApprovalSnapshot) -> list[str]:
    """紧邻首次实施启动前按项目重查文件，允许宿主已追加授权消息而不改签上下文。"""
    return _changed_basis(session, snapshot, set())


def continuation_file_changes(
    session: AgentSession,
    snapshot: ApprovalSnapshot,
    report: ImplementationReport | None,
) -> list[str]:
    """续执行时只重查尚未完成及只读依据文件；已由本任务修改的计划文件视为预期。"""

    changed_keys: set[tuple[str | None, str]] = set()
    if report is not None:
        for project_id, paths in report.project_changed_paths.items():
            owner = None if project_id == "primary" else project_id
            for path in paths:
                changed_keys.add((owner, _norm_relative(path)))
        if not snapshot.planned_changes:
            for label in report.changed_paths:
                changed_keys.add((None, _norm_relative(label)))
    return _changed_basis(session, snapshot, changed_keys)


def _changed_basis(
    session: AgentSession,
    snapshot: ApprovalSnapshot,
    skip_keys: set[tuple[str | None, str]],
) -> list[str]:
    scope = ProjectScope.from_session(session)
    grouped: dict[str | None, list[FileFingerprint]] = {}
    for item in snapshot.files:
        key = (item.project_id, _norm_relative(item.path))
        if key in skip_keys:
            continue
        grouped.setdefault(item.project_id, []).append(item)
    changes: list[str] = []
    for project_id, items in grouped.items():
        root = scope.root_for_project(project_id) or session.workspace
        current = _fingerprints(root, (item.path for item in items), project_id)
        for before, after in zip(items, current, strict=True):
            if before != after or after.state == "unverified":
                changes.append(
                    f"审批依据文件「{_label(project_id, before.path)}」已变化或无法核对。"
                )
    return changes


def audit_implementation(
    session: AgentSession,
    snapshot: ApprovalSnapshot,
    command_id: str,
    reported_paths: Iterable[str] = (),
    interrupted: bool = False,
    confirmed_paths: Iterable[str] = (),
) -> ImplementationReport:
    """对照真实前后指纹及本命令工具记录；保留不确定副作用，供只读恢复核查。"""
    scope = ProjectScope.from_session(session)
    confirmed = set(confirmed_paths)
    planned = {
        (item.project_id, item.path) for item in snapshot.planned_changes
    } or {(None, path) for path in snapshot.planned_paths}
    before = {(item.project_id, item.path): item for item in snapshot.files}
    grouped: dict[str | None, list[str]] = {}
    for project_id, path in before:
        grouped.setdefault(project_id, []).append(path)
    current: dict[tuple[str | None, str], FileFingerprint] = {}
    for project_id, paths in grouped.items():
        root = scope.root_for_project(project_id) or session.workspace
        for item in _fingerprints(root, paths, project_id):
            current[(project_id, item.path)] = item
    changed, unchanged, outside, unverified = set(), set(), set(), set()
    changed_keys: set[tuple[str | None, str]] = set()
    for key, old in before.items():
        new = current[key]
        label = _label(*key)
        if old.state == "unverified" or new.state == "unverified":
            unverified.add(label)
        elif old != new:
            (changed if key in planned else outside).add(label)
            if key in planned:
                changed_keys.add(key)
        elif key in planned:
            unchanged.add(label)

    operations: dict[tuple[str | None, str], dict[str, Any]] = {}
    last_finished: dict[tuple[str | None, str], str | None] = {}
    for event in session.events:
        data = event.data
        if (event.command_id != command_id
                or event.type.value not in {"tool_started", "tool_finished"}
                or str(data.get("tool_name", "")).casefold() not in {"write", "edit"}):
            continue
        project_id = data.get("project_id")
        raw_path = str(data.get("path") or "")
        root = scope.root_for_project(project_id) or session.workspace
        path = normalized_path(root, raw_path)
        key_value = (project_id, path) if path else None
        label = (
            _label(project_id, path) if path
            else f"{project_id}:{raw_path}" if project_id and raw_path
            else raw_path or "未记录路径的写操作"
        )
        if key_value not in planned:
            outside.add(label)
        if path is None:
            unverified.add(label)
        key = (event.correlation_id, str(data.get("tool_use_id") or event.id))
        item = operations.setdefault(key, {"path": label, "key": key_value, "finished": False})
        if event.type.value == "tool_finished":
            item.update(finished=True, is_error=data.get("is_error", True),
                        sha256=data.get("content_sha256"))
            if key_value is not None:
                last_finished[key_value] = data.get("content_sha256")
    for item in operations.values():
        if not item["finished"] or item.get("is_error"):
            if item["path"] in confirmed and item.get("key") in changed_keys:
                # 只读恢复已核对文件内容与方案要求，确认此前的未知写入结果。
                continue
            unverified.add(item["path"])
    # 同一文件多次正常修改只核对最后一次完成指纹，避免旧写入被误判为漂移。
    for key_value, sha256 in last_finished.items():
        new = current.get(key_value)
        if new is not None and (not sha256 or new.sha256 != sha256):
            if _label(*key_value) not in confirmed:
                unverified.add(_label(*key_value))

    reported_only = set()
    for reference in reported_paths:
        # 模型可返回项目内路径、绝对路径或报告里的“项目:路径”。沿用审批归属规则，
        # 同名歧义不能用另一个项目的实际变化抵消。旧快照仍按主工作区核对。
        if not snapshot.planned_changes:
            owner, path = None, normalized_path(session.workspace, reference)
        else:
            prefix, separator, suffix = reference.partition(":")
            declared = prefix if separator and scope.entry_for_project(prefix) else None
            raw = (suffix if declared else reference).replace("\\", "/")
            try:
                owner, path, _ = _change_location(scope, raw, declared)
            except (OSError, RuntimeError, ValueError):
                reported_only.add(reference)
                continue
        if not path or (owner, path) not in planned:
            reported_only.add(reference)
        elif (owner, path) not in changed_keys:
            reported_only.add(_label(owner, path))
    by_project: dict[str, list[str]] = {}
    for project_id, relative in changed_keys:
        by_project.setdefault(project_id or "primary", []).append(relative)
    planned_ids = set(snapshot.planned_projects)
    completed_ids = {
        project for project, paths in by_project.items() if paths
    }
    # 运行中断与实施完成度分开：中断本身不再把“方案文件全部已修改”误判为部分完成。
    partial = bool(
        unchanged
        or unverified
        or outside
        or reported_only
        or (
            len(planned_ids) > 1
            and (completed_ids - {"primary"}) != (planned_ids - {"primary"})
            and bool(changed)
        )
    )
    return ImplementationReport(
        snapshot_id=snapshot.id,
        command_id=command_id,
        changed_paths=tuple(sorted(changed)),
        unchanged_paths=tuple(sorted(unchanged)),
        out_of_scope_paths=tuple(sorted(outside)),
        unverified_paths=tuple(sorted(unverified)),
        reported_only_paths=tuple(sorted(reported_only)),
        interrupted=interrupted,
        project_changed_paths={
            project: tuple(sorted(paths)) for project, paths in by_project.items()
        },
        partial=partial,
        limitations=(
            "仅核对方案文件、读取依据与已观察写操作，未扫描整个工作区。",
            "文件变化不证明由 ACE 独占产生，也不证明功能验证通过。",
            *(
                ["多项目任务只完成部分项目，不能视为整体成功。"] if partial else []
            ),
        ),
    )


def report_text(report: ImplementationReport) -> str:
    """统一 UI 与恢复上下文所用的简明文件核对摘要。"""
    lines = [f"### 执行核对 · 方案 {report.snapshot_id[:8]}"]
    if report.interrupted:
        lines.append("执行已中断；先核对已保存结果，再继续剩余步骤。")
    for label, paths in (
        ("已观察到计划内变化", report.changed_paths),
        ("计划内未变化", report.unchanged_paths),
        ("范围外写尝试或变化", report.out_of_scope_paths),
        ("结果尚未核实", report.unverified_paths),
        ("仅模型报告，尚无文件变化证据", report.reported_only_paths),
    ):
        if paths:
            lines.append(f"\n**{label}（{len(paths)}）**")
            lines.extend(f"- `{path}`" for path in paths[:20])
            if len(paths) > 20:
                lines.append(f"- 另有 {len(paths) - 20} 项，详见任务核对记录。")
    if not any((report.changed_paths, report.unchanged_paths, report.out_of_scope_paths,
                report.unverified_paths, report.reported_only_paths)):
        lines.append("本次没有可核对的文件改动记录。")
    lines.append("\n" + " ".join(report.limitations))
    return "\n".join(lines)
