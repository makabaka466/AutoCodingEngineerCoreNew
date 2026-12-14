"""远程审批与诊断交接的真实应用门面契约，不触发外部模型或真实文件修改。"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest
from fastapi.testclient import TestClient
from test_agent_flows import _approval, _completed, _diagnosed_incident
from test_http_api import OTHER_TOKEN, applications, create, headers, server_config
from test_incident_tracing import TraceRuntime
from test_investigation_entry import entry, record_read

from autocoding_agent.config import Settings
from autocoding_agent.core.models import AgentDecision, AgentMode, AgentStatus, ApprovalScope
from autocoding_agent.incident.application import build_incident_application
from autocoding_agent.incident.models import IncidentDecision, IncidentSession, IncidentStatus
from autocoding_agent.model.database.query import DataQuery
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.model.investigation.assessment import WorkflowAssessment, WorkflowEvidence
from autocoding_agent.model.task.state import TaskState
from autocoding_agent.services.incident.query_report import incident_query_evidence
from autocoding_agent.services.incident.tracing import record_trace
from autocoding_api.http import create_app
from autocoding_api.store import QueueStore
from autocoding_api.worker import Worker


@pytest.fixture
def configured(tmp_path, development_knowledge):
    return server_config(tmp_path)


def diagnosed_source(config, client):
    job = create(client, workflow="incident")
    queue = QueueStore(config.data_dir)
    assert queue.claim()["id"] == job["job_id"]
    session = _diagnosed_incident(config.projects["demo"].workspace).model_copy(
        update={"id": job["task_id"]}
    )
    # 已完成的真实领域快照由原有 Store 保存；诊断引擎证据门槛由原有测试覆盖。
    from autocoding_api.service import ApiService

    ApiService(config).sessions["incident"].create(session)
    queue.finish(job["job_id"], "succeeded")
    return job


def approval_payload(view):
    return {"expected_version": view["version"],
            "approval_id": view["pending_approval"]["approval_id"],
            "scope": view["pending_approval"]["scope"]}


def trace_checkpoint(config, client, state, *, confirmed=True):
    """生成带真实源码指纹的可恢复领域快照；HTTP 与 Worker 走真实 SQLite 存储。"""
    job = create(client, workflow="incident")
    service = client.app.state.service
    assert service.queue.claim()["id"] == job["job_id"]
    workspace = config.projects["demo"].workspace
    session = IncidentSession(
        id=job["task_id"], workspace=str(workspace), problem="请求校验失败",
        task_state=state, trace_contract_version=1,
        trace_budget_exhausted=state == TaskState.PAUSED,
    )
    if confirmed:
        record_read(session, workspace)
        incident_entry = entry()
        trace = IncidentTrace(
            direct_cause="订单路由的校验分支拒绝该请求",
            next_step="核对上游请求的来源",
            evidence=incident_entry.evidence,
        )
        decision = IncidentDecision(
            status=IncidentStatus.NEEDS_INPUT, question="来自哪个入口？",
            message="已定位校验分支", entry=incident_entry, trace=trace,
        )
        assert record_trace(session, decision, job["job_id"])
        session.investigation_entry = incident_entry
        session.last_decision = decision
        session.status = decision.status
    service.sessions["incident"].create(session)
    service.queue.finish(job["job_id"], "succeeded")
    return job, f"/v1/tasks/{job['task_id']}"


@pytest.mark.parametrize("state", [TaskState.PAUSED, TaskState.WAITING_INPUT])
def test_finish_trace_idle_is_idempotent_delivers_solution_and_allows_handoff(configured, state):
    client = TestClient(create_app(configured))
    source, path = trace_checkpoint(configured, client, state)
    view = client.get(path, headers=headers()).json()
    assert view["available_actions"]["can_finish_trace"] and not view["can_remediate"]
    assert view["trace_budget_exhausted"] == (state == TaskState.PAUSED)
    intent = {"expected_version": view["version"], "cycle_number": view["cycle_number"]}
    finish = client.post(path + "/finish-trace", headers=headers("finish"), json=intent)
    assert finish.status_code == 202
    assert finish.json()["job_id"] != source["job_id"]
    apps, runtime = applications(configured, AgentDecision(
        status=AgentStatus.NEEDS_INPUT, message="请确认希望展示的提示文案。",
    ))
    worker = Worker(configured, apps)
    assert worker.run_once()
    final = client.get(path, headers=headers()).json()
    assert final["job"]["status"] == "succeeded" and final["state"] == "completed"
    assert final["can_remediate"] and not final["available_actions"]["can_finish_trace"]
    assert view["trace"]["direct_cause"] in final["summary"]
    assert not apps["incident"]._engine.runtime.turns

    reopened = TestClient(create_app(configured))
    replay = reopened.post(path + "/finish-trace", headers=headers("finish"), json=intent)
    assert replay.status_code == 202 and replay.json()["job_id"] == finish.json()["job_id"]
    assert not worker.run_once()
    handoff = reopened.post(path + "/remediation", headers=headers("handoff"), json={
        "expected_version": final["version"], "cycle_number": final["cycle_number"],
    })
    assert handoff.status_code == 202 and handoff.json()["task_id"] != source["task_id"]
    assert worker.run_once()
    development = reopened.get(
        f"/v1/tasks/{handoff.json()['task_id']}", headers=headers(),
    ).json()
    assert development["job"]["status"] == "succeeded"
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT]


def test_finish_trace_running_is_bound_to_owner_job_cycle_and_version(configured, monkeypatch):
    client = TestClient(create_app(configured))
    source, path = trace_checkpoint(configured, client, TaskState.WAITING_INPUT)
    view = client.get(path, headers=headers()).json()
    job = client.post(path + "/messages", headers=headers("continue"), json={
        "expected_version": view["version"], "message": "来自自动导入。",
    }).json()
    apps, _ = applications(configured, incident_decisions=[
        IncidentDecision(status=IncidentStatus.NEEDS_INPUT, question="批次号？", message="待核对"),
    ])
    runtime = apps["incident"]._engine.runtime
    started, release = Event(), Event()
    original = runtime.run_structured

    def wait_for_client(turn, response_model):
        started.set()
        assert release.wait(10)
        return original(turn, response_model)

    monkeypatch.setattr(runtime, "run_structured", wait_for_client)
    worker = Worker(configured, apps)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(worker.run_once)
        try:
            assert started.wait(10)
            view = client.get(path, headers=headers()).json()
            assert view["available_actions"]["can_finish_trace"]
            assert view["job"]["status"] == "running"
            intent = {"expected_version": view["version"], "cycle_number": view["cycle_number"],
                      "job_id": job["job_id"]}
            finish_path = path + "/finish-trace"
            foreign = client.post(finish_path, headers=headers("finish", OTHER_TOKEN), json=intent)
            assert foreign.status_code == 404
            for overrides in ({"job_id": None}, {"job_id": source["job_id"]},
                              {"cycle_number": view["cycle_number"] + 1},
                              {"expected_version": view["version"] + 1}):
                rejected = client.post(
                    finish_path, headers=headers("finish"), json={**intent, **overrides},
                )
                assert rejected.status_code == 409
            sessions = client.app.state.service.sessions["incident"]
            assert not sessions.database.stop_requested(source["task_id"])
            for _ in range(2):
                response = client.post(finish_path, headers=headers("finish"), json=intent)
                assert response.status_code == 202 and response.json()["job_id"] == job["job_id"]
            assert sessions.trace_finish_requested(source["task_id"], view["cycle_number"])
        finally:
            release.set()
        assert running.result(timeout=10)
    events = client.get(path + "/events", headers=headers()).json()["events"]
    assert sum(event["kind"] == "finish_trace_requested" for event in events) == 1
    final = client.get(path, headers=headers()).json()
    assert final["state"] == "completed" and final["can_remediate"]
    assert final["job"]["status"] == "succeeded"
    assert not sessions.database.stop_requested(source["task_id"])


def test_finish_trace_before_direct_cause_cannot_enqueue_an_operation(configured):
    client = TestClient(create_app(configured))
    job, path = trace_checkpoint(configured, client, TaskState.PAUSED, confirmed=False)
    view = client.get(path, headers=headers()).json()
    assert view["trace"] is None and not view["available_actions"]["can_finish_trace"]
    response = client.post(path + "/finish-trace", headers=headers("finish"), json={
        "expected_version": view["version"], "cycle_number": view["cycle_number"],
    })
    assert response.status_code == 409
    assert client.get(path, headers=headers()).json()["job"]["job_id"] == job["job_id"]


@pytest.mark.parametrize("match", [True, False])
def test_incident_query_detail_distinguishes_cited_and_executed_after_restart(configured, match):
    workspace = configured.projects["demo"].workspace
    (workspace / "handler.py").write_text("reject_on_hold()", encoding="utf-8")
    (workspace / "upstream.py").write_text("# unrelated", encoding="utf-8")
    path = workspace / "orders.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE orders (order_code TEXT, status TEXT, password TEXT)")
        db.executemany("INSERT INTO orders VALUES (?, ?, ?)", [
            ("BOX-7", "QA-HOLD-47", "never-show-this-value"), ("BOX-8", "UNCITED-89", "other"),
        ])
        db.commit()
    query = IncidentDecision(
        status="query_required", message="按业务键核对订单", query_stage="business_data",
        entry=entry(), queries=[DataQuery(
            name="target", purpose="核对现场状态",
            sql="SELECT order_code,status,password FROM orders WHERE order_code=:id",
            parameters={"id": "BOX-7" if match else "missing"},
        ), DataQuery(
            name="unused", purpose="核对其他候选",
            sql="SELECT status FROM orders WHERE order_code=:id", parameters={"id": "BOX-8"},
        )],
    )
    reason = "当前订单的状态触发校验" if match else "本次业务键没有匹配到订单"
    answer = IncidentDecision(
        status="completed", entry=entry(), message="已确认本次校验的原因。", diagnosis=reason,
        assessment=WorkflowAssessment(phase="diagnosing_cause", reason=reason),
        trace=IncidentTrace(cause_status="local_confirmed", direct_cause=reason,
                            direct_basis="database_state", next_step="", evidence=[
                                WorkflowEvidence(kind="code", reference="handler.py"),
                                WorkflowEvidence(kind="query", reference="target"),
                            ]),
    )
    followup = IncidentDecision(status="needs_input", message="请确认第二个异常。",
                                question="第二个异常发生在哪个班次？")
    runtime = TraceRuntime([query, answer, followup])
    runtime.incident_trace_version = 2
    application = build_incident_application(
        Settings(data_dir=configured.data_dir, hermes_skills_enabled=False),
        runtime=runtime, sqlite_path=path,
    )
    job = create(TestClient(create_app(configured)), workflow="incident")
    assert Worker(configured, {"incident": application}).run_once()
    client = TestClient(create_app(configured))
    url = "/v1/tasks/" + job["task_id"]
    assert client.get(url, headers=headers(token=OTHER_TOKEN)).status_code == 404
    task = client.get(url, headers=headers()).json()
    assert task["state"] == "completed", (task["job"], task["summary"])
    assert len(runtime.turns) == 2 and task["trace"]["cause_status"] == "local_confirmed"
    evidence = task["result"]["query_evidence"]
    assert [(item["query_name"], item["cited"]) for item in evidence] == [
        ("target", True), ("unused", False),
    ]
    assert evidence[0]["returned_rows"] == int(match)
    rows = evidence[0]["sample"]["rows"]
    if match:
        assert rows[0]["status"] == "QA-HOLD-47" and rows[0]["order_code"] == "BOX-7"
    else:
        assert rows == []
    assert application.outcome(job["task_id"]).query_evidence == evidence
    public = json.dumps(task)
    assert "never-show-this-value" not in public
    assert evidence[1]["sample"]["rows"] == [{"status": "UNCITED-89"}]
    assert "UNCITED-89" not in json.dumps(task["messages"])
    assert "QA-HOLD-47" not in json.dumps(task["messages"])
    session = application.get_session(job["task_id"])
    assert [item.query_name for item in session.query_evidence] == ["target", "unused"]
    assert "QA-HOLD-47" not in json.dumps([event.data for event in session.events])

    # 重开调查周期后，当前结果隔离，旧报告仍从原事件取样，不重新查库。
    application.send(job["task_id"], "再查另一个异常")
    reopened = application.get_session(job["task_id"])
    assert reopened.cycle_number == 2 and not incident_query_evidence(reopened)
    archive = next(ev for ev in reopened.events if "query_evidence_refs" in ev.data)
    assert reopened.messages[archive.data["report_message_index"]].role.value == "assistant"
    assert incident_query_evidence(reopened, completed_event=archive) == evidence


def test_diagnosis_to_review_modify_verify_is_remote_and_restartable(configured):
    client = TestClient(create_app(configured))
    source = diagnosed_source(configured, client)
    source_path = f"/v1/tasks/{source['task_id']}"
    diagnosed = client.get(source_path, headers=headers()).json()
    assert diagnosed["can_remediate"]
    handoff_path = source_path + "/remediation"
    handoff = {"expected_version": diagnosed["version"],
               "cycle_number": diagnosed["cycle_number"]}
    submitted = client.post(handoff_path, headers=headers("handoff-1"), json=handoff)
    assert submitted.status_code == 202, submitted.text
    job = submitted.json()
    assert job["task_id"] != source["task_id"]
    assert client.post(handoff_path, headers=headers("handoff-1"), json=handoff).json() == job
    assert client.post(handoff_path, headers=headers("handoff-2"), json=handoff).json() == job
    assert client.post(handoff_path, headers=headers("handoff-2"), json={
        **handoff, "expected_version": handoff["expected_version"] + 1
    }).status_code == 409

    apps, first_runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    worker = Worker(configured, apps)
    assert worker.run_once()
    repair_path = f"/v1/tasks/{job['task_id']}"
    review = client.get(repair_path, headers=headers()).json()
    assert review["state"] == "waiting_modify_approval"
    assert client.post(
        repair_path + "/messages", headers=headers("handoff-2"),
        json={"message": "换个问题", "expected_version": review["version"]},
    ).status_code == 409
    assert review["pending_approval"]["proposal"]["changes"][0]["path"]
    assert review["pending_approval"]["proposal"]["changes"][0]["current"]
    assert review["pending_approval"]["proposal"]["changes"][0]["proposed"]
    assert review["pending_approval"]["proposal"]["impact"]
    assert review["pending_approval"]["proposal"]["validation"]
    snapshot = apps["development"].get_session(job["task_id"]).pending_approval_snapshot
    assert review["pending_approval"]["review"] == {
        "snapshot_id": snapshot.id,
        "planned_paths": list(snapshot.planned_paths),
        "planned_changes": [
            item.model_dump(mode="json") for item in snapshot.planned_changes
        ],
        "requires_revision": False,
    }
    assert apps["development"].get_session(job["task_id"]).source_incident_key == (
        f"{source['task_id']}:{handoff['cycle_number']}"
    )
    assert first_runtime.turns[0].mode == AgentMode.INSPECT
    assert not list(configured.projects["demo"].workspace.iterdir())

    # API、Worker 均重建后，从持久化方案继续审批。
    next_apps, next_runtime = applications(
        configured, _approval(ApprovalScope.VERIFY), _completed()
    )
    restarted = TestClient(create_app(configured))
    review = restarted.get(repair_path, headers=headers()).json()
    modify = approval_payload(review)
    for index, changed in enumerate((
        {**modify, "expected_version": modify["expected_version"] + 1},
        {**modify, "scope": "verify"},
        {**modify, "approval_id": "0" * 64},
    )):
        assert restarted.post(
            repair_path + "/approve", headers=headers(f"bad-{index}"), json=changed
        ).status_code == 409
    accepted = restarted.post(repair_path + "/approve", headers=headers("approve-modify"),
                              json=modify)
    assert accepted.status_code == 202
    assert restarted.post(repair_path + "/approve", headers=headers("approve-modify"),
                          json=modify).json()["job_id"] == accepted.json()["job_id"]
    assert restarted.post(repair_path + "/approve", headers=headers("different-key"),
                          json=modify).status_code == 409
    second_worker = Worker(configured, next_apps)
    assert second_worker.run_once()
    assert next_runtime.turns[0].mode == AgentMode.IMPLEMENT
    assert restarted.post(repair_path + "/approve", headers=headers("approve-modify"),
                          json=modify).json()["status"] == "succeeded"
    verifying = restarted.get(repair_path, headers=headers()).json()
    assert verifying["state"] == "waiting_verify_approval"
    assert verifying["pending_approval"]["scope"] == "verify"
    assert verifying["pending_approval"]["approval_id"] != modify["approval_id"]
    stale = {**modify, "expected_version": verifying["version"]}
    assert restarted.post(repair_path + "/approve", headers=headers("stale"),
                          json=stale).status_code == 409
    approved_verify = restarted.post(repair_path + "/approve", headers=headers("approve-verify"),
                                     json=approval_payload(verifying))
    assert approved_verify.status_code == 202
    assert second_worker.run_once()
    done = restarted.get(repair_path, headers=headers()).json()
    assert done["state"] == "completed"
    assert done["pending_approval"] is None
    assert [turn.mode for turn in next_runtime.turns] == [AgentMode.IMPLEMENT, AgentMode.VERIFY]
    assert restarted.get(source_path, headers=headers()).json()["state"] == "completed"


def test_rejection_stays_read_only_and_does_not_reuse_approval(configured):
    apps, runtime = applications(
        configured, _approval(ApprovalScope.MODIFY),
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="只读说明"),
    )
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    worker.run_once()
    path = f"/v1/tasks/{job['task_id']}"
    view = client.get(path, headers=headers()).json()
    rejection = {**approval_payload(view), "reason": "先不要改代码"}
    response = client.post(path + "/reject", headers=headers("reject-1"), json=rejection)
    assert response.status_code == 202
    assert worker.run_once()
    assert client.get(path, headers=headers()).json()["pending_approval"] is None
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT, AgentMode.INSPECT]
    assert "先不要改代码" in runtime.turns[-1].user_message
    assert client.post(path + "/reject", headers=headers("reject-1"),
                       json=rejection).json()["job_id"] == response.json()["job_id"]
    assert client.post(path + "/approve", headers=headers("later"),
                       json=approval_payload(view)).status_code == 409


def test_selected_remediation_validates_option_and_preserves_job_after_restart(configured):
    client = TestClient(create_app(configured))
    source = diagnosed_source(configured, client)
    path = f"/v1/tasks/{source['task_id']}"
    view = client.get(path, headers=headers()).json()
    assert view["available_actions"]["can_remediate"] and view["can_remediate"]
    handoff = {"expected_version": view["version"], "cycle_number": view["cycle_number"]}
    for value, status in ((0, 422), (True, 422), (2, 409)):
        response = client.post(path + "/remediation", headers=headers("choice"),
                               json={**handoff, "solution_number": value})
        assert response.status_code == status
    chosen = {**handoff, "solution_number": 1}
    job = client.post(path + "/remediation", headers=headers("choice"), json=chosen).json()
    assert client.post(path + "/remediation", headers=headers("other"),
                       json=handoff).status_code == 409
    repair_path = f"/v1/tasks/{job['task_id']}"
    assert client.get(repair_path, headers=headers()).json()["available_actions"]["can_stop"]
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    assert Worker(configured, apps).run_once()
    assert apps["development"].get_session(job["task_id"]).source_solution_number == 1
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT]
    restarted = TestClient(create_app(configured))
    replay = restarted.post(path + "/remediation", headers=headers("choice"), json=chosen)
    assert replay.json()["job_id"] == job["job_id"]
    reviewed = restarted.get(repair_path, headers=headers()).json()
    assert reviewed["available_actions"]["can_approve"]
    assert reviewed["available_actions"]["can_reject"]
    assert not reviewed["available_actions"]["can_stop"]


def test_approval_is_rechecked_when_saved_proposal_changes_before_worker(configured):
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    worker.run_once()
    path = f"/v1/tasks/{job['task_id']}"
    view = client.get(path, headers=headers()).json()
    response = client.post(path + "/approve", headers=headers("approve"),
                           json=approval_payload(view))
    assert response.status_code == 202
    saved = worker.service.sessions["development"].load(job["task_id"])
    saved.pending_approval.proposal.changes[0].proposed = "另一项未审阅修改"
    worker.service.sessions["development"].save(saved)
    assert worker.run_once()
    assert worker.service.queue.job(response.json()["job_id"], "alice")["status"] == "failed"
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT]


def test_approval_version_is_checked_inside_application_after_worker_checks(
    configured, monkeypatch,
):
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    worker.run_once()
    path = f"/v1/tasks/{job['task_id']}"
    view = client.get(path, headers=headers()).json()
    response = client.post(path + "/approve", headers=headers("approve-race"),
                           json=approval_payload(view))
    assert response.status_code == 202
    application = apps["development"]
    original_approve = application.approve

    def approve_after_other_client_updates(session_id, *args, **kwargs):
        session = application.get_session(session_id)
        session.version += 1
        application._engine.sessions.save(session)
        return original_approve(session_id, *args, **kwargs)

    monkeypatch.setattr(application, "approve", approve_after_other_client_updates)
    assert worker.run_once()
    assert worker.service.queue.job(response.json()["job_id"], "alice")["status"] != "succeeded"
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT]


def test_saved_progress_events_are_cursor_based_and_owner_scoped(configured):
    apps, _ = applications(configured, AgentDecision(
        status=AgentStatus.NEEDS_INPUT, message="请补充页面"
    ))
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    worker.run_once()
    path = f"/v1/tasks/{job['task_id']}/events"
    assert client.get(path, headers=headers(token="b" * 40)).status_code == 404
    assert client.get(path + "?after=-1", headers=headers()).status_code == 422
    assert client.get(path + "?limit=101", headers=headers()).status_code == 422
    page = client.get(path + "?limit=2", headers=headers()).json()
    assert len(page["events"]) == 2
    assert [event["kind"] for event in page["events"]] == ["job_queued", "job_started"]
    restarted = TestClient(create_app(configured))
    later = restarted.get(path + f"?after={page['next_cursor']}", headers=headers()).json()
    assert later["events"] and later["events"][-1]["data"]["status"] == "succeeded"
    assert any(item["kind"] == "progress" for item in later["events"])
    assert all(item["id"] > page["next_cursor"] for item in later["events"])
    assert restarted.get(path + f"?after={later['next_cursor']}",
                         headers=headers()).json() == {
        "events": [], "next_cursor": later["next_cursor"]
    }
    assert "system_prompt" not in json.dumps(later)


def test_remediation_source_version_is_checked_again_before_execution(configured):
    client = TestClient(create_app(configured))
    source = diagnosed_source(configured, client)
    path = f"/v1/tasks/{source['task_id']}"
    view = client.get(path, headers=headers()).json()
    intent = {"expected_version": view["version"], "cycle_number": view["cycle_number"]}
    response = client.post(path + "/remediation", headers=headers("remediate"), json=intent)
    assert response.status_code == 202
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    session = apps["incident"].get_session(source["task_id"])
    session.version += 1
    apps["incident"]._engine.sessions.save(session)
    worker = Worker(configured, apps)
    assert worker.run_once()
    assert worker.service.queue.job(response.json()["job_id"], "alice")["status"] == "failed"
    assert not runtime.turns
    repair = worker.service.queue.task(response.json()["task_id"], "alice")
    assert worker.service.session(repair) is None


def test_same_incident_cycle_cannot_silently_reuse_a_different_diagnosis_version(configured):
    client = TestClient(create_app(configured))
    source = diagnosed_source(configured, client)
    path = f"/v1/tasks/{source['task_id']}"
    view = client.get(path, headers=headers()).json()
    original = {"expected_version": view["version"], "cycle_number": view["cycle_number"]}
    first = client.post(path + "/remediation", headers=headers("old"), json=original)
    assert first.status_code == 202
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    session = apps["incident"].get_session(source["task_id"])
    session.version += 1
    apps["incident"]._engine.sessions.save(session)
    updated = client.get(path, headers=headers()).json()
    assert updated["can_remediate"] and updated["cycle_number"] == view["cycle_number"]
    fresh = {"expected_version": updated["version"],
             "cycle_number": updated["cycle_number"]}
    assert client.post(path + "/remediation", headers=headers("new"), json=fresh).status_code == 409
    worker = Worker(configured, apps)
    assert worker.run_once()  # 旧操作无法基于变化后的诊断自动执行。
    retry = client.post(path + "/remediation", headers=headers("retry"), json=fresh)
    assert retry.status_code == 202
    assert retry.json()["task_id"] == first.json()["task_id"]
    assert worker.run_once()
    assert len(runtime.turns) == 1


def test_reconfigured_project_cannot_read_or_execute_existing_task(configured):
    client = TestClient(create_app(configured))
    job = create(client)
    moved = configured.data_dir.parent / "another-workspace"
    moved.mkdir()
    configured.projects["demo"].workspace = moved
    for endpoint in (f"/v1/tasks/{job['task_id']}", f"/v1/jobs/{job['job_id']}",
                     f"/v1/tasks/{job['task_id']}/events"):
        assert client.get(endpoint, headers=headers()).status_code == 403
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    assert Worker(configured, apps).run_once()
    assert not runtime.turns


def test_remediation_recovers_before_domain_session_was_created(configured):
    client = TestClient(create_app(configured))
    source = diagnosed_source(configured, client)
    view = client.get(f"/v1/tasks/{source['task_id']}", headers=headers()).json()
    response = client.post(
        f"/v1/tasks/{source['task_id']}/remediation", headers=headers("handoff"),
        json={"expected_version": view["version"], "cycle_number": view["cycle_number"]},
    )
    assert response.status_code == 202
    repair_id = response.json()["task_id"]
    queue = QueueStore(configured.data_dir)
    assert queue.claim()["id"] == response.json()["job_id"]
    queue.recover_interrupted()
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    recovery = client.post(
        f"/v1/tasks/{repair_id}/resume", headers=headers("recovery"),
        json={"expected_version": None},
    )
    assert recovery.status_code == 202
    assert Worker(configured, apps).run_once()
    assert client.get(f"/v1/tasks/{repair_id}", headers=headers()).json()[
        "state"
    ] == "waiting_modify_approval"
    assert len(runtime.turns) == 1 and runtime.turns[0].mode == AgentMode.INSPECT


def test_remediation_reuses_existing_domain_session_with_api_binding(configured):
    client = TestClient(create_app(configured))
    source = diagnosed_source(configured, client)
    apps, runtime = applications(
        configured, _approval(ApprovalScope.MODIFY), _approval(ApprovalScope.VERIFY)
    )
    incident = apps["incident"].get_session(source["task_id"])
    existing = apps["development"].start_incident_remediation(incident)
    assert existing.session_id != source["task_id"]
    view = client.get(f"/v1/tasks/{source['task_id']}", headers=headers()).json()
    response = client.post(
        f"/v1/tasks/{source['task_id']}/remediation", headers=headers("handoff"),
        json={"expected_version": view["version"], "cycle_number": view["cycle_number"]},
    )
    assert response.status_code == 202
    worker = Worker(configured, apps)
    assert worker.run_once()
    repair_id = response.json()["task_id"]
    assert worker.service.queue.domain_id(repair_id) == existing.session_id
    repair_path = f"/v1/tasks/{repair_id}"
    review = client.get(repair_path, headers=headers()).json()
    assert review["state"] == "waiting_modify_approval"
    assert len(runtime.turns) == 1
    approved = client.post(repair_path + "/approve", headers=headers("approved"),
                           json=approval_payload(review))
    assert approved.status_code == 202
    assert worker.run_once()
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT, AgentMode.IMPLEMENT]
    assert client.get(repair_path, headers=headers()).json()["state"] == "waiting_verify_approval"


def test_recovery_does_not_bind_a_different_solution_for_the_same_diagnosis(configured):
    client = TestClient(create_app(configured))
    source = diagnosed_source(configured, client)
    path = f"/v1/tasks/{source['task_id']}"
    view = client.get(path, headers=headers()).json()
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    incident = apps["incident"].get_session(source["task_id"])
    # 同一轮另一个终端已创建通用处理任务，当前请求明确选了一项。
    apps["development"].start_incident_remediation(incident)
    response = client.post(path + "/remediation", headers=headers("choose"), json={
        "expected_version": view["version"], "cycle_number": view["cycle_number"],
        "solution_number": 1,
    })
    assert response.status_code == 202
    job = response.json()
    worker = Worker(configured, apps)
    assert worker.service.queue.claim()["id"] == job["job_id"]
    worker.reconcile_finished_commands()
    assert worker.service.queue.job(job["job_id"], "alice")["status"] == "running"
    assert worker.service.queue.domain_id(job["task_id"]) == job["task_id"]
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT]


def test_restarted_worker_recognizes_approved_command_receipt(configured):
    apps, runtime = applications(
        configured, _approval(ApprovalScope.MODIFY), _approval(ApprovalScope.VERIFY)
    )
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    worker.run_once()
    path = f"/v1/tasks/{job['task_id']}"
    view = client.get(path, headers=headers()).json()
    approval = client.post(path + "/approve", headers=headers("approve"),
                           json=approval_payload(view)).json()
    claimed = worker.service.queue.claim()
    assert claimed["id"] == approval["job_id"]
    worker._execute(claimed)  # 领域回执已保存，模拟队列 finish 之前进程退出。
    restarted = Worker(configured, apps)
    restarted.reconcile_finished_commands()
    restarted.service.queue.recover_interrupted()
    assert restarted.service.queue.job(approval["job_id"], "alice")["status"] == "succeeded"
    assert [turn.mode for turn in runtime.turns] == [AgentMode.INSPECT, AgentMode.IMPLEMENT]
    assert not restarted.run_once()


def test_restarted_worker_recognizes_saved_remediation_without_rerunning(configured):
    client = TestClient(create_app(configured))
    source = diagnosed_source(configured, client)
    view = client.get(f"/v1/tasks/{source['task_id']}", headers=headers()).json()
    handoff = client.post(
        f"/v1/tasks/{source['task_id']}/remediation", headers=headers("handoff"),
        json={"expected_version": view["version"], "cycle_number": view["cycle_number"]},
    ).json()
    apps, runtime = applications(configured, _approval(ApprovalScope.MODIFY))
    worker = Worker(configured, apps)
    claimed = worker.service.queue.claim()
    assert claimed["id"] == handoff["job_id"]
    worker._execute(claimed)  # 修复方案已保存，但队列完成状态尚未写入。
    restarted = Worker(configured, apps)
    restarted.reconcile_finished_commands()
    restarted.service.queue.recover_interrupted()
    assert restarted.service.queue.job(handoff["job_id"], "alice")["status"] == "succeeded"
    assert len(runtime.turns) == 1
    assert client.get(f"/v1/tasks/{handoff['task_id']}", headers=headers()).json()[
        "state"
    ] == "waiting_modify_approval"
