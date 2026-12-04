"""摘要展示结论引用，详情按真实执行事件展示当前周期的脱敏查询样本。"""

import pytest

from autocoding_agent.model.database.query import QueryEvidenceSnapshot, QuerySource
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.investigation.assessment import WorkflowAssessment, WorkflowEvidence
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.services.incident.query_report import format_query_evidence
from autocoding_agent.services.incident.report import (
    format_incident_summary,
    incident_query_evidence,
)


def report_session(workspace):
    source = QuerySource(datasource_id="mes", name="MES", environment="测试")
    rows = [
        {
            "ID": f"order-{i}",
            "工序": "A|B\nC" if i == 4 else "<待录入>",
            "数量": None,
            "说明": "",
            "附注": "仅在诊断详情显示",
        }
        for i in range(1, 5)
    ]
    del rows[0]["数量"]  # 截限的字段不能假装成数据库 NULL。
    audit = {
        "name": "check_order",
        "source": source.model_dump(),
        "returned_rows": len(rows),
        "sql_fingerprint": "fp",
        "truncated": False,
    }
    ev = AgentEvent(
        type=EventType.DATABASE_QUERIES_EXECUTED,
        message="只读查询",
        data={"cycle_number": 1, "query_stage": "business_data", "queries": [audit]},
    )
    session = IncidentSession(
        workspace=str(workspace),
        problem="查询订单",
        status="completed",
        events=[ev],
        last_decision=IncidentDecision(
            status="completed",
            message="订单条件判定失败。",
            diagnosis="订单状态触发拒绝分支。",
            assessment=WorkflowAssessment(
                phase="diagnosing_cause",
                reason="已核对业务查询。",
                evidence=[
                    WorkflowEvidence(
                        kind="query", reference="check_order", verified=True, event_id=ev.id
                    ),
                ],
            ),
        ),
        query_evidence=[
            QueryEvidenceSnapshot(
                event_id=ev.id,
                cycle_number=1,
                query_name="check_order",
                source=source,
                datasource_id="mes",
                sql_fingerprint="fp",
                returned_rows=len(rows),
                columns=list(rows[-1]),
                rows=rows,
                truncated=False,
                sample_truncated=True,
            )
        ],
    )
    return session


def test_presentation_snapshot_has_compact_and_expanded_views(tmp_path):
    session = report_session(tmp_path)
    records = incident_query_evidence(session)
    compact = format_query_evidence(records, expanded=False)
    full = format_query_evidence(records, expanded=True)
    assert "订单条件判定失败" in format_incident_summary(session.last_decision, session=session)
    assert "order-1" not in format_incident_summary(session.last_decision, session=session)
    assert "order-1" in compact and "order-4" in compact and "order-3" not in compact
    assert "order-3" in full and "仅在诊断详情显示" in full
    assert "NULL" in full and "（空字符串）" in full and "（未留存）" in full
    assert "A&#124;B ↵ C" in full and "样本已截限" in full


@pytest.mark.parametrize(
    "invalid",
    [
        "other_cycle",
        "other_event",
        "unverified",
        "menu",
        "failed",
        "duplicate_name",
        "same_name_different_sources",
        "partial_diagnosis",
    ],
)
def test_unverified_citations_do_not_mark_other_executions_as_cited(tmp_path, invalid):
    session = report_session(tmp_path)
    ev = session.events[0]
    if invalid == "other_cycle":
        ev.data["cycle_number"] += 1
    elif invalid == "other_event":
        session.last_decision.assessment.evidence[0].event_id = "unknown"
    elif invalid == "unverified":
        session.last_decision.assessment.evidence[0].verified = False
    elif invalid == "menu":
        ev.data["query_stage"] = "page_lookup"
    elif invalid == "failed":
        ev.data["queries"][0]["status"] = "failed"
    elif invalid == "duplicate_name":
        ev.data["queries"] *= 2
    elif invalid == "same_name_different_sources":
        other = ev.model_copy(deep=True, update={"id": "other"})
        other.data["queries"][0]["source"]["datasource_id"] = "finance"
        session.events.append(other)
    else:
        session.status = "needs_input"
    records = incident_query_evidence(session)
    if invalid in {"other_event", "unverified", "partial_diagnosis", "same_name_different_sources"}:
        assert len(records) == (2 if invalid == "same_name_different_sources" else 1)
        assert all(record["cited"] is False for record in records)
        assert not format_query_evidence(records, expanded=False)
    else:
        assert records == []


