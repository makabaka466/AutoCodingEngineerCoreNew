"""用两条真实主流程配合本地假库检查查询后的上下文重建。"""

import json
from pathlib import Path

import pytest
from test_agent_flows import ScriptedRuntime, _settings
from test_incident_flow import FakeDatabase, ScriptedStructuredRuntime, _page
from test_session_brief import _payload, _sample, _session, _trace

from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
from autocoding_agent.application import build_application
from autocoding_agent.incident.engine import IncidentEngine
from autocoding_agent.model.database.query import DataQuery, QueryResult
from autocoding_agent.model.development.decision import AgentDecision
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.investigation.assessment import TaskObservation, WorkflowAssessment
from autocoding_agent.model.investigation.image import ImageEvidence
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.progress import ProgressPhase
from autocoding_agent.services.incident.session_brief import build_brief_payload


class _Database(FakeDatabase):
    def execute(self, query: DataQuery) -> QueryResult:
        self.queries.append(query)
        if query.name == "broken":
            raise RuntimeError("ORA-00904 invalid identifier")
        return QueryResult(
            query_name=query.name, columns=["status"],
            rows=[{"status": f"value-{query.name}"}], returned_rows=1,
        )


def _query(name):
    return DataQuery(name=name, purpose="核实状态", sql="SELECT status FROM orders")


def _request(*names):
    return IncidentDecision(
        status="query_required", message="查订单", query_stage="business_data",
        page=_page(), queries=[_query(name) for name in names],
        assessment=WorkflowAssessment(
            phase=ProgressPhase.DIAGNOSING_CAUSE, reason="需核对入库记录",
            confirmed=["定位到订单详情页"], missing=["仍需确认是否已出库"],
        ),
    )


def _conclusion():
    return IncidentDecision(
        status="completed", message="已调查", page=_page(), diagnosis="缺少现场记录。",
    )


@pytest.mark.parametrize("repair_limit", [0, 1])
def test_partial_query_returns_all_successes_once_and_keeps_findings(tmp_path, repair_limit):
    runtime = ScriptedStructuredRuntime([_request("a", "b", "broken", "c"), _conclusion()])
    database = _Database()
    engine = IncidentEngine(
        runtime, JsonIncidentStore(tmp_path / "state"), database,
        max_query_repair_rounds=repair_limit,
    )
    result = engine.start(tmp_path, "查订单", "/orders/42")
    assert [query.name for query in database.queries] == ["a", "b", "broken"]
    message = runtime.turns[1].user_message
    payload = _payload(message)
    assert payload["prior_samples"] == []
    assert "定位到订单详情页" in payload["previous_findings"]
    assert "仍需确认是否已出库" in payload["open_issues"]
    assert "ORA-00904" in message and "broken" in message
    assert message.count("value-a") == message.count("value-b") == 1
    rows = json.loads(message.rsplit("\n\n", 1)[1])
    event = next(e for e in result.events if e.type == EventType.DATABASE_QUERIES_EXECUTED)
    assert [item["query_name"] for item in rows] == ["a", "b"]
    assert all(item["event_id"] == event.id for item in rows)


@pytest.mark.parametrize("budget", [False, True])
def test_no_new_rows_does_not_drop_previous_batch(tmp_path, budget):
    runtime = ScriptedStructuredRuntime([
        _request("a", "b"), _request("broken"), _conclusion(),
    ])
    engine = IncidentEngine(
        runtime, JsonIncidentStore(tmp_path / "state"), _Database(),
        max_business_query_rounds=1 if budget else 2,
    )
    engine.start(tmp_path, "查订单", "/orders/42")
    first = runtime.turns[1].user_message
    second = runtime.turns[2].user_message
    assert _payload(first)["prior_samples"] == []
    assert first.count("value-a") == first.count("value-b") == 1
    assert ("query budget" if budget else "ORA-00904") in second
    assert {q["query_name"] for q in _payload(second)["prior_samples"]} == {"a", "b"}


