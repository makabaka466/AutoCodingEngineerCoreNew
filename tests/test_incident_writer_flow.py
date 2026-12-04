"""从诊断入口验证数据写入方复核。数据库与任务都是临时 SQLite 文件。"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from test_investigation_entry import ObservedEntryRuntime
from test_navigation_integration import configured

from autocoding_agent.adapters.sqlite_database import SQLiteDatabaseReader
from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.incident.flow import IncidentEngine
from autocoding_agent.model.database.query import DataQuery, QueryEvidenceSnapshot
from autocoding_agent.model.incident.decision import IncidentCompletionKind, IncidentDecision
from autocoding_agent.model.incident.trace import GapResolution, IncidentTrace, WriteLink
from autocoding_agent.model.investigation.assessment import (
    CallSummary,
    WorkflowAssessment,
    WorkflowEvidence,
)
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.task.event import EventType
from autocoding_agent.services.incident.write_coverage import covers_target_rows


@pytest.fixture
def writer_case(tmp_path):
    context, _, access = configured(tmp_path)
    (Path(context.workspace) / "handler.py").write_text(
        "def save(db, sn):\n"
        "    db.execute('UPDATE test SET is_valid=-1 WHERE sn=?', (sn,))\n",
        encoding="utf-8",
    )
    path = tmp_path / "samples.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE test(sn TEXT, is_valid INTEGER, last_write_id TEXT, actor TEXT);
            INSERT INTO test VALUES ('SN-42', -1, 'write-42', 'operator-a');
            INSERT INTO test VALUES ('SN-70', -1, 'write-70', 'operator-a');
            CREATE TABLE writes(
                sn TEXT, operation TEXT, to_value INTEGER, write_id TEXT, actor TEXT
            );
            INSERT INTO writes VALUES ('SN-42', 'repair.save', -1, 'write-42', 'operator-a');
            INSERT INTO writes VALUES ('SN-70', 'repair.save', -1, 'write-70', 'operator-a');
        """)
    source = context.database_binding.sources["ds-menu"]
    reader = SQLiteDatabaseReader(path)
    executed = []

    def execute(snapshot, query, stage, **kwargs):
        assert stage == "business_data" and query.datasource_id == source.datasource_id
        executed.append(query.name)
        return reader.execute(query).model_copy(update={"source": source})

    access.service.execute = execute
    target = InvestigationEntry(
        kind="data", state="candidate", label="test", data_object="test",
        data_source=source.datasource_id, reason="用户给出的业务表和异常 SN。",
    )
    queries = [
        DataQuery(name=name, sql=sql, parameters={"sn": "SN-42"}, purpose="核对本案数据",
                  datasource_id=source.datasource_id)
        for name, sql in [
            ("target_state", "SELECT sn, is_valid, last_write_id, actor FROM test WHERE sn=:sn"),
            ("write_audit",
             "SELECT sn, operation, to_value, write_id, actor FROM writes WHERE sn=:sn"),
        ]
    ]
    read = IncidentDecision(status="query_required", entry=target, query_stage="business_data",
                            queries=queries, message="核对状态与操作记录。")
    state = WorkflowEvidence(kind="query", reference="target_state")
    code = WorkflowEvidence(kind="code", reference="handler.py")
    proposed = IncidentDecision(
        status="completed", message="保存分支会失效同一 SN 的数据。",
        diagnosis="保存时按 SN 更新有效标记。", recommended_actions=["核对保存操作记录。"],
        entry=target.model_copy(update={"evidence": [state, code]}),
    )

    def run(decisions, *, trace_version=2, has_write_audit=True, projection=None,
            problem="查 test 表 SN-42 失效的来源", state_sn="SN-42", operation_sn="SN-42",
            runtime_type=ObservedEntryRuntime):
        if projection:
            target_cols, log_cols = (projection if isinstance(projection, tuple)
                                     else (projection, projection))
            read.queries[0].sql = f"SELECT {target_cols} FROM test WHERE sn=:sn"
            read.queries[1].sql = f"SELECT {log_cols} FROM writes WHERE sn=:sn"
        read.queries[0].parameters["sn"] = state_sn
        read.queries[1].parameters["sn"] = operation_sn
        if not has_write_audit:
            with closing(sqlite3.connect(path)) as db:
                db.execute("DELETE FROM writes")
                db.commit()
        runtime = runtime_type([read, *decisions])
        runtime.incident_trace_version = trace_version
        engine = IncidentEngine(runtime, SQLiteIncidentStore(tmp_path / "tasks"), None)
        engine.database_access = access
        result = engine.start(context.workspace, problem, project=context.project)
        return result, engine.get_session(result.session_id), runtime.turns

    return proposed, run, executed


