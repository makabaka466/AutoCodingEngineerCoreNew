"""开发各阶段共用的模型输入格式，运行器仍按当前阶段控制可用工具。"""

import json

from autocoding_agent.model.conversation.message import MessageRole
from autocoding_agent.model.development.decision import AgentStatus
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.runtime.turn import AgentMode
from autocoding_agent.services.investigation.assessment import (
    evidence_catalog,
    task_analysis_context,
)
from autocoding_agent.services.investigation.entry_verification import (
    ENTRY_CORE_RULES,
    ENTRY_RULES,
    entry_text,
)
from autocoding_agent.skills import SkillRegistry


def entry_confirmation_message(entry: InvestigationEntry) -> str:
    """界面与续接共用这一条单选入口问题，兼容旧会话已经展示的原文。"""
    return (entry_text(entry) + f"\n需要你回答：本次要处理的是“{entry.label}”吗？"
            "如不是，请提供正确的入口名称或路径；确认前不会修改代码。")


def clarification_reply(
    session: AgentSession, answer: str, *, has_attachments: bool,
) -> tuple[str, InvestigationEntry | None, list[str]]:
    """Claude 恢复的是模型会话，需在本轮输入中显式传回宿主实际展示过的问题。"""
    # 普通和已排队的 send 均已落盘；只承接本周期紧邻此次答复的公开问题。
    previous = session.last_decision
    preceding = session.messages[-2] if len(session.messages) >= 2 else None
    if (not previous or previous.status != AgentStatus.NEEDS_INPUT
            or not preceding or preceding.role != MessageRole.ASSISTANT
            or preceding.content != previous.message):
        return answer, None, []
    question = preceding.content
    asked = None
    ambiguous = []
    if (not has_attachments and answer.strip().rstrip("。.!！").casefold()
            in {"是", "是的", "对", "对的", "没错", "就是这个", "确认", "yes"}):
        entry = session.investigation_entry
        if (entry and entry.state == "candidate" and entry.kind != "unknown"
                and not entry.conflicts and question == entry_confirmation_message(entry)):
            asked = entry
        if previous.assessment:
            visible = list(dict.fromkeys(q for q in previous.assessment.user_questions
                                         if q in question))
            if len(visible) > 1:
                ambiguous = visible
    if len(question) > 4800:
        question = question[:1200] + "\n…\n" + question[-3600:]
    context = {"当前开发目标": (session.cycle_objective or session.goal)[:1200],
               "上一条实际展示给用户的内容": question, "用户原话": answer}
    prompt = (
        "继续同一轮只读调查。按实际展示的问题理解回复，用户没有看到的草案不作为答复对象。"
        "若只问了入口身份，明确答复只确认该入口；若有多个选项或新的冲突，只澄清仍未解决的部分。"
        "需求已清楚且证据齐备时，提交本周期的修改方案供审阅。普通聊天回复没有修改授权。\n"
        + json.dumps(context, ensure_ascii=False)
    )
    return prompt, asked, ambiguous


def build_phase_prompt(
    session: AgentSession, mode: AgentMode, skills: SkillRegistry,
    readable_capability_dir: str | None, database_context: str,
    hermes_catalog: str, knowledge_context: str, *, database_available: bool = True,
) -> str:
    prompt = skills.build_system_prompt(
        mode, readable_capability_dir, database_context, session.project, hermes_catalog,
    )
    if skills.compact_phase_prompts and mode != AgentMode.INSPECT:
        # 已批方案和本次验证输出由宿主单独发送，不把历史查询、旧检查当成此次验证。
        return prompt + task_analysis_context(session, execution=True)

    entry = session.investigation_entry
    page_rules = (
        not skills.compact_phase_prompts or not entry or entry.state == "excluded"
        or entry.kind == "unknown" or (entry.kind == "page" and entry.state != "confirmed")
    )
    prompt += ENTRY_RULES if page_rules and database_available else ENTRY_CORE_RULES
    if entry:
        prompt += entry_text(entry) + "\n"
    if knowledge_context:
        prompt += f"\n<retrieved_knowledge>\n{knowledge_context}\n</retrieved_knowledge>\n"
    return prompt + task_analysis_context(session) + evidence_catalog(session)
