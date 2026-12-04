"""历史写入归因的三个公开出口：过程摘要、澄清和完成后的现场问题。"""

import pytest
from test_incident_writer_flow import writer_case as writer_case
from test_investigation_entry import ObservedEntryRuntime, entry

from autocoding_agent.core.workflow import read_fingerprint
from autocoding_agent.model.database.query import DataQuery
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.incident.trace import IncidentTrace, WriteLink
from autocoding_agent.model.investigation.assessment import (
    CallSummary,
    WorkflowAssessment,
    WorkflowEvidence,
)
from autocoding_agent.model.runtime.activity import RuntimeActivity, RuntimeEventKind
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.services.incident.tracing import direct_solution, supported_write_claim
from autocoding_agent.services.incident.write_claim import pending_write_evidence
from autocoding_agent.services.incident.write_origin import supports_field_mismatch
from autocoding_agent.services.investigation.entry_verification import accept_entry


@pytest.mark.parametrize("line,expected_lead", [(1, True), (2, False)])
def test_repeated_exact_claim_keeps_only_the_checked_batch_writer_lead(writer_case, tmp_path,
                                                                       line, expected_lead):
    _, run, executed = writer_case
    (tmp_path / "repo" / "Repair.cs").write_text(
        'string sql = "update test set is_valid=-1 where sn=@sn";\n// end\n', encoding="utf-8",
    )

    class RepairRuntime(ObservedEntryRuntime):
        def run_structured_observed(self, turn, response_model, run_id, activity_sink):
            activity_sink(RuntimeActivity(run_id=run_id, kind=RuntimeEventKind.TOOL_FINISHED,
                                          summary="Read repair file", tool_name="Read",
                                          data={"path": "Repair.cs", "is_error": False}))
            return super().run_structured_observed(turn, response_model, run_id, activity_sink)

    page = entry("page", label="包装", data_object="test", data_source="ds-menu")
    state = WorkflowEvidence(kind="query", reference="target_state")
    checked = IncidentDecision(
        status="query_required", message="已确认包装拦截条件。", entry=page,
        query_stage="business_data",
        queries=[DataQuery(name="latest", sql="SELECT sn FROM writes WHERE sn=:sn",
                           purpose="核对操作", parameters={"sn": "SN-42"},
                           datasource_id="ds-menu")],
        trace=IncidentTrace(cause_status="needs_upstream", direct_basis="database_state",
                            direct_cause="测试无有效记录，包装被拦截。",
                            evidence=[*page.evidence, state], next_step="核对旧借料分支。"),
    )
    disputed = "11 月 9 日 19:01 那次保存导致了失效。"
    exact = IncidentDecision(
        status="completed", entry=page, write_claim="execution", message=disputed,
        diagnosis=disputed,
        assessment=WorkflowAssessment(phase="diagnosing_cause", reason=disputed),
        trace=IncidentTrace(
            cause_status="upstream_confirmed", direct_basis="historical_write",
            write_link=WriteLink(
                state_query="target_state", state_key="sn", state_effect="is_valid",
                operation_query="write_audit", operation_key="sn", operation_fact="actor",
                batch_write_ref=f"Repair.cs:{line}",
            ),
            evidence=[*page.evidence, state], direct_cause=checked.trace.direct_cause,
            root_evidence=[WorkflowEvidence(kind="query", reference="write_audit"),
                           WorkflowEvidence(kind="code", reference="Repair.cs"),
                           WorkflowEvidence(kind="code", reference="unread.py")],
            root_cause=disputed, next_step="",
        ),
    )
    result, session, turns = run([checked, exact, exact.model_copy(deep=True)],
                                 runtime_type=RepairRuntime)
    assert len(turns) == 4 and executed.count("latest") == 1
    assert not session.can_remediate and not result.trace.root_cause and result.can_finish_trace
    final = direct_solution(session)
    assert final.diagnosis == checked.trace.direct_cause and disputed not in final.model_dump_json()
    if expected_lead:
        assert result.task_state.value == "waiting_input"
        assert "候选写入位置 Repair.cs:1" in result.question
        assert result.question == result.trace.next_step and "变更流水" in final.impact
        assert "Repair.cs:1" in final.impact and "借料" not in final.impact
    else:
        assert result.task_state.value == "paused"
        assert final.trace.next_step == checked.trace.next_step


