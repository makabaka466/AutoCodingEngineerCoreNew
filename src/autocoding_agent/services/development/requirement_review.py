"""按审批需求项核对模型结论与本轮读取证据；文件变化不等于需求落实。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from autocoding_agent.model.approval.snapshot import (
    ApprovalSnapshot,
    ApprovedChange,
    RequirementOutcome,
)
from autocoding_agent.services.approval.snapshot import (
    _fingerprints,
    _label,
    normalized_path,
)
from autocoding_agent.services.investigation.project_scope import ProjectScope


@dataclass(frozen=True)
class RequirementEvaluation:
    has_review: bool
    outcomes: tuple[RequirementOutcome, ...]
    confirmed_paths: tuple[str, ...]


def requirement_items(snapshot: ApprovalSnapshot) -> tuple[ApprovedChange, ...]:
    """返回带稳定编号的需求项；兼容没有扩展字段的历史快照。"""

    changes = snapshot.planned_changes
    if not changes:
        return tuple(
            ApprovedChange(path=path, change_id=f"R{index}")
            for index, path in enumerate(snapshot.planned_paths, 1)
        )
    return tuple(
        change.model_copy(update={"change_id": change.change_id or f"R{index}"})
        for index, change in enumerate(changes, 1)
    )


def requirement_context(snapshot: ApprovalSnapshot) -> str:
    """提供给模型的需求编号清单，用于逐项返回 implementation_review。"""

    items = requirement_items(snapshot)
    if not items:
        return ""
    lines = [
        "## 审批需求清单",
        "完成、申请验证或只读核对时，必须在 implementation_review.requirements 中"
        "逐项填写下列 change_id 的落实状态和本轮实际读取证据：",
    ]
    for change in items:
        target = f"{change.project_id}:{change.path}" if change.project_id else change.path
        line = f"- {change.change_id} [{target}] {change.area}"
        if change.proposed:
            line += f"；拟实现：{change.proposed[:240]}"
        elif change.current:
            line += f"；原行为：{change.current[:240]}"
        lines.append(line)
    lines.append(
        "状态只能是 pending / partial / satisfied / already_satisfied / uncertain。"
        "satisfied、already_satisfied、partial 必须给出 evidence_paths，且这些文件必须"
        "在本轮实际 Read 过并与当前内容指纹一致；仅修改文件或在 changed_files 提到路径"
        "不能证明需求已落实。原代码已满足且文件未变化时用 already_satisfied。"
    )
    return "\n".join(lines) + "\n"


def missing_review_outcomes(
    snapshot: ApprovalSnapshot, *, strict: bool,
) -> tuple[RequirementOutcome, ...]:
    """模型没有返回逐需求清单时的状态：恢复轮严格未知，首轮兼容旧契约。"""

    outcomes = []
    for change in requirement_items(snapshot):
        outcomes.append(RequirementOutcome(
            change_id=change.change_id,
            project_id=change.project_id,
            path=change.path,
            status="uncertain" if strict else "satisfied",
            remaining="" if strict else "",
            reason=(
                "恢复/核对轮未逐项声明需求落实状态。"
                if strict else "历史契约未返回逐需求清单，按文件写入证据兼容核对。"
            ),
        ))
    return tuple(outcomes)


def evaluate_requirement_review(
    session: Any,
    snapshot: ApprovalSnapshot,
    command_id: str,
    run_id: str | None,
    decision: Any,
    *,
    strict_missing: bool,
) -> RequirementEvaluation:
    """核对模型逐需求结论：只采信本核对轮次成功读取且仍匹配当前内容的证据。"""

    requirements = requirement_items(snapshot)
    review = getattr(decision, "implementation_review", None)
    if review is None or not getattr(review, "requirements", None):
        return RequirementEvaluation(
            has_review=False,
            outcomes=missing_review_outcomes(snapshot, strict=strict_missing),
            confirmed_paths=(),
        )

    scope = ProjectScope.from_session(session)
    keys = list(dict.fromkeys(
        (change.project_id, change.path) for change in requirements
    ))
    roots = {
        project_id: scope.root_for_project(project_id) or session.workspace
        for project_id, _ in keys
    }
    current = {
        key: _fingerprints(roots[key[0]], [key[1]], key[0])[0]
        for key in keys
    }
    baseline = {
        (item.project_id, item.path): item for item in snapshot.files
    }
    read_events: dict[tuple[str | None, str], list[Any]] = {}
    write_keys: set[tuple[str | None, str]] = set()
    for event in session.events:
        if event.command_id != command_id:
            continue
        data = event.data
        tool = str(data.get("tool_name", "")).casefold()
        if tool in {"read", "write", "edit"}:
            event_project = data.get("project_id")
            event_root = scope.root_for_project(event_project) or session.workspace
            raw = str(data.get("path") or "")
            event_key = (event_project, normalized_path(event_root, raw))
            if tool in {"write", "edit"} and event.type.value in {
                "tool_started", "tool_finished",
            }:
                write_keys.add(event_key)
            event_run = event.correlation_id or data.get("run_id")
            if (
                tool == "read"
                and event.type.value == "tool_finished"
                and not data.get("is_error", True)
                and (run_id is None or event_run == run_id)
            ):
                read_events.setdefault(event_key, []).append(event)

    items_by_id = {}
    for item in review.requirements:
        items_by_id.setdefault(item.change_id, item)

    outcomes: list[RequirementOutcome] = []
    confirmed: list[str] = []
    for change in requirements:
        key = (change.project_id, change.path)
        label = _label(*key)
        current_fp = current.get(key)
        baseline_fp = baseline.get(key)
        item = items_by_id.get(change.change_id)
        if item is None:
            outcomes.append(RequirementOutcome(
                change_id=change.change_id, project_id=change.project_id,
                path=change.path, status="uncertain",
                reason="未逐项声明该需求的落实状态。",
            ))
            continue
        status = item.status
        remaining = item.remaining or ""
        reason = ""
        valid_paths: list[str] = []
        valid_event_ids: list[str] = []
        own_read = False
        evidence_errors: list[str] = []
        for raw_path in item.evidence_paths:
            evidence_project = change.project_id
            evidence_root = roots.get(key) or scope.primary_root
            resolved = normalized_path(evidence_root, str(raw_path))
            if resolved is None:
                # 允许证据引用其他项目/根；按权限根尝试定位。
                for other_project, other_root in roots.items():
                    resolved = normalized_path(other_root, str(raw_path))
                    if resolved is not None:
                        evidence_project = other_project
                        evidence_root = other_root
                        break
            if resolved is None:
                evidence_errors.append(f"证据路径无法归属：{raw_path}")
                continue
            evidence_key = (evidence_project, resolved)
            candidates = read_events.get(evidence_key, [])
            evidence_sha = (
                current_fp.sha256
                if evidence_key == key and current_fp is not None
                and current_fp.state == "present" else None
            )
            if evidence_key != key:
                evidence_sha = _current_sha(roots, evidence_key, scope)
            matching = [
                event for event in candidates
                if evidence_sha and event.data.get("content_sha256") == evidence_sha
            ]
            if not matching:
                evidence_errors.append(f"证据不是本轮匹配当前内容的读取：{raw_path}")
                continue
            valid_paths.append(resolved)
            valid_event_ids.extend(event.id for event in matching)
            if evidence_key == key:
                own_read = True

        if status in {"satisfied", "already_satisfied", "partial"}:
            if current_fp is None or current_fp.state != "present" or not current_fp.sha256:
                status, reason = "uncertain", "无法读取需求文件的当前内容。"
            elif not item.evidence_paths:
                status, reason = "uncertain", "声明落实状态但未提供本轮读取证据。"
            elif evidence_errors or not valid_paths:
                status, reason = "uncertain", (
                    evidence_errors[0] if evidence_errors else "读取证据无效。"
                )
            elif not own_read:
                status, reason = "uncertain", "证明未读取该需求对应的文件。"
            elif status == "satisfied" and baseline_fp is not None and (
                baseline_fp.state == current_fp.state
                and baseline_fp.sha256 == current_fp.sha256
            ):
                status, reason = "uncertain", (
                    "文件未发生变化，不能声明 satisfied；原代码已满足请使用 already_satisfied。"
                )
            elif status == "already_satisfied" and (
                baseline_fp is None or baseline_fp.state != current_fp.state
                or baseline_fp.sha256 != current_fp.sha256
            ):
                status, reason = "uncertain", "文件已经变化，不能声明原代码已满足且未修改。"
            elif status == "partial" and baseline_fp is not None and (
                baseline_fp.state == current_fp.state
                and baseline_fp.sha256 == current_fp.sha256
            ):
                status, reason = "uncertain", (
                    "文件未发生变化，不能声明 partial；请确认是否尚未开始。"
                )
        outcomes.append(RequirementOutcome(
            change_id=change.change_id,
            project_id=change.project_id,
            path=change.path,
            status=status,
            evidence_paths=tuple(dict.fromkeys(valid_paths)),
            evidence_event_ids=tuple(dict.fromkeys(valid_event_ids)),
            remaining=remaining,
            reason=reason,
        ))
        if (
            status in {"satisfied", "partial", "already_satisfied"}
            and key in write_keys
            and valid_event_ids
            and current_fp is not None
            and current_fp.state == "present"
        ):
            confirmed.append(label)
    return RequirementEvaluation(
        has_review=True,
        outcomes=tuple(outcomes),
        confirmed_paths=tuple(dict.fromkeys(confirmed)),
    )


def _current_sha(
    roots: dict[str | None, str],
    key: tuple[str | None, str],
    scope: ProjectScope,
) -> str | None:
    root = roots.get(key[0]) or scope.root_for_project(key[0]) or scope.primary_root
    fingerprint = _fingerprints(root, [key[1]], key[0])
    if len(fingerprint) != 1 or fingerprint[0].state != "present":
        return None
    return fingerprint[0].sha256
