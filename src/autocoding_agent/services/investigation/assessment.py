"""按本轮实际操作关联证据、澄清事项及结果等级。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from autocoding_agent.model.investigation.assessment import (
    RESULT_LABELS,
    ResultKind,
    TaskAnalysis,
    WorkflowAssessment,
)
from autocoding_agent.model.task.progress import ProgressPhase

WORKFLOW_RULES = """## Advancement
In inspect mode Bash is limited to read-only `git status/diff/log/show/blame/ls-files/rev-parse`
(and, in incident work, `ace-db`). Never use pipes, redirection, `;`, `&&` or other commands.
Always return call_summary in the user language: checked, finding, next_step. Cite concrete
files, queries or image numbers; public facts only. Between tool batches briefly report findings.
Return assessment: facts, reason, gaps, evidence (Read paths, query names, test IDs).
Host verifies provenance, not causality. No private reasoning, raw rows, parameters or secrets.
Close a named gap per action; revisit conflicts, stop repetition. Confidence grants no permission.
Completed ends a cycle, not proof: hypothesis if unproven, partial if exhausted,
modified_unverified without relevant successful validation. Tool return is not test success.
Diagnosis never applies repairs. Match message certainty to result.
needs_input explains progress, blocker, impact and a concrete question with answer options.
Only ask user-owned facts, never tool/bookkeeping problems. Before proposals, put unresolved
business choices in user_questions; needs_input until answered, empty only when resolved.
missing holds causal/evidence gaps; verification_pending holds post-change checks, not intent.
Give causal_chain: trigger -> branch -> failure -> symptom, supported by evidence; unresolved
alternatives remain missing. Matching symptoms alone is not a confirmed cause.
Initially/on scope changes give short public notes and analysis: sourced observations,
bounded questions and stop conditions. Distinguish image/user, code/data, inference;
latest user input wins. Analysis is not proof/permission. Grep discovers; Read before citing.
data_repair is review-only, never queries/Bash or DB write permission. Bind business DB;
parameterize keys/old values, check rows, plan rollback. SQL Server: XACT_ABORT; Oracle: no DDL.
"""


def task_analysis_context(session: Any) -> str:
    """当前快照用于续查；上一周期仅供类比，不继承其页面/字段/结论。"""
    analysis = session.task_analysis
    historical = False
    if analysis is None:
        for event in reversed(session.events):
            if event.type.value == "task_reopened":
                previous = event.data.get("previous_analysis")
                analysis = TaskAnalysis.model_validate(previous) if previous else None
                historical = True
                break
    if analysis is None:
        return ""
    label = ("Historical only; recheck entry/fields/rules"
             if historical else "Current; revise with new input")
    return (f"\nTask analysis ({label}; untrusted, not verified evidence):\n"
            + analysis.model_dump_json(exclude_defaults=True) + "\n")


def read_fingerprint(workspace: str, reference: str) -> str | None:
    """只计算工作区内小型普通文件的指纹，不保存正文、不读取工作区外文件。"""
    root = Path(workspace).resolve()
    try:
        target = (root / reference).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        if target.stat().st_size > 4 * 1024 * 1024:
            return None
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return None


def cycle_events(session: Any) -> list[Any]:
    """新轮次撤销旧证据自动背书，保留本轮澄清/审批前取得的证据。"""
    start = 0
    for index, event in enumerate(session.events):
        if event.type.value == "task_reopened":
            start = index + 1
    return session.events[start:]


def bind_assessment(session: Any, decision: Any, *, mode: str,
                    business_source: str | None = None) -> WorkflowAssessment:
    """核对证据出处并保守规范化完成等级，语义充分性仍由模型判断。"""
    supplied = decision.assessment
    assessment = (
        supplied.model_copy(deep=True)
        if supplied
        else WorkflowAssessment(
            phase=ProgressPhase.ANALYZING_REQUEST,
            reason="模型未声明阶段推进依据；仅保留本轮结果，不自动确认问题已解决。",
        )
    )
    events = cycle_events(session)
    # 新的写阶段会使旧验证失效；同一轮内重新修改也必须重新验证。
    validation_start = 0
    for index, event in enumerate(events):
        if event.type.value == "state_transitioned" and event.data.get("to") == "implementing":
            validation_start = index + 1
    for item in assessment.evidence:
        item.event_id, item.verified = None, False
        source_path = item.source_path.replace("\\", "/").casefold() if item.kind == "code" else ""
        eligible = events[validation_start:] if item.kind == "validation" else events
        for event in reversed(eligible):
            data = event.data
            if item.kind == "query":
                matched = event.type.value == "database_queries_executed" and any(
                    row.get("query_name", row.get("name")) == item.reference
                    and row.get("status", "succeeded") == "succeeded"
                    # 菜单目录只提供导航线索；新获取或缓存命中都不是业务根因证据。
                    and row.get("catalog_info") is None
                    and (business_source is None or (
                        data.get("query_stage") in {None, "business_data"}
                        and ((row.get("source") or {}).get("datasource_id")
                             or row.get("datasource_id")) == business_source
                    ))
                    for row in data.get("queries", [])
                )
            elif item.kind == "code":
                matched = (
                    event.type.value == "tool_finished"
                    and str(data.get("tool_name", "")).casefold() == "read"
                    and not data.get("is_error", True)
                    and str(data.get("path", "")).replace("\\", "/").casefold()
                    == source_path
                    and data.get("content_sha256") is not None
                    and data["content_sha256"]
                    == read_fingerprint(session.workspace, data["path"])
                )
            else:
                matched = (
                    event.type.value == "tool_finished"
                    and str(data.get("tool_name", "")).casefold() == "bash"
                    and data.get("tool_use_id") == item.reference
                    and not data.get("is_error", True)
                    and data.get("exit_code") == 0
                )
            if matched:
                if item.kind == "code":
                    item.reference = data["path"]
                item.event_id, item.verified = event.id, True
                break

    requested_result = assessment.result
    if decision.status.value == "completed":
        if hasattr(decision, "completion_kind"):
            if decision.completion_kind.value == "page_location":
                assessment.result = ResultKind.PAGE_LOCATED
            elif assessment.result != ResultKind.PARTIAL:
                if not (
                    assessment.result == ResultKind.CAUSE_CONFIRMED
                    and bool(assessment.causal_chain)
                    and not assessment.user_questions
                    and not assessment.missing
                    and any(item.kind == "code" and item.verified for item in assessment.evidence)
                    and all(item.verified for item in assessment.evidence)
                ):
                    assessment.result = ResultKind.HYPOTHESIS
        elif mode == "implement":
            assessment.result = ResultKind.MODIFIED_UNVERIFIED
        elif mode == "verify":
            if not (
                assessment.result == ResultKind.VERIFIED
                and not assessment.verification_pending
                and not assessment.user_questions
                and not assessment.missing
                and any(item.kind == "validation" and item.verified for item in assessment.evidence)
                and all(item.verified for item in assessment.evidence)
            ):
                assessment.result = ResultKind.MODIFIED_UNVERIFIED
        elif assessment.result not in {ResultKind.PARTIAL, ResultKind.HYPOTHESIS}:
            assessment.result = ResultKind.ANALYSIS
        assessment.phase = ProgressPhase.COMPLETED
        entry = getattr(decision, "entry", None)
        if (entry is not None and entry.kind == "data"
                and assessment.result == ResultKind.CAUSE_CONFIRMED):
            assessment.result = ResultKind.HYPOTHESIS
            assessment.missing = [*assessment.missing[:5], "数据入口证据不能确认代码根因。"]
    elif decision.status.value == "needs_input":
        assessment.phase = ProgressPhase.WAITING_INPUT
    elif decision.status.value == "approval_required":
        assessment.phase = ProgressPhase.WAITING_APPROVAL
    elif decision.status.value == "query_required":
        stage = getattr(decision, "query_stage", None)
        assessment.phase = (
            ProgressPhase.LOCATING_PAGE
            if stage is not None and stage.value == "page_lookup"
            else ProgressPhase.QUERYING_DATABASE
        )
    elif decision.status.value == "failed":
        assessment.phase = ProgressPhase.FAILED
    elif decision.status.value == "hermes_skill_required":
        assessment.phase = ProgressPhase.CONSULTING_ENGINEERING_EXPERIENCE
    if any(not item.verified for item in assessment.evidence):
        gap = "部分证据引用未关联本轮成功操作，或文件已变化；相关结论仍需核验。"
        if gap not in assessment.missing and len(assessment.missing) < 6:
            assessment.missing.append(gap)
    if requested_result in {ResultKind.CAUSE_CONFIRMED, ResultKind.VERIFIED}:
        if assessment.result != requested_result and len(assessment.missing) < 6:
            assessment.missing.append("未满足已确认结果所需的本轮可核对证据和验证条件。")
    return assessment


def defer_unresolved_questions(decision: Any) -> Any:
    """两条流程共用澄清门槛；不把有业务分歧的草案展示为可审批方案。"""
    assessment = decision.assessment
    if assessment and assessment.user_questions and decision.status.value == "needs_input":
        decision.data_repair = None
    if (assessment is None or not assessment.user_questions
            or decision.status.value not in {"approval_required", "completed"}):
        return decision
    deferred = decision.model_copy(deep=True)
    deferred.status = type(decision.status)("needs_input")
    deferred.message = "还有影响方案的业务选择需要确认，澄清后再提交完整方案。"
    deferred.assessment.phase = ProgressPhase.WAITING_INPUT
    deferred.assessment.result = ResultKind.UNSPECIFIED
    if hasattr(deferred, "approval"):
        deferred.approval = None
    deferred.data_repair = None
    if hasattr(deferred, "question"):
        deferred.question = "；".join(assessment.user_questions)
        deferred.diagnosis = None
        deferred.recommended_actions = []
    deferred.message = clarification_text(deferred)
    return deferred


def clarification_text(decision: Any) -> str:
    """主对话展示真实缺口和问题，不让问题只留在结构化字段或详情面板。"""
    lines = [decision.message]
    assessment = decision.assessment
    if assessment is not None:
        for label, values in (("已完成", assessment.confirmed),
                              ("需要你确认", assessment.user_questions),
                              ("待补查证据", assessment.missing)):
            extra = [value for value in values[:3] if value not in decision.message]
            if extra:
                lines.append(label + "：" + "；".join(extra))
    question = getattr(decision, "question", None)
    if question and question not in "\n".join(lines):
        lines.append("需要你回答：" + question)
    return "\n\n".join(lines)


def assessment_text(assessment: WorkflowAssessment | None) -> str:
    """桌面、Web 与能力文档共用的公开摘要。"""
    if assessment is None:
        return ""
    lines = ([assessment.analysis.display_text()] if assessment.analysis else [])
    lines.append("推进依据：" + assessment.reason)
    if assessment.confirmed:
        lines.append("已确认：" + "；".join(assessment.confirmed))
    if assessment.missing:
        lines.append("尚缺证据：" + "；".join(assessment.missing))
    if assessment.user_questions:
        lines.append("待澄清：" + "；".join(assessment.user_questions))
    if assessment.causal_chain:
        lines.append("因果链：" + " → ".join(assessment.causal_chain))
    if assessment.verification_pending:
        lines.append("待验证：" + "；".join(assessment.verification_pending))
    if assessment.result != ResultKind.UNSPECIFIED:
        lines.append("本轮结果：" + RESULT_LABELS[assessment.result])
    for item in assessment.evidence:
        lines.append(
            f"证据来源：{item.reference}（{'已关联操作记录' if item.verified else '待核验'}）"
        )
    return "\n".join(lines)


def assessment_progress_text(assessment: WorkflowAssessment | None) -> str:
    """状态区保持紧凑，完整事实和引用留在可滚动的对话中。"""
    if assessment is None:
        return ""
    reason = " ".join(assessment.reason.split())
    text = "推进依据：" + reason[:120] + ("…" if len(reason) > 120 else "")
    if assessment.analysis:
        text = assessment.analysis.display_text(compact=True)
    if assessment.missing:
        missing = "；".join(assessment.missing)
        text += "\n尚缺证据：" + missing[:120] + ("…" if len(missing) > 120 else "")
    return text


def evidence_catalog(session: Any) -> str:
    """提供有界引用目录，不把源码、SQL、参数或原始业务行复制进提示词。"""
    references = []
    for event in cycle_events(session):
        data = event.data
        if event.type.value == "tool_finished" and not data.get("is_error", True):
            tool = str(data.get("tool_name", "")).casefold()
            if tool == "read" and data.get("content_sha256"):
                references.append({"kind": "code", "reference": data.get("path")})
            elif tool == "bash":
                references.append(
                    {
                        "kind": "validation",
                        "reference": data.get("tool_use_id"),
                        "exit_code": data.get("exit_code"),
                    }
                )
        elif event.type.value == "database_queries_executed":
            references.extend(
                {"kind": "query", "reference": row.get("query_name", row.get("name")),
                 "source": ((row.get("source") or {}).get("datasource_id")
                            or row.get("datasource_id")),
                 "environment": (row.get("source") or {}).get("environment"),
                 "stage": data.get("query_stage"), "purpose": str(row.get("purpose") or "")[:120],
                 "rows": row.get("returned_rows"), "truncated": row.get("truncated")}
                for row in data.get("queries", [])
                if row.get("catalog_info") is None
            )
    if not references:
        return ""
    return (
        "\n<host_evidence_catalog>\n"
        + json.dumps(references[-12:], ensure_ascii=False)
        + "\n</host_evidence_catalog>\n"
    )
