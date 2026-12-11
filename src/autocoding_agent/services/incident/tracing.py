"""核对直接原因和上游原因各自的证据。暂停、结束和普通任务取消是独立的操作。"""
import hashlib
import re
from itertools import islice
from pathlib import Path

from autocoding_agent.adapters.task_artifact_store import redact_artifact_text
from autocoding_agent.core.state_machine.machine import StaleTaskVersion
from autocoding_agent.model.incident.decision import (
    IncidentCompletionKind,
    IncidentDecision,
    IncidentStatus,
)
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.model.investigation.assessment import (
    ResultKind,
    WorkflowAssessment,
    WorkflowEvidence,
)
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressPhase
from autocoding_agent.services.incident.write_coverage import matches_batch_update
from autocoding_agent.services.incident.write_origin import (
    matches_writer_target,
    reviewed_writer_target,
    supports_field_mismatch,
    verified_write_link,
    writer_review_required,
)
from autocoding_agent.services.investigation.assessment import bind_assessment, cycle_events
from autocoding_agent.services.investigation.entry_verification import same_target
from autocoding_agent.services.investigation.project_scope import (
    AmbiguousProjectPath,
    ProjectScope,
)

# 单条用户命令内，为提前提交结论补做的模型调用额度。正常的工具调查使用原有预算。
MAX_TRACE_MODEL_FOLLOWUPS = 3
# 写入归因被宿主退回后的独立复核额度；不占用上面的提前收束额度。
MAX_WRITE_REPAIR_ROUNDS = 2


def _resolves_previous_gap(session: IncidentSession, decision: IncidentDecision,
                           citations: list[WorkflowEvidence]) -> bool:
    """旧记录可用于改判，但需明确消解的是哪一项缺口并定位到真实分支或数据字段。"""
    resolution = decision.trace.gap_resolution
    if not resolution or resolution.gap != session.trace.next_step:
        return False
    scope = ProjectScope.from_session(session)
    for item in citations:
        if not item.verified:
            continue
        if item.kind == "code":
            ref, _, line = resolution.reference.rpartition(":")
            if (not re.fullmatch(r"[1-9][0-9]{0,6}", line)
                    or Path(ref) != Path(item.source_path)):
                continue
            try:
                located = scope.locate(item.source_path)
            except AmbiguousProjectPath:
                continue
            if located is None:
                continue
            try:
                file = located.path
                if file.stat().st_size > 4 * 1024 * 1024:
                    continue
                with file.open("rb") as source:
                    # 识别显式注释块，避免将旧版注释掉的 throw 当作实际执行分支。
                    block_end = b""
                    for number, raw in enumerate(islice(source, int(line)), 1):
                        statement = raw.strip()
                        if statement.startswith(b"/*") and not block_end:
                            block_end = b"*/"
                        elif statement.startswith(b"<!--") and not block_end:
                            block_end = b"-->"
                        if block_end:
                            _, closed, statement = statement.partition(block_end)
                            if closed:
                                block_end = b""
                            statement = statement.lstrip()
                        if number == int(line):
                            return (not statement.startswith((b"//", b"#", b"--", b"'"))
                                    and bool(re.search(rb"[\w\x80-\xff]", statement)))
                return False
            except (OSError, ValueError):
                return False
        # 只有数据入口才能凭已存的实际字段消解原缺口。表里零行不足以确认代码路径。
        if (item.kind == "query" and decision.entry.kind == "data"
                and resolution.reference == item.reference):
            return any(
                sample.cycle_number == session.cycle_number and sample.event_id == item.event_id
                and sample.query_name == item.reference and resolution.column in sample.columns
                and resolution.column not in sample.redacted_columns
                and any(resolution.column in row for row in sample.rows)
                for sample in session.query_evidence
            )
    return False


def _binding_for_project(session: IncidentSession, project_id: str | None):
    if project_id:
        bindings = getattr(session, "project_bindings", {}) or {}
        if project_id in bindings:
            return bindings[project_id]
        if project_id == session.project:
            return session.database_binding
        return None
    return session.database_binding