def test_source_and_fingerprint_are_required_before_showing_saved_values(tmp_path):
    session = report_session(tmp_path)
    sample = session.query_evidence[0]
    sample.source.environment = "生产"
    assert incident_query_evidence(session)[0]["sample"] is None
    sample.source.environment = "测试"
    sample.sql_fingerprint = "another"
    assert incident_query_evidence(session)[0]["sample"] is None
    session.query_evidence.clear()
    history = format_query_evidence(incident_query_evidence(session), expanded=True)
    assert "未留存" in history and "返回 0 行" not in history


def test_local_query_proves_zero_rows_without_database_filename(tmp_path):
    session = report_session(tmp_path)
    audit = session.events[0].data["queries"][0]
    audit.update(source=None, returned_rows=0)
    sample = session.query_evidence[0]
    sample.source, sample.datasource_id = None, None
    sample.rows, sample.returned_rows = [], 0
    records = incident_query_evidence(session)
    assert records[0]["sample"]["rows"] == []
    report = format_query_evidence(records, expanded=False)
    assert "本次查询返回 0 行" in report and "任务配置的数据源" in report
    assert "未留存" not in report and str(tmp_path) not in report


@pytest.mark.parametrize("closed_by_user", [True, False])
def test_completed_diagnosis_keeps_executed_business_queries(tmp_path, closed_by_user):
    session = report_session(tmp_path)
    session.trace_closed_by_user = closed_by_user
    session.last_decision.assessment.evidence = []

    records = incident_query_evidence(session)

    assert [record["query_name"] for record in records] == ["check_order"]
    assert not format_query_evidence(records, expanded=False)
    details = format_query_evidence(records, expanded=True)
    assert "仅执行" in details and "返回 4 行" in details


@pytest.mark.parametrize("same_event", [True, False])
def test_cross_source_names_keep_separate_samples_and_archives(tmp_path, same_event):
    from autocoding_agent.model.conversation.message import ChatMessage, MessageRole
    from autocoding_agent.model.database.datasource import (
        DataSourceDefinition,
        ProjectDataSources,
        TaskDataSources,
    )
    from autocoding_agent.services.incident.completion import record_outcome

    session = report_session(tmp_path)
    first = session.events[0]
    other = first.model_copy(deep=True, update={"id": "other"})
    second = first if same_event else other
    if same_event:
        first.data["queries"].append(other.data["queries"][0])
    else:
        session.events.append(other)
    samples = session.query_evidence
    samples.append(samples[0].model_copy(deep=True, update={"event_id": second.id}))
    sources = {}
    for env, event, sample in zip(("test", "prod"), (first, second), samples, strict=True):
        source = QuerySource(datasource_id=f"ds-{env}", name="MES", environment=env,
                             database_type="sqlserver")
        sources[source.datasource_id] = DataSourceDefinition(**source.model_dump())
        sample.source, sample.datasource_id = source, source.datasource_id
        sample.rows[0]["ID"] = env
        query = event.data["queries"][0 if env == "test" else -1]
        query["source"] = source.model_dump()
    session.database_binding = TaskDataSources(project="one", sources=sources,
        binding=ProjectDataSources(source_ids=list(sources)))
    session.project = "one"
    session.messages.append(ChatMessage(role=MessageRole.ASSISTANT, content="诊断完成"))
    record_outcome(session, session.last_decision, None, "offline", "cmd", None)
    records = incident_query_evidence(session)
    assert [r["sample"]["rows"][0]["ID"] for r in records] == ["test", "prod"]
    assert all(r["cited"] is False for r in records)
    archived = session.events[-1]
    session.cycle_number += 1
    archived_records = incident_query_evidence(session, completed_event=archived)
    assert archived_records == records
    session.database_binding.binding.source_ids.remove("ds-prod")
    assert incident_query_evidence(session, completed_event=archived) == records[:1]
