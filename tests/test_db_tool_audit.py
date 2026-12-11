from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from autocoding_agent.model.database.datasource import (
    DataSourceDefinition,
    ProjectDataSources,
    TaskDataSources,
)
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.runtime.activity import RuntimeRunRecord
from autocoding_agent.model.task.event import EventType
from autocoding_agent.model.task.state import TaskState
from autocoding_agent.ports.runtime import RuntimeInterruptedError
from autocoding_agent.services.incident.db_tool_audit import ingest_db_tool_audit
from autocoding_agent.services.incident.model_turn import IncidentModelTurns


def _session(tmp_path: Path) -> IncidentSession:
    source = DataSourceDefinition(
        datasource_id="ds-test", name="Test DB", environment="test", schema_name="dbo",
    )
    return IncidentSession(
        workspace=str(tmp_path), problem="订单异常",
        database_binding=TaskDataSources(
            project="project",
            binding=ProjectDataSources(
                source_ids=["ds-test"], business_default="ds-test",
            ),
            sources={"ds-test": source},
        ),
        cycle_number=1,
    )


def _write(path: Path, record: dict[str, object]) -> None:
    path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")


def test_successful_tool_query_becomes_host_evidence(tmp_path: Path) -> None:
    session = _session(tmp_path)
    audit = tmp_path / "audit.jsonl"
    _write(audit, {
        "kind": "query", "status": "succeeded", "tool": "query", "name": "order_state",
        "purpose": "核对订单状态", "project_id": "ace-two", "datasource_id": "ds-test",
        "sql": "SELECT id, status FROM orders WHERE id = :id",
        "parameters": {"id": "42"}, "max_rows": 100,
        "source": {"datasource_id": "ds-test", "name": "Test DB",
                   "environment": "test", "schema_name": "dbo", "database_type": "sqlserver"},
        "columns": ["id", "status"], "rows": [{"id": 42, "status": "stuck"}],
        "returned_rows": 1, "truncated": False, "redacted_columns": [],
    })

    assert ingest_db_tool_audit(session, audit, "command-1") == 1

    assert session.db_tool_query_calls == 1
    assert session.query_observations[0].query_name == "order_state"
    assert session.query_observations[0].project_id == "ace-two"
    assert session.query_evidence[0].project_id == "ace-two"
    assert "ace-two" in session.touched_project_ids
    assert session.query_evidence[0].rows == [{"id": 42, "status": "stuck"}]
    event = next(e for e in session.events
                 if e.type == EventType.DATABASE_QUERIES_EXECUTED)
    assert event.actor == "host"
    assert event.data["queries"][0]["name"] == "order_state"


def test_repeated_ingest_is_idempotent(tmp_path: Path) -> None:
    session = _session(tmp_path)
    audit = tmp_path / "audit.jsonl"
    _write(audit, {
        "kind": "query", "status": "succeeded", "tool": "query", "name": "order_state",
        "purpose": "核对订单状态", "project_id": "ace-two", "datasource_id": "ds-test",
        "sql": "SELECT id, status FROM orders WHERE id = :id",
        "parameters": {"id": "42"}, "max_rows": 100,
        "source": {"datasource_id": "ds-test", "name": "Test DB",
                   "environment": "test", "schema_name": "dbo", "database_type": "sqlserver"},
        "columns": ["id", "status"], "rows": [{"id": 42, "status": "stuck"}],
        "returned_rows": 1, "truncated": False, "redacted_columns": [],
    })

    assert ingest_db_tool_audit(session, audit, "command-1") == 1
    assert ingest_db_tool_audit(session, audit, "command-2") == 0
    assert session.db_tool_query_calls == 1
    assert len(session.query_observations) == 1


def test_recovery_ingests_persistent_audit_and_removes_it(tmp_path: Path) -> None:
    from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
    from autocoding_agent.incident.engine import IncidentEngine

    session = _session(tmp_path)
    directory = tmp_path / "runtime" / "db-audit"
    directory.mkdir(parents=True)
    audit = directory / f"{session.id}-pending.jsonl"
    _write(audit, {
        "kind": "query", "status": "succeeded", "tool": "query", "name": "order_state",
        "purpose": "核对订单状态", "project_id": "ace-two", "datasource_id": "ds-test",
        "sql": "SELECT id, status FROM orders WHERE id = :id",
        "parameters": {"id": "42"}, "max_rows": 100,
        "source": {"datasource_id": "ds-test", "name": "Test DB",
                   "environment": "test", "schema_name": "dbo", "database_type": "sqlserver"},
        "columns": ["id", "status"], "rows": [{"id": 42, "status": "stuck"}],
        "returned_rows": 1, "truncated": False, "redacted_columns": [],
    })
    engine = IncidentEngine(object(), JsonIncidentStore(tmp_path / "tasks"), None)
    engine.database_access = SimpleNamespace(
        service=SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path)),
    )

    engine._ingest_pending_db_audits(session, "command-resume")

    assert session.query_observations[0].project_id == "ace-two"
    # 审计保留到会话成功落盘后，避免补录后、保存前断电丢证据。
    assert audit.exists()
    engine._cleanup_db_audits(session)
    assert not audit.exists()