def _trace_evidence(session: IncidentSession, decision: IncidentDecision
                    ) -> tuple[list[WorkflowEvidence], list[WorkflowEvidence]]:
    trace = decision.trace
    # 模型自报的 verified/event_id 一律重算。菜单缓存和其他周期的引用不构成本案证据。
    proposal = WorkflowAssessment(
        phase=ProgressPhase.DIAGNOSING_CAUSE, reason="核实原因引用",
        evidence=trace.evidence + trace.root_evidence,
    )
    checked = bind_assessment(
        session, decision.model_copy(update={"assessment": proposal}), mode="inspect",
        business_source=decision.entry.data_source if decision.entry.kind == "data" else None,
    ).evidence
    # 业务查询可与旧菜单查询同名。核对阶段/授权来源，同一名字跨库时要求用明确的查询重取。
    query_refs = [
        (original, item) for original, item in zip(proposal.evidence, checked, strict=True)
        if item.kind == "query"
    ]
    if query_refs:
        for original, item in query_refs:
            matches = [
                (
                    event.id,
                    (row.get("source") or {}).get("datasource_id")
                    or row.get("datasource_id"),
                    row.get("project_id") or session.project,
                )
                for event in cycle_events(session)
                if event.type == EventType.DATABASE_QUERIES_EXECUTED and event.actor == "host"
                and event.data.get("query_stage") == "business_data"
                for row in event.data.get("queries", [])
                if row.get("query_name", row.get("name")) == item.reference
                and row.get("status", "succeeded") == "succeeded" and not row.get("catalog_info")
            ]
            sources = {(source, project_id) for _, source, project_id in matches}
            # 同一名称的两次查询可能使用不同业务键。按宿主事件定位具体那次查询。
            event_id = original.event_id or item.event_id
            unique = sum(candidate_id == event_id for candidate_id, _, _ in matches) == 1
            unambiguous = (original.event_id or len(matches) == 1
                           or session.trace_contract_version < 2)
            model_project = original.project_id or item.project_id
            source_ok = len(sources) == 1 and (
                not model_project or model_project in {
                    project_id for _, _, project_id in matches
                }
            ) and (
                decision.entry.kind != "data" or decision.entry.data_source in {
                    source for source, _ in sources
                }
            )
            if source_ok:
                source, project_id = next(iter(sources))
                binding = _binding_for_project(session, project_id)
                source_ok = binding is None or source in binding.binding.source_ids
                if source_ok:
                    item.project_id = project_id
            item.verified = bool(unique and unambiguous and source_ok)
            item.event_id = event_id if item.verified else None
    return checked[:len(trace.evidence)], checked[len(trace.evidence):]


def batch_writer_question(session: IncidentSession, decision: IncidentDecision) -> str | None:
    """精确归因被退回时，保留可现场核对的候选代码。这个问题不参与根因或授权判定。"""
    trace, entry, binding = decision.trace, decision.entry, session.database_binding
    link = trace.write_link if trace else None
    if (not link or not link.batch_write_ref or trace.direct_basis != "historical_write"
            or not entry or entry.state != "confirmed" or entry.conflicts or not entry.data_object
            or not binding or entry.data_source not in binding.binding.source_ids
            or (session.project and session.project != binding.project)
            or not session.can_finish_trace or not session.trace_entry
            or not same_target(entry, session.trace_entry)):
        return None
    previous = session.trace_entry
    if ((previous.data_source and previous.data_source != entry.data_source)
            or (previous.data_object
                and previous.data_object.casefold() != entry.data_object.casefold())):
        return None
    target = reviewed_writer_target(session)
    if target and not matches_writer_target(entry, target):
        return None
    # 引用只用于说明这行源码能写什么。同名查询、相近的操作时间均不能指认一次执行。
    path, _, line = link.batch_write_ref.rpartition(":")
    queries = {link.state_query, link.operation_query}
    if len(queries) != 2:
        return None
    refs = [item for item in trace.evidence + trace.root_evidence
            if (item.kind == "code" and Path(item.source_path) == Path(path))
            or (item.kind == "query" and item.reference in queries)]
    assessment = WorkflowAssessment(phase=ProgressPhase.DIAGNOSING_CAUSE,
                                    reason="核对候选写入线索的出处。", evidence=refs)
    checked = bind_assessment(session, decision.model_copy(update={"assessment": assessment}),
                              mode="inspect", business_source=entry.data_source).evidence
    table = entry.data_object.replace("[", "").replace("]", "")
    if ({item.reference for item in checked if item.kind == "query" and item.verified} != queries
            or not matches_batch_update(session.workspace, checked, link, table.casefold())):
        return None
    question = (f"请核对候选写入位置 {Path(path).name}:{line}（按 {link.state_key} 更新 "
                f"{table.rsplit('.', 1)[-1]} 的 {link.state_effect}）。"
                "是否有能将目标记录与其中一次操作对应起来的变更流水或保存日志？")
    return question if len(question) <= 320 else None


