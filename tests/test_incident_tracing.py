"""离线演练直接原因、上游核验和用户收束在真实 SQLite 快照上的边界。"""

import pytest
from test_incident_flow import FakeDatabase, ScriptedStructuredRuntime
from test_investigation_entry import entry

from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.core.state_machine.machine import StaleTaskVersion
from autocoding_agent.incident.flow import IncidentEngine
from autocoding_agent.model.database.query import DataQuery, QueryEvidenceSnapshot
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.incident.trace import DirectAction, GapResolution, IncidentTrace
from autocoding_agent.model.investigation.assessment import WorkflowAssessment, WorkflowEvidence
from autocoding_agent.model.runtime.activity import RuntimeActivity, RuntimeEventKind
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.services.incident.decision_review import record_assessment
from autocoding_agent.services.incident.tracing import record_trace


class TraceRuntime(ScriptedStructuredRuntime):
    incident_trace_version = 2
    investigation_entry_version = 1

    def run_structured_observed(self, turn, response_model, run_id, sink):
        path = "upstream.py" if self.turns else "handler.py"
        sink(
            RuntimeActivity(
                run_id=run_id,
                kind=RuntimeEventKind.TOOL_FINISHED,
                summary="Read " + path,
                tool_name="Read",
                data={"path": path, "is_error": False},
            )
        )
        return self.run_structured(turn, response_model)


def decision(stage, *, cause="读取明细为空时抛出订单错误", action="补充缺明细时的局部回退分支"):
    trace = IncidentTrace(
        cause_status="needs_upstream",
        direct_cause=cause,
        evidence=[WorkflowEvidence(kind="code", reference="handler.py")],
        next_step="比较正常与异常订单的上游写入分支。",
        direct_actions=[
            DirectAction(target="handler.py", action=action, expected="覆盖已证实的条件")
        ],
    )
    if stage == "root":
        trace.cause_status = "upstream_confirmed"
        trace.next_step = ""
        trace.root_cause = "自动导入分支只写主记录。"
        trace.root_evidence = [WorkflowEvidence(kind="code", reference="upstream.py")]
    kwargs = dict(trace=trace, entry=entry("api"), message=cause, assessment=WorkflowAssessment(
        phase="diagnosing_cause", reason="根据读取方和实际写入分支核对当前订单的异常。",
    ))
    if stage == "query":
        return IncidentDecision(
            status="query_required",
            query_stage="business_data",
            queries=[
                DataQuery(
                    name="order", purpose="核对订单", sql="SELECT id FROM orders", max_rows=1
                ),
            ],
            **kwargs,
        )
    if stage == "question":
        return IncidentDecision(
            status="needs_input",
            clarification_kind="other",
            question="上一步是导入还是扫码？",
            **kwargs,
        )
    return IncidentDecision(status="completed", diagnosis=trace.root_cause or cause, **kwargs)


def make_engine(tmp_path, decisions):
    (tmp_path / "handler.py").write_text("raise_if_no_detail()", encoding="utf-8")
    (tmp_path / "upstream.py").write_text("insert_header()", encoding="utf-8")
    runtime = TraceRuntime(decisions)
    sessions = SQLiteIncidentStore(tmp_path / "state")
    engine = IncidentEngine(runtime, sessions, FakeDatabase(), max_business_query_rounds=1)
    return engine, runtime


@pytest.mark.parametrize("root_text", ["添加前的边界条件把允许的第十盘拦截了", None])
def test_local_guard_finishes_in_one_call_with_the_same_evidence(tmp_path, root_text):
    local = decision("direct", cause="已有九盘时，添加操作进入拒绝分支",
                     action="将添加前的满盘条件与十盘上限对齐")
    local.trace.cause_status = "local_confirmed"
    local.trace.next_step = ""
    local.trace.root_cause = root_text
    local.assessment.reason = "已确认上限为十盘，录入前已有九盘就被此处校验拒绝。"
    local.assessment.verification_pending = ["修改后验证第十盘允许、第十一盘被拒绝。"]
    engine, runtime = make_engine(tmp_path, [local])
    (tmp_path / "handler.py").write_text("def refuse(count): return count >= 9", encoding="utf-8")

    result = engine.start(tmp_path, "业务要求允许十盘，为什么第十盘就被挡住了？")

    assert result.task_state.value == "completed" and len(runtime.turns) == 1
    assert engine.database.queries == []
    session = engine.get_session(result.session_id)
    assert session.trace_contract_version == 2
    assert session.trace.cause_status == "local_confirmed" and session.can_remediate
    assert session.trace.root_cause == (root_text or local.trace.direct_cause)
    assert session.trace.root_evidence == session.trace.evidence
    assert session.last_decision.assessment.evidence == session.trace.evidence
    assert session.last_decision.assessment.causal_chain == [session.trace.root_cause]
    assert session.last_decision.diagnosis == session.trace.root_cause


