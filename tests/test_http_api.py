"""HTTP 到真实应用门面的回归；模型用脚本替代，不访问真实模型或业务数据库。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_agent_flows import EditingScriptedRuntime, ScriptedRuntime
from test_git_version import git
from test_incident_flow import ScriptedStructuredRuntime

from autocoding_agent.application import build_application
from autocoding_agent.config import Settings
from autocoding_agent.core.models import (
    AgentDecision,
    AgentMode,
    AgentSession,
    AgentStatus,
    ApprovalRequest,
    ApprovalScope,
    ChangeProposal,
    ProposedChange,
)
from autocoding_agent.git_version import GitTarget
from autocoding_agent.incident.application import build_incident_application
from autocoding_agent.incident.models import IncidentDecision, IncidentSession, IncidentStatus
from autocoding_api.config import ServerConfig
from autocoding_api.http import create_app
from autocoding_api.service import ApiService
from autocoding_api.store import ApiError, QueueStore
from autocoding_api.worker import Worker, build_services, worker_lock

TOKEN = "a" * 40
OTHER_TOKEN = "b" * 40


def server_config(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return ServerConfig.model_validate({
        "data_dir": str(tmp_path / "data"),
        "projects": {"demo": {"workspace": str(workspace)},
                     "private": {"workspace": str(workspace)}},
        "users": {"alice": {"token": TOKEN, "projects": ["demo"]},
                  "bob": {"token": OTHER_TOKEN, "projects": ["demo", "private"]}},
    })


@pytest.fixture
def configured(tmp_path):
    return server_config(tmp_path)


def headers(key="request-1", token=TOKEN):
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": key}


def create(client, *, workflow="development", key="request-1", project="demo"):
    response = client.post("/v1/tasks", headers=headers(key), json={
        "workflow": workflow, "project_id": project, "message": "请先调查异常",
    })
    assert response.status_code == 202, response.text
    return response.json()


def applications(config, *decisions, incident_decisions=()):
    settings = Settings(data_dir=config.data_dir, hermes_skills_enabled=False)
    runtime = EditingScriptedRuntime(
        *decisions, write_paths=["src/upload_service.py"],
    )
    incident_runtime = ScriptedStructuredRuntime(incident_decisions)
    return {"development": build_application(settings, runtime=runtime),
            "incident": build_incident_application(settings, runtime=incident_runtime)}, runtime


@pytest.mark.parametrize("workflow", ["development", "incident"])
def test_wrong_source_copy_prompts_before_starting_a_task(configured, workflow):
    workspace = configured.projects["demo"].workspace
    wrong_file = workspace.parent / "workspace-copy" / "StorageScan.cs"
    apps, _ = applications(configured)
    with pytest.raises(ValueError, match="修改工作目录"):
        apps[workflow].start(workspace, str(wrong_file))
    assert not apps[workflow].list_sessions()

    client = TestClient(create_app(configured))
    payload = {"workflow": workflow, "project_id": "demo", "message": str(wrong_file)}
    response = client.post("/v1/tasks", headers=headers(), json=payload)
    assert response.status_code == 422 and "工作目录" in response.json()["detail"]
    assert str(workspace) not in response.json()["detail"]
    assert not QueueStore(configured.data_dir).claim()
    payload["message"] = str(workspace / "StorageScan.cs")
    assert client.post("/v1/tasks", headers=headers(), json=payload).status_code == 202


def test_http_auth_scope_and_input_boundaries(configured):
    client = TestClient(create_app(configured))
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 503
    QueueStore(configured.data_dir).worker_heartbeat()
    assert client.get("/readyz").status_code == 200
    with sqlite3.connect(QueueStore(configured.data_dir).path) as db:
        db.execute("UPDATE service_state SET updated_at='2000-01-01T00:00:00+00:00'")
    assert client.get("/readyz").status_code == 503
    assert client.get("/v1/projects").status_code == 401
    assert client.get("/v1/projects", headers=headers(token="wrong")).status_code == 401
    response = client.get("/v1/projects", headers=headers())
    assert response.json() == {"projects": [{"project_id": "demo"}]}
    payload = {"workflow": "incident", "project_id": "private", "message": "问题"}
    assert client.post("/v1/tasks", headers=headers(), json=payload).status_code == 403
    payload["project_id"] = "demo"
    payload["workspace"] = "C:/Windows"
    assert client.post("/v1/tasks", headers=headers(), json=payload).status_code == 422
    del payload["workspace"]
    payload["message"] = " "
    assert client.post("/v1/tasks", headers=headers(), json=payload).status_code == 422
    payload["message"] = "x" * 20001
    assert client.post("/v1/tasks", headers=headers(), json=payload).status_code == 422
    assert client.get("/v1/tasks/not-a-uuid", headers=headers()).status_code == 422
    assert client.post("/v1/tasks", headers={"Authorization": f"Bearer {TOKEN}"},
                       json=payload).status_code == 422
    assert "/v1/tasks/{task_id}/messages" in client.get("/openapi.json").json()["paths"]


def test_incident_area_scopes_roots_and_preferred_to_user(tmp_path):
    first_workspace = tmp_path / "first"
    second_workspace = tmp_path / "second"
    first_workspace.mkdir()
    second_workspace.mkdir()
    config = ServerConfig.model_validate({
        "data_dir": str(tmp_path / "data"),
        "projects": {"demo": {"workspace": str(first_workspace)},
                     "private": {"workspace": str(second_workspace)}},
        "areas": {"vehicle": ["demo", "private"]},
        "users": {"alice": {"token": TOKEN, "projects": ["demo"]},
                  "bob": {"token": OTHER_TOKEN, "projects": ["demo", "private"]}},
    })
    client = TestClient(create_app(config))

    response = client.post("/v1/tasks", headers=headers(), json={
        "workflow": "incident", "area_id": "vehicle", "message": "数据不对",
    })
    assert response.status_code == 202, response.text
    task = client.get(f"/v1/tasks/{response.json()['task_id']}", headers=headers()).json()
    assert task["project_id"] == "demo"

    job = QueueStore(config.data_dir).claim()
    assert job["payload"]["preferred_project_ids"] == []
    assert job["payload"]["candidate_project_ids"] == ["demo"]
    assert job["payload"]["authorized_roots"] == [str(first_workspace.resolve())]
    assert job["payload"]["project_roots"] == {"demo": str(first_workspace.resolve())}

    primary = client.post("/v1/tasks", headers=headers(key="request-5", token=OTHER_TOKEN), json={
        "workflow": "incident", "area_id": "vehicle",
        "project_id": "private", "message": "数据不对",
    })
    assert primary.status_code == 202, primary.text
    selected = QueueStore(config.data_dir).claim()
    assert selected["payload"]["candidate_project_ids"] == ["private", "demo"]
    assert selected["payload"]["authorized_roots"] == [
        str(second_workspace.resolve()), str(first_workspace.resolve()),
    ]

    blocked = client.post("/v1/tasks", headers=headers(key="request-2"), json={
        "workflow": "incident", "area_id": "vehicle",
        "preferred_project_ids": ["private"], "message": "数据不对",
    })
    assert blocked.status_code == 403

    missing = client.post("/v1/tasks", headers=headers(key="request-3"), json={
        "workflow": "incident", "area_id": "missing", "message": "数据不对",
    })
    assert missing.status_code == 422

    development = client.post("/v1/tasks", headers=headers(key="request-4"), json={
        "workflow": "development", "area_id": "vehicle", "message": "改代码",
    })
    assert development.status_code == 422

    # 调用人有权访问的区域外项目路径不应在创建阶段被误拦；扩展仍由引擎按线索执行。
    cross = client.post(
        "/v1/tasks", headers=headers(key="request-6", token=OTHER_TOKEN), json={
            "workflow": "incident", "area_id": "vehicle",
            "message": f"请检查 {second_workspace / 'Order.cs'} 的状态",
        },
    )
    assert cross.status_code == 202, cross.text

    forbidden = client.post("/v1/tasks", headers=headers(key="request-7"), json={
        "workflow": "incident", "area_id": "vehicle",
        "message": f"请检查 {second_workspace / 'Order.cs'} 的状态",
    })
    assert forbidden.status_code == 422


def test_worker_area_scope_only_narrows_existing_authorization(tmp_path):
    first_workspace = tmp_path / "first"
    second_workspace = tmp_path / "second"
    first_workspace.mkdir()
    second_workspace.mkdir()
    config = ServerConfig.model_validate({
        "data_dir": str(tmp_path / "data"),
        "projects": {"demo": {"workspace": str(first_workspace)},
                     "private": {"workspace": str(second_workspace)}},
        "areas": {"vehicle": ["demo", "private"]},
        "users": {"alice": {"token": TOKEN, "projects": ["demo"]}},
    })
    worker = Worker(config, {})
    task = {"owner": "alice", "project_id": "demo"}

    roots, candidates, preferred, project_roots = worker._area_scope(task, {
        "candidate_project_ids": ["demo", "private"],
        "authorized_roots": [str(first_workspace), str(second_workspace)],
        "preferred_project_ids": ["private"],
    }, "vehicle")

    assert candidates == ["demo"]
    assert roots == [str(first_workspace.resolve())]
    assert preferred == []
    assert project_roots == {"demo": str(first_workspace.resolve())}


def test_task_and_job_are_owned_even_with_shared_project(configured):
    client = TestClient(create_app(configured))
    job = create(client)
    for path in (f"/v1/tasks/{job['task_id']}", f"/v1/jobs/{job['job_id']}"):
        assert client.get(path, headers=headers(token=OTHER_TOKEN)).status_code == 404
        assert client.get(path, headers=headers()).status_code == 200


def test_creation_is_atomic_durable_and_concurrent_retries_are_idempotent(configured):
    service = ApiService(configured)
    payload = {"workflow": "development", "project_id": "demo", "message": "调查"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = list(pool.map(lambda _: service.create("alice", "same", payload), range(12)))
    assert len({job["job_id"] for job in jobs}) == 1
    restarted = ApiService(configured)
    job = restarted.queue.claim()
    assert job["task_id"] == jobs[0]["task_id"]
    assert restarted.queue.claim() is None
    with pytest.raises(ApiError, match="幂等键"):
        service.create("alice", "same", {**payload, "message": "不同操作"})


def test_http_development_start_and_send_preserve_core_contract(configured):
    apps, runtime = applications(
        configured, AgentDecision(status=AgentStatus.NEEDS_INPUT, message="请说明预期"),
        AgentDecision(status=AgentStatus.COMPLETED, message="完成只读核验"),
    )
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    initial = client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()
    assert initial["version"] is None and initial["job"]["status"] == "queued"
    assert runtime.turns == []
    assert worker.run_once()
    view = client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()
    assert view["state"] == "waiting_input"
    assert view["summary"] == "请说明预期"
    assert view["job"]["progress"] is not None
    assert apps["development"].get_session(job["task_id"]).id == job["task_id"]
    assert str(configured.data_dir) not in json.dumps(view)
    path = f"/v1/tasks/{job['task_id']}/messages"
    payload = {"message": "预期信息", "expected_version": view["version"]}
    response = client.post(path, headers=headers("reply-1"), json=payload)
    assert response.status_code == 202
    assert client.post(path, headers=headers("reply-2"), json=payload).status_code == 409
    assert worker.run_once()
    # 已完成后重试旧版本的同一请求，仍返回原 job，不执行第二次。
    retry = client.post(path, headers=headers("reply-1"), json=payload)
    assert retry.json()["job_id"] == response.json()["job_id"]
    assert retry.json()["status"] == "succeeded"
    assert not worker.run_once()
    assert len(runtime.turns) == 2
    assert all(turn.mode == AgentMode.INSPECT for turn in runtime.turns)
    final = client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()
    assert final["state"] == "completed"


def test_http_git_preview_publish_and_manual_sync(configured, tmp_path):
    workspace = configured.projects["demo"].workspace
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare")
    git(workspace, "init", "-b", "main")
    git(workspace, "config", "user.name", "Test User")
    git(workspace, "config", "user.email", "test@example.invalid")
    (workspace / "file.txt").write_text("initial", encoding="utf-8")
    git(workspace, "add", "--all")
    git(workspace, "commit", "-m", "initial")
    git(workspace, "push", str(remote), "HEAD:refs/heads/main")
    configured.projects["demo"].git_remote = str(remote)
    configured.projects["demo"].git_branch = "main"
    target = {str(workspace): GitTarget(workspace, str(remote), "main")}
    settings = Settings(data_dir=configured.data_dir, hermes_skills_enabled=False)
    apps = {
        "development": build_application(
            settings, runtime=ScriptedRuntime(
                AgentDecision(status=AgentStatus.COMPLETED, message="检查完成")
            ), git_targets=target,
        ),
        "incident": build_incident_application(
            settings, runtime=ScriptedStructuredRuntime([]), git_targets=target,
        ),
    }
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    assert worker.run_once()
    view = client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()
    assert view["state"] == "completed"
    (workspace / "file.txt").write_text("changed", encoding="utf-8")
    preview_path = f"/v1/tasks/{job['task_id']}/git-preview"
    preview = client.get(preview_path, headers=headers()).json()
    assert preview["files"] == ["file.txt"]
    publish_path = f"/v1/tasks/{job['task_id']}/git-publish"
    body = {"expected_version": view["version"], "fingerprint": preview["fingerprint"],
            "summary": "update file"}
    publish = client.post(publish_path, headers=headers("git-push"), json=body)
    assert publish.status_code == 202
    assert worker.run_once()
    pushed = git(remote, "rev-parse", "refs/heads/main")
    assert pushed == git(workspace, "rev-parse", "HEAD")
    assert client.get(
        f"/v1/jobs/{publish.json()['job_id']}", headers=headers(),
    ).json()["progress"]["commit"] == pushed
    sync_path = f"/v1/tasks/{job['task_id']}/git-sync"
    assert client.post(sync_path, headers=headers("git-sync"), json={
        "expected_version": view["version"]
    }).status_code == 202
    assert worker.run_once()


def test_http_incident_uses_real_facade_and_returns_concise_result(configured):
    apps, _ = applications(configured, incident_decisions=[
        IncidentDecision(
            status=IncidentStatus.NEEDS_INPUT, message="需要页面名称", question="哪个页面？"
        )
    ])
    client = TestClient(create_app(configured))
    job = create(client, workflow="incident")
    assert Worker(configured, apps).run_once()
    session = apps["incident"].get_session(job["task_id"])
    assert session.source == "api"
    view = client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()
    assert view["state"] == "waiting_input"
    assert view["result"]["question"] == "哪个页面？"
    assert "query_observations" not in view
    assert "runtime_session_id" not in view


def test_plain_messages_never_approve_changes(configured):
    proposal = ChangeProposal(
        summary="修复",
        changes=[ProposedChange(path="app.py", area="查询", current="旧", proposed="新")],
        expected_result="结果正确", impact=["仅查询"], validation=["核验"],
    )
    decision = AgentDecision(
        status=AgentStatus.APPROVAL_REQUIRED, message="请确认方案",
        approval=ApprovalRequest(scope=ApprovalScope.MODIFY, reason="需要修复", proposal=proposal),
    )
    apps, runtime = applications(configured, decision, decision)
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    worker.run_once()
    view = client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()
    assert view["state"] == "waiting_modify_approval"
    assert view["result"]["approval"]["proposal"]["changes"][0]["path"] == "app.py"
    response = client.post(f"/v1/tasks/{job['task_id']}/messages", headers=headers("yes"), json={
        "message": "同意", "expected_version": view["version"],
    })
    assert response.status_code == 202
    worker.run_once()
    assert all(turn.mode == AgentMode.INSPECT for turn in runtime.turns)
    # 只有明确提交完整方案标识与范围的专用请求才可能批准。
    assert client.post(f"/v1/tasks/{job['task_id']}/approve", headers=headers()).status_code == 422


@pytest.mark.parametrize("with_session", [False, True])
def test_interrupted_claim_requires_explicit_recovery_and_keeps_queued_jobs(
    configured, with_session,
):
    apps, runtime = applications(
        configured, AgentDecision(status=AgentStatus.NEEDS_INPUT, message="中断前的结果"),
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="恢复后的核验"),
    )
    client = TestClient(create_app(configured))
    first = create(client)
    second = create(client, key="second")
    queue = QueueStore(configured.data_dir)
    claim = queue.claim()
    if with_session:
        # 模拟领域结果已保存、队列尚未确认时进程退出。
        Worker(configured, apps)._execute(claim)
    queue.recover_interrupted()
    worker = Worker(configured, apps)
    assert worker.run_once()  # 只执行未领取的 second
    assert worker.service.queue.job(second["job_id"], "alice")["status"] == "succeeded"
    assert not worker.run_once()
    view = client.get(f"/v1/tasks/{first['task_id']}", headers=headers()).json()
    assert view["recovery_required"]
    message = {"message": "继续", "expected_version": view["version"] or 0}
    assert client.post(f"/v1/tasks/{first['task_id']}/messages", headers=headers("continue"),
                       json=message).status_code == 409
    response = client.post(f"/v1/tasks/{first['task_id']}/resume", headers=headers("recover"),
                           json={"expected_version": view["version"]})
    assert response.status_code == 202, response.text
    assert worker.run_once()
    assert len(runtime.turns) == (3 if with_session else 2)
    assert all(turn.mode == AgentMode.INSPECT for turn in runtime.turns)


@pytest.mark.parametrize("workflow", ["development", "incident"])
def test_explicit_recovery_after_session_creation_before_runtime(configured, workflow):
    apps, _ = applications(
        configured, AgentDecision(status=AgentStatus.NEEDS_INPUT, message="重新核验"),
        incident_decisions=[
            IncidentDecision(
                status=IncidentStatus.NEEDS_INPUT,
                message="重新核验", question="请提供页面名称",
            )
        ],
    )
    client = TestClient(create_app(configured))
    job = create(client, workflow=workflow)
    queue = QueueStore(configured.data_dir)
    queue.claim()
    workspace = str(configured.projects["demo"].workspace)
    if workflow == "development":
        session = AgentSession(id=job["task_id"], workspace=workspace, goal="调查")
    else:
        session = IncidentSession(id=job["task_id"], workspace=workspace, problem="调查")
    ApiService(configured).sessions[workflow].create(session)
    queue.recover_interrupted()
    view = client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()
    assert view["recovery_required"] and view["version"] == 0
    response = client.post(
        f"/v1/tasks/{job['task_id']}/resume", headers=headers("recovery"),
        json={"expected_version": 0},
    )
    assert response.status_code == 202, response.text
    Worker(configured, apps).run_once()
    assert queue.job(response.json()["job_id"], "alice")["status"] == "succeeded"
    assert client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()[
        "state"
    ] == "waiting_input"


def test_version_is_rechecked_before_execution(configured):
    apps, runtime = applications(configured, AgentDecision(
        status=AgentStatus.NEEDS_INPUT, message="补充信息"
    ))
    client = TestClient(create_app(configured))
    job = create(client)
    worker = Worker(configured, apps)
    worker.run_once()
    view = client.get(f"/v1/tasks/{job['task_id']}", headers=headers()).json()
    response = client.post(f"/v1/tasks/{job['task_id']}/messages", headers=headers("reply"), json={
        "message": "新消息", "expected_version": view["version"],
    })
    assert response.status_code == 202
    store = worker.service.sessions["development"]
    session = store.load(job["task_id"])
    session.version += 1
    store.save(session)
    worker.run_once()
    assert worker.service.queue.job(response.json()["job_id"], "alice")["status"] == "failed"
    assert len(runtime.turns) == 1


def test_worker_error_is_sanitized_and_not_automatically_retried(configured):
    class BrokenApplication:
        def start(self, *args, **kwargs):
            raise RuntimeError("password=super-secret C:/private/key")

    service = ApiService(configured)
    job = service.create("alice", "one", {
        "workflow": "development", "project_id": "demo", "message": "调查",
    })
    worker = Worker(configured, {"development": BrokenApplication()})
    assert worker.run_once()
    result = service.queue.job(job["job_id"], "alice")
    assert result["status"] == "recovery_required"
    assert "super-secret" not in json.dumps(result)
    assert not worker.run_once()


def test_only_one_worker_process_can_hold_lock(configured):
    script = (
        "import sys; from pathlib import Path; from autocoding_api.worker import worker_lock\n"
        "try:\n with worker_lock(Path(sys.argv[1])): pass\n"
        "except RuntimeError: sys.exit(42)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    with worker_lock(configured.data_dir):
        blocked = subprocess.run([sys.executable, "-c", script, str(configured.data_dir)],
                                 env=env, capture_output=True, timeout=20)
        assert blocked.returncode == 42, blocked.stderr
    released = subprocess.run([sys.executable, "-c", script, str(configured.data_dir)],
                              env=env, capture_output=True, timeout=20)
    assert released.returncode == 0, released.stderr


@pytest.mark.parametrize(
    "change", ["short_token", "duplicate_token", "unknown_project", "relative", "placeholder"]
)
def test_invalid_server_config_is_rejected(configured, change):
    data = configured.model_dump(mode="json")
    # SecretStr 的导出掩码不是原始 Token。
    data["users"]["alice"]["token"] = TOKEN
    data["users"]["bob"]["token"] = OTHER_TOKEN
    if change == "short_token":
        data["users"]["alice"]["token"] = "short"
    elif change == "duplicate_token":
        data["users"]["bob"]["token"] = TOKEN
    elif change == "unknown_project":
        data["users"]["alice"]["projects"] = ["missing"]
    elif change == "placeholder":
        data["users"]["alice"]["token"] = "REPLACE_WITH_REAL_TOKEN_OF_AT_LEAST_32_CHARS"
    else:
        data["data_dir"] = "relative"
    with pytest.raises(ValidationError):
        ServerConfig.model_validate(data)


def test_worker_bootstrap_without_database_does_not_call_model(configured, monkeypatch):
    monkeypatch.setenv("AUTO_CODING_HERMES_SKILLS_ENABLED", "false")
    monkeypatch.delenv("AUTO_CODING_INCIDENT_SQLITE_PATH", raising=False)
    services = build_services(configured)
    assert set(services) == {"development", "incident"}
    assert services["development"].list_sessions() == []
    assert services["incident"].list_sessions() == []