@pytest.mark.parametrize("status", ["needs_input", "completed"])
def test_biased_question_from_page_is_checked_without_requiring_user_to_name_the_writer(
    writer_case, status,
):
    _, run, _ = writer_case
    page = entry("page", label="包装页")
    state = WorkflowEvidence(kind="query", reference="target_state")
    checked = IncidentDecision(
        status="query_required", entry=page, query_stage="business_data", message="已有直接原因。",
        queries=[DataQuery(name="other_record", sql="SELECT sn FROM writes WHERE sn=:sn",
                           purpose="核对另一次操作", datasource_id="ds-menu",
                           parameters={"sn": "SN-42"})],
        trace=IncidentTrace(cause_status="needs_upstream", direct_basis="database_state",
                            direct_cause="有效测试数为零，包装被拦截。",
                            evidence=[*page.evidence, state], next_step="哪次写入改变了状态？"),
    )
    blamed = "两条测试记录均被手动失效操作修改。"
    question = "11 月 4 日的失效属于误操作还是有意操作？"
    unsafe = IncidentDecision(
        status=status, entry=page, diagnosis=blamed if status == "completed" else None,
        message=blamed, question=question, clarification_kind="business_choice",
        call_summary=CallSummary(checked="已查日志", finding=blamed, next_step=question),
        assessment=WorkflowAssessment(phase="waiting_input", reason=blamed,
                                      confirmed=[blamed], user_questions=[question]),
        trace=checked.trace.model_copy(update={
            "direct_cause": blamed, "cause_status": "local_confirmed", "next_step": "",
            "root_cause": blamed,
        }),
    )
    result, session, turns = run([checked, unsafe, unsafe.model_copy(deep=True)])
    assert len(turns) == 4 and result.task_state.value == "paused"
    assert result.trace.direct_cause == checked.trace.direct_cause and result.can_finish_trace
    assert not result.trace.root_cause and not session.can_remediate
    assert "早于目标行" in turns[-1].user_message
    public = [m.content for m in session.messages] + [str(e.data) for e in session.events
              if e.type in (EventType.DECISION_RECORDED, EventType.RUNTIME_COMPLETED)]
    assert all(blamed not in value and question not in value for value in public)


def test_speculative_or_ordinary_business_question_reaches_user_without_a_review(writer_case):
    _, run, _ = writer_case
    question = "为避免误操作，是否要求恢复数据前由主管确认？"
    decision = IncidentDecision(
        status="needs_input", entry=entry("page"), clarification_kind="business_choice",
        message="尚未证实这些记录被手动失效操作修改。", question=question,
    )
    result, _, turns = run([decision])
    assert len(turns) == 2 and result.question == question


def test_normal_rule_question_survives_unrelated_description_of_a_write(writer_case):
    _, run, _ = writer_case
    question = "新规则是否有意允许多个项目？"
    ask = IncidentDecision(
        status="needs_input", entry=entry("page"), message="页面保存时写入项目名。",
        question=question, clarification_kind="business_choice",
    )
    result, _, turns = run([ask])
    assert len(turns) == 2 and result.question == question


