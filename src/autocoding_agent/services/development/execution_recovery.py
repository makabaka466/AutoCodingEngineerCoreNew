"""根据审批快照与实际文件核对构造断点续执行上下文。"""

from __future__ import annotations

from dataclasses import dataclass

from autocoding_agent.model.approval.snapshot import (
    ApprovalSnapshot,
    ApprovedChange,
    ImplementationReport,
)
from autocoding_agent.services.approval.snapshot import report_text
from autocoding_agent.services.development.requirement_review import (
    requirement_context,
    requirement_items,
)


@dataclass(frozen=True)
class RemainingWork:
    completed: tuple[str, ...]
    remaining: tuple[str, ...]
    unknown: tuple[str, ...]
    outside: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return bool(
            self.completed
            and not self.remaining
            and not self.unknown
            and not self.outside
        )

    @property
    def has_remaining(self) -> bool:
        return bool(self.remaining)


def _planned_labels(snapshot: ApprovalSnapshot) -> tuple[str, ...]:
    if snapshot.planned_changes:
        return tuple(
            f"{item.project_id}:{item.path}" if item.project_id else item.path
            for item in snapshot.planned_changes
        )
    return tuple(snapshot.planned_paths)


def remaining_work(
    snapshot: ApprovalSnapshot,
    report: ImplementationReport | None,
) -> RemainingWork:
    planned = _planned_labels(snapshot)
    if report is None:
        return RemainingWork((), planned, (), ())
    changed = set(report.changed_paths)
    return RemainingWork(
        completed=tuple(item for item in planned if item in changed),
        remaining=tuple(item for item in planned if item in set(report.unchanged_paths)),
        unknown=tuple(report.unverified_paths),
        outside=tuple(report.out_of_scope_paths),
    )


def _numbered(items: tuple[str, ...]) -> str:
    if not items:
        return "（无）"
    return "\n".join(f"{index}. {item}" for index, item in enumerate(items, 1))


def _requirement_lines(
    snapshot: ApprovalSnapshot,
    report: ImplementationReport | None,
    *,
    unfinished_only: bool = False,
) -> str:
    outcomes = {
        item.change_id: item for item in (report.requirements if report else ())
    }
    lines: list[str] = []
    for change in requirement_items(snapshot):
        outcome = outcomes.get(change.change_id)
        status = outcome.status if outcome else "pending"
        if unfinished_only and status in {"satisfied", "already_satisfied"}:
            continue
        target = f"{change.project_id}:{change.path}" if change.project_id else change.path
        line = f"- {change.change_id} [{target}] {change.area}：{status}"
        if outcome and outcome.remaining:
            line += f"；剩余：{outcome.remaining}"
        if outcome and outcome.reason:
            line += f"；说明：{outcome.reason}"
        lines.append(line)
    return "\n".join(lines) if lines else "（无）"


def continuation_instruction(
    snapshot: ApprovalSnapshot,
    report: ImplementationReport | None,
) -> str:
    """情况 A/C：原审批仍有效，只继续尚未完成需求对应的可写文件。"""

    writable = writable_changes(snapshot, report)
    writable_labels = [
        f"{item.project_id}:{item.path}" if item.project_id else item.path
        for item in writable
    ]
    return (
        "原审批方案仍有效。文件发生变化不代表需求已完成，本轮只按尚未完成的需求继续。\n"
        "尚未完成的需求项：\n"
        + _requirement_lines(snapshot, report, unfinished_only=True)
        + "\n\n本轮允许写入的文件：\n"
        + _numbered(tuple(writable_labels))
        + "\n\n不得重复修改已确认满足的需求或已无剩余需求的文件；"
        "若某个文件仍有部分需求未落实，可以先只读核对再继续，但不得扩大到审批范围外。"
        "完成后必须在 implementation_review.requirements 中逐项给出 change_id、状态和"
        "本轮实际 Read 证据（satisfied/already_satisfied/partial 必须提供 evidence_paths）。"
        "需要验证时申请 verify approval。\n\n"
        + (report_text(report) if report else "")
    )


def reconciliation_instruction(
    snapshot: ApprovalSnapshot,
    report: ImplementationReport | None,
) -> str:
    """情况 B/D：只读核对文件与逐项需求落实情况，不写文件。"""

    work = remaining_work(snapshot, report)
    return (
        "本轮是已批准实施后的只读核对，不得编辑任何文件。\n"
        "宿主文件状态（仅表示写入归属，不代表需求已完成）：\n"
        "已确认写入的文件：\n"
        + _numbered(work.completed)
        + "\n\n写入结果未知的文件：\n"
        + _numbered(work.unknown)
        + "\n\n尚未观察变化的文件：\n"
        + _numbered(work.remaining)
        + "\n\n"
        + requirement_context(snapshot)
        + "\n请先 Read 需求对应的文件（必须是本轮读取且与当前内容一致），再逐项返回 "
        "implementation_review.requirements 的结论；不得仅凭文件已变化或 changed_files "
        "提到路径就标记 satisfied。若部分落实，明确列出剩余工作；若原代码已满足且文件未变化，"
        "状态使用 already_satisfied 并给出读取依据\n\n"
        + (report_text(report) if report else "")
    )


def _change_label(change: ApprovedChange) -> str:
    return f"{change.project_id}:{change.path}" if change.project_id else change.path


def writable_changes(
    snapshot: ApprovalSnapshot,
    report: ImplementationReport | None,
) -> tuple[ApprovedChange, ...]:
    """本轮可写文件 = 原审批文件 ∩ 仍有未完成需求 ∩ 指纹可信 − 未知/外部冲突文件。"""

    items = requirement_items(snapshot)
    unique: dict[tuple[str | None, str], ApprovedChange] = {}
    for change in items:
        unique.setdefault((change.project_id, change.path), change)
    if report is None or report.snapshot_id != snapshot.id:
        return tuple(unique.values())
    frozen = (
        set(report.unverified_paths)
        | set(report.unattributed_paths)
        | set(report.out_of_scope_paths)
    )
    outcomes: dict[str, object] = {}
    for item in report.requirements:
        outcomes[item.change_id] = item
    writable: list[ApprovedChange] = []
    for key, change in unique.items():
        label = _change_label(change)
        if label in frozen:
            continue
        file_changes = [
            item for item in items
            if (item.project_id, item.path) == key
        ]
        if report.requirements:
            statuses = []
            for item in file_changes:
                outcome = outcomes.get(item.change_id)
                statuses.append(outcome.status if outcome is not None else "uncertain")
            if any(status == "uncertain" for status in statuses):
                continue
            if any(status in {"pending", "partial"} for status in statuses):
                writable.append(change)
        elif label not in report.write_fingerprints:
            # 没有逐需求清单时沿用保守策略：已写入文件不再重复开放。
            writable.append(change)
    return tuple(writable)