def supported_write_claim(session: IncidentSession, decision: IncidentDecision, scope: str) -> bool:
    """核实某功能写了本案记录；仅解释代码行为的结论走常规 trace 核验。"""
    trace, entry = decision.trace, decision.entry
    if scope == "function" and trace is None:
        # 功能级归因可以沿用本周期已经核验的直接原因；执行级仍要求本次决策自带流水。
        trace = session.trace
        if (trace is not None and session.trace_entry is not None and entry is not None
                and not same_target(session.trace_entry, entry)):
            return False
    if not trace or not entry or entry.state != "confirmed" or entry.conflicts:
        return False
    target = reviewed_writer_target(session)
    if target and not matches_writer_target(entry, target):
        return False
    checked = decision if decision.trace is trace else decision.model_copy(update={"trace": trace})
    direct, upstream = _trace_evidence(session, checked)
    # 字段级读写不匹配由宿主核对实际源码，不依赖模型用词是否再次触发归因检查。
    if (scope == "function" and not target
            and trace.direct_basis != "historical_write" and not trace.write_link
            and supports_field_mismatch(session, checked, direct + upstream)):
        return True
    if not trace.write_link or not entry.data_object:
        return False
    if scope == "execution" and not (trace.write_link.state_event
                                     and trace.write_link.operation_event):
        return False
    return all(ref.verified for ref in direct + upstream) and verified_write_link(
        session, checked, direct, upstream,
    )