@pytest.mark.parametrize("has_write_audit", [True, False])
def test_writer_candidate_gets_one_review_but_root_needs_a_separate_decision(
    writer_case, has_write_audit,
):
    first, run, executed = writer_case
    verified = first.model_copy(deep=True)
    verified.entry.state = "confirmed"
    verified.assessment = WorkflowAssessment(
        phase="diagnosing_cause", reason="核对业务标识及写入分支。",
    )
    verified.trace = IncidentTrace(
        cause_status="upstream_confirmed" if has_write_audit else "needs_upstream",
        direct_basis="historical_write" if has_write_audit else "database_state",
        direct_cause="该 SN 当前有效标记为 -1。",
        evidence=verified.entry.evidence,
        next_step="" if has_write_audit else "尚缺能区分具体一次写入的操作记录。",
    )
    if has_write_audit:
        verified.trace.write_link = WriteLink(
            state_query="target_state", state_key="sn", operation_query="write_audit",
            operation_key="sn", state_effect="is_valid", operation_fact="operation",
        )
        verified.trace.root_cause = "该 SN 的操作记录与保存时写入失效标记的分支吻合。"
        verified.trace.root_evidence = [WorkflowEvidence(kind="query", reference="write_audit")]
    else:
        verified.clarification_kind = "other"
        verified.trace.field_question = "现场是否有这次写入的操作流水号？"

    result, session, turns = run([first, verified], has_write_audit=has_write_audit)
    assert len(turns) == 3 and executed == ["target_state", "write_audit"]
    assert result.entry.state == "confirmed"
    if has_write_audit:
        assert result.task_state.value == "completed" and session.can_remediate
        assert result.trace.root_cause == verified.trace.root_cause
        assert all(item.verified for item in result.trace.root_evidence)
    else:
        assert result.task_state.value == "waiting_input" and not session.can_remediate
        assert result.trace.root_cause is None and result.can_finish_trace
        assert result.question == verified.trace.field_question


