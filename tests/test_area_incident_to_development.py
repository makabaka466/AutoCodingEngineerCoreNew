"""跨项目验收：从 A 页面报错追到 B 库的写入，再交接、重载、审批和验证。"""

import sqlite3
from contextlib import closing
from textwrap import dedent

import pytest
from support_area_development import AreaDevelopmentRuntime
from support_area_incident import diagnose_case
from test_cross_area import make_access

from autocoding_agent.adapters.sqlite_database import SQLiteDatabaseReader
from autocoding_agent.application import build_application
from autocoding_agent.config import Settings
from autocoding_agent.knowledge_rag.service import build_fake_rag_service
from autocoding_agent.model.database.query import QuerySource
from autocoding_agent.model.task.state import TaskState
from autocoding_agent.workspace_knowledge import MarkdownKnowledgeService


@pytest.mark.parametrize("expanded", [False, True], ids=["same-area", "cross-area"])
def test_page_error_to_reviewed_cross_project_repair(tmp_path, monkeypatch, expanded):
    first, second = tmp_path / "mes", tmp_path / "backend"
    first.mkdir()
    second.mkdir()
    screen, repair = first / "Screen.cs", second / "Repair.sql"
    screen.write_text(
        'if (repository.ValidTestCount(sn) == 0) ShowError("缺少有效测试记录");\n',
        encoding="utf-8",
    )
    repair.write_text("UPDATE test SET is_valid=-1 WHERE sn=:sn;\n", encoding="utf-8")
    check = second / "check_repair.py"
    check.write_text(dedent("""\
        import sqlite3
        from pathlib import Path

        def test_repair_updates_only_selected_row():
            db = sqlite3.connect(":memory:")
            db.execute("CREATE TABLE test(sn TEXT, row_id INTEGER, is_valid INTEGER)")
            db.executemany("INSERT INTO test VALUES (?, ?, 1)", [
                ("SN-001", 1), ("SN-001", 2), ("SN-002", 1),
            ])
            sql = Path(__file__).with_name("Repair.sql").read_text(encoding="utf-8")
            db.execute(sql, {"sn": "SN-001", "row_id": 1})
            rows = db.execute("SELECT is_valid FROM test ORDER BY sn, row_id").fetchall()
            db.close()
            assert rows == [(-1,), (1,), (1,)], rows
        """), encoding="utf-8")
    original = {path: path.read_bytes() for path in (screen, repair, check)}

    database = tmp_path / "business.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript("""
            CREATE TABLE test(sn TEXT, row_id INTEGER, is_valid INTEGER,
                              last_write_id TEXT, actor TEXT, test_time TEXT);
            CREATE TABLE writes(sn TEXT, operation TEXT, to_value INTEGER,
                                write_id TEXT, actor TEXT, save_time TEXT);
            INSERT INTO test VALUES ('SN-001', 1, 1, NULL, NULL, '2026-11-09 09:00');
            INSERT INTO test VALUES ('SN-001', 2, 1, NULL, NULL, '2026-11-09 09:01');
            CREATE TRIGGER track_repair AFTER UPDATE OF is_valid ON test
            BEGIN
                UPDATE test SET last_write_id='W1', actor='worker' WHERE rowid=NEW.rowid;
            END;
        """)
        connection.execute(repair.read_text(encoding="utf-8"), {"sn": "SN-001"})
        connection.execute("INSERT INTO writes VALUES "
                           "('SN-001','repair.save',-1,'W1','worker','2026-11-09 10:00')")
        connection.commit()
    reader = SQLiteDatabaseReader(database)
    access = make_access(tmp_path, [])
    knowledge = MarkdownKnowledgeService(tmp_path)
    for project in ("ace-one", "ace-two"):
        knowledge.ensure_project(project)
    access.knowledge_root = knowledge.knowledge_root

    def execute(snapshot, query, stage, *, stop_requested=None):
        assert (snapshot.project, query.project_id, query.datasource_id) == (
            "ace-two", "ace-two", "ds-two",
        )
        result = reader.execute(query)
        result.source = QuerySource.model_validate(snapshot.sources["ds-two"].model_dump())
        return result

    monkeypatch.setattr(access.service, "execute", execute)
    incident = diagnose_case(tmp_path, first, second, access, expanded=expanded)
    assert incident.expanded_project_ids == (["ace-two"] if expanded else [])
    assert incident.can_remediate and incident.trace and incident.trace.root_cause
    evidence = incident.trace.evidence + incident.trace.root_evidence
    assert {(e.project_id, e.reference) for e in evidence if e.verified and e.event_id} >= {
        ("ace-one", "Screen.cs"), ("ace-two", "Repair.sql"),
        ("ace-two", "target_state"), ("ace-two", "write_audit"),
    }
    samples = {sample.query_name: sample for sample in incident.query_evidence}
    for name, count in (("target_state", 2), ("write_audit", 1)):
        sample = samples[name]
        assert (sample.project_id, sample.datasource_id, sample.returned_rows) == (
            "ace-two", "ds-two", count,
        )
        assert all(row["sn"] == "SN-001" for row in sample.rows)
    states = samples["target_state"].rows
    assert {(r["row_id"], r["is_valid"], r["last_write_id"]) for r in states} == {
        (1, -1, "W1"), (2, -1, "W1"),
    }
    assert samples["write_audit"].rows[0]["write_id"] == "W1"
    assert all(path.read_bytes() == contents for path, contents in original.items())

    settings = Settings(data_dir=tmp_path / "state", hermes_skills_enabled=False, _env_file=None)
    monkeypatch.setattr(
        "autocoding_agent.application.PROJECT_KNOWLEDGE_ROOT", knowledge.knowledge_root,
    )
    monkeypatch.setattr(
        "autocoding_agent.application.DataSourceService", lambda _settings: access.service,
    )

    def open_development(runtime):
        return build_application(
            settings, runtime=runtime,
            knowledge_retriever=build_fake_rag_service(settings, project_root=tmp_path),
        )

    app = open_development(AreaDevelopmentRuntime(second))
    handoff = app.start_incident_remediation(incident, solution_number=1)
    assert handoff.task_state == TaskState.WAITING_INPUT, handoff.message
    bound_at_handoff = access.binding_for(app.get_session(handoff.session_id), "ace-two")

    runtime = AreaDevelopmentRuntime(second)
    restarted = open_development(runtime)
    session = restarted.get_session(handoff.session_id)
    bound_after_reload = access.binding_for(session, "ace-two")
    assert bound_at_handoff == bound_after_reload == incident.project_bindings["ace-two"]
    assert session.source_incident_key == f"{incident.id}:{incident.cycle_number}"
    assert session.source_solution_number == 1
    assert session.project_roots["ace-two"] == str(second.resolve())
    assert session.expanded_project_ids == incident.expanded_project_ids
    assert all(path.read_bytes() == contents for path, contents in original.items())

    plan = restarted.send(session.id, "仅修复后续保存，保留历史数据。")
    saved = restarted.get_session(session.id)
    recheck = next((q for q in saved.query_observations if q.query_name == "recheck_state"), None)
    assert all(path.read_bytes() == contents for path, contents in original.items())
    assert recheck is not None, plan.message
    assert recheck.status.value == "succeeded", (
        f"开发重载后复查 {recheck.project_id}/{recheck.datasource_id} 失败：{recheck.error}。"
        f"B 库绑定存在性：诊断={access.binding_for(incident, 'ace-two') is not None}，"
        f"交接后={bound_at_handoff is not None}，重载后={bound_after_reload is not None}。"
        f"开发任务状态={saved.task_state.value}。"
    )
    assert (recheck.project_id, recheck.datasource_id, recheck.returned_rows) == (
        "ace-two", "ds-two", 2,
    )
    assert plan.task_state == TaskState.WAITING_MODIFY_APPROVAL, plan.message
    changes = saved.pending_approval_snapshot.planned_changes
    assert [(c.project_id, c.path.casefold()) for c in changes] == [("ace-two", "repair.sql")]

    implemented = restarted.approve(session.id, expected_version=plan.version)
    assert implemented.task_state == TaskState.WAITING_VERIFY_APPROVAL, implemented.message
    report = restarted.get_session(session.id).implementation_report
    assert list(report.project_changed_paths) == ["ace-two"]
    assert not report.reported_only_paths and implemented.assessment.result.value != "partial"
    assert repair.read_bytes() != original[repair]
    assert screen.read_bytes() == original[screen] and check.read_bytes() == original[check]
    checked = restarted.approve(session.id, expected_version=implemented.version)
    [verification] = [
        event for event in checked.events
        if event.type.value == "tool_finished" and event.data.get("verification_approval")
    ]
    assert verification.data["project_id"] == "ace-two" and verification.data["exit_code"] == 0
    [audit] = [event for event in checked.events if event.type.value == "test_executed"]
    assert audit.data["host_verified"] and audit.data["project_id"] == "ace-two"
    assert checked.task_state == TaskState.COMPLETED, checked.message
    assert checked.assessment.result.value == "verified"
    assert any(e.kind == "validation" and e.project_id == "ace-two" and e.verified
               for e in checked.assessment.evidence)