@pytest.mark.parametrize("defect", [
    "missing_scope", "needs_upstream", "no_reason", "pending_investigation", "unverified_extra",
    "missing_business_query", "upstream_reusing_downstream",
])
def test_new_contract_never_closes_merely_because_cause_texts_match(tmp_path, defect):
    candidate = decision("direct")
    trace = candidate.trace
    trace.cause_status = "local_confirmed"
    trace.next_step = ""
    trace.root_cause = trace.direct_cause
    trace.root_evidence = list(trace.evidence)
    if defect == "missing_scope":
        trace.cause_status = None
    elif defect == "needs_upstream":
        trace.cause_status = "needs_upstream"
    elif defect == "no_reason":
        candidate.assessment = None
    elif defect == "pending_investigation":
        trace.next_step = "核对上限来自配置还是业务规则"
    elif defect == "unverified_extra":
        trace.root_evidence = [WorkflowEvidence(kind="code", reference="missing.py", verified=True)]
    elif defect == "missing_business_query":
        trace.direct_basis = "database_state"
    else:
        trace.cause_status = "upstream_confirmed"
    engine, runtime = make_engine(tmp_path, [candidate, decision("question")])
    result = engine.start(tmp_path, "查询订单来源")
    assert len(runtime.turns) == 2 and result.task_state.value == "waiting_input"
    assert not result.trace.root_cause and not engine.get_session(result.session_id).can_remediate


def test_legacy_runtime_still_accepts_an_old_local_conclusion(tmp_path):
    local = decision("direct")
    local.trace.cause_status = None
    local.trace.root_cause = local.trace.direct_cause
    local.trace.root_evidence = list(local.trace.evidence)
    local.trace.next_step = ""
    local.assessment = None
    engine, runtime = make_engine(tmp_path, [local])
    runtime.incident_trace_version = 1
    result = engine.start(tmp_path, "调查原任务")
    assert result.task_state.value == "completed" and len(runtime.turns) == 1
    assert engine.get_session(result.session_id).trace.cause_status is None


@pytest.mark.parametrize("anchor", [
    None, "upstream.py:1", "handler.py:200", "handler.py:2", "handler.py:4",
    "handler.py:6", "handler.py:1",
])
def test_reclassifying_the_original_failure_requires_addressing_the_saved_gap(tmp_path, anchor):
    first = decision("question", cause="重复扫描因已保存标记被拦截")
    first.trace.next_step = "首次仓位写入究竟在哪个分支抛错？"
    first.question = "首次失败时完整的报错是什么？"
    local = decision("direct", cause="首次仓位写入的本地分支报错")
    local.trace.cause_status = "local_confirmed"
    local.trace.next_step = ""
    if anchor:
        local.trace.gap_resolution = GapResolution(
            gap=first.trace.next_step, reference=anchor,
            reason="现场反馈的完整文案正好匹配本地写入分支。",
        )
    decisions = [first, local]
    question = "首次仓位写入失败时，提示原因一栏的原文是什么？"
    if anchor != "handler.py:1":
        retry = local.model_copy(deep=True)
        retry.trace.field_question = question
        decisions.append(retry)
    engine, runtime = make_engine(tmp_path, decisions)
    (tmp_path / "handler.py").write_text(
        "if (location == null) throw WriteFailure();\n// throw WhenRowsEmpty();\n"
        "/* legacy write:\nthrow WhenRowsEmpty();\n*/\n}\n"
    )
    result = engine.start(tmp_path, "首次仓位写入失败，重扫提示已扫描")
    # 从真实 SQLite 快照接续同一个案件，不把重扫原因升为第一次失败的根因。
    restarted = IncidentEngine(runtime, SQLiteIncidentStore(tmp_path / "state"), None)
    result = restarted.send(result.session_id, "复核原来的证据")
    if anchor == "handler.py:1":
        assert result.trace.root_cause == local.trace.direct_cause
        assert result.task_state.value == "completed" and len(runtime.turns) == 2
        saved = restarted.get_session(result.session_id)
        assert "## 上轮疑点核实" in saved.messages[-1].content
        assert "handler.py:1" in saved.messages[-1].content
        assert all("gap_resolution" not in e.data.get("trace", {}) for e in saved.events)
        return
    assert result.task_state.value == "waiting_input" and result.trace.root_cause is None
    assert result.trace.next_step == first.trace.next_step
    assert result.trace.direct_cause == first.trace.direct_cause
    assert result.question == question
    assert not result.recommended_actions and not result.diagnosis
    partial = restarted.finish_trace(result.session_id)
    assert partial.diagnosis == first.trace.direct_cause
    assert first.trace.next_step in partial.assessment.missing