@pytest.mark.parametrize("scenario,level", [
    ("multiple_operations", "function"), ("multiple_exact", None), ("sn_as_event", None),
    ("actor_as_event", None), ("unique_event", "execution"), ("different_sn", None),
    ("wrong_table", None), ("both_queries_wrong_sn", None), ("mixed_actions", None),
    ("key_only", None), ("counts_only", None), ("key_as_effect", None), ("key_as_fact", None),
    ("effect_match", "execution"), ("effect_opposite", None), ("effect_missing", None),
])
def test_write_link_distinguishes_the_function_and_a_single_execution(
    writer_case, tmp_path, scenario, level,
):
    first, run, _ = writer_case
    if scenario.startswith("multiple") or scenario == "mixed_actions":
        operation = "manual.expire" if scenario == "mixed_actions" else "repair.save"
        with closing(sqlite3.connect(tmp_path / "samples.db")) as db:
            db.execute(
                "INSERT INTO writes VALUES ('SN-42', ?, -1, 'write-18', 'operator-a')", (operation,)
            )
            db.commit()
    subject = first.model_copy(deep=True)
    subject.entry.state = "confirmed"
    if scenario == "wrong_table":
        subject.entry.data_object = "other_tests"
    link = WriteLink(
        state_query="target_state", state_key="sn",
        operation_query="write_audit", operation_key="sn",
        state_effect="sn" if scenario == "key_as_effect" else "is_valid",
        operation_fact="sn" if scenario == "key_as_fact" else "operation",
    )
    if scenario.startswith("effect_"):
        link.operation_effect = "missing" if scenario == "effect_missing" else "to_value"
        if scenario == "effect_opposite":
            with closing(sqlite3.connect(tmp_path / "samples.db")) as db:
                db.execute("UPDATE writes SET to_value=1 WHERE sn='SN-42'")
                db.commit()
    if scenario in {"unique_event", "multiple_exact"} or scenario.startswith("effect_"):
        link.state_event, link.operation_event = "last_write_id", "write_id"
    elif scenario in {"sn_as_event", "actor_as_event"}:
        link.state_event = link.operation_event = "sn" if scenario == "sn_as_event" else "actor"
    subject.assessment = WorkflowAssessment(
        phase="diagnosing_cause", reason="核对写入源码和本案两侧的业务记录。",
    )
    subject.trace = IncidentTrace(
        cause_status="upstream_confirmed", direct_basis="historical_write", write_link=link,
        direct_cause="目标记录已失效。", evidence=subject.entry.evidence, next_step="",
        root_cause="保存操作写入失效标记。",
        root_evidence=[WorkflowEvidence(kind="query", reference="write_audit")],
    )
    result, session, _ = run(
        [first, subject, subject.model_copy(deep=True)],
        state_sn="SN-70" if scenario == "both_queries_wrong_sn" else "SN-42",
        operation_sn="SN-70" if scenario in {"both_queries_wrong_sn", "different_sn"} else "SN-42",
        projection={"key_only": "sn", "counts_only": "count(*) AS n"}.get(scenario),
    )
    if level:
        assert result.task_state.value == "completed" and session.can_remediate
        limitation = "具体哪一次执行尚未核实" if level == "function" else "已核对本次变更流水"
        assert limitation in result.message and limitation in session.messages[-1].content
    else:
        assert result.task_state.value == "paused" and not session.can_remediate
        assert not (result.trace and result.trace.root_cause)
        if scenario.startswith("effect_"):
            assert result.can_finish_trace
            assert result.trace.direct_cause == subject.trace.direct_cause


@pytest.mark.parametrize("defect", [None, "older_log", "wrong_row", "no_time", "no_row_link"])
def test_log_must_cover_each_test_row_in_time(writer_case, tmp_path, defect):
    first, run, _ = writer_case
    with closing(sqlite3.connect(tmp_path / "samples.db")) as db:
        db.executescript("""
            ALTER TABLE test ADD row_id TEXT;
            ALTER TABLE test ADD test_time TEXT;
            ALTER TABLE writes ADD target_id TEXT;
            ALTER TABLE writes ADD action_time TEXT;
            UPDATE test SET row_id='old', test_time='2026-09-24 09:01' WHERE sn='SN-42';
            UPDATE writes SET target_id='old', action_time='2026-11-04 12:00' WHERE sn='SN-42';
            INSERT INTO test(sn, is_valid, row_id, test_time)
                VALUES('SN-42', -1, 'new', '2026-11-06 08:00');
        """)
        db.execute("INSERT INTO writes(sn, operation, target_id, action_time)"
                   " VALUES('SN-42', 'repair.save', ?, ?)",
                   ("other" if defect == "wrong_row" else "new",
                    "2026-11-04 12:00" if defect == "older_log" else "2026-11-09 12:00"))
        db.commit()
    checked = first.model_copy(deep=True)
    checked.entry.state = "confirmed"
    checked.assessment = WorkflowAssessment(phase="diagnosing_cause", reason="逐行核对写入记录")
    link = WriteLink(state_query="target_state", state_key="sn", state_effect="is_valid",
                     operation_query="write_audit", operation_key="sn", operation_fact="operation",
                     state_row_id="row_id", operation_row_id="target_id",
                     state_time="test_time", operation_time="action_time")
    if defect == "no_time":
        link.state_time = link.operation_time = None
    if defect == "no_row_link":
        link.state_row_id = link.operation_row_id = None
    checked.trace = IncidentTrace(
        cause_status="upstream_confirmed", direct_basis="historical_write", write_link=link,
        direct_cause="两条测试行均失效。", evidence=checked.entry.evidence, next_step="",
        root_cause="操作记录逐笔对应两条测试行。",
        root_evidence=[WorkflowEvidence(kind="query", reference="write_audit")],
    )
    outcome, session, _ = run([first, checked, checked.model_copy(deep=True)],
                              projection=("sn, row_id, test_time, is_valid",
                                          "sn, target_id, action_time, operation"))
    assert session.can_remediate == (defect is None)
    assert outcome.task_state.value == ("completed" if defect is None else "paused")