@pytest.mark.parametrize("basis", ["reported_symptom", "database_state"])
def test_unrelated_read_and_target_state_cannot_confirm_a_historical_writer(
    writer_case, tmp_path, basis,
):
    _, run, _ = writer_case
    (tmp_path / "repo" / "handler.py").write_text("def render_label(): return 'hello'")
    blamed = "该记录由返修保存操作修改。"
    decision = IncidentDecision(
        status="completed", write_claim="function", entry=entry("page"), message=blamed,
        diagnosis=blamed, recommended_actions=["修改返修保存。"],
        assessment=WorkflowAssessment(phase="diagnosing_cause", reason=blamed),
        trace=IncidentTrace(
            direct_cause=blamed, cause_status="local_confirmed", direct_basis=basis,
            evidence=[WorkflowEvidence(kind="code", reference="handler.py"),
                      WorkflowEvidence(kind="query", reference="target_state")], next_step="",
        ),
    )
    result, session, turns = run([decision, decision.model_copy(deep=True)], has_write_audit=False)
    assert not session.can_remediate and not (result.trace and result.trace.root_cause)
    assert len(turns) == 3 and blamed not in session.messages[-1].content


def test_disputed_writer_preserves_newly_verified_state(writer_case):
    _, run, _ = writer_case
    page = entry("page")
    direct = "目标测试记录无有效行，包装校验被拦截。"
    blamed = "该记录由返修保存操作修改。"
    decision = IncidentDecision(
        status="completed", write_claim="function", entry=page,
        diagnosis=direct + blamed, message=blamed,
        assessment=WorkflowAssessment(phase="diagnosing_cause", reason=blamed),
        trace=IncidentTrace(
            cause_status="upstream_confirmed", direct_basis="database_state",
            direct_cause=direct,
            evidence=[*page.evidence, WorkflowEvidence(kind="query", reference="target_state")],
            root_cause=blamed, next_step="",
        ),
    )
    result, session, _ = run([decision, decision.model_copy(deep=True)], has_write_audit=False)
    assert result.can_finish_trace and result.trace.direct_cause == direct
    assert result.trace.root_cause is None and not session.can_remediate
    assert blamed not in direct_solution(session).model_dump_json()


def test_unverified_progress_executes_the_read_without_publishing_a_write_claim(writer_case):
    _, run, executed = writer_case
    blamed = "一定是批量作废导致这行数据失效。"
    plan = IncidentDecision(
        status="query_required", entry=entry("page"), query_stage="business_data",
        write_claim="execution", message=blamed,
        call_summary=CallSummary(checked="历史记录", finding=blamed, next_step="核对时间"),
        queries=[DataQuery(name="timeline", sql="SELECT sn FROM writes WHERE sn=:sn",
                           purpose="核对同码所经历的各次操作", parameters={"sn": "SN-42"},
                           datasource_id="ds-menu")],
    )
    answer = IncidentDecision(status="needs_input", entry=entry("page"),
                              clarification_kind="other", message="还缺现场操作流水。",
                              question="现场是否有该记录的操作流水号？")
    result, session, turns = run([plan, answer])
    assert result.question == answer.question and len(turns) == 3
    assert executed.count("timeline") == 1
    assert all(blamed not in m.content for m in session.messages)
    assert all(blamed not in str(e.data) for e in session.events
               if e.type == EventType.RUNTIME_COMPLETED)


@pytest.mark.parametrize("has_event", [False, True])
def test_asking_about_the_intent_of_a_write_requires_the_execution_not_only_the_function(
    writer_case, has_event,
):
    first, run, _ = writer_case
    target = first.entry.model_copy(update={"state": "confirmed"})
    link = WriteLink(state_query="target_state", state_key="sn", state_effect="is_valid",
                     operation_query="write_audit", operation_key="sn", operation_fact="operation",
                     state_event="last_write_id" if has_event else None,
                     operation_event="write_id" if has_event else None)
    question = "请确认这次写入是否属于误操作？"
    ask = IncidentDecision(
        status="needs_input", entry=target, clarification_kind="business_choice",
        write_claim="function", message="已找到写入记录。", question=question,
        trace=IncidentTrace(
            direct_basis="historical_write", cause_status="upstream_confirmed",
            evidence=target.evidence, direct_cause="该 SN 已失效。", write_link=link,
            root_evidence=[WorkflowEvidence(kind="query", reference="write_audit")],
            root_cause="保存操作更新了记录。", next_step="",
        ),
    )
    result, _, turns = run([ask] if has_event else [ask, ask.model_copy(deep=True)])
    if has_event:
        assert len(turns) == 2 and result.question == question
    else:
        assert result.task_state.value == "paused" and result.question != question


