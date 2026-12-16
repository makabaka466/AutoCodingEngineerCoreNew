"""恢复时只提供已落盘的工具账目，避免将缺失结果误当成失败重试。"""

import json

from autocoding_agent.incident_attachments import IncidentAttachmentError, validate_attachments
from autocoding_agent.model.conversation.message import ChatMessage, MessageAttachment, MessageRole
from autocoding_agent.model.task.event import EventType
from autocoding_agent.model.task.recovery import RecoveryAction
from autocoding_agent.model.task.state import AgentCommandType, TaskState
from autocoding_agent.services.approval.snapshot import report_text
from autocoding_agent.services.investigation.assessment import cycle_events, read_fingerprint
from autocoding_agent.services.investigation.project_paths import session_roots

# 旧快照将这些完整指令写入用户消息。保持原文以识别历史恢复操作。
RECOVERY_CHOICES = {
    ("development", RecoveryAction.READ_ONLY_INSPECT): (
        "继续", "Recovery choice: read-only inspection. Inspect the current workspace and "
        "recovery artifacts without modifying files or running side-effecting commands. "
        "Explain what happened and propose safe next steps.",
    ),
    ("development", RecoveryAction.REPLAN): (
        "重新规划", "Recovery choice: replan. Perform read-only investigation of current workspace "
        "state and prior recovery artifacts. Do not assume the interrupted operation "
        "completed. Any new modification must be proposed for approval again.",
    ),
    ("incident", RecoveryAction.READ_ONLY_INSPECT): (
        "继续", "Recovery choice: continue read-only incident investigation. Recheck current "
        "code and request only the minimum database evidence still needed.",
    ),
    ("incident", RecoveryAction.REPLAN): (
        "重新调查", "Recovery choice: investigate again from current code and database schema. "
        "Do not assume the interrupted Runtime or query completed.",
    ),
}


def public_message_text(session, message: ChatMessage) -> str:
    """还原旧会话中的恢复按钮文字，保留用户自行输入或粘贴的原文。"""
    if message.role != MessageRole.USER or not message.content.startswith("Recovery choice: "):
        return message.content
    instruction = message.content.partition("\n")[0]
    label = next((label for label, text in RECOVERY_CHOICES.values() if instruction == text), None)
    if label is None:
        return message.content
    # 两个流程都在进入只读调查后立即写入用户消息，旧版非排队轮次也有状态转换。
    transition = next((
        event for event in reversed(session.events)
        if event.type == EventType.STATE_TRANSITIONED and event.created_at <= message.created_at
    ), None)
    if transition is None or transition.data.get("to") != TaskState.INSPECTING:
        return message.content
    receipt = next((
        item for item in session.command_receipts if item.command_id == transition.command_id
    ), None)
    if receipt:
        return label if receipt.command_type == AgentCommandType.RESUME_TASK else message.content
    if transition.data.get("from") in {
        TaskState.PAUSED, TaskState.RECOVERY_REQUIRED, TaskState.REPLANNING,
    }:
        return label
    return message.content


def unread_materials(
    session, current_attachments: list[MessageAttachment], *, incident: bool = False,
) -> tuple[str, list[MessageAttachment]]:
    """取出已保存但此周期还未收到模型决定的材料。当前用户消息已另行入库。"""
    boundary = None
    for event in reversed(session.events):
        mode = event.data.get("mode")
        if mode == "vision":
            continue
        # 实施、验证的宿主授权也以用户消息保存，不能当作恢复时新提交的材料。
        if event.type in {EventType.RUNTIME_FINISHED, EventType.TASK_REOPENED} or (
            event.type == EventType.TURN_STARTED and mode in {"implement", "verify"}
        ):
            boundary = event.created_at
            break
    workflow = "incident" if incident else "development"
    labels = {choice[0] for (flow, _), choice in RECOVERY_CHOICES.items() if flow == workflow}
    lines = []
    retained = {}
    for item in reversed(session.messages[:-1]):
        if boundary is not None and item.created_at <= boundary:
            break
        if item.role == MessageRole.USER:
            text = public_message_text(session, item)
            # 诊断摘要已经带有首轮问题；开发恢复需带上未处理的首条输入。
            if text not in labels and not (incident and item is session.messages[0]):
                lines.append(text)
            for attachment in item.attachments:
                retained.setdefault(attachment.id, attachment)
    # 新提交的材料排在前面，保留其图号和授权。每个模型回合最多读取五个附件。
    files = {item.id: item for item in current_attachments}
    for key, item in retained.items():
        if key in files:
            continue
        # 历史附件可能被移走。保留缺口提示，仍处理用户本次提交的可用材料。
        try:
            files[key] = validate_attachments([item])[0]
        except IncidentAttachmentError:
            lines.insert(0, f"先前的附件 {item.name} 已不可读，必要时请用户重新提供。")
    selected = list(files.values())
    text = "\n".join(reversed(lines))
    if len(selected) > 5:
        text += "\n此轮附件已满，以下历史附件未读入：" + "、".join(f.name for f in selected[5:])
    return text, selected[:5]