def verified_trace(
    session: IncidentSession, decision: IncidentDecision,
) -> IncidentTrace | None:
    trace = decision.trace
    if (trace is None or decision.completion_kind != IncidentCompletionKind.DIAGNOSIS
            or not decision.entry or decision.entry.state != "confirmed"
            or decision.entry.conflicts):
        return None
    direct, upstream = _trace_evidence(session, decision)
    required = "query" if decision.entry.kind == "data" else "code"
    if (not all(item.verified for item in direct)
            or not any(item.kind == required for item in direct)):
        return None
    if decision.entry.kind == "data" or trace.direct_basis == "database_state":
        # 过程正文可解释筛选条件，但不能代替本案记录的状态、数量或发生时间。
        refs = {(item.event_id, item.reference) for item in direct if item.kind == "query"}
        if not refs or not any(
            (event.id, row.get("query_name", row.get("name"))) in refs
            and row.get("definition_info") is None
            for event in cycle_events(session) if event.type == EventType.DATABASE_QUERIES_EXECUTED
            for row in event.data.get("queries", [])
        ):
            return None
    if (trace.direct_basis == "historical_write"
            and not (decision.entry.data_source and decision.entry.data_object)):
        return None
    if (decision.status == IncidentStatus.COMPLETED
            and trace.cause_status != "needs_upstream" and writer_review_required(session, decision)
            and not verified_write_link(session, decision, direct, upstream)):
        # 不把未证实的归因原样降为“直接原因”，否则用户提前收束也可能交接错误方案。
        return None
    # 旧契约按原有条件复原；新模型需声明此次输入是否已经解释完整。
    scope = trace.cause_status
    legacy = scope is None and session.trace_contract_version < 2
    if legacy and trace.root_cause:
        scope = (
            "local_confirmed" if trace.root_cause == trace.direct_cause and not trace.next_step
            else "upstream_confirmed"
        )
    root_cause = trace.root_cause
    if scope == "local_confirmed" and not legacy:
        root_cause = root_cause or trace.direct_cause
        upstream = upstream or direct
    direct_refs = {(item.kind, item.reference) for item in direct}
    root_refs = {(item.kind, item.reference) for item in upstream}
    assessment = decision.assessment
    gaps = assessment.missing + assessment.user_questions if assessment else []
    complete_explanation = assessment and assessment.reason.strip() and not trace.next_step
    scope_supported = scope == "local_confirmed" or (
        scope == "upstream_confirmed" and bool(root_refs - direct_refs)
    )
    root_ok = (
        decision.status == IncidentStatus.COMPLETED and root_cause and not gaps
        and (legacy or (complete_explanation and not (decision.question or trace.field_question)))
        and scope_supported and upstream and all(item.verified for item in upstream)
    )
    previous = session.trace
    resolution = None
    advanced_direct = False
    if previous and previous.cause_status == "needs_upstream" and previous.next_step:
        prior_refs = {(item.kind, item.reference) for item in previous.evidence}
        if root_ok:
            # 上游结论可由新增且独立的证据确认。改判本地或重新解释旧证据时，
            # 清空 missing/next_step 并不能撤销之前明确记录的问题。
            independent = (
                scope == "upstream_confirmed" and bool(root_refs - direct_refs - prior_refs)
            )
            if not independent:
                if not _resolves_previous_gap(session, decision, upstream):
                    return None
                resolution = trace.gap_resolution.model_copy(update={
                    name: redact_artifact_text(value)[0]
                    for name, value in trace.gap_resolution.model_dump().items()
                })
        elif scope != "needs_upstream":
            # 页面判定分支及本案状态已经查实，模型却在有上游缺口时填了 local_confirmed。
            # 只推进直接原因。相同的查询、换页、额外的模型文字都不能覆盖上轮缺口。
            new_queries = {
                (item.event_id, item.reference) for item in direct
                if item.kind == "query" and (item.kind, item.reference) not in prior_refs
            }
            new_queries.intersection_update(
                (event.id, row.get("name", row.get("query_name")))
                for event in cycle_events(session)
                if event.type == EventType.DATABASE_QUERIES_EXECUTED and event.actor == "host"
                and event.data.get("query_stage") == "business_data"
                for row in event.data.get("queries", [])
                if row.get("parameter_names") and not (row.get("definition_info")
                                                      or row.get("catalog_info"))
            )
            advanced_direct = bool(
                decision.status == IncidentStatus.COMPLETED and scope == "local_confirmed"
                and not trace.next_step and assessment
                and assessment.missing and not assessment.user_questions
                and trace.direct_basis == "database_state" and decision.entry.kind == "page"
                and session.trace_entry and same_target(session.trace_entry, decision.entry)
                and any(kind == "code" for kind, _ in direct_refs & prior_refs)
                and any(sample.cycle_number == session.cycle_number
                        and (sample.event_id, sample.query_name) in new_queries
                        and any(v is not None and k not in sample.redacted_columns
                                for row in sample.rows for k, v in row.items())
                        for sample in session.query_evidence)
            )
            if not advanced_direct:
                return None
            scope = "needs_upstream"
    next_step = trace.next_step
    if (previous and previous.cause_status == "needs_upstream" and scope == "needs_upstream"
            and decision.status == IncidentStatus.COMPLETED
            and direct_refs == {(item.kind, item.reference) for item in previous.evidence}):
        # 同一组事实连续提交完成时，保留尚未解释的原问题，防止逐轮改写直至消失。
        next_step = previous.next_step
    if not root_ok and not next_step:
        if gaps:
            next_step = gaps[0]
        elif decision.question:
            next_step = decision.question[:400]
        elif scope == "upstream_confirmed":
            next_step = "核对本次实际命中的上游操作，引用可与下游触发条件区分的业务证据。"
        elif scope == "needs_upstream":
            next_step = "指出哪一项输入或数据的来源仍可能改变本次结论，以及如何核对。"
        else:
            next_step = "核对本次输入、实际命中的条件和结果，说明是否已完整回答用户的问题。"
    # 收束时只交付与直接证据绑定的局部处置，待核实的上游动作不沿用。
    targets = {v.casefold() for item in trace.evidence for v in (item.reference, item.source_path)}
    direct_actions = [
        action for action in trace.direct_actions
        if action.target.casefold() in targets and not re.search(
            r"失效.{0,8}(?:数据|记录)|作废|重插|重新插入|补写|删除.{0,6}(数据|记录)"
            r"|\b(insert|update|delete|merge|truncate)\b", action.action, re.I,
        )
    ]
    return trace.model_copy(update={
        "cause_status": "needs_upstream" if scope == "needs_upstream" else (
            trace.cause_status if root_ok else None
        ),
        "next_step": next_step,
        "direct_actions": [] if advanced_direct else direct_actions,
        "direct_cause": trace.direct_cause.strip(), "evidence": direct,
        "root_cause": root_cause if root_ok else None,
        "root_evidence": upstream if root_ok else [],
        "gap_resolution": resolution,
    })