@pytest.mark.parametrize("condition,date,expected", [
    ("", "2026-11-09 18:00", True),
    ("", "2026-11-04 18:00", False),
    (" and id=1", "2026-11-09 18:00", False),
])
def test_batch_writer_needs_verified_scope_and_a_later_save(tmp_path, condition, date, expected):
    file = tmp_path / "Repair.cs"
    file.write_text(
        'string sql = "update tests set valid=-1 where sn=\'" + Sn + "\''
        + condition + '";\n', encoding="utf-8",
    )
    target = QueryEvidenceSnapshot(event_id="states", cycle_number=1, query_name="states",
                                   sql_fingerprint="x", source_object="dbo.tests",
                                   columns=["sn", "valid", "test_time"], returned_rows=2,
                                   rows=[{"sn": "s", "valid": -1, "test_time": t}
                                         for t in ("2026-09-24 13:00", "2026-11-06 19:00")],
                                   truncated=False, sample_truncated=False)
    log = target.model_copy(update={"columns": ["sn", "action", "save_time"],
                                    "rows": [{"sn": "s", "action": "save", "save_time": date}]})
    link = WriteLink(state_query="states", state_key="sn", state_effect="valid",
                     operation_query="operations", operation_key="sn", operation_fact="action",
                     state_time="test_time", operation_time="save_time",
                     batch_write_ref="Repair.cs:1")
    refs = [WorkflowEvidence(kind="code", reference="Repair.cs", verified=True)]
    assert covers_target_rows(target, log, link, str(tmp_path), refs) is expected
    assert not covers_target_rows(target, log, link, str(tmp_path), [])


def test_repeated_writer_candidate_pauses_instead_of_promoting_or_looping(writer_case):
    first, run, _ = writer_case
    first.message = "未核实便断言某一次写入"
    first.call_summary = CallSummary(checked="已读源码", finding=first.message, next_step="结束")
    first.trace = IncidentTrace(
        cause_status="local_confirmed", direct_basis="database_state",
        direct_cause="模型声称候选写入方是唯一来源。", evidence=first.entry.evidence, next_step="",
    )
    result, session, turns = run([first, first.model_copy(deep=True)])
    assert len(turns) == 3 and result.task_state.value == "paused"
    assert session.investigation_entry.state == "candidate"
    assert session.trace is None and not session.can_remediate
    assert [event.data["writer_target"] for event in session.events
            if "writer_target" in event.data] == [{"source": "ds-menu", "object": "test"}]
    for event in session.events:
        if event.type == EventType.RUNTIME_COMPLETED:
            assert first.message not in str(event.data)