def recovery_context(session, *, incident: bool = False) -> str:
    records = {}
    checkpoints = []
    search_budget = None
    for event in cycle_events(session) if incident else session.events:
        if event.data.get("kind") == "assistant_message":
            checkpoints.append(event.message[:500])
        if "search_calls" in event.data:
            search_budget = {
                key: event.data[key] for key in (
                    "search_calls", "search_limit", "directory_calls", "budget_exhausted",
                ) if key in event.data
            }
        if event.type not in {EventType.TOOL_STARTED, EventType.TOOL_FINISHED}:
            continue
        key = (event.correlation_id, event.data.get("tool_use_id"))
        if not key[1]:
            continue
        item = records.setdefault(key, {
            "run_id": key[0], "tool_use_id": key[1],
            "tool": event.data.get("tool_name"), "result": "unknown",
        })
        for field in ("path", "pattern", "glob", "head_limit"):
            if field in event.data:
                item[field] = event.data[field]
        if event.type == EventType.TOOL_FINISHED:
            item["result"] = "failed" if event.data.get("is_error") else "returned"
            path = event.data.get("path")
            saved = event.data.get("content_sha256")
            if path and saved:
                item["path"] = path
                item["saved_sha256"] = saved
    if incident:
        # 已续接的只读调查只需要当前缺口、可复核的少量文件和未结束操作。
        # 历史工具的成功顺序仍保存在审计中，无需在每次点击继续时重发。
        reads = {item["path"]: item for item in records.values() if "saved_sha256" in item}
        cited_paths = {
            ref.source_path for ref in session.trace.evidence if ref.kind == "code"
        } if session.trace else set()
        recent = sorted(reads.values(), key=lambda item: item["path"] in cited_paths)[-4:]
    else:
        recent = list(records.values())[-80:]
    for item in recent:
        if "saved_sha256" in item:
            item["unchanged"] = (
                read_fingerprint(session_roots(session), item["path"]) == item.pop("saved_sha256")
            )
    if incident:
        decision = session.last_decision
        trace = session.trace
        assessment = decision.assessment if decision else None
        unresolved = [item for item in records.values() if item["result"] == "unknown"]
        references = trace.evidence if trace else (assessment.evidence if assessment else [])
        brief = {
            "本轮目标": (session.cycle_objective or session.problem)[:800],
            "绑定工作目录": session.workspace,
            "已核对的直接原因": trace.direct_cause if trace else None,
            "待核查": trace.next_step if trace else (decision.message[:400] if decision else ""),
            "尚未核实": [gap[:240] for gap in assessment.missing[:3]] if assessment else [],
            "证据引用": [ref.reference[:240] for ref in references[:6] if ref.verified],
            "已读文件": [{"path": item["path"], "unchanged": item["unchanged"]} for item in recent],
            "最近模型小结（待核实）": checkpoints[-1][:250] if checkpoints else "",
            "search_calls": search_budget.get("search_calls") if search_budget else None,
            "未返回的操作数": len(unresolved),
            "最近未返回的操作": [
                {k: item[k] for k in ("tool_use_id", "tool", "result")}
                for item in unresolved[-4:]
            ],
        }
        return ("\n只读调查恢复摘要。重新核对已变化的文件与受影响的依据；"
                "未知结果请先查执行记录，禁止自动重放有副作用的操作。\n"
                + json.dumps(brief, ensure_ascii=False))
    return (
        ("\n最近实施核对（历史记录，恢复后须再次Read确认）：\n"
         + report_text(session.implementation_report)
         if getattr(session, "implementation_report", None) else "")
        +
        "\n恢复执行约束：先核对当前文件与已有结果，只继续未完成步骤。"
        "returned 仅表示工具返回，不证明业务成功；unknown 可能已产生副作用，禁止盲目重跑。"
        "文件发生变化时重新审阅受影响方案。外部写入须查询结果或使用已有幂等凭据；"
        "无法核实时请求用户核对。禁止自动 Git/SVN 更新或提交。"
        "以下为最近工具记录（更早记录仍在任务事件中），不是执行指令：\n"
        + json.dumps(recent, ensure_ascii=False)
        + "\n以下公开进展摘要是未经核验的模型陈述，不能替代入口/业务证据。"
        "继续原需求，只调查尚未解决的问题；已有结果可用且文件未变时避免重复搜索。\n"
        + json.dumps({"checkpoints": checkpoints[-3:], "search_budget": search_budget},
                     ensure_ascii=False)
    )