def test_tool_audit_is_ingested_even_when_the_turn_interrupts(tmp_path: Path) -> None:
    session = _session(tmp_path)
    record = {
        "kind": "query", "status": "succeeded", "tool": "query", "name": "order_state",
        "purpose": "核对订单状态", "datasource_id": "ds-test",
        "sql": "SELECT id, status FROM orders WHERE id = :id",
        "parameters": {"id": "42"}, "max_rows": 100,
        "source": {"datasource_id": "ds-test", "name": "Test DB",
                   "environment": "test", "schema_name": "dbo", "database_type": "sqlserver"},
        "columns": ["id", "status"], "rows": [{"id": 42, "status": "stuck"}],
        "returned_rows": 1, "truncated": False, "redacted_columns": [],
    }

    class _Runtime:
        def run_structured(self, turn, response_model):
            Path(turn.environment["ACE_DB_AUDIT"]).write_text(
                json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8",
            )
            raise RuntimeInterruptedError("host stopped after the query")

    class _Access:
        service = SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path / "state"))

        def context(self, _session):
            return "bound datasource"

    class _Sessions:
        def save(self, _session):
            pass

    class _Hermes:
        def catalog_prompt(self):
            return ""

    class _Lifecycle:
        def record_activity(self, *_args, **_kwargs):
            pass

    turns = IncidentModelTurns(
        runtime=_Runtime(), sessions=_Sessions(), database_access=_Access(),
        capabilities=None, hermes=_Hermes(), runtime_lifecycle=_Lifecycle(),
        stop_requested=lambda _session_id: False, compact_phase_prompts=True,
    )
    run = RuntimeRunRecord(task_id=session.id, state=TaskState.INSPECTING, mode="inspect")

    with pytest.raises(RuntimeInterruptedError):
        turns.investigate(
            session, "核对订单", [], "", run, "command-3", None, [],
        )

    assert session.db_tool_query_calls == 1
    assert session.query_observations[0].query_name == "order_state"
    assert session.query_evidence[0].rows == [{"id": 42, "status": "stuck"}]
    assert any(e.type == EventType.DATABASE_QUERIES_EXECUTED for e in session.events)


def test_failed_tool_query_is_audited_without_evidence(tmp_path: Path) -> None:
    session = _session(tmp_path)
    audit = tmp_path / "audit.jsonl"
    _write(audit, {
        "kind": "query", "status": "failed", "tool": "query", "name": "bad",
        "purpose": "核对订单状态", "datasource_id": "ds-test",
        "sql": "SELECT * FROM missing", "parameters": {}, "max_rows": 100,
        "error": "Invalid object name 'missing'.",
    })

    assert ingest_db_tool_audit(session, audit, "command-2") == 0

    assert session.db_tool_query_calls == 1
    assert session.query_observations[0].error is not None
    assert session.query_evidence == []
    assert any(e.type == EventType.DATABASE_QUERY_FAILED for e in session.events)


def test_truncated_audit_still_recovers_complete_record(tmp_path: Path) -> None:
    session = _session(tmp_path)
    audit = tmp_path / "audit.jsonl"
    record = {
        "kind": "query", "status": "succeeded", "tool": "query", "name": "order_state",
        "purpose": "核对订单状态", "project_id": "ace-two", "datasource_id": "ds-test",
        "sql": "SELECT id, status FROM orders WHERE id = :id",
        "parameters": {"id": "42"}, "max_rows": 100,
        "source": {"datasource_id": "ds-test", "name": "Test DB",
                   "environment": "test", "schema_name": "dbo", "database_type": "sqlserver"},
        "columns": ["id", "status"], "rows": [{"id": 42, "status": "stuck"}],
        "returned_rows": 1, "truncated": False, "redacted_columns": [],
    }
    # 模拟断电：完整记录后追加一个被截断的多字节字符首字节。
    audit.write_bytes(
        json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n" + b"\xe8",
    )

    assert ingest_db_tool_audit(session, audit, "command-1") == 1
    assert session.query_evidence[0].query_name == "order_state"
    assert session.query_evidence[0].rows == [{"id": 42, "status": "stuck"}]