def open_trace_question(decision: IncidentDecision, trace: IncidentTrace,
                        question: str) -> IncidentDecision:
    """已能问清现场缺口时，直接进入澄清流程，不展示模型夹带的未核实结论和处置。"""
    return IncidentDecision(
        status=IncidentStatus.NEEDS_INPUT, entry=decision.entry, page=decision.page, trace=trace,
        clarification_kind=decision.clarification_kind or "other", question=question,
        message="已保存直接原因的证据，还需要一项现场信息来判断上游原因。",
        assessment=WorkflowAssessment(
            phase=ProgressPhase.WAITING_INPUT, reason="本次尚缺可区分上游原因的现场信息。",
            result=ResultKind.PARTIAL, confirmed=[trace.direct_cause[:240]],
            missing=[trace.next_step[:240]], evidence=trace.evidence,
        ),
    )


def record_trace(
    session: IncidentSession, decision: IncidentDecision, command_id: str, *,
    entry_supplied: bool = True,
) -> bool:
    """核实后才公开。在下一次模型调用前由流程保存快照和审计事件。"""
    # 省略入口时宿主会降级本次候选；只有实际提出的矛盾才撤销已保存的直接原因。
    if (entry_supplied and session.trace_entry and decision.entry
            and same_target(session.trace_entry, decision.entry)
            and (decision.entry.state == "excluded" or decision.entry.conflicts)):
        session.trace = None
        session.trace_entry = None
        session.events.append(AgentEvent(
            type=EventType.DECISION_REPAIRED, actor="host", command_id=command_id,
            message="原调查入口被排除或出现身份冲突，已撤销旧直接原因。",
            data={"policy": "trace_invalidated", "cycle_number": session.cycle_number},
        ))
    checked = verified_trace(session, decision)
    if checked is None:
        return False
    if (not checked.direct_actions and session.trace
            and session.trace.direct_cause == checked.direct_cause
            and session.trace.evidence == checked.evidence):
        checked.direct_actions = list(session.trace.direct_actions)
    if checked != session.trace:
        session.events.append(AgentEvent(
            type=EventType.DECISION_RECORDED, actor="host", command_id=command_id,
            message="已核验异常原因的证据引用。",
            data={"trace": checked.model_dump(mode="json", exclude={"gap_resolution"}),
                  "cycle_number": session.cycle_number},
        ))
    if checked.root_cause:
        local = checked.cause_status == "local_confirmed"
        assessment = decision.assessment or WorkflowAssessment(
            phase=ProgressPhase.DIAGNOSING_CAUSE, reason="已核对直接触发条件和上游依据。",
        )
        assessment.result = ResultKind.CAUSE_CONFIRMED
        assessment.evidence = checked.evidence + [
            item for item in checked.root_evidence if item not in checked.evidence
        ]
        assessment.causal_chain = [checked.root_cause[:240]]
        if not local and checked.root_cause != checked.direct_cause:
            assessment.causal_chain.append(checked.direct_cause[:240])
        decision.assessment = assessment
        if not decision.recommended_actions and checked.direct_actions:
            decision.recommended_actions = [
                f"{action.target}：{action.action}。预期效果：{action.expected}"
                for action in checked.direct_actions
            ]
        decision.diagnosis = (checked.root_cause if local else
                              "直接原因：" + checked.direct_cause + "\n根因：" + checked.root_cause)
        if checked.direct_basis == "historical_write" and checked.write_link:
            decision.message = ("已核对本次变更流水。" if checked.write_link.state_event
                                else "已找到与本案数据吻合的写入功能，具体哪一次执行尚未核实。")
            decision.diagnosis = f"{decision.message}\n{checked.root_cause}"
    session.trace = checked
    session.trace_entry = decision.entry.model_copy(deep=True)
    return True


