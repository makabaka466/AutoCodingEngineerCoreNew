"""按项目路由只读查询；省略项目时沿用主项目绑定。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from autocoding_agent.database_models import DataQuery, QueryResult, QuerySource
from autocoding_agent.datasource_models import (
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.incident.models import IncidentSession
from autocoding_agent.services.database.task_access import TaskDatabaseAccess


def bindings(tmp_path):
    one = DataSourceDefinition(
        datasource_id="ds-one", name="接口库", environment="prod",
    )
    two = DataSourceDefinition(
        datasource_id="ds-two", name="MES 库", environment="prod",
    )
    first = TaskDataSources(
        project="ace-one",
        binding=ProjectDataSources(source_ids=["ds-one"], business_default="ds-one"),
        sources={"ds-one": one}, fingerprints={"ds-one": "f1"},
    )
    second = TaskDataSources(
        project="ace-two",
        binding=ProjectDataSources(source_ids=["ds-two"], business_default="ds-two"),
        sources={"ds-two": two}, fingerprints={"ds-two": "f2"},
    )
    return first, second


def access_with_calls():
    calls = []

    class Service:
        settings = SimpleNamespace(data_dir="unused")

        def snapshot(self, project):
            return None

        def execute(self, snapshot, query, stage, *, stop_requested=None):
            calls.append((snapshot.project, query.project_id, query.datasource_id))
            source = snapshot.sources[query.datasource_id]
            return QueryResult(
                query_name=query.name,
                source=QuerySource.model_validate(source.model_dump()),
                columns=["n"], rows=[{"n": 1}], returned_rows=1,
            )

    return TaskDatabaseAccess(Service(), None, None), calls


def test_query_routes_to_selected_project_binding(tmp_path):
    first, second = bindings(tmp_path)
    access, calls = access_with_calls()
    session = IncidentSession(
        workspace=str(tmp_path), problem="包装报错", project="ace-one",
        database_binding=first,
        project_bindings={"ace-one": first, "ace-two": second},
        candidate_project_ids=["ace-one", "ace-two"],
    )
    query = DataQuery(
        name="order_state", purpose="核对 MES 记录", query_kind="sql",
        project_id="ace-two", datasource_id="ds-two", sql="SELECT 1",
    )

    result = access.execute(session, query, "business_data")

    assert calls == [("ace-two", "ace-two", "ds-two")]
    assert result.source.environment == "prod"


def test_query_without_project_uses_primary_binding(tmp_path):
    first, second = bindings(tmp_path)
    access, calls = access_with_calls()
    session = IncidentSession(
        workspace=str(tmp_path), problem="包装报错", project="ace-one",
        database_binding=first,
        project_bindings={"ace-one": first, "ace-two": second},
    )
    query = DataQuery(
        name="order_state", purpose="核对接口记录", datasource_id="ds-one", sql="SELECT 1",
    )

    access.execute(session, query, "business_data")

    assert calls == [("ace-one", None, "ds-one")]


def test_query_rejects_project_without_binding(tmp_path):
    first, _ = bindings(tmp_path)
    access, calls = access_with_calls()
    session = IncidentSession(
        workspace=str(tmp_path), problem="包装报错", project="ace-one",
        database_binding=first, project_bindings={"ace-one": first},
        candidate_project_ids=["ace-one", "ace-two"],
    )
    query = DataQuery(
        name="q", purpose="越权项目", project_id="ace-two", sql="SELECT 1",
    )

    with pytest.raises(ValueError, match="未绑定"):
        access.execute(session, query, "business_data")
    assert calls == []
