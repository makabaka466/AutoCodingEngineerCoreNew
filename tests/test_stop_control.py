"""两个流程可分别替换会话仓储和停止标记存储。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest

from autocoding_agent.adapters.capability_store import CapabilityStore
from autocoding_agent.adapters.execution_scheduler import ExecutionScheduler
from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
from autocoding_agent.adapters.json_session_store import JsonSessionStore
from autocoding_agent.core.policies import ExecutionPolicy
from autocoding_agent.core.state_machine.models import TaskState
from autocoding_agent.development.flow import AgentEngine
from autocoding_agent.incident.flow import IncidentEngine
from autocoding_agent.model.runtime.activity import RunStatus, RuntimeActivity, RuntimeEventKind
from autocoding_agent.skills.registry import SkillRegistry


class FileStopControl:
    def __init__(self, root: Path):
        self.root = root

    def request_stop(self, task_id: str):
        (self.root / task_id).touch()

    def stop_requested(self, task_id: str) -> bool:
        return (self.root / task_id).exists()

    def clear_stop(self, task_id: str):
        (self.root / task_id).unlink(missing_ok=True)


@pytest.mark.parametrize("workflow", ["development", "incident"])
def test_independent_stop_control_at_queue_and_runtime_boundaries(tmp_path, workflow):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scheduler = ExecutionScheduler(tmp_path / "scheduler", 1)
    control = FileStopControl(tmp_path)
    if workflow == "development":
        sessions = JsonSessionStore(tmp_path)
        runtime = Mock(spec_set=["run_observed"])
        stream = runtime.run_observed
        engine = AgentEngine(
            runtime, sessions, CapabilityStore(tmp_path / "caps"), SkillRegistry(),
            ExecutionPolicy(), "test", scheduler=scheduler, stop_control=control,
        )
    else:
        sessions = JsonIncidentStore(tmp_path)
        runtime = Mock(spec_set=["run_structured_observed"])
        stream = runtime.run_structured_observed
        engine = IncidentEngine(
            runtime, sessions, None, scheduler=scheduler, stop_control=control,
        )

    queued = Event()
    task_id = str(uuid4())

    def progress(event):
        if event.phase.value == "queued":
            queued.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with scheduler.acquire("git", "busy", workspace, write=True):
            future = pool.submit(
                engine.start, workspace, "定位问题", session_id=task_id, progress_sink=progress,
            )
            assert queued.wait(5)
            engine.request_stop(task_id)
            assert future.result(5).task_state == TaskState.PAUSED
    assert scheduler.status(workflow, task_id)["state"] == "cancelled"
    assert control.stop_requested(task_id)
    assert sessions.load(task_id).runs == []
    stream.assert_not_called()

    def stop_running(turn, *args):
        assert not control.stop_requested(task_id)
        run_id, sink = args[-2:]
        engine.request_stop(task_id)
        sink(RuntimeActivity(run_id=run_id, kind=RuntimeEventKind.HEARTBEAT, summary="waiting"))
        pytest.fail("运行中的停止请求应由活动回调抛出中断")

    stream.side_effect = stop_running
    assert engine.resume(task_id).task_state == TaskState.PAUSED
    stream.assert_called_once()
    assert sessions.load(task_id).runs[-1].status == RunStatus.INTERRUPTED