def test_reloaded_incident_reuses_only_audited_samples_without_replaying_sql(tmp_path):
    runtime = ScriptedStructuredRuntime([_request("a"), _request("b"), _conclusion()])
    database = _Database()
    store = JsonIncidentStore(tmp_path / "state")
    engine = IncidentEngine(runtime, store, database, max_business_query_rounds=1)
    paused = engine.start(tmp_path, "查订单", "/orders/42")
    session = store.load(paused.session_id)
    session.query_evidence.append(_sample("unbound"))
    store.save(session)

    fresh_runtime = ScriptedStructuredRuntime([_conclusion()])
    IncidentEngine(fresh_runtime, store, database).resume(paused.session_id)
    message = fresh_runtime.turns[0].user_message
    assert [query.name for query in database.queries] == ["a"]
    assert "value-a" in message and "unbound" not in message
    assert session.query_evidence[0].event_id in message


def test_development_returns_success_without_persisting_rows_or_wrong_dialect(tmp_path):
    runtime = ScriptedRuntime(
        AgentDecision(
            status="query_required", message="核对状态", queries=[_query("a"), _query("broken")],
        ),
        AgentDecision(status="completed", message="仅确认第一条查询"),
    )
    app = build_application(_settings(tmp_path / "state"), runtime=runtime, database=_Database())
    repo = tmp_path / "repo"
    repo.mkdir()
    result = app.start(repo, "查订单")
    message = runtime.turns[1].user_message
    assert "TOP must precede" not in message and "ORA-00904" in message
    row, = json.loads(message.rsplit("\n\n", 1)[1])
    assert row["rows"] == [{"status": "value-a"}]
    assert "value-a" not in app.get_session(result.session_id).model_dump_json()


def test_query_identity_survives_shared_names_and_repeated_execution(tmp_path):
    session = _session(tmp_path)
    session.trace = _trace(query="same")
    for evidence in (session.trace.evidence[-1], *session.trace.root_evidence):
        evidence.project_id = "A"
        evidence.event_id = "cited"
    for project, source, event in [
        ("A", "old", "cited"), ("A", "new", "previous"), ("B", "old", "other"),
        ("C", "old", "latest"), ("A", "new", "delivered"),
    ]:
        item = _sample("same")
        item.project_id = project
        item.datasource_id = source
        item.event_id = event
        session.query_evidence.append(item)
    payload = build_brief_payload(session, "继续", delivered_event_id="delivered")
    assert [sample["event_id"] for sample in payload["prior_samples"]] == ["cited", "latest"]
    assert payload["trace"]["root_evidence"][0]["project_id"] == "A"


def test_current_batch_only_and_review_keeps_original_observations(tmp_path: Path):
    session = _session(tmp_path)
    session.vision_model = "test"
    session.cycle_number = 2
    for cycle, attachment_id, text, focus in [
        (1, "old", "旧周期图片", ""), (2, "other", "上次补充", ""),
        (2, "new", "原始截图", ""), (2, "new", "复核截图", "右下角"),
    ]:
        event = AgentEvent(
            type=EventType.TOOL_FINISHED, message="成功读取", actor="runtime",
            data={"role": "vision", "tool_name": "Read", "is_error": False,
                  "image_delivered": True, "image_sha256": attachment_id},
        )
        session.events.append(event)
        session.image_evidence.append(ImageEvidence(
            attachment_id=attachment_id, path="private-path", name="shot.png", sha256=attachment_id,
            read_event_id=event.id, cycle_number=cycle, number=1, focus=focus,
            observations=[TaskObservation(source="image", summary=text, reference="图1")],
        ))
    payload = build_brief_payload(session, "继续", image_ids={"new"})
    image, = payload["images"]
    assert image["attachment_id"] == "new" and "path" not in image
    assert [obs["summary"] for obs in image["observations"]] == ["复核截图", "原始截图"]
    assert [item["attachment_id"] for item in build_brief_payload(session, "继续")["images"]] == [
        "new", "other",
    ]