def test_field_question_uses_waiting_input_but_budget_pause_retains_priority(tmp_path):
    question = "现场是从托盘入库还是逐箱入库？提供上一步的功能名或截图即可。"
    pending = decision("direct")
    pending.trace.field_question = question
    engine, runtime = make_engine(
        tmp_path, [decision("query"), decision("query"), pending, pending]
    )
    paused = engine.start(tmp_path, "查上游录入路径")
    assert paused.trace_budget_exhausted and paused.task_state.value == "paused"
    assert not paused.question
    resumed = engine.resume(paused.session_id)
    assert resumed.task_state.value == "waiting_input" and resumed.question == question
    assert resumed.can_finish_trace and len(runtime.turns) == 4


@pytest.mark.parametrize("column,expected", [("STATE", True), ("TOKEN", False), ("other", False)])
def test_data_gap_requires_a_retained_visible_field_in_the_cited_execution(
    tmp_path, column, expected,
):
    session = IncidentSession(workspace=str(tmp_path), problem="查订单", trace_contract_version=2)
    event = AgentEvent(
        type=EventType.DATABASE_QUERIES_EXECUTED, message="已执行",
        data={"query_stage": "business_data", "queries": [
            {"name": "order_state", "datasource_id": "mes", "returned_rows": 1},
        ]},
    )
    session.events.append(event)
    session.query_evidence.append(QueryEvidenceSnapshot(
        event_id=event.id, cycle_number=1, query_name="order_state", datasource_id="mes",
        sql_fingerprint="fp", columns=["STATE", "TOKEN"],
        rows=[{"STATE": "released", "TOKEN": "[REDACTED]"}],
        returned_rows=1, truncated=False, sample_truncated=False, redacted_columns=["TOKEN"],
    ))
    ref = WorkflowEvidence(kind="query", reference="order_state")
    candidate = decision("direct")
    candidate.entry = entry("data", data_source="mes", data_object="ORDERS", evidence=[ref])
    candidate.trace.evidence = [ref]
    candidate.trace.direct_basis = "database_state"
    assert record_trace(session, candidate, "first")
    gap = session.trace.next_step
    candidate.trace.cause_status = "local_confirmed"
    candidate.trace.next_step = ""
    candidate.trace.gap_resolution = GapResolution(
        gap=gap, reason="已核验本次订单的状态字段。", reference="order_state", column=column,
    )
    assert record_trace(session, candidate, "check") is expected
    assert bool(session.trace.root_cause) is expected


@pytest.mark.parametrize(
    ("cause", "action"),
    [
        ("缺明细触发异常", "允许查看当前仍可读取的主记录"),
        ("非法工序类型进入数值转换分支", "在转换入口校验并返回字段校验结果"),
    ],
)
def test_direct_snapshot_survives_restart_and_supports_scoped_handoff(tmp_path, cause, action):
    engine, runtime = make_engine(
        tmp_path,
        [
            decision("direct", cause=cause, action=action),
            decision("question", cause=cause, action=action),
        ],
    )
    result = engine.start(tmp_path, "上游导入后报错")
    assert len(runtime.turns) == 2
    assert result.task_state.value == "waiting_input"
    assert result.can_finish_trace and result.trace.evidence[0].event_id
    restarted = IncidentEngine(runtime, SQLiteIncidentStore(tmp_path / "state"), None)
    finished = restarted.finish_trace(result.session_id, expected_cycle=1, command_id="end")
    assert action in finished.recommended_actions[0]
    assert cause in finished.diagnosis and len(runtime.turns) == 2
    assert restarted.get_session(result.session_id).can_remediate
    assert restarted.finish_trace(result.session_id, command_id="end") == finished


def test_root_found_with_final_budget_result_finishes_without_a_materials_prompt(tmp_path):
    engine, runtime = make_engine(
        tmp_path, [decision("query"), decision("query"), decision("root")]
    )
    result = engine.start(tmp_path, "查订单来源")
    assert len(runtime.turns) == 3 and len(engine.database.queries) == 1
    assert result.trace.root_cause == "自动导入分支只写主记录。"
    assert result.task_state.value == "completed" and not result.trace_budget_exhausted