@pytest.mark.parametrize("source,advances", [
    ("target_state", True), ("already_cited", False), ("write_audit", False),
])
def test_new_business_rows_advance_the_page_trigger_without_confirming_the_writer(
    writer_case, source, advances,
):
    _, run, _ = writer_case
    page = entry("page", label="包装页")
    state = WorkflowEvidence(kind="query",
                             reference="target_state" if source == "already_cited" else source)
    previous = IncidentDecision(
        status="query_required", entry=page, query_stage="business_data",
        queries=[DataQuery(name="lookup", sql="SELECT sn FROM writes WHERE sn=:sn",
                           purpose="按产品标识取证", datasource_id="ds-menu",
                           parameters={"sn": "SN-42"})], message="已找到包装拦截位置。",
        trace=IncidentTrace(
            cause_status="needs_upstream", direct_cause="页面在校验返回 NG 后中止。",
            evidence=[*page.evidence, state] if source == "already_cited" else page.evidence,
            next_step="查看实际测试状态及拦截条件。",
        ),
    )
    reason = "包装要求有效测试记录，该 SN 的记录均已失效，触发包装拦截。"
    open_gap = "哪条上游路径将测试记录设为无效？"
    partial = IncidentDecision(
        status="completed", entry=page, message=reason, diagnosis=reason,
        assessment=WorkflowAssessment(phase="diagnosing_cause", reason="对照校验条件与当前状态。",
                                      missing=[open_gap]),
        trace=IncidentTrace(cause_status="local_confirmed", direct_basis="database_state",
                            direct_cause=reason, evidence=[*page.evidence, state], next_step=""),
    )
    # 同一查询批次的 target_state 有结果，write_audit 没有。前者不能给后者背书。
    result, session, _ = run([previous, partial, partial.model_copy(deep=True)],
                             has_write_audit=False)
    assert result.can_finish_trace and not session.can_remediate and not result.trace.root_cause
    assert result.trace.cause_status == "needs_upstream"
    if advances:
        assert result.trace.direct_cause == reason and result.trace.next_step == open_gap
    else:
        assert result.trace.direct_cause == previous.trace.direct_cause
        assert result.trace.next_step == previous.trace.next_step


def test_scoped_write_rejection_keeps_confirmed_facts_and_direct_cause(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="返修保存后测试记录失效")
    trace = IncidentTrace(
        direct_cause="页面因有效测试记录为零而拦截。",
        evidence=[WorkflowEvidence(kind="code", reference="handler.py")],
        next_step="",
    )
    decision = IncidentDecision(
        status="needs_input", message="返修保存代码会批量失效记录。",
        question="哪次保存能与目标行对应？",
        assessment=WorkflowAssessment(
            phase="diagnosing_cause", reason="页面拦截与保存代码已核实。",
            confirmed=[
                "页面因有效测试记录为零而拦截。",
                "返修保存代码能按 SN 批量失效记录。",
                "两条测试记录均被手动失效操作修改。",
            ],
            causal_chain=["记录为零 -> 拦截", "返修保存批量失效"],
            result="partial",
        ),
        trace=trace,
    )

    pending = pending_write_evidence(session, decision, gap="写入归因待核对。")

    assert "页面因有效测试记录为零而拦截。" in pending.assessment.confirmed
    assert "返修保存代码能按 SN 批量失效记录。" in pending.assessment.confirmed
    assert all("手动失效" not in fact for fact in pending.assessment.confirmed)
    assert pending.trace is not None
    assert pending.trace.direct_cause == trace.direct_cause


