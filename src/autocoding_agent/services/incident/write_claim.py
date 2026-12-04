"""核对对外话术的归因范围。模型显式声明优先，兼容已有模型省略声明的历史归因问题。"""

import re
from typing import Literal

from autocoding_agent.model.incident.decision import IncidentDecision, IncidentStatus
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import ResultKind

FUNCTION_EVIDENCE_GAP = (
    "已读源码能说明功能怎样读写；要确认本案记录来自哪个功能，还缺与该记录对应的写入依据。"
)

_WRITE = r"失效|删除|作废|写入|更新|修改|覆盖|插入|标记为|置为|改为"
_MOTIVE = re.compile(r"(?:是否|是不是|还是|属于|是|[AB])\s*(?:属于|为)?(?:一次|人为)?"
                     r"(?:误操作|误点|误删|有意|故意)|误操作.{0,16}(?:还是|或)|"
                     r"\b(?:accidental(?:ly)?|intentional(?:ly)?|by mistake)\b", re.I)
_OPERATION = re.compile(_WRITE + r"|\b(?:invalidat\w*|updat\w*|delet\w*|writ\w*)\b", re.I)
_ATTRIBUTION = re.compile(
    rf"(?:由|被).{{1,48}}?(?:操作|按钮|程序|接口|任务|用户|手动|人员|保存|脚本).{{0,30}}?(?:{_WRITE})"
    rf"|(?:手动|人工|批量|返修|脚本).{{0,16}}?(?:{_WRITE}|保存).{{0,28}}?(?:导致|造成|所致)"
    r"|\b(?:was|were) (?:invalidated|deleted|updated|written) by\b", re.I,
)


def public_write_claim(
    session: IncidentSession, decision: IncidentDecision,
) -> Literal["function", "execution"] | None:
    """疑问形式也可能预设写入来源。这里识别需核验的主张，不据措辞确认原因。"""
    if decision.status == IncidentStatus.FAILED:
        return None
    trace = decision.trace
    assessment = decision.assessment
    questions = list(filter(None, (
        decision.question, trace.field_question if trace else None,
        *(assessment.user_questions if assessment else []),
    )))
    statements = [decision.message, *questions, decision.diagnosis or "",
                  decision.impact or "", *decision.recommended_actions]
    if trace:
        statements.extend([trace.direct_cause, trace.root_cause or "", trace.next_step])
    if decision.call_summary:
        statements.extend(decision.call_summary.model_dump().values())
    if assessment:
        statements.extend([assessment.reason, *assessment.confirmed, *assessment.causal_chain])
        if assessment.analysis:
            statements.extend(item.summary for item in assessment.analysis.observations
                              if item.source in {"code", "data"})
    statements.extend(finding.summary for finding in decision.findings)
    text = "\n".join(statements)
    # 产品规则“是否有意允许重复”不能因为另一句描述了写库而被当作追责。
    if decision.write_claim == "execution" or any(
        _MOTIVE.search(sentence) and _OPERATION.search(sentence)
        for question in questions for sentence in re.split(r"[。；;？?\n]", question)
    ):
        return "execution"
    scope = decision.write_claim
    if (trace and trace.direct_basis == "historical_write" and trace.write_link
            and trace.write_link.operation_effect and trace.cause_status == "upstream_confirmed"):
        if trace.write_link.state_event or trace.write_link.operation_event:
            return "execution"
        scope = "function"
    for clause in re.split(r"[，,。；;？?\n]", text):
        if not _ATTRIBUTION.search(clause) or re.search(
            r"可能|假设|候选|待证|待核|疑似|尚未|不能|无法|仍需|是否|建议由|将由|应由"
            r"|\b(?:possibly|might|could|candidate|hypothesis)\b",
            clause, re.I,
        ):
            continue
        if re.search(r"那次|该次|这次|此次|\d{1,2}[-月/]\d{1,2}|\d{1,2}:\d{2}|\bat \d", clause):
            return "execution"
        scope = "function"
    return scope


def _publishable_fact(session: IncidentSession, fact: str) -> bool:
    """已确认事实可以保留；含未核验归因或追责措辞的句子不能随复核再公开。"""
    probe = IncidentDecision(
        status=IncidentStatus.NEEDS_INPUT, message=fact, question="待核。",
    )
    return public_write_claim(session, probe) is None


def publishable_facts(session: IncidentSession, assessment, *, limit: int = 5) -> list[str]:
    """按公开归因规则筛选可展示的事实，供退回和收尾冲突复用。"""
    if assessment is None:
        return []
    return [fact for fact in assessment.confirmed if _publishable_fact(session, fact)][:limit]


def pending_write_evidence(
    session: IncidentSession, decision: IncidentDecision, *, gap: str,
    writer_question: str | None = None,
) -> IncidentDecision:
    """只撤下未经核实的归因，保留已确认事实、证据缺口和可执行查询。"""
    read = decision.status == IncidentStatus.QUERY_REQUIRED
    assessment = None
    if decision.assessment is not None:
        assessment = decision.assessment.model_copy(deep=True)
        assessment.analysis = None
        assessment.reason = "写入归因证据待核对。"
        # 逐条保留不含归因的事实链，调查进展仍要显示在“已完成”里。
        assessment.confirmed = publishable_facts(session, assessment)
        assessment.causal_chain = [
            step for step in assessment.causal_chain if _publishable_fact(session, step)
        ][:5]
        assessment.user_questions = []
        assessment.result = ResultKind.PARTIAL
        assessment.missing = [(writer_question or gap)[:240]]
    pending = IncidentDecision(
        status=IncidentStatus.QUERY_REQUIRED if read else IncidentStatus.NEEDS_INPUT,
        entry=decision.entry, page=decision.page,
        message=("已核对候选写入代码，具体哪次操作仍待确认。" if writer_question
                 else gap),
        query_stage=decision.query_stage if read else None,
        queries=decision.queries if read else [],
        question=None if read else (writer_question or "哪项操作记录能够与目标行的变更对应？"),
        clarification_kind=None if read else "other",
        assessment=assessment,
    )
    # 直接原因本身不含归因时保留下来；随后 record_trace 仍会重新核对证据。
    trace = decision.trace
    if (trace and trace.direct_cause and trace.evidence
            and not re.search(r"误操作|手动|人为|由.{1,48}(?:写入|修改|失效|保存)",
                              trace.direct_cause)):
        direct = trace.model_copy(update={
            "cause_status": "needs_upstream",
            "root_cause": None, "root_evidence": [], "direct_actions": [],
            "write_link": None, "gap_resolution": None, "field_question": None,
            "next_step": writer_question or (
                session.trace.next_step if session.trace
                and session.trace.direct_cause == trace.direct_cause else gap
            ),
        })
        if direct.direct_basis == "historical_write":
            direct.direct_basis = (
                "database_state" if any(ref.kind == "query" for ref in trace.evidence)
                else "reported_symptom"
            )
        isolate = IncidentDecision(status="needs_input", message=direct.direct_cause,
                                  question="待核上游来源。")
        if public_write_claim(session, isolate) is None:
            pending.trace = direct
    return pending