def test_budget_pause_has_priority_over_materials_and_resume_grants_more_sql(tmp_path):
    engine, runtime = make_engine(
        tmp_path,
        [
            decision("query"),
            decision("query"),
            decision("question"),
            decision("query"),
            decision("root"),
        ],
    )
    paused = engine.start(tmp_path, "查订单来源")
    assert paused.task_state.value == "paused" and paused.trace_budget_exhausted
    assert paused.question is None and paused.can_finish_trace
    assert paused.trace.direct_cause in paused.message
    assert all(
        "上一步是导入还是扫码" not in m.content
        for m in engine.get_session(paused.session_id).messages
    )
    result = engine.resume(paused.session_id)
    assert len(engine.database.queries) == 2 and len(runtime.turns) == 5
    assert result.task_state.value == "completed" and result.trace.root_cause


def test_active_close_is_durable_and_scoped_to_reviewed_cycle_and_state(tmp_path):
    engine, runtime = make_engine(tmp_path, [decision("direct")])

    def on_progress(event):
        if not event.trace_cycle:
            return
        live = engine.get_session(event.task_id)
        with pytest.raises(StaleTaskVersion):
            engine.request_finish_trace(
                live.id, expected_cycle=1, expected_version=live.version + 1
            )
        engine.request_finish_trace(live.id, expected_cycle=1, expected_version=live.version)

    result = engine.start(tmp_path, "查订单来源", progress_sink=on_progress)
    assert len(runtime.turns) == 1 and result.task_state.value == "completed"
    assert engine.get_session(result.session_id).trace_closed_by_user
    assert not engine._stop_requested(result.session_id)


def test_forged_upstream_evidence_does_not_confirm_root(tmp_path):
    bad = decision("root")
    bad.trace.root_evidence = [WorkflowEvidence(kind="code", reference="fake.py", verified=True)]
    engine, runtime = make_engine(tmp_path, [bad, decision("question")])
    result = engine.start(tmp_path, "查订单来源")
    assert result.trace is not None and not result.trace.root_cause and len(runtime.turns) == 2
    assert result.task_state.value == "waiting_input"


def test_mutated_source_cannot_authorize_new_handoff_and_old_cycle_cannot_finish(tmp_path):
    engine, _ = make_engine(tmp_path, [decision("question")])
    result = engine.start(tmp_path, "查订单来源")
    with pytest.raises(ValueError, match="周期"):
        engine.finish_trace(result.session_id, expected_cycle=2)
    (tmp_path / "handler.py").write_text("changed", encoding="utf-8")
    paused = engine.finish_trace(result.session_id)
    assert paused.task_state.value == "paused" and "证据已经变化" in paused.message
    assert not paused.can_finish_trace

    assert not engine.get_session(result.session_id).can_remediate


def test_root_returned_as_finish_is_requested_keeps_full_report(tmp_path, monkeypatch):
    engine, runtime = make_engine(tmp_path, [decision("direct"), decision("root")])
    original = runtime.run_structured_observed

    def finish_on_last_result(turn, response_model, run_id, sink):
        result = original(turn, response_model, run_id, sink)
        if len(runtime.turns) == 2:
            engine.request_finish_trace(turn.session_id, expected_cycle=1)
        return result

    monkeypatch.setattr(runtime, "run_structured_observed", finish_on_last_result)
    result = engine.start(tmp_path, "查订单来源")
    session = engine.get_session(result.session_id)
    assert result.task_state.value == "completed" and session.can_remediate
    assert result.trace.root_cause and not session.trace_closed_by_user
    assert "## 直接原因" in result.message and "## 上游根因" in result.message
    assert not engine._stop_requested(session.id)
    assert not engine.sessions.trace_finish_requested(session.id, 1)


def test_changed_evidence_during_active_finish_can_resume(tmp_path):
    engine, runtime = make_engine(tmp_path, [
        decision("direct"),
        IncidentDecision(status="needs_input", question="异常发生在哪个班次？",
                         message="需确认发生时间。"),
    ])

    def request_with_changed_file(event):
        if event.trace_cycle:
            engine.request_finish_trace(event.task_id, expected_cycle=event.trace_cycle)
            (tmp_path / "handler.py").write_text("changed", encoding="utf-8")

    result = engine.start(tmp_path, "查订单来源", progress_sink=request_with_changed_file)
    assert result.task_state.value == "paused" and not result.can_finish_trace
    assert not engine._stop_requested(result.session_id)
    assert not engine.sessions.trace_finish_requested(result.session_id, 1)
    resumed = engine.resume(result.session_id)
    assert resumed.task_state.value == "waiting_input" and len(runtime.turns) == 2