def test_confirming_data_identity_cannot_bypass_write_attribution(writer_case):
    first, run, _ = writer_case
    bypass = first.model_copy(deep=True)
    bypass.entry.state = "confirmed"
    bypass.assessment = WorkflowAssessment(phase="diagnosing_cause", reason="已看过保存分支。")
    bypass.trace = IncidentTrace(
        cause_status="local_confirmed", direct_basis="database_state",
        direct_cause="该 SN 一定由保存操作失效。", evidence=bypass.entry.evidence, next_step="",
    )
    result, session, turns = run(
        [first, bypass, bypass.model_copy(deep=True)], has_write_audit=False,
    )
    assert len(turns) == 4 and result.task_state.value == "paused"
    assert not (session.trace and session.trace.root_cause)
    assert not session.can_remediate


@pytest.mark.parametrize("scope_change", ["page_location", "other_object"])
def test_writer_retry_preserves_target_and_delivery_scope(writer_case, scope_change):
    first, run, _ = writer_case
    switched = first.model_copy(deep=True)
    switched.entry.state = "confirmed"
    if scope_change == "page_location":
        switched.completion_kind = IncidentCompletionKind.PAGE_LOCATION
    else:
        switched.entry.data_object = "writes"
    result, session, turns = run([first, switched])
    assert len(turns) == 3 and result.task_state.value == "paused"
    assert session.investigation_entry.data_object == "test"
    assert not session.can_remediate and not (session.trace and session.trace.root_cause)


def test_explicit_unfinished_write_trace_survives_attempted_local_reclassification(writer_case):
    first, run, _ = writer_case
    # 模型主动声明写入来源，不经过 candidate 的内部纠正。
    first.entry.state = "confirmed"
    first.assessment = WorkflowAssessment(phase="diagnosing_cause", reason="已核对本案状态。")
    first.trace = IncidentTrace(
        cause_status="needs_upstream", direct_basis="historical_write", direct_cause="已失效。",
        evidence=first.entry.evidence, next_step="需核对触发本次状态更新的操作。",
    )
    local = first.model_copy(deep=True)
    local.trace.direct_basis = "database_state"
    local.trace.cause_status = "local_confirmed"
    local.trace.next_step = ""
    local.trace.gap_resolution = GapResolution(
        gap=first.trace.next_step, reason="仅凭同一源码分支断言本次命中。",
        reference="handler.py:2",
    )
    result, session, _ = run([first, local, local.model_copy(deep=True)], has_write_audit=False)
    assert result.task_state.value == "paused" and not session.can_remediate
    assert result.trace.cause_status == "needs_upstream" and result.trace.root_cause is None
    assert result.trace.next_step == first.trace.next_step
    assert any(event.type == EventType.DECISION_RECORDED and event.actor == "host"
               and event.data.get("writer_target") == {"source": "ds-menu", "object": "test"}
               for event in session.events)


@pytest.mark.parametrize("defect", [
    "unread_code", "forged_query", "other_source", "entry_conflict", "legacy_runtime",
    "current_value_only",
])
def test_unqualified_data_candidate_cannot_trigger_writer_retry(writer_case, defect):
    first, run, _ = writer_case
    target = first.entry
    if defect == "unread_code":
        target.evidence[1] = WorkflowEvidence(kind="code", reference="other.py", verified=True)
    elif defect == "forged_query":
        target.evidence[0] = WorkflowEvidence(kind="query", reference="missing", verified=True)
    elif defect == "other_source":
        target.data_source = "unbound-production"
    elif defect == "entry_conflict":
        target.conflicts = ["用户描述的环境与当前连接不一致。"]
    result, session, turns = run(
        [first], trace_version=1 if defect == "legacy_runtime" else 2,
        problem=("查 test 表 SN-42 当前的有效标记" if defect == "current_value_only"
                 else "查 test 表 SN-42 失效的来源"),
    )
    assert len(turns) == 2 and result.task_state.value == "waiting_input"
    assert session.investigation_entry.state == "candidate"
    assert session.trace is None and not session.can_remediate
