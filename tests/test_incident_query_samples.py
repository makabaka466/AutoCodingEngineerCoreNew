"""异常查询快照保留真实业务字段，校验展示边界与独立审计。"""

from types import SimpleNamespace

import pytest

from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.model.database.query import DataQuery, QueryResult, QuerySource
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.ports.runtime import RuntimeInterruptedError
from autocoding_agent.services.incident.queries import IncidentQueries
from autocoding_agent.services.incident.query_evidence import (
    MAX_QUERY_SAMPLES,
    MAX_SAMPLE_BYTES,
    capture_query_sample,
    store_query_samples,
)
from autocoding_agent.services.incident.tracing import trace_progress


def capture(columns, rows, *, sql="select * from orders", truncated=False):
    return capture_query_sample(
        DataQuery(name="订单", purpose="核对明细", sql=sql),
        QueryResult(query_name="订单", columns=columns, rows=rows, returned_rows=len(rows),
                    truncated=truncated),
        event_id="host-event", cycle_number=2,
    )


def test_preserves_native_types_all_100_rows_and_differentiates_empty_from_truncated():
    columns = ["ORDER_NO", "数量", "启用", "备注"]
    rows = [dict(zip(columns, [f"LOT-{i}", i, bool(i), None], strict=True)) for i in range(100)]
    result = capture(columns, rows, truncated=True)
    assert result.rows == rows and result.columns == columns
    assert result.truncated and not result.sample_truncated
    assert result.returned_rows == 100
    empty = capture(columns, [])
    assert empty.returned_rows == 0 and empty.rows == [] and empty.columns == columns
    assert not empty.truncated and not empty.sample_truncated


@pytest.mark.parametrize("sql,table", [
    ("SELECT SN, Flag FROM [MES].[dbo].[Data] WITH(NOLOCK) WHERE SN=@sn", "MES.dbo.Data"),
    ("SELECT SN, Flag FROM MES.DATA WHERE SN=:sn ORDER BY SN DESC", "MES.DATA"),
    ("SELECT TOP 1 * FROM Data WHERE SN=:sn", None),
    ("SELECT SN, 1 AS Flag FROM Data WHERE SN=:sn", None),
    ("SELECT * FROM Data WHERE SN=:sn OR Flag=0", None),
    ("SELECT * FROM Data JOIN Audit ON Data.SN=Audit.SN WHERE SN=:sn", None),
])
def test_writer_provenance_only_marks_direct_keyed_projections(sql, table):
    query = DataQuery(name="state", purpose="取本案状态", sql=sql, parameters={"sn": "sample"})
    row = {"SN": "sample", "Flag": 1}
    sample = capture_query_sample(
        query, QueryResult(query_name="state", columns=list(row), rows=[row], returned_rows=1),
        event_id="host", cycle_number=1,
    )
    assert sample.rows == [row]
    assert sample.source_object == table and sample.filter_columns == (["SN"] if table else [])


def test_protects_credentials_personal_identifiers_and_private_values_in_notes():
    row = {
        "订单编号": "13800138000", "batch_no": "123456789012345678", "凭据": "hidden",
        "employee_id": "user123", "密码": "not-public", "auth_token": "token-raw",
        "操作人": "张三", "备注": "联系方式 user@example.org",
        "报文": '{"password": "pw123"}', "诊断": "Bearer abcdefg",
        "编号": "110101199001011234", "客户电话": 13800138000,
    }
    # 读接口可指定需要隐藏的列，尚未脱敏的测试适配器也必须获得同等保护。
    result = capture_query_sample(
        DataQuery(name="订单", purpose="检查", sql="select * from orders"),
        QueryResult(query_name="订单", columns=list(row), rows=[row], returned_rows=1,
                    redacted_columns=["凭据"]),
        event_id="host", cycle_number=1,
    )
    assert result.rows[0]["订单编号"] == row["订单编号"]
    assert result.rows[0]["batch_no"] == row["batch_no"]
    for col in row.keys() - {"订单编号", "batch_no"}:
        assert result.rows[0][col] == "[REDACTED]"
        assert col in result.redacted_columns
    alias = capture(["状态", "X"], [{"状态": 1, "X": "cleartext"}],
                    sql="SELECT status AS 状态, password AS X FROM orders")
    assert alias.rows == [{"状态": 1, "X": "[REDACTED]"}]


def test_caps_bytes_and_wide_columns_independently_of_database_truncation():
    cols = [f"col_{i}" for i in range(30)]
    row = {col: "格" * 1000 for col in cols}
    result = capture(cols, [row] * 100)
    assert result.sample_truncated and not result.truncated and result.returned_rows == 100
    assert 0 < len(result.rows) < result.returned_rows
    assert len(result.columns) == 24
    assert len(result.model_dump_json().encode("utf-8")) <= MAX_SAMPLE_BYTES