def test_repeated_query_names_require_the_matching_execution_for_row_evidence(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="查订单", trace_contract_version=2)
    for _ in range(2):
        session.events.append(AgentEvent(
            type=EventType.DATABASE_QUERIES_EXECUTED, message="已执行",
            data={"query_stage": "business_data", "queries": [
                {"name": "order", "datasource_id": "mes", "returned_rows": 1},
            ]},
        ))
    query = WorkflowEvidence(kind="query", reference="order")
    problem = IncidentDecision(
        entry=entry("data", data_source="mes", data_object="ORDERS", evidence=[query]),
        status="needs_input", message="已核对订单", question="由哪个上游产生？",
        trace=IncidentTrace(cause_status="needs_upstream", direct_basis="database_state",
                            direct_cause="读取到受限状态", evidence=[query],
                            next_step="核对写入方"),
    )
    assert not record_trace(session, problem, "turn")
    first_id = session.events[0].id
    problem.trace.evidence[0].event_id = first_id
    assert record_trace(session, problem, "turn")
    assert session.trace.evidence[0].event_id == first_id
    problem.trace.evidence[0].event_id = "a-different-task"
    assert not record_trace(session, problem, "turn")


def test_corrected_entry_revokes_old_cause_and_finish_action(tmp_path):
    denied = IncidentDecision(
        status="needs_input", message="先前定位的接口已排除。", question="现场执行的上一步是什么？",
        entry=entry("api", state="excluded", conflicts=["用户澄清该订单来自导入任务"]),
    )
    engine, _ = make_engine(tmp_path, [decision("question"), denied])
    first = engine.start(tmp_path, "查订单来源")
    assert first.can_finish_trace
    events = []
    updated = engine.send(
        first.session_id, "不是这个接口，实际走的是导入任务", progress_sink=events.append,
    )
    assert updated.trace is None and not updated.can_finish_trace
    assert any(event.trace_invalidated for event in events)
    with pytest.raises(ValueError):
        engine.finish_trace(first.session_id)


@pytest.mark.parametrize("source,stage,accepted", [
    ("orders-prod", "business_data", True),
    ("orders-test", "business_data", False),
    ("orders-prod", "page_lookup", False),
])
def test_data_cause_is_bound_to_business_query_in_the_incident_environment(
    tmp_path, source, stage, accepted,
):
    session = IncidentSession(workspace=str(tmp_path), problem="订单缺少明细")
    for name, datasource, query_stage in [
        ("check_details", source, stage), ("import_audit", "orders-prod", "business_data"),
    ]:
        session.events.append(AgentEvent(
            type=EventType.DATABASE_QUERIES_EXECUTED, message="完成查询",
            data={"query_stage": query_stage, "queries": [
                {"query_name": name, "status": "succeeded", "datasource_id": datasource},
            ]},
        ))
    problem = decision("root")
    problem.trace.direct_basis = "database_state"
    problem.trace.evidence = [WorkflowEvidence(kind="query", reference="check_details")]
    problem.trace.root_evidence = [WorkflowEvidence(kind="query", reference="import_audit")]
    problem.entry = entry("data", data_source="orders-prod", data_object="ORDERS",
                          evidence=problem.trace.evidence, source_paths=[])
    assert record_trace(session, problem, "inspect") is accepted
    if accepted:
        record_assessment(session, problem, None, "inspect", None, root_already_bound=True)
        assert problem.assessment.result.value == "cause_confirmed"
        assert problem.assessment.evidence == session.trace.evidence + session.trace.root_evidence
    else:
        assert session.trace is None


def test_solution_ready_query_gets_one_delivery_recheck(tmp_path):
    query = decision("query")
    query.recommended_actions = ["更换 tray 盘包装。"]
    engine, runtime = make_engine(tmp_path, [
        decision("question"),
        query,
        decision("root"),
    ])

    opened = engine.start(tmp_path, "查订单来源")
    result = engine.send(opened.session_id, "继续")

    assert result.task_state.value == "completed"
    assert engine.database.queries == []
    assert "Return the conclusion" in runtime.turns[2].user_message
    saved = engine.get_session(opened.session_id)
    assert any(
        event.type == EventType.POLICY_REPAIR_REQUESTED
        and event.data.get("policy") == "solution_first"
        for event in saved.events
    )
