"""跨区只读扩展与绑定即授权；只打开被线索指向的单个项目。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
from autocoding_agent.core.models import AgentUsage
from autocoding_agent.database_models import DataQuery, QueryResult, QuerySource
from autocoding_agent.datasource_models import (
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.incident.engine import IncidentEngine
from autocoding_agent.incident.models import (
    IncidentDecision,
    IncidentQueryStage,
    IncidentStatus,
)
from autocoding_agent.ports.structured_runtime import StructuredRuntimeResult
from autocoding_agent.services.database.task_access import TaskDatabaseAccess


class ScriptedRuntime:
    def __init__(self, decisions):
        self.decisions = iter(decisions)
        self.turns = []

    def run_structured(self, turn, response_model):
        self.turns.append(turn)
        return StructuredRuntimeResult(
            output=next(self.decisions),
            runtime_session_id=turn.session_id,
            usage=AgentUsage(),
        )


def project_binding(project_id, source_id):
    source = DataSourceDefinition(
        datasource_id=source_id, name=project_id, environment="prod",
    )
    return TaskDataSources(
        project=project_id,
        binding=ProjectDataSources(source_ids=[source_id], business_default=source_id),
        sources={source_id: source}, fingerprints={source_id: "same"},
    )


def make_access(tmp_path, calls):
    one = project_binding("ace-one", "ds-one")
    two = project_binding("ace-two", "ds-two")

    class Service:
        settings = SimpleNamespace(data_dir=tmp_path / "state")

        def snapshot(self, project_id):
            return {"ace-one": one, "ace-two": two}.get(project_id)

        def execute(self, snapshot, query, stage, *, stop_requested=None):
            calls.append((snapshot.project, query.project_id, query.datasource_id))
            source = snapshot.sources[query.datasource_id]
            return QueryResult(
                query_name=query.name,
                source=QuerySource.model_validate(source.model_dump()),
                columns=["n"], rows=[{"n": 1}], returned_rows=1,
            )

    return TaskDatabaseAccess(Service(), None, None)


def roots(tmp_path):
    first = tmp_path / "one"
    second = tmp_path / "two"
    other = tmp_path / "other"
    for root in (first, second, other):
        (root / "src").mkdir(parents=True)
        (root / "src" / "Order.cs").write_text("class Order {}", encoding="utf-8")
    return first, second, other


def start_engine(tmp_path, runtime, calls, *, allowed):
    first, second, other = roots(tmp_path)
    access = make_access(tmp_path, calls)
    engine = IncidentEngine(
        runtime, JsonIncidentStore(tmp_path / "tasks"), None,
        database_access=access,
        project_registry={
            "ace-one": str(first), "ace-two": str(second), "ace-other": str(other),
        },
    )
    engine.start(
        first, f"请检查 {second / 'src' / 'Order.cs'} 的数据不一致",
        project="ace-one", area_id="ace-area-vehicle",
        candidate_project_ids=["ace-one"], authorized_roots=[str(first)],
        project_roots={"ace-one": str(first)},
        allowed_project_ids=allowed,
    )
    return engine, first, second, other


def test_cross_area_path_expands_only_the_matched_project(tmp_path):
    calls = []
    runtime = ScriptedRuntime([
        IncidentDecision(status=IncidentStatus.NEEDS_INPUT, message="请确认", question="标题？"),
    ])

    engine, first, second, other = start_engine(
        tmp_path, runtime, calls, allowed=["ace-one", "ace-two"],
    )

    session = engine.list_sessions()[0]
    assert session.expanded_project_ids == ["ace-two"]
    assert str(second.resolve()) in session.authorized_roots
    assert str(other.resolve()) not in session.authorized_roots
    assert session.project_roots["ace-two"] == str(second.resolve())
    event_types = {event.type.value for event in session.events}
    assert {"project_scope_expanded", "cross_area_read"} <= event_types


def test_cross_area_path_requires_caller_permission(tmp_path):
    calls = []
    runtime = ScriptedRuntime([])

    with pytest.raises(ValueError, match="不一致"):
        start_engine(tmp_path, runtime, calls, allowed=["ace-one"])
    assert calls == []


def test_cross_area_bound_query_runs_without_confirmation(tmp_path):
    from autocoding_agent.core.state_machine.machine import AgentStateMachine
    from autocoding_agent.incident.models import IncidentSession
    from autocoding_agent.model.task.state import (
        AgentCommand,
        AgentCommandType,
        TaskState,
    )
    from autocoding_agent.services.incident.queries import IncidentQueries

    first, second, _ = roots(tmp_path)
    session = IncidentSession(
        workspace=str(first), problem="包装报错", project="ace-one",
        expanded_project_ids=["ace-two"],
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
        task_state=TaskState.INSPECTING,
    )
    calls = []

    class Access:
        def available(self, _session):
            return True

        def execute(self, _session, query, stage=None, *, stop_requested=None):
            calls.append(query.name)
            return QueryResult(
                query_name=query.name, columns=["n"], rows=[{"n": 1}], returned_rows=1,
            )

    queries = IncidentQueries(
        database_access=Access(),
        sessions=SimpleNamespace(save=lambda _session: None),
        state_machine=AgentStateMachine(),
        stop_requested=lambda _: False, max_page_query_rounds=2,
        max_business_query_rounds=2, max_query_repair_rounds=1,
    )
    query = DataQuery(
        name="mes_state", purpose="核对 MES 记录", project_id="ace-two",
        datasource_id="ds-two", sql="SELECT 1",
    )
    decision = IncidentDecision(
        status=IncidentStatus.QUERY_REQUIRED, message="读取 MES 数据",
        query_stage=IncidentQueryStage.BUSINESS_DATA, queries=[query],
    )
    command = AgentCommand(
        task_id=session.id, type=AgentCommandType.SUBMIT_USER_INPUT,
        expected_version=session.version,
    )

    _, _ = queries.run(session, decision, command, None)

    assert calls == ["mes_state"]
    assert session.pending_cross_area is None


def test_query_rejects_project_without_frozen_binding(tmp_path):
    first, _, _ = roots(tmp_path)
    calls = []
    access = make_access(tmp_path, calls)
    session = SimpleNamespace(
        workspace=str(first), project="ace-one", candidate_project_ids=["ace-one"],
        project_roots={"ace-one": str(first)}, area_id="ace-area-vehicle",
        database_binding=None, project_bindings={}, query_defaults={},
    )
    access.bind(session)

    query = DataQuery(
        name="mes_state", purpose="核对 MES 记录", project_id="ace-two",
        datasource_id="ds-two", sql="SELECT 1",
    )
    with pytest.raises(ValueError, match="未绑定"):
        access.execute(session, query, "business_data")
    assert calls == []


def test_cross_area_path_prefix_does_not_match_sibling_project(tmp_path):
    """me 与 me2 两个平级目录，用户只给出 me2 下路径时不得误扩 me。"""
    me = tmp_path / "me"
    me2 = tmp_path / "me2"
    for root in (me, me2):
        (root / "src").mkdir(parents=True)
        (root / "src" / "Order.cs").write_text("class Order {}", encoding="utf-8")

    calls = []
    runtime = ScriptedRuntime([
        IncidentDecision(status=IncidentStatus.NEEDS_INPUT, message="请确认", question="标题？"),
    ])
    access = make_access(tmp_path, calls)
    engine = IncidentEngine(
        runtime, JsonIncidentStore(tmp_path / "tasks"), None,
        database_access=access,
        project_registry={"ace-me": str(me), "ace-me2": str(me2)},
    )
    engine.start(
        me, f"请检查 {me2 / 'src' / 'Order.cs'} 的报错",
        project="ace-me", area_id="ace-area-vehicle",
        candidate_project_ids=["ace-me"], authorized_roots=[str(me)],
        project_roots={"ace-me": str(me)},
        allowed_project_ids=["ace-me", "ace-me2"],
    )

    session = engine.list_sessions()[0]
    assert session.expanded_project_ids == ["ace-me2"]
    assert str(me2.resolve()) in session.authorized_roots
