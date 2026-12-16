"""根据审批快照与实际文件核对构造断点续执行上下文。"""

from __future__ import annotations

from dataclasses import dataclass

from autocoding_agent.model.approval.snapshot import (
    ApprovalSnapshot,
    ImplementationReport,
)
from autocoding_agent.services.approval.snapshot import report_text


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


def continuation_instruction(
    snapshot: ApprovalSnapshot,
    report: ImplementationReport | None,
) -> str:
    """情况 A/C：原审批仍有效，只继续剩余内容，不重新调查或重写已完成文件。"""

    work = remaining_work(snapshot, report)
    return (
        "原审批方案仍有效。以下是宿主根据文件指纹核对的执行进展，不是新的审批请求。\n\n"
        "已经完成：\n"
        + _numbered(work.completed)
        + "\n\n尚未完成：\n"
        + _numbered(work.remaining)
        + ("\n\n写入结果尚未核实：\n" + _numbered(work.unknown) if work.unknown else "")
        + "\n\n继续执行剩余内容。禁止重复创建或重复修改已经完成的文件；"
        "不得扩大审批范围。若某个文件只修改了一半，先用只读工具核对该文件再继续。"
        "完成后返回 completed，或在需要验证时申请 verify approval。\n\n"
        + (report_text(report) if report else "")
    )


def reconciliation_instruction(
    snapshot: ApprovalSnapshot,
    report: ImplementationReport | None,
) -> str:
    """情况 B/D：只读检查已执行内容与需求完成情况，不写文件。"""

    work = remaining_work(snapshot, report)
    return (
        "本轮是已批准实施后的只读核对，不得编辑任何文件。\n"
        "宿主已核对审批范围内的文件指纹，结果如下：\n"
        "已经发生变化的批准文件：\n"
        + _numbered(work.completed)
        + "\n\n结果尚未核实的文件：\n"
        + _numbered(work.unknown)
        + "\n\n尚未完成的批准文件：\n"
        + _numbered(work.remaining)
        + "\n\n请使用只读工具逐项检查原方案要求是否已落实。"
        "若某项要求尚未落实，不要假装完成，返回 needs_input 说明缺口，"
        "或申请新的 modify approval 说明范围变化。"
        "若全部落实，返回 completed 并在 test_summary 中如实说明尚未运行编译/测试；"
        "需要运行验证时申请 verify approval。\n\n"
        + (report_text(report) if report else "")
    )
