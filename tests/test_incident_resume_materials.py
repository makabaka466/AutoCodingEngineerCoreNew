"""验证补充材料与恢复作为一次只读命令持久化。"""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_http_api import applications, create, headers, server_config
from test_search_recovery import BudgetRuntime

from autocoding_agent.config import Settings
from autocoding_agent.core.state_machine.machine import StaleTaskVersion
from autocoding_agent.incident.application import build_incident_application
from autocoding_agent.incident_attachments import IncidentAttachmentError
from autocoding_agent.model.conversation.message import MessageAttachment
from autocoding_agent.model.runtime.activity import RuntimeActivity, RuntimeEventKind
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.ports.runtime import RuntimeInterruptedError, RuntimeTurnTimeoutError
from autocoding_agent.services.task.recovery_context import recovery_context
from autocoding_api.http import create_app
from autocoding_api.worker import Worker


@pytest.mark.parametrize("timed_out", [False, True])
def test_only_model_deadline_preserves_read_progress_for_manual_resume(tmp_path, timed_out):
    class DeadlineRuntime(BudgetRuntime):
        def run_structured_observed(self, turn, response_model, run_id, event_sink):
            if not self.turns:
                self.turns.append(turn)
                event_sink(RuntimeActivity(
                    run_id=run_id, kind=RuntimeEventKind.TOOL_FINISHED, tool_name="Read",
                    tool_use_id="read-before-timeout", summary="Read Page.cs",
                    data={"path": "Page.cs", "is_error": False},
                ))
                error = RuntimeTurnTimeoutError if timed_out else RuntimeError
                raise error("model timeout")
            return super().run_structured_observed(turn, response_model, run_id, event_sink)

    settings = Settings(data_dir=tmp_path / "state")
    (tmp_path / "Page.cs").write_text("SaveBinding", encoding="utf-8")
    runtime = DeadlineRuntime()
    app = build_incident_application(settings=settings, runtime=runtime)
    outcome = app.start(tmp_path, "检查保存失败")
    assert len(runtime.turns) == 1
    app = build_incident_application(settings=settings, runtime=runtime)
    saved = app.get_session(outcome.session_id)
    assert any(e.data.get("tool_use_id") == "read-before-timeout" for e in saved.events)
    if not timed_out:
        assert saved.task_state == "failed" and saved.runs[-1].status == "failed"
        return
    assert saved.task_state == "paused" and saved.runs[-1].status == "interrupted"
    assert "模型超时" in outcome.message and "继续调查" in outcome.message
    assert app.resume(saved.id).task_state == "waiting_input"
    assert len(runtime.turns) == 2 and "Page.cs" in runtime.turns[-1].user_message
    assert app.get_session(saved.id).cycle_number == saved.cycle_number


@pytest.mark.parametrize("text", ["首次报错在仓位修改页面", ""])
def test_resume_carries_materials_once_after_restart(tmp_path, text):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "Page.cs").write_text("SaveBinding", encoding="utf-8")
    runtime = BudgetRuntime()
    settings = Settings(data_dir=tmp_path / "state")
    app = build_incident_application(settings=settings, runtime=runtime)
    paused = app.start(workspace, "查保存失败的原因")
    task = app.get_session(paused.session_id)
    assert task.task_state == "paused"
    app = build_incident_application(settings=settings, runtime=runtime)
    screenshot = tmp_path / "仓位.png"
    Image.new("RGB", (4, 4)).save(screenshot)
    image = MessageAttachment(
        name=screenshot.name, path=str(screenshot), media_type="image/png",
        size_bytes=screenshot.stat().st_size,
    )
    log = tmp_path / "sample.log"
    log.write_text("sample: warehouse failure", encoding="utf-8")
    attachment = MessageAttachment(
        name=log.name, path=str(log), media_type="text/plain", size_bytes=log.stat().st_size,
        kind="file",
    )
    with pytest.raises(StaleTaskVersion):
        app.resume(task.id, message=text, expected_version=task.version - 1)
    with pytest.raises(IncidentAttachmentError):
        app.resume(task.id, attachments=[image.model_copy(update={"size_bytes": 999})])
    assert app.get_session(task.id).messages == task.messages

    request = dict(message=text, attachments=[image, attachment],
                   expected_version=task.version, command_id=str(uuid4()))
    app.resume(task.id, **request)
    saved = app.get_session(task.id)
    assert saved.cycle_number == task.cycle_number and saved.task_state == "waiting_input"
    user = [m for m in saved.messages if m.role == "user"][-1]
    assert user.content == (text or "继续") and user.attachments == [image, attachment]
    turn = runtime.turns[-1]
    assert turn.mode == "inspect" and str(screenshot) in turn.user_message
    assert str(screenshot.parent) in turn.additional_dirs
    assert "warehouse failure" in turn.user_message
    assert json.dumps(str(workspace), ensure_ascii=False) in turn.user_message
    assert "查保存失败的原因" in turn.user_message
    assert turn.user_message.index(text or "图1") < turn.user_message.index("只读调查恢复摘要")
    assert len(runtime.turns) == 2
    assert app.resume(task.id, **request).session_id == task.id
    assert len(runtime.turns) == 2 and app.get_session(task.id).messages == saved.messages


