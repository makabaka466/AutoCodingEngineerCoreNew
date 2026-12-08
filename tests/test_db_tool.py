from __future__ import annotations

import json
from pathlib import Path

from autocoding_agent.model.database.datasource import (
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.model.database.query import QueryResult
from autocoding_agent.services.database import db_tool


def _snapshot(tmp_path: Path, database_type: str = "sqlserver") -> Path:
    source = DataSourceDefinition(
        datasource_id="ds-test", name="Test DB", environment="test", schema_name="dbo",
        database_type=database_type,
    )
    snapshot = TaskDataSources(
        project="project",
        binding=ProjectDataSources(
            source_ids=["ds-test"], business_default="ds-test",
        ),
        sources={"ds-test": source},
        fingerprints={"ds-test": "fingerprint"},
    )
    path = tmp_path / "binding.json"
    path.write_text(snapshot.model_dump_json(), encoding="utf-8")
    return path


class _FakeService:
    calls: list[tuple[str, str, dict[str, object]]] = []
    error: Exception | None = None

    def __init__(self, settings) -> None:
        self.settings = settings

    def execute(self, snapshot, query, stage):
        self.calls.append((query.name, query.sql, query.parameters))
        if self.error is not None:
            raise self.error
        return QueryResult(
            query_name=query.name,
            source=snapshot.sources["ds-test"],
            columns=["n"],
            rows=[{"n": 1}],
            returned_rows=1,
        )


def _run(
    tmp_path: Path, monkeypatch, capsys, *args: str,
    database_type: str = "sqlserver",
) -> dict[str, object]:
    _FakeService.calls = []
    _FakeService.error = None
    monkeypatch.setattr(db_tool, "DataSourceService", _FakeService)
    binding = _snapshot(tmp_path, database_type)
    audit = tmp_path / "audit.jsonl"
    code = db_tool.main([
        "--data-dir", str(tmp_path), "--binding", str(binding), "--audit", str(audit),
        *args,
    ])
    assert code == 0
    return json.loads(capsys.readouterr().out.strip())


def test_sources_lists_only_authorized_datasources(tmp_path, monkeypatch, capsys) -> None:
    payload = _run(tmp_path, monkeypatch, capsys, "sources")

    assert payload["ok"] is True
    assert payload["sources"][0]["datasource_id"] == "ds-test"
    assert payload["defaults"]["business"] == "ds-test"


def test_query_returns_bounded_rows_and_writes_audit(tmp_path, monkeypatch, capsys) -> None:
    payload = _run(
        tmp_path, monkeypatch, capsys,
        "query", "--name", "order_count", "--sql", "SELECT COUNT(*) AS n FROM orders",
    )

    assert payload["ok"] is True
    assert payload["rows"] == [{"n": 1}]
    assert _FakeService.calls[0][0] == "order_count"
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    record = json.loads(audit[0])
    assert record["kind"] == "query" and record["name"] == "order_count"
    assert record["status"] == "succeeded"


def test_duplicate_query_names_are_rejected(tmp_path, monkeypatch, capsys) -> None:
    _run(
        tmp_path, monkeypatch, capsys,
        "query", "--name", "same", "--sql", "SELECT 1 AS n",
    )
    payload = _run(
        tmp_path, monkeypatch, capsys,
        "query", "--name", "same", "--sql", "SELECT 1 AS n",
    )

    assert payload["ok"] is False
    assert "唯一" in payload["error"]


def test_query_quota_is_enforced(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(db_tool, "DataSourceService", _FakeService)
    binding = _snapshot(tmp_path)
    audit = tmp_path / "audit.jsonl"
    first = db_tool.main([
        "--data-dir", str(tmp_path), "--binding", str(binding), "--audit", str(audit),
        "--max-queries", "1", "query", "--name", "one", "--sql", "SELECT 1 AS n",
    ])
    assert first == 0
    capsys.readouterr()
    second = db_tool.main([
        "--data-dir", str(tmp_path), "--binding", str(binding), "--audit", str(audit),
        "--max-queries", "1", "query", "--name", "two", "--sql", "SELECT 2 AS n",
    ])
    assert second == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is False
    assert "额度" in payload["error"]


def test_sqlserver_table_and_column_discovery(tmp_path, monkeypatch, capsys) -> None:
    _run(tmp_path, monkeypatch, capsys, "tables", "--datasource", "ds-test")
    assert "INFORMATION_SCHEMA.TABLES" in _FakeService.calls[0][1]
    assert _FakeService.calls[0][2]["schema"] == "dbo"

    _FakeService.calls = []
    _run(
        tmp_path, monkeypatch, capsys,
        "describe", "--datasource", "ds-test", "--table", "orders",
    )
    assert "INFORMATION_SCHEMA.COLUMNS" in _FakeService.calls[0][1]
    assert _FakeService.calls[0][2] == {"schema": "dbo", "table": "orders"}


def test_oracle_table_and_column_discovery_uses_owner_views(
    tmp_path, monkeypatch, capsys,
) -> None:
    _run(
        tmp_path, monkeypatch, capsys,
        "tables", "--datasource", "ds-test", "--like", "%ORDER%", database_type="oracle",
    )
    sql = _FakeService.calls[0][1]
    assert "ALL_TABLES" in sql and "TABLE_NAME LIKE :like" in sql
    assert "ALL_VIEWS" in sql and "VIEW_NAME LIKE :like" in sql

    _FakeService.calls = []
    _run(
        tmp_path, monkeypatch, capsys,
        "describe", "--datasource", "ds-test", "--table", "ORDERS",
        database_type="oracle",
    )
    assert "ALL_TAB_COLUMNS" in _FakeService.calls[0][1]
    assert _FakeService.calls[0][2] == {"schema": "dbo", "table": "ORDERS"}


def test_query_failures_are_audited_and_returned(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(db_tool, "DataSourceService", _FakeService)
    _FakeService.error = ValueError("Only SELECT or WITH queries are accepted.")
    binding = _snapshot(tmp_path)
    audit = tmp_path / "audit.jsonl"
    code = db_tool.main([
        "--data-dir", str(tmp_path), "--binding", str(binding), "--audit", str(audit),
        "query", "--name", "bad", "--sql", "DELETE FROM orders",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is False
    assert "SELECT" in payload["error"]
    record = json.loads((tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert record["status"] == "failed"
