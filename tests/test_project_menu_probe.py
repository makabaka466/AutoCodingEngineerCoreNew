"""区域页面探测：共享菜单源只读一次，结果按项目规则映射。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
from autocoding_agent.core.models import AgentUsage
from autocoding_agent.database_models import QueryResult, QuerySource
from autocoding_agent.datasource_models import (
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.incident.engine import IncidentEngine
from autocoding_agent.incident.models import IncidentDecision, IncidentStatus
from autocoding_agent.ports.structured_runtime import StructuredRuntimeResult


class OneShotRuntime:
    def __init__(self) -> None:
        self.turns = []

    def run_structured(self, turn, response_model):
        self.turns.append(turn)
        return StructuredRuntimeResult(
            output=IncidentDecision(
                status=IncidentStatus.NEEDS_INPUT,
                message="候选待核对。",
                question="请确认页面标题。",
            ),
            runtime_session_id=turn.session_id,
            usage=AgentUsage(),
        )


def write_navigation(root, project, *, datasource_id="menu_default", directory="src"):
    folder = root / "knowledge" / "navigation" / project
    folder.mkdir(parents=True)
    payload = {
        "catalogs": [{
            "datasource_id": datasource_id,
            "sql": (
                "SELECT id AS menu_id, title AS menu_name, url AS menu_path "
                "FROM menus WHERE language = :lang"
            ),
            "parameters": {"lang": 1},
        }],
        "path_mappings": [{"namespace_prefix": "Client", "relative_directory": directory}],
    }
    fence = chr(96) * 3
    (folder / f"{project}.md").write_text(
        fence + "ace-navigation\n" + json.dumps(payload) + "\n" + fence,
        encoding="utf-8",
    )


def make_access(tmp_path, rows):
    source = DataSourceDefinition(
        datasource_id="ds-menu", name="菜单", environment="test",
    )

    def binding(project):
        return TaskDataSources(
            project=project,
            binding=ProjectDataSources(source_ids=["ds-menu"], menu_default="ds-menu"),
            sources={"ds-menu": source},
            fingerprints={"ds-menu": "same-connection"},
        )

    calls = []

    class Service:
        settings = SimpleNamespace(data_dir=tmp_path / "state")

        def snapshot(self, project):
            return binding(project)

        def execute(self, snapshot, query, stage, *, stop_requested=None):
            calls.append((snapshot.project, query.datasource_id, query.project_id))
            start = query.parameters["ace_catalog_start"]
            end = query.parameters["ace_catalog_end"]
            page = rows[start:end]
            return QueryResult(
                query_name=query.name,
                source=QuerySource.model_validate(source.model_dump()),
                columns=list(page[0]) if page else [],
                rows=page,
                returned_rows=len(page),
            )

    from autocoding_agent.services.database.task_access import TaskDatabaseAccess

    return TaskDatabaseAccess(Service(), None, None, knowledge_root=tmp_path / "knowledge"), calls


def start_engine(tmp_path, rows, *, second_directory="mes/src"):
    first = tmp_path / "repo-one"
    second = tmp_path / "repo-two"
    (first / "src").mkdir(parents=True)
    (second / "mes" / "src").mkdir(parents=True)
    (first / "src" / "Order1.cs").write_text("class Order1 {}", encoding="utf-8")
    (second / "mes" / "src" / "Order1.cs").write_text("class Order1 {}", encoding="utf-8")
    write_navigation(tmp_path, "ace-one", directory="src")
    write_navigation(tmp_path, "ace-two", directory=second_directory)
    access, calls = make_access(tmp_path, rows)
    runtime = OneShotRuntime()
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "tasks"), None)
    engine.database_access = access
    engine.start(
        first, "采集页面无法保存。",
        project="ace-one",
        area_id="ace-area-vehicle",
        candidate_project_ids=["ace-one", "ace-two"],
        preferred_project_ids=["ace-one"],
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )
    return engine, runtime, calls


def row(index=1, path="Client.Order1"):
    return {"menu_id": str(index), "menu_name": f"订单 {index}", "menu_path": path}


def test_shared_menu_source_is_read_once_and_mapped_per_project(tmp_path):
    engine, runtime, calls = start_engine(tmp_path, [row()])

    assert calls == [("ace-one", "ds-menu", "ace-one")]
    prompt = runtime.turns[0].user_message
    assert "project_paths" in prompt
    assert "ace-one" in prompt and "ace-two" in prompt
    assert "src/Order1.cs" in prompt
    assert "mes/src/Order1.cs" in prompt
    session = engine.list_sessions()[0]
    assert session.page_query_rounds == 1
    event = next(item for item in session.events if item.type.value == "project_probe")
    assert event.data["hit_project_ids"] == ["ace-one", "ace-two"]


def test_empty_catalog_records_probed_projects_without_guessing(tmp_path):
    engine, runtime, calls = start_engine(tmp_path, [])

    assert calls == [("ace-one", "ds-menu", "ace-one")]
    prompt = runtime.turns[0].user_message
    assert "without a matching page candidate" in prompt
    assert "ace-one" in prompt and "ace-two" in prompt
    session = engine.list_sessions()[0]
    event = next(item for item in session.events if item.type.value == "project_probe")
    assert event.data["hit_project_ids"] == []




def test_probe_continues_after_irrelevant_menu_source(tmp_path):
    """首个项目的菜单非空但源码不存在时，仍要探测后续项目。"""
    from autocoding_agent.datasource_models import (
        DataSourceDefinition,
        ProjectDataSources,
        TaskDataSources,
    )
    from autocoding_agent.services.database.task_access import TaskDatabaseAccess

    first = tmp_path / "repo-one"
    second = tmp_path / "repo-two"
    (first / "src").mkdir(parents=True)
    (second / "mes" / "src").mkdir(parents=True)
    (first / "src" / "Order1.cs").write_text("class Order1 {}", encoding="utf-8")
    (second / "mes" / "src" / "Order1.cs").write_text("class Order1 {}", encoding="utf-8")
    write_navigation(tmp_path, "ace-one", datasource_id="ds-a", directory="src")
    write_navigation(tmp_path, "ace-two", datasource_id="ds-b", directory="mes/src")
    sources = {
        "ds-a": DataSourceDefinition(datasource_id="ds-a", name="A", environment="test"),
        "ds-b": DataSourceDefinition(datasource_id="ds-b", name="B", environment="test"),
    }
    rows_by_source = {
        "ds-a": [{"menu_id": "1", "menu_name": "无关页面", "menu_path": "Other.Nope"}],
        "ds-b": [row()],
    }
    calls = []

    def project_binding(project, source_id):
        return TaskDataSources(
            project=project,
            binding=ProjectDataSources(source_ids=[source_id], menu_default=source_id),
            sources={source_id: sources[source_id]},
            fingerprints={source_id: f"same-{source_id}"},
        )

    class Service:
        settings = SimpleNamespace(data_dir=tmp_path / "state")

        def snapshot(self, project):
            return project_binding(
                project, "ds-a" if project == "ace-one" else "ds-b",
            )

        def execute(self, snapshot, query, stage, *, stop_requested=None):
            calls.append((snapshot.project, query.datasource_id))
            rows = rows_by_source[query.datasource_id]
            start = query.parameters["ace_catalog_start"]
            end = query.parameters["ace_catalog_end"]
            page = rows[start:end]
            return QueryResult(
                query_name=query.name,
                source=QuerySource.model_validate(
                    snapshot.sources[query.datasource_id].model_dump(),
                ),
                columns=list(page[0]) if page else [],
                rows=page,
                returned_rows=len(page),
            )

    runtime = OneShotRuntime()
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "tasks"), None)
    engine.database_access = TaskDatabaseAccess(
        Service(), None, None, knowledge_root=tmp_path / "knowledge",
    )
    engine.start(
        first, "采集页面无法保存。", project="ace-one", area_id="ace-area-vehicle",
        candidate_project_ids=["ace-one", "ace-two"],
        preferred_project_ids=["ace-one"],
        authorized_roots=[str(first), str(second)],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )

    assert ("ace-one", "ds-a") in calls
    assert ("ace-two", "ds-b") in calls
    session = engine.list_sessions()[0]
    event = next(item for item in session.events if item.type.value == "project_probe")
    assert event.data["hit_project_ids"] == ["ace-two"]
    assert "mes/src/Order1.cs" in runtime.turns[0].user_message
