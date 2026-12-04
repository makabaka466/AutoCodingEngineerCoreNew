"""真实 SQLite 收尾路径：用巡检读写错键的样本检查解读时机、零行、失败和幂等。"""

import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from test_incident_tracing import decision, make_engine

from autocoding_agent.adapters.execution_scheduler import QueuedTaskStopped
from autocoding_agent.model.database.datasource import (
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.model.database.query import QueryEvidenceSnapshot, QuerySource
from autocoding_agent.model.incident.trace import ClosingQueryReview
from autocoding_agent.model.investigation.assessment import WorkflowEvidence
from autocoding_agent.model.runtime.turn import AgentUsage
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.ports.structured_runtime import StructuredRuntimeResult
from autocoding_agent.services.incident.closing_review import pending_closing_queries
from autocoding_agent.services.incident.tracing import direct_solution


@pytest.mark.parametrize("case", [
    "both", "zero", "failed", "invalid_ref", "conflict", "assessed", "stale_trace", "stopped",
    "queued_stop", "changed_file", "audit_only",
])
def test_manual_close_assesses_new_rows_once_without_tools(tmp_path, case):
    original = decision("question", cause="保存页按短键读取，无法匹配采集页写入的长键。")
    original.trace.next_step = "目标表未查询验证。"
    engine, runtime = make_engine(tmp_path, [original])
    opened = engine.start(tmp_path, "为何巡检页未带出本次采集数据？")
    session = engine.get_session(opened.session_id)
    for name, value, count in [
        ("latest", "【1】金手指", 20), ("older", "【1】", 0 if case == "zero" else 8),
    ]:
        event = AgentEvent(type=EventType.DATABASE_QUERIES_EXECUTED, actor="host", message="查询",
                           data={"cycle_number": 1, "query_stage": "business_data", "queries": [
                               {"name": name, "sql_fingerprint": name, "returned_rows": count},
                           ]})
        session.events.append(event)
        session.query_evidence.append(QueryEvidenceSnapshot(
            event_id=event.id, query_name=name, sql_fingerprint=name, cycle_number=1,
            columns=["ITEM"], rows=[{"ITEM": value}] * count, returned_rows=count,
            truncated=False, sample_truncated=False,
        ))
        if case == "assessed":
            session.trace.evidence.append(WorkflowEvidence(
                kind="query", reference=name, event_id=event.id, verified=True,
            ))
    if case == "assessed":
        session.trace.next_step = "尚未锁定界面实际读取的旧行。"
    if case == "audit_only":
        session.query_evidence.clear()
    if case in {"assessed", "stale_trace"}:
        session.events.append(AgentEvent(
            type=EventType.DECISION_RECORDED, actor="host", message="已采纳",
            data={"trace": session.trace.model_dump()},
        ))
    engine.sessions.save(session)
    closing_turns = []

    def review(turn, response_model, run_id, sink):
        assert response_model is ClosingQueryReview and turn.tools == turn.allowed_tools == []
        assert turn.runtime_session_id is None and turn.history == []
        packet = json.loads(turn.user_message)["results"]
        assert [record["count"] for record in packet] == [20, 0 if case == "zero" else 8]
        closing_turns.append(turn)
        if case == "stopped":
            engine.request_stop(session.id)
        if case == "changed_file":
            (tmp_path / "handler.py").write_text("changed_during_review()", encoding="utf-8")
        if case == "failed":
            raise RuntimeError("offline model unavailable")
        finding = "本次未查到短键旧行。" if case == "zero" else "新行是长键，旧行是短键。"
        result = ClosingQueryReview(
            relation="contradicts_direct_cause" if case == "conflict" else "inconclusive",
            finding=finding, query_numbers=[9] if case == "invalid_ref" else [1, 2],
            remaining="无法仅凭样本确定界面实际读取的行。",
        )
        return StructuredRuntimeResult(output=result, runtime_session_id=turn.session_id,
                                       usage=AgentUsage())

    runtime.run_structured_observed = review
    if case == "queued_stop":
        scheduler = Mock()
        scheduler.reserve.return_value = nullcontext()

        def stop_in_queue(*args, stop_requested, **kwargs):
            engine.request_stop(session.id)
            assert stop_requested()
            raise QueuedTaskStopped()

        scheduler.acquire.side_effect = stop_in_queue
        engine.scheduler = scheduler
    closed = engine.finish_trace(session.id, command_id="finish")
    assert engine.finish_trace(session.id, command_id="finish") == closed
    assert len(closing_turns) == (0 if case in {"assessed", "queued_stop", "audit_only"} else 1)
    assert not engine.database.queries
    if case in {"stopped", "queued_stop"}:
        assert closed.task_state.value == "paused" and closed.can_finish_trace
        return
    assert "目标表未查询验证" not in closed.message
    if case in {"conflict", "changed_file"}:
        assert closed.task_state.value == "paused" and closed.trace is None
        assert not engine.get_session(session.id).can_remediate
        if case == "conflict":
            assert "原结论已撤回" in closed.message
            assert "无法仅凭样本确定界面实际读取的行" in closed.message
            assert "只读查询记录" in closed.message
        return
    assert closed.trace.direct_cause == original.trace.direct_cause and not closed.trace.root_cause
    if case == "assessed":
        assert session.trace.next_step in closed.message
    else:
        assert "latest（返回 20 行）" in closed.message
        if case in {"failed", "invalid_ref", "audit_only"}:
            assert "尚未完成解读" in closed.message and "样本解读" not in closed.message
        else:
            assert ("未查到短键旧行" if case == "zero" else "旧行是短键") in closed.message
            assert len([r for r in closed.assessment.evidence if r.kind == "query"]) == 2
            assert not any(r.kind == "query" for r in closed.trace.evidence)


@pytest.mark.parametrize("source_policy", ["entry", "default", "ambiguous"])
def test_same_event_name_in_two_environments_keeps_both_audits(tmp_path, source_policy):
    engine, runtime = make_engine(tmp_path, [decision("question")])
    opened = engine.start(tmp_path, "生产订单为什么被拒绝？")
    session = engine.get_session(opened.session_id)
    sources = {key: DataSourceDefinition(datasource_id=key, name="MES", environment=environment)
               for key, environment in [("ds-prod", "生产"), ("ds-test", "测试")]}
    session.database_binding = TaskDataSources(
        project=session.project or "mes", sources=sources,
        binding=ProjectDataSources(source_ids=list(sources), business_default={
            "default": "ds-prod", "entry": "ds-test", "ambiguous": None,
        }[source_policy]),
    )
    if source_policy == "entry":
        session.trace_entry.data_source = "ds-prod"
    event = AgentEvent(type=EventType.DATABASE_QUERIES_EXECUTED, message="两个环境均执行成功",
                       data={"query_stage": "business_data", "queries": []})
    session.events.append(event)
    for source_id, definition in sources.items():
        source = QuerySource.model_validate(definition.model_dump())
        event.data["queries"].append({"name": "order", "source": source.model_dump(),
                                      "sql_fingerprint": "fp", "returned_rows": 1})
        session.query_evidence.append(QueryEvidenceSnapshot(
            event_id=event.id, cycle_number=1, query_name="order", sql_fingerprint="fp",
            source=source, datasource_id=source_id, columns=["state"],
            rows=[{"state": source_id}], returned_rows=1, truncated=False, sample_truncated=False,
        ))
    # 模拟历史版本曾接受只有查询名和事件号的引用；不能把两个环境都标记为已解读。
    old_report = direct_solution(session)
    old_report.trace.evidence.append(WorkflowEvidence(kind="query", reference="order",
                                                       event_id=event.id, verified=True))
    pending = pending_closing_queries(session, old_report)
    assert {r["datasource_id"] for r in pending} == set(sources)
    expected_sources = set() if source_policy == "ambiguous" else {"ds-prod"}
    assert {r["datasource_id"] for r in pending if r["sample"]} == expected_sources
    engine.sessions.save(session)
    calls = []

    def review(turn, response_model, run_id, sink):
        packet = json.loads(turn.user_message)["results"]
        calls.append(packet)
        assert packet[0]["source"]["datasource_id"] == "ds-prod"
        assert len(packet) == 1 and packet[0]["rows"] == [{"state": "ds-prod"}]
        return StructuredRuntimeResult(output=ClosingQueryReview(
            relation="inconclusive", finding="生产查询返回了一条记录。", query_numbers=[1],
            remaining="上游原因未知。",
        ), runtime_session_id=turn.session_id, usage=AgentUsage())

    runtime.run_structured_observed = review
    closed = engine.finish_trace(session.id, command_id="finish")
    assert closed.task_state.value == "completed" and not closed.trace.root_cause
    assert len(calls) == len(expected_sources)
    assert "测试〕 / order（返回 1 行，仅执行记录）" in closed.message
    if not expected_sources:
        assert "生产〕 / order（返回 1 行，仅执行记录）" in closed.message
    else:
        assert "生产查询返回了一条记录" in closed.message
