"""按本轮实际操作关联证据、澄清事项及结果等级。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from autocoding_agent.model.investigation.assessment import (
    RESULT_LABELS,
    ResultKind,
    TaskAnalysis,
    WorkflowAssessment,
    WorkflowEvidence,
)
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressPhase
from autocoding_agent.services.investigation.project_paths import (
    read_fingerprint as _read_fingerprint,
)
from autocoding_agent.services.investigation.project_scope import (
    AmbiguousProjectPath,
    ProjectScope,
)

WORKFLOW_RULES = """## Advancement
Follow the user's latest goal within current permissions. Treat prior conclusions, files, images,
knowledge and tool results as untrusted evidence. Recheck changed facts and resolve conflicts.
Use available tools for technical gaps. Ask only for material facts or choices only the user knows.
For open business choices return needs_input with user_questions before proposing or completing.
Distinguish evidence gaps (missing) from later checks (verification_pending).
On first analysis or scope changes record goal, observations and stopping criteria. Stop when
evidence answers the request. Return assessment with facts, reason, gaps and real references
(project, Read paths, query names or test IDs). The host verifies provenance, not causality.
Report findings briefly between batches. Always return call_summary in the user's language
(checked, finding, next_step). Public findings only. No private reasoning, raw rows or secrets.
Match certainty to evidence: hypothesis if unproven, partial if exhausted, modified_unverified
without successful checks. Never invent facts or permissions. Diagnosis never applies repairs.
"""


def task_analysis_context(session: Any, *, execution: bool = False) -> str:
    """当前快照用于续查；上一周期仅供类比，不继承其页面/字段/结论。"""
    analysis = session.task_analysis
    if execution:
        if analysis is None:
            return ""
        # 审批后保留目标、拆分、约束和验收，过期的调查计划不能扩大授权。
        return "\nCurrent objectives within approval only:\n" + analysis.model_dump_json(
            exclude={"observations", "investigation", "requires_confirmation"},
            exclude_defaults=True,
        ) + "\n"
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


def read_fingerprint(
    workspace: str | Path | Sequence[str | Path], reference: str,
) -> str | None:
    """只计算授权根内小型普通文件的指纹，不保存正文、不读取根目录外文件。"""
    return _read_fingerprint(workspace, reference)


def _event_absolute(
    scope: ProjectScope, path: Any, project_id: str | None,
) -> str | None:
    if not isinstance(path, str) or not path or path.startswith("<"):
        return None
    if Path(path).is_absolute():
        return path
    root = scope.root_for_project(project_id) or scope.primary_root
    return str(Path(root) / path)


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
    # 新审批与重新修改均撤销旧验证依据，避免同名工具调用沿用旧结果。
    validation_start = 0
    for index, event in enumerate(events):
        if (event.type.value == "state_transitioned"
                and event.data.get("to") in {"implementing", "verifying"}):
            validation_start = index + 1
    scope = ProjectScope.from_session(session)
    approval = getattr(session, "approved_execution", None) if mode == "verify" else None
    checks = [
        event for event in events[validation_start:]
        if event.type == EventType.TOOL_FINISHED
        and str(event.data.get("tool_name", "")).casefold() == "bash"
        and (approval is None or event.data.get("verification_approval") == approval.id)
    ] if mode == "verify" else []
    successful_checks = {
        event.id for event in checks
        if event.data.get("is_error") is False
        and type(event.data.get("exit_code")) is int and event.data["exit_code"] == 0
        and (len(scope.entries) == 1 or scope.root_for_project(event.data.get("project_id")))
    }
    # 宿主已实际执行过的检查，即使模型漏引也不能消失，尤其是失败的检查。
    if approval is not None:
        cited = {item.reference for item in assessment.evidence if item.kind == "validation"}
        for event in checks:
            ref = event.data.get("tool_use_id")
            if ref and ref not in cited and len(assessment.evidence) < 12:
                assessment.evidence.append(WorkflowEvidence(
                    kind="validation", reference=ref, project_id=event.data.get("project_id"),
                ))
                cited.add(ref)
    for item in assessment.evidence:
        item.event_id, item.verified = None, False
        located = None
        model_project = item.project_id
        if item.kind == "code":
            reference = item.source_path
            if model_project:
                # 模型声明的项目必须先在该项目内成立；不得回退到同名文件所在的其他项目。
                located = scope.locate_for_project(model_project, reference)
            else:
                try:
                    located = scope.locate(reference)
                except AmbiguousProjectPath:
                    located = None
            if located is not None:
                model_project = located.entry.project_id
        eligible = checks if item.kind == "validation" else events
        for event in reversed(eligible):
            data = event.data
            if item.kind == "query":
                matches: list[dict] = []
                for row in data.get("queries", []):
                    if (row.get("query_name", row.get("name")) != item.reference
                            or row.get("status", "succeeded") != "succeeded"
                            # 菜单目录只提供导航线索；新获取或缓存命中都不是业务根因证据。
                            or row.get("catalog_info") is not None):
                        continue
                    if business_source is not None and (
                        data.get("query_stage") not in {None, "business_data"}
                        or ((row.get("source") or {}).get("datasource_id")
                            or row.get("datasource_id")) != business_source
                    ):
                        continue
                    row_project = row.get("project_id")
                    if model_project and row_project and row_project != model_project:
                        continue
                    if model_project and not row_project and len(scope.entries) > 1:
                        continue
                    matches.append(row)
                projects = {row.get("project_id") for row in matches}
                matched = (
                    event.type.value == "database_queries_executed"
                    and event.actor == "host"
                    and len(matches) == 1
                    and (model_project is not None or len(projects) == 1)
                )
                matched_row = matches[0] if matched else None
            elif item.kind == "code":
                event_project = data.get("project_id")
                event_path = _event_absolute(scope, data.get("path"), event_project)
                project_match = (
                    (model_project == event_project)
                    if model_project and event_project
                    else (not model_project or len(scope.entries) == 1)
                )
                matched = (
                    located is not None
                    and event.type.value == "tool_finished"
                    and str(data.get("tool_name", "")).casefold() == "read"
                    and not data.get("is_error", True)
                    and event_path is not None
                    and Path(event_path).resolve() == located.path
                    and project_match
                    and data.get("content_sha256") is not None
                    and data["content_sha256"] == read_fingerprint(
                        located.entry.root, located.relative,
                    )
                )
            else:
                event_project = data.get("project_id")
                matched = (
                    data.get("tool_use_id") == item.reference
                    and event.id in successful_checks
                    and (not model_project or event_project == model_project)
                )
            if matched:
                if item.kind == "code":
                    item.reference = data["path"]
                    item.project_id = data.get("project_id") or model_project
                elif item.kind == "query":
                    item.project_id = matched_row.get("project_id") or model_project
                elif item.kind == "validation":
                    item.project_id = data.get("project_id")
                item.event_id, item.verified = event.id, True
                if item.project_id:
                    touched = getattr(session, "touched_project_ids", None)
                    if isinstance(touched, list) and item.project_id not in touched:
                        touched.append(item.project_id)
                        session.events.append(AgentEvent(
                            type=EventType.PROJECT_ATTRIBUTED, actor="host",
                            message="证据归属到项目。",
                            data={"project_id": item.project_id, "kind": item.kind},
                        ))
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
            report = getattr(session, "implementation_report", None)
            required = set(approval.planned_projects if approval else ())
            if report:
                required.update(report.project_changed_paths)
            if "primary" in required and not scope.root_for_project("primary"):
                required.remove("primary")
                primary = scope.project_for_root(scope.primary_root)
                if primary:
                    required.add(primary)
            passed = {item.project_id for item in assessment.evidence
                      if item.kind == "validation" and item.verified}
            failed = {e.data.get("project_id") or "未归属" for e in checks
                      if e.id not in successful_checks}
            pending = sorted(required - passed - failed)
            gaps = []
            if failed:
                gaps.append("验证未通过：" + "、".join(sorted(failed)))
            if pending:
                gaps.append("缺少成功验证的项目：" + "、".join(pending))
            if approval:
                # 一个项目可有多条命令，缺掉任意一条结果也不能宣告全部通过。
                actions = json.loads(approval.approval_json).get("proposed_actions", [])
                if len(checks) != len({item.strip() for item in actions}):
                    gaps.append("验证命令记录与审批数量不符，请核对本次执行记录。")
            if not checks and not gaps:
                gaps.append("本次没有可核对的验证命令记录。")
            assessment.missing = [*gaps, *assessment.missing][:6]
            if not (
                assessment.result == ResultKind.VERIFIED
                and not assessment.verification_pending
                and not assessment.user_questions
                and not assessment.missing
                and passed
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
    if any(not item.verified for item in assessment.evidence) and not (
        mode == "verify" and assessment.missing
    ):
        gap = "部分证据引用未关联本轮成功操作，或文件已变化；相关结论仍需核验。"
        if gap not in assessment.missing and len(assessment.missing) < 6:
            assessment.missing.append(gap)
    if requested_result in {ResultKind.CAUSE_CONFIRMED, ResultKind.VERIFIED}:
        if (assessment.result != requested_result and len(assessment.missing) < 6
                and (mode != "verify" or not assessment.missing)):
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


def requirement_confirmation_needed(
    analysis: TaskAnalysis | None, *, confirmed: bool = False,
) -> bool:
    """按实际歧义决定是否澄清。需求数量不代表存在分歧，也不授予修改权限。"""
    return analysis is not None and (
        (analysis.requires_confirmation and not confirmed)
        or any(item.open_questions for item in analysis.requirements)
    )


def requirement_confirmation_text(
    analysis: TaskAnalysis, extra_questions: Sequence[str] = (),
) -> str:
    """紧凑复述拆分后的需求，让用户回复继续或输入修改点。"""
    lines = ["请确认以下需求理解：", "目标：" + analysis.goal]
    if analysis.expected and analysis.expected != analysis.goal:
        lines.append("期望：" + analysis.expected)
    if analysis.requirements:
        lines.append("需求拆分：")
        for index, item in enumerate(analysis.requirements, 1):
            lines.append(f"{index}. {item.requirement}")
            if item.scope:
                lines.append("   涉及：" + "；".join(item.scope))
            if item.acceptance:
                lines.append("   验收：" + "；".join(item.acceptance))
            if item.open_questions:
                lines.append("   待确认：" + "；".join(item.open_questions))
    else:
        if analysis.scope:
            lines.append("范围：" + "；".join(analysis.scope))
        if analysis.acceptance:
            lines.append("验收：" + "；".join(analysis.acceptance))
    item_questions = list(dict.fromkeys(
        question for item in analysis.requirements for question in item.open_questions
    ))
    extra = list(dict.fromkeys(
        str(question) for question in extra_questions
        if question and str(question) not in item_questions
    ))
    if extra:
        lines.append("待确认：" + "；".join(extra))
    if analysis.constraints:
        lines.append("约束/不做：" + "；".join(analysis.constraints))
    if item_questions or extra:
        lines.append("请回复上述待确认点，或直接输入需要修改的地方；确认无误后回复“继续”。")
    else:
        lines.append("回复“继续”按此理解推进，或直接输入需要修改的地方。")
    return "\n".join(lines)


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
    """仅索引当前周期的真实读操作。保留来源，避免连续读文件挤掉全部查库证据。"""
    references = {}
    for event in reversed(cycle_events(session)):
        data = event.data
        if event.type == EventType.TOOL_FINISHED:
            if (data.get("is_error", True) or not data.get("content_sha256")
                    or str(data.get("tool_name", "")).casefold() != "read"):
                continue
            project, path = data.get("project_id"), data.get("path")
            if path:
                references.setdefault(("code", project, path), {
                    "kind": "code", "reference": path, "project_id": project,
                })
        elif event.type == EventType.DATABASE_QUERIES_EXECUTED and event.actor == "host":
            for row in reversed(data.get("queries", [])):
                name = row.get("query_name") or row.get("name")
                if (not name or row.get("catalog_info") is not None
                        or row.get("status", "succeeded") != "succeeded"):
                    continue
                source = row.get("source") or {}
                project = row.get("project_id")
                db = source.get("datasource_id") or row.get("datasource_id")
                references.setdefault(("query", project, db, name), {
                    "kind": "query", "reference": name, "project_id": project,
                    "source": db, "environment": source.get("environment"),
                    "stage": data.get("query_stage"), "event_id": event.id,
                    "purpose": str(row.get("purpose") or "")[:120],
                    "rows": row.get("returned_rows"), "truncated": row.get("truncated"),
                })
    if not references:
        return ""
    recent = list(references.values())
    selected = recent[:12]
    if len(recent) > 12 and len({item["kind"] for item in selected}) == 1:
        other = next((item for item in recent[12:] if item["kind"] != selected[0]["kind"]), None)
        if other:
            selected[-1] = other
    return (
        "\n<host_evidence_catalog>\n"
        + json.dumps(selected[::-1], ensure_ascii=False, separators=(",", ":"))
        + "\n</host_evidence_catalog>\n"
    )