def trace_progress(session: IncidentSession) -> frozenset[tuple[str, str]]:
    """按取回的证据区分进展。同一参数化 SQL 可返回不同结果，重复读到同一内容不算前进。"""
    progress = set()
    samples = {
        (item.event_id, item.query_name, item.datasource_id, item.sql_fingerprint): item
        for item in session.query_evidence if item.cycle_number == session.cycle_number
    }
    for event in cycle_events(session):
        data = event.data
        if (event.type == EventType.TOOL_FINISHED and data.get("content_sha256")
                and not data.get("is_error", True)):
            progress.add((str(data.get("path", "")).casefold(), str(data["content_sha256"])))
        elif event.type == EventType.DATABASE_QUERIES_EXECUTED and event.actor == "host":
            for row in data.get("queries", []):
                if row.get("status", "succeeded") != "succeeded":
                    continue
                source = (row.get("source") or {}).get("datasource_id") or row.get("datasource_id")
                fingerprint = row.get("sql_fingerprint")
                sample = samples.get((event.id, row.get("query_name", row.get("name")),
                                      source, fingerprint))
                result = str(row.get("returned_rows"))
                if sample:
                    content = sample.model_dump_json(include={
                        "columns", "rows", "returned_rows", "truncated", "sample_truncated",
                    })
                    result = hashlib.sha256(content.encode()).hexdigest()
                progress.add((str(source), f"{fingerprint}:{result}"))
    return frozenset(progress)


def direct_solution(session: IncidentSession) -> IncidentDecision:
    trace = session.trace
    if not session.can_finish_trace or trace is None or session.trace_entry is None:
        raise ValueError("尚无已核验、可按直接原因收束的调查。")
    assessment = WorkflowAssessment(
        phase=ProgressPhase.DIAGNOSING_CAUSE, reason="用户选择按已确认的直接原因交付。",
        confirmed=[trace.direct_cause[:240]], evidence=trace.evidence,
        missing=[trace.next_step[:240]], result=ResultKind.PARTIAL,
    )
    references = "、".join(item.reference for item in trace.evidence)
    impact = "仅覆盖上述已核实的触发条件。仍待核实：" + trace.next_step[:300]
    decision = IncidentDecision(
        entry=session.trace_entry, status=IncidentStatus.COMPLETED, trace=trace,
        message="直接原因已确认，已按你的选择结束上游追查。",
        diagnosis=trace.direct_cause, assessment=assessment,
        recommended_actions=[
            f"{action.target}：{action.action}。预期效果：{action.expected}"
            for action in trace.direct_actions
        ] or [
            f"在「{references}」按本次业务标识复核触发条件「{trace.direct_cause}」，"
            "对照正常样本记录最先出现差异的输入和分支，作为后续开发核对依据。"
        ],
        impact=impact,
    )
    # 审阅期间源码可能已变化，交接不能以过期的读取记录为据。
    checked = verified_trace(session, decision)
    if checked is None or any(
        previous.kind == "query" and previous.event_id != current.event_id
        for previous, current in zip(trace.evidence, checked.evidence, strict=True)
    ):
        raise ValueError("直接原因的证据已经变化，请继续只读调查后再生成方案。")
    decision.trace = checked
    assessment.evidence = checked.evidence
    return decision


def check_trace_request(session, expected_cycle, expected_version):
    if expected_cycle is not None and session.cycle_number != expected_cycle:
        raise ValueError("诊断周期已变化，请刷新后重试。")
    if expected_version is not None and session.version != expected_version:
        raise StaleTaskVersion("诊断状态版本已变化，请刷新后重试。")
    if not session.can_finish_trace:
        raise ValueError("当前任务没有可结束的上游追查。")


def request_finish_trace(sessions, stop_control, session_id, *, expected_cycle=None,
                         expected_version=None) -> None:
    session = sessions.load(session_id)
    check_trace_request(session, expected_cycle, expected_version)
    if stop_control is None or not hasattr(sessions, "signal_finish_trace"):
        raise ValueError("当前存储不支持执行期间的持久化收束请求。")
    sessions.signal_finish_trace(session.id, session.cycle_number, expected_version)