def _field_mismatch_case(tmp_path, writer_text):
    (tmp_path / "Writer.cs").write_text(writer_text, encoding="utf-8")
    (tmp_path / "Reader.cs").write_text(
        """var item = Query("SELECT * FROM B_FIRSTTESTTATA WHERE EATTRIBUTE1 = ?", key);
""",
        encoding="utf-8",
    )
    session = IncidentSession(workspace=str(tmp_path), problem="巡检保存页带出的数据不对")
    refs = [
        WorkflowEvidence(kind="code", reference="Writer.cs", source_path="Writer.cs",
                         verified=True),
        WorkflowEvidence(kind="code", reference="Reader.cs", source_path="Reader.cs",
                         verified=True),
    ]
    trace = IncidentTrace(
        direct_cause=(
            "采集页把整串项目名写入 B_FIRSTTESTTATA.EATTRIBUTE1，"
            "保存页按 EATTRIBUTE1 = 测试项名精确匹配，所以读不到新行。"
        ),
        evidence=refs, next_step="",
    )
    decision = IncidentDecision(
        status="needs_input", message="同上", question="这次采集是否执行了保存？", trace=trace,
    )
    return supports_field_mismatch(session, decision, refs)


def test_field_mismatch_is_supported_only_when_writer_and_reader_are_locatable(tmp_path):
    supported = _field_mismatch_case(
        tmp_path,
        """var sql = "INSERT INTO B_FIRSTTESTTATA VALUES(...)";
row.EATTRIBUTE1 = csv[0];
""",
    )
    unsupported = _field_mismatch_case(
        tmp_path,
        """row.EATTRIBUTE1 = csv[0];
""",
    )

    assert supported is True
    assert unsupported is False


def test_function_claim_accepts_verified_field_mismatch_without_write_streams(tmp_path):
    writer = tmp_path / "Writer.cs"
    reader = tmp_path / "Reader.cs"
    writer.write_text(
        """var sql = "INSERT INTO B_FIRSTTESTTATA VALUES(...)";
row.EATTRIBUTE1 = csv[0];
""",
        encoding="utf-8",
    )
    reader.write_text(
        """var item = Query("SELECT * FROM B_FIRSTTESTTATA WHERE EATTRIBUTE1 = ?", key);
""",
        encoding="utf-8",
    )
    session = IncidentSession(workspace=str(tmp_path), problem="巡检保存页带出的数据不对")
    for path in (writer, reader):
        session.events.append(AgentEvent(
            type=EventType.TOOL_FINISHED, message="Read",
            data={
                "tool_name": "Read", "path": path.name, "is_error": False,
                "content_sha256": read_fingerprint(str(tmp_path), path.name),
            },
        ))
    page = accept_entry(session, entry(
        "page", label="采集页", source_paths=["Writer.cs", "Reader.cs"],
        evidence=[
            WorkflowEvidence(kind="code", reference="Writer.cs"),
            WorkflowEvidence(kind="code", reference="Reader.cs"),
        ],
    ))
    decision = IncidentDecision(
        status="needs_input", entry=page, write_claim="function",
        message="采集页写入整串项目名，保存页按短名称匹配。",
        question="这次采集是否执行了保存？",
        trace=IncidentTrace(
            direct_cause=(
                "采集页把整串项目名写入 B_FIRSTTESTTATA.EATTRIBUTE1，"
                "保存页按 EATTRIBUTE1 = 测试项名精确匹配，所以读不到新行。"
            ),
            evidence=[
                WorkflowEvidence(kind="code", reference="Writer.cs"),
                WorkflowEvidence(kind="code", reference="Reader.cs"),
            ],
            next_step="",
        ),
    )

    assert supported_write_claim(session, decision, "function")
    assert not supported_write_claim(session, decision, "execution")