@pytest.mark.parametrize("stage", ["business_data", "page_lookup"])
def test_query_samples_survive_sqlite_without_copying_rows_to_audit(tmp_path, stage):
    reader = IncidentQueries(None, None, None, lambda _: False, 2, 2, 1)
    db = SQLiteIncidentStore(tmp_path / "data")
    s = IncidentSession(workspace=str(tmp_path), problem="追查订单", cycle_number=3)
    db.create(s)
    q = DataQuery(name="check_order", purpose="查询订单", sql="SELECT id FROM orders",
                  datasource_id="ds-prod")
    decision = IncidentDecision(status="query_required", message="核对订单记录", query_stage=stage,
                                queries=[q])
    source = QuerySource(datasource_id="ds-prod", name="订单库", environment="生产")
    data = QueryResult(query_name=q.name, columns=["id"], rows=[{"id": "order-evidence-123"}],
                       returned_rows=1, source=source)
    reader._record_query_results(s, decision, [data], "cmd")
    db.save(s)
    restored = db.load(s.id)
    ev = restored.events[-1]
    assert restored.query_observations[0].returned_rows == 1
    assert "order-evidence-123" not in ev.model_dump_json()
    assert "order-evidence-123" not in restored.query_observations[0].model_dump_json()
    assert not any("order-evidence-123" in m.content for m in restored.messages)
    if stage == "business_data":
        sample = restored.query_evidence[0]
        assert sample.event_id == ev.id and sample.cycle_number == 3
        assert sample.sql_fingerprint == ev.data["queries"][0]["sql_fingerprint"]
        assert sample.source == source and sample.datasource_id == "ds-prod"
        assert sample.rows == [{"id": "order-evidence-123"}]
    else:
        assert not restored.query_evidence


def test_stopped_batch_keeps_only_successful_prefix(tmp_path):
    class ReadAndStop:
        def available(self, _):
            return True

        def execute(self, session, query, stage, stop_requested):
            if query.name == "second":
                raise RuntimeInterruptedError("stopped")
            return QueryResult(query_name=query.name, columns=["id"], rows=[{"id": 17}],
                               returned_rows=1)

    reader = IncidentQueries(ReadAndStop(), None, None, lambda _: False, 2, 2, 1)
    s = IncidentSession(workspace=str(tmp_path), problem="检查明细")
    decision = IncidentDecision(
        status="query_required", query_stage="business_data", message="读取表状态",
        queries=[DataQuery(name=name, purpose="检查", sql="SELECT id FROM orders")
                 for name in ["first", "second"]],
    )
    with pytest.raises(RuntimeInterruptedError):
        reader.run(s, decision, SimpleNamespace(id="cmd"), None)
    assert [q.query_name for q in s.query_observations] == ["first"]
    assert [sample.query_name for sample in s.query_evidence] == ["first"]
    assert s.query_evidence[0].event_id == s.events[-1].id


def test_query_sample_is_skipped_for_inconsistent_result_name_or_source():
    query = DataQuery(name="prod_orders", purpose="核对生产订单", sql="select id from orders",
                      datasource_id="ds-prod")
    result = QueryResult(
        query_name="prod_orders", columns=["id"], rows=[], returned_rows=0,
        source=QuerySource(name="订单库", environment="测试", datasource_id="ds-test"),
    )
    assert capture_query_sample(query, result, event_id="read", cycle_number=1) is None
    result.query_name = "other_orders"
    result.source = None
    assert capture_query_sample(query, result, event_id="read", cycle_number=1) is None


def test_trace_progress_tracks_each_source_when_same_query_returns_changed_values(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="对比两库订单状态")
    queries = IncidentQueries(None, None, None, lambda _: False, 2, 2, 1)
    sources = [QuerySource(datasource_id=f"ds-{env}", environment=env, name="MES")
               for env in ("test", "prod")]
    decision = IncidentDecision(
        status="query_required", message="读取同一订单", query_stage="business_data",
        queries=[DataQuery(name="order_state", purpose="核对状态", datasource_id=s.datasource_id,
                           sql="SELECT status FROM orders WHERE id=:id", parameters={"id": 42})
                 for s in sources],
    )
    progress = []
    for test_value in ("hold", "hold", "ready", "ready"):
        results = [QueryResult(query_name="order_state", source=source, columns=["status"],
                               rows=[{"status": value}], returned_rows=1)
                   for source, value in zip(sources, (test_value, "pending"), strict=True)]
        queries._record_query_results(session, decision, results, "cmd")
        progress.append(trace_progress(session))
    first, repeated, changed, repeated_again = progress
    assert {source for source, _ in first} == {"ds-test", "ds-prod"}
    assert first == repeated and changed == repeated_again
    assert [source for source, _ in changed - first] == ["ds-test"]


def test_storage_limit_keeps_old_report_and_confirmed_evidence_before_unused_candidates(tmp_path):
    s = IncidentSession(workspace=str(tmp_path), problem="核对订单")
    query = DataQuery(name="details", purpose="取证", sql="SELECT id FROM orders")
    result = QueryResult(query_name="details", columns=["id"], rows=[{"id": 1}], returned_rows=1)
    store_query_samples(s, [query], [result], "previous-report")
    s.cycle_number += 1
    store_query_samples(s, [query], [result], "confirmed")
    s.trace = IncidentTrace(
        direct_cause="用户记录缺少明细",
        evidence=[{"kind": "query", "reference": "details", "event_id": "confirmed",
                   "verified": True}], next_step="核对写入方",
    )
    for i in range(MAX_QUERY_SAMPLES + 2):
        store_query_samples(s, [query], [result], str(i))
    events = [sample.event_id for sample in s.query_evidence]
    assert len(events) == MAX_QUERY_SAMPLES
    assert events[:2] == ["previous-report", "confirmed"]
    assert "0" not in events and events[-1] == str(MAX_QUERY_SAMPLES + 1)