def test_resume_brief_stays_bounded_and_keeps_unknown_operations(tmp_path):
    runtime = BudgetRuntime()
    app = build_incident_application(settings=Settings(data_dir=tmp_path/"state"), runtime=runtime)
    paused = app.start(tmp_path, "查入口")
    task = app.get_session(paused.session_id)
    for n in range(90):
        task.events.append(AgentEvent(
            type=EventType.TOOL_FINISHED, message="Read", correlation_id="run",
            data={"tool_name": "Read", "tool_use_id": str(n), "path": f"Page{n}.cs",
                  "content_sha256": "0" * 64, "is_error": False},
        ))
    brief = recovery_context(task, incident=True)
    assert len(brief) < 1800
    assert "Page89.cs" in brief and "Page10.cs" not in brief and "search-save" in brief


@pytest.mark.parametrize("file_still_exists", [True, False])
def test_interrupted_material_is_available_when_next_resume_is_empty(tmp_path, file_still_exists):
    class InterruptedSupplement(BudgetRuntime):
        def run_structured_observed(self, turn, response_model, run_id, event_sink):
            if len(self.turns) == 1:
                self.turns.append(turn)
                raise RuntimeInterruptedError("用户在模型回复前停止")
            return super().run_structured_observed(turn, response_model, run_id, event_sink)

    settings = Settings(data_dir=tmp_path/"state")
    runtime = InterruptedSupplement()
    app = build_incident_application(settings=settings, runtime=runtime)
    task_id = app.start(tmp_path, "查用户报错").session_id
    log = tmp_path/"first-failure.log"
    log.write_text("warehouse detail not found", encoding="utf-8")
    attachment = MessageAttachment(
        name=log.name, path=str(log), size_bytes=log.stat().st_size, media_type="text/plain",
        kind="file",
    )
    interrupted = app.resume(task_id, message="首次写入失败", attachments=[attachment])
    assert interrupted.task_state == "paused"
    if not file_still_exists:
        log.unlink()
    app = build_incident_application(settings=settings, runtime=runtime)
    assert app.resume(task_id).task_state == "waiting_input"
    turn = runtime.turns[-1]
    assert "首次写入失败" in turn.user_message
    assert ("warehouse detail not found" if file_still_exists else "已不可读") in turn.user_message
    users = [m for m in app.get_session(task_id).messages if m.role == "user"]
    assert users[-1].content == "继续" and not users[-1].attachments
    assert sum(m.content == "首次写入失败" for m in users) == 1


def test_http_resume_passes_supplement_through_durable_queue(tmp_path):
    config = server_config(tmp_path)
    client = TestClient(create_app(config))
    apps, _ = applications(config)
    runtime = BudgetRuntime()
    apps["incident"] = build_incident_application(
        settings=Settings(data_dir=config.data_dir), runtime=runtime,
    )
    Path(config.projects["demo"].workspace, "Page.cs").write_text("save", encoding="utf-8")
    worker = Worker(config, apps)
    job = create(client, workflow="incident")
    assert worker.run_once()
    task = apps["incident"].get_session(job["task_id"])
    url = f"/v1/tasks/{task.id}/resume"
    payload = {"expected_version": task.version, "message": "上游操作是仓位修改"}
    response = client.post(url, headers=headers("resume-with-note"), json=payload)
    assert response.status_code == 202
    claim = worker.service.queue.claim()
    worker._execute(claim)
    # 模拟领域恢复已完成、Worker 尚未确认队列即退出。重启只核对回执。
    Worker(config, apps).reconcile_finished_commands()
    assert payload["message"] in runtime.turns[-1].user_message
    replay = client.post(url, headers=headers("resume-with-note"), json=payload).json()
    assert replay["job_id"] == response.json()["job_id"] and replay["status"] == "succeeded"
    assert not worker.run_once()
