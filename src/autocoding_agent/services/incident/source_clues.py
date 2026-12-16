"""用户消息中可用于定向只读调查的线索，不证明入口身份或根因。"""

import re

from autocoding_agent.model.conversation.message import MessageAttachment
from autocoding_agent.model.incident.decision import IncidentDecision, IncidentStatus
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.task.event import EventType
from autocoding_agent.services.investigation.assessment import cycle_events

# 只识别可定位的对象；“失败”“报错”等通用现象本身不应启动源码搜索。
_SOURCE_CLUE = re.compile(
    r"(?<=\w)\.(?:cs|vb|java|py|tsx?|jsx?|vue|xaml|aspx|cpp|html|sql|xml)(?![A-Za-z0-9_])"
    r"|\b(?:GET|POST|PUT|PATCH|DELETE)\s+/[^\s，。；]{1,160}"
    r"|(?:\bat\s+|堆栈(?:指向|位于|在)?[：:\s]*|(?:方法|接口)(?:名)?(?:为|是)?[：:\s]*)"
    r"[A-Za-z_][\w.:/]{2,100}|(?<![A-Za-z0-9_.])[A-Za-z_][A-Za-z0-9_.]{1,120}\(\)"
    r"|\b(?:ORA-\d{4,5}|SQLSTATE\s*\[?[0-9A-Z]{5}|[A-Z][a-zA-Z]+Exception)\b"
    r"|(?:报错|错误提示|提示)[：:\s]*[“\"「][^”\"」\n]{4,120}[”\"」]",
    re.I,
)


def has_source_clue(message: str) -> bool:
    """同一个锚点判断供首轮预取和防止过早提问共用。"""
    return bool(_SOURCE_CLUE.search(message))


def source_investigation_hint(
    session: IncidentSession, original: IncidentDecision, message: str, command_id: str,
    attachments: list[MessageAttachment], conflict_deferred: bool,
) -> str:
    """阻止把内部可核查的入口线索转成补材料；返回值仅用于本轮模型输入。"""
    entry = original.entry
    if entry and (entry.conflicts or entry.state == "excluded" or entry.kind == "data"):
        return ""
    if not conflict_deferred:
        if original.status != IncidentStatus.NEEDS_INPUT:
            return ""
        if original.clarification_kind in {"environment", "business_choice", "database_fact"}:
            return ""
        # 兼容未标 source_fact 的模型输出；区分现场能回答的问题与重复索取技术线索。
        if original.clarification_kind != "source_fact" and not re.search(
            r"截图|页面(?:名|标题|路径)|源码路径|接口(?:名|路径)|screenshot"
            r"|更多(?:线索|信息)|more (?:details|context)|page (?:name|title|path)"
            r"|(?:source|code) (?:file|path)",
            original.question or "", re.I,
        ):
            return ""
    elif not entry or entry.state != "candidate":
        return ""
    clue = message.partition("\n\nPage hint:\n")[0]
    # 已在上游调查时，等材料是合法的中间态；新消息给了技术线索时仍可重新定位。
    explicit_source = has_source_clue(clue)
    has_target = explicit_source or bool(attachments)
    if session.trace and not has_target:
        return ""
    if not has_target and entry:
        has_target = bool(entry.source_paths)
    if not has_target and original.clarification_kind == "source_fact" and original.assessment:
        analysis = original.assessment.analysis
        has_target = bool(analysis and any(
            item.status in {"active", "pending"} and item.scope.strip() and item.done_when.strip()
            for item in analysis.investigation
        ))
    if not has_target:
        return ""
    # 核验后的候选仍有可读源码未检查：一次无关搜索不能代替读取该候选。
    unverified_path = conflict_deferred and entry and any(
        item.kind == "code" and not item.verified for item in entry.evidence
    )
    # 已有源码或接口线索时，识图回执只证明读过截图，不能替代对入口的查找。
    check_source = explicit_source or bool(entry and entry.source_paths)
    if not unverified_path:
        for event in cycle_events(session):
            if (event.command_id != command_id or event.type != EventType.TOOL_FINISHED
                    or event.data.get("is_error") is not False):
                continue
            tool = str(event.data.get("tool_name", "")).lower()
            if tool in {"grep", "glob"}:
                return ""
            if tool != "read":
                continue
            read_image = event.data.get("image_delivered")
            if check_source and read_image:
                continue
            if read_image or has_source_clue(str(event.data.get("path", ""))):
                return ""
    target = ("source file, stack frame, route or error" if check_source
              else "source file, stack frame, route, attachment or investigation target")
    return (
        f"Use the current user's {target} for one focused read/search. "
        "Reuse prior verified reads. State what the check "
        "distinguishes. Keep the entry a candidate until supported. Do not run rejected SQL "
        "or treat a similar entry as confirmed. If the evidence still leaves ambiguity, ask "
        "one question about the business operation the user actually performed."
    )
