"""已核实的报错页面转查写入方时，漏填入口只允许有界重交。"""

from pathlib import Path

import pytest
from test_investigation_entry import ObservedEntryRuntime, entry
from test_navigation_integration import configured

from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.incident.flow import IncidentEngine
from autocoding_agent.model.database.query import DataQuery, QueryResult
from autocoding_agent.model.incident.decision import IncidentDecision


@pytest.mark.parametrize("correction", ["same_page", "data_entry", "omit_again", "source", "page"])
def test_confirmed_page_query_must_be_resubmitted_before_running(tmp_path, correction):
    context, _, access = configured(tmp_path)
    (Path(context.workspace) / "handler.py").write_text("check_order()", encoding="utf-8")
    source = context.database_binding.sources["ds-menu"]
    calls = []

    def execute(snapshot, query, stage, **kwargs):
        calls.append(query.name)
        return QueryResult(query_name=query.name, rows=[], columns=["id"],
                           returned_rows=0, source=source)

    access.service.execute = execute
    page = entry("page", label="订单")
    lookup = IncidentDecision(
        status="query_required", query_stage="business_data", entry=page, message="核对目标记录",
        queries=[DataQuery(name="state", purpose="核对记录", datasource_id=source.datasource_id,
                           sql="SELECT id FROM orders WHERE id=:id", parameters={"id": 7})],
    )
    omitted = lookup.model_copy(deep=True)
    omitted.entry = None
    omitted.queries[0].name = "unreviewed"
    corrected = omitted.model_copy(deep=True)
    corrected.queries[0].name = "timeline"
    corrected.entry = page.model_copy(deep=True)
    if correction == "data_entry":
        corrected.entry = entry("data", state="candidate", data_object="orders",
                                data_source=source.datasource_id, evidence=[], source_paths=[])
    elif correction == "omit_again":
        corrected.entry = None
    elif correction == "source":
        corrected.queries[0].datasource_id = "another_environment"
    elif correction == "page":
        corrected.entry.source_paths = ["src/Order1.cs"]
    turns = [lookup, omitted, corrected]
    if correction in {"same_page", "data_entry"}:
        turns.append(IncidentDecision(
            status="needs_input", entry=corrected.entry, message="继续核对写入来源",
            clarification_kind="other", question="是否有对应的操作回执？",
        ))
    runtime = ObservedEntryRuntime(turns)
    engine = IncidentEngine(runtime, SQLiteIncidentStore(tmp_path / "state"), None)
    engine.database_access = access
    result = engine.start(context.workspace, "handler.py 的订单为何失效？", project=context.project)
    saved = engine.get_session(result.session_id)
    assert [event.data["query_review_source"] for event in saved.events
            if "query_review_source" in event.data] == [source.datasource_id]
    assert "漏填 entry" in runtime.turns[2].user_message
    if correction in {"same_page", "data_entry"}:
        assert calls == ["state", "timeline"] and result.task_state.value == "waiting_input"
    else:
        assert calls == ["state"] and not saved.can_remediate
        expected_state = "paused" if correction == "omit_again" else "waiting_input"
        assert result.task_state.value == expected_state
