"""区域异常转开发集成用例的诊断阶段。宿主执行查询和证据核验，模型响应离线回放。"""

import hashlib
from pathlib import Path

from test_incident_flow import ScriptedStructuredRuntime

from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.incident.application import IncidentApplication
from autocoding_agent.incident.flow import IncidentEngine
from autocoding_agent.model.database.query import DataQuery
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.incident.trace import IncidentTrace, WriteLink
from autocoding_agent.model.investigation.assessment import WorkflowAssessment, WorkflowEvidence
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.runtime.activity import RuntimeActivity, RuntimeEventKind
from autocoding_agent.services.database.task_access import TaskDatabaseAccess


class AreaIncidentRuntime(ScriptedStructuredRuntime):
    incident_trace_version = 2
    investigation_entry_version = 1

    def run_structured_observed(self, turn, response_model, run_id, activity_sink):
        if not self.turns:
            for root, project in turn.root_projects.items():
                name = {"ace-one": "Screen.cs", "ace-two": "Repair.sql"}[project]
                content = (Path(root) / name).read_bytes()
                activity_sink(RuntimeActivity(
                    run_id=run_id, kind=RuntimeEventKind.TOOL_FINISHED, summary=f"Read {name}",
                    tool_name="Read", tool_use_id=f"read-{project}",
                    data={"project_id": project, "path": name, "is_error": False,
                          "content_sha256": hashlib.sha256(content).hexdigest()},
                ))
        return self.run_structured(turn, response_model)


def diagnose_case(
    tmp_path: Path, first: Path, second: Path, access: TaskDatabaseAccess,
    *, expanded: bool = False,
) -> IncidentSession:
    screen = WorkflowEvidence(kind="code", project_id="ace-one", reference="Screen.cs")
    writer = WorkflowEvidence(kind="code", project_id="ace-two", reference="Repair.sql")
    state = WorkflowEvidence(kind="query", project_id="ace-two", reference="target_state")
    operation = WorkflowEvidence(kind="query", project_id="ace-two", reference="write_audit")
    entry = InvestigationEntry(
        kind="code", state="confirmed", label="有效测试记录检查", source_paths=["Screen.cs"],
        data_object="test", data_source="ds-two", evidence=[screen],
        reason="页面对有效测试记录的检查与用户报告的报错一致。",
    )
    queries = [
        DataQuery(name=name, project_id="ace-two", datasource_id="ds-two", sql=sql,
                  parameters={"sn": "SN-001"}, purpose="核对异常序列号对应的状态和写入记录。")
        for name, sql in [
            ("target_state", "SELECT sn, row_id, is_valid, last_write_id, test_time "
                             "FROM test WHERE sn=:sn"),
            ("write_audit", "SELECT sn, operation, to_value, write_id, save_time "
                            "FROM writes WHERE sn=:sn"),
        ]
    ]
    inspect = IncidentDecision(status="query_required", message="核对返修保存流水。",
                               entry=entry, query_stage="business_data", queries=queries)
    reason = "返修保存按 SN 失效整组测试记录，使当前页面读不到有效记录。"
    conclusion = IncidentDecision(
        status="completed", entry=entry, message=reason, diagnosis=reason,
        recommended_actions=["将 Repair.sql 的更新范围限定到选中的测试行。"],
        assessment=WorkflowAssessment(
            phase="diagnosing_cause", reason="两行的最后写入编号均对应 W1。",
        ),
        trace=IncidentTrace(
            direct_basis="historical_write", cause_status="upstream_confirmed",
            direct_cause="SN-001 的两条测试行均已失效。", evidence=[screen, state],
            root_cause=reason, root_evidence=[writer, operation], next_step="",
            write_link=WriteLink(
                state_query="target_state", state_key="sn", state_effect="is_valid",
                state_time="test_time", state_event="last_write_id",
                operation_query="write_audit", operation_key="sn", operation_fact="operation",
                operation_effect="to_value", operation_time="save_time", operation_event="write_id",
            ),
        ),
    )
    runtime = AreaIncidentRuntime([inspect, conclusion, conclusion.model_copy(deep=True)])
    store = SQLiteIncidentStore(tmp_path / "state")
    roots = {"ace-one": str(first), "ace-two": str(second)}
    initial = {"ace-one": str(first)} if expanded else roots
    app = IncidentApplication(IncidentEngine(
        runtime, store, None, database_access=access, project_registry=roots,
    ))
    problem = "请调查 Screen.cs 对 SN-001 报缺少有效测试记录的原因。"
    if expanded:
        problem += "请同时核对 ace-two 的返修保存。"
    result = app.start(
        first, problem, project="ace-one", area_id="mes", candidate_project_ids=list(initial),
        authorized_roots=list(initial.values()), project_roots=initial,
        allowed_project_ids=list(roots),
    )
    session = app.get_session(result.session_id)
    assert session.can_remediate, f"跨项目诊断没有形成可交接方案：{result.message}"
    return session
