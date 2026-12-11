"""ace-db 多项目绑定：按 --project 路由查询并写入项目归属。"""

from __future__ import annotations

import json

from autocoding_agent.database_models import QueryResult, QuerySource
from autocoding_agent.datasource_models import (
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.services.database import db_tool


def catalog(tmp_path):
    one = DataSourceDefinition(
        datasource_id="ds-one", name="接口库", environment="prod", schema_name="dbo",
    )
    two = DataSourceDefinition(
        datasource_id="ds-two", name="MES 库", environment="prod", schema_name="dbo",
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
    path = tmp_path / "binding.json"
    path.write_text(json.dumps({
        "primary_project": "ace-one",
        "projects": {
            "ace-one": first.model_dump(mode="json"),
            "ace-two": second.model_dump(mode="json"),
        },
    }), encoding="utf-8")
    return path


class FakeService:
    calls = []

    def __init__(self, settings) -> None:
        self.settings = settings

    def execute(self, snapshot, query, stage):
        self.calls.append((snapshot.project, query.project_id, query.datasource_id))
        source = snapshot.sources[query.datasource_id]
        return QueryResult(
            query_name=query.name,
            source=QuerySource.model_validate(source.model_dump()),
            columns=["n"], rows=[{"n": 1}], returned_rows=1,
        )


def run(tmp_path, monkeypatch, capsys, *args):
    FakeService.calls = []
    monkeypatch.setattr(db_tool, "DataSourceService", FakeService)
    audit = tmp_path / "audit.jsonl"
    code = db_tool.main([
        "--data-dir", str(tmp_path), "--binding", str(catalog(tmp_path)),
        "--audit", str(audit), *args,
    ])
    assert code == 0
    return json.loads(capsys.readouterr().out.strip()), audit


def test_sources_list_projects_and_primary(tmp_path, monkeypatch, capsys):
    payload, _ = run(tmp_path, monkeypatch, capsys, "sources")

    assert payload["primary_project"] == "ace-one"
    assert {item["project_id"] for item in payload["projects"]} == {"ace-one", "ace-two"}
    assert payload["sources"][0]["datasource_id"] == "ds-one"


def test_query_with_project_routes_and_records_attribution(tmp_path, monkeypatch, capsys):
    payload, audit = run(
        tmp_path, monkeypatch, capsys,
        "query", "--project", "ace-two", "--datasource", "ds-two",
        "--name", "mes_state", "--sql", "SELECT 1",
    )

    assert payload["ok"] is True
    assert FakeService.calls == [("ace-two", "ace-two", "ds-two")]
    record = json.loads(audit.read_text(encoding="utf-8").strip())
    assert record["project_id"] == "ace-two"
    assert record["datasource_id"] == "ds-two"


def test_unknown_project_is_rejected(tmp_path, monkeypatch, capsys):
    payload, _ = run(
        tmp_path, monkeypatch, capsys,
        "query", "--project", "ace-missing", "--datasource", "ds-one",
        "--name", "bad", "--sql", "SELECT 1",
    )

    assert payload["ok"] is False
    assert "授权范围" in payload["error"]
    assert FakeService.calls == []
