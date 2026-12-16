"""识图与推理共用同一 CLI 适配器时，权限、模型和预算按当前调用生效。"""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest
from test_claude_runtime import _option_value, _settings, _turn

from autocoding_agent.adapters.claude_code import ClaudeCodeError, ClaudeCodeRuntime
from autocoding_agent.core.models import AgentDecision
from autocoding_agent.ports.runtime import RuntimePolicyBlockedError


@pytest.fixture
def vision(tmp_path):
    turn = _turn(tmp_path)
    folder = tmp_path / "private image set"
    folder.mkdir()
    for index in (1, 2):
        image = folder / f"image_{index}.png"
        image.write_bytes(b"image")
        turn.attachment_paths.append(str(image))
    turn.workspace = str(folder)
    turn.capability_dir = None
    turn.model_override = "vision-test"
    turn.vision_only = True
    return turn


def test_concurrent_models_isolate_environments_and_permissions(tmp_path, vision, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_MODEL", "parent")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "other-provider")
    both_started = Barrier(2)
    reason = _turn(tmp_path)
    reason.model_override = "reason-test"
    vision.environment = {"ANTHROPIC_AUTH_TOKEN": "fake", "ANTHROPIC_MODEL": "stale"}
    vision.permission_mode = "bypassPermissions"
    vision.tools.append("Bash")

    def runner(command, **kwargs):
        both_started.wait(timeout=10)
        assert os.environ["ANTHROPIC_MODEL"] == "parent"
        model = _option_value(command, "--model")
        assert kwargs["env"]["ANTHROPIC_MODEL"] == model
        if model == "vision-test":
            assert kwargs["env"]["ANTHROPIC_AUTH_TOKEN"] == "fake"
            assert "ANTHROPIC_API_KEY" not in kwargs["env"]
            assert _option_value(command, "--tools") == "Read"
            assert _option_value(command, "--permission-mode") == "dontAsk"
            rules = command[command.index("--allowedTools") + 1:
                            command.index("--append-system-prompt-file")]
            assert rules == ["Read(./image_1.png)", "Read(./image_2.png)"]
            assert "--no-session-persistence" in command and "--restricted" in command
            assert "--resume" not in command and "--add-dir" not in command
            assert _option_value(command, "--mcp-config") == '{"mcpServers":{}}'
        else:
            assert model == "reason-test"
            assert "--no-session-persistence" not in command
            assert "--max-turns" not in command and "--add-dir" in command
        return subprocess.CompletedProcess(command, 0, json.dumps({
            "session_id": model, "structured_output": {"status": "completed", "message": model},
        }))

    runtime = ClaudeCodeRuntime(_settings(tmp_path), runner=runner)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(runtime.run, [vision, reason]))
    assert [r.decision.message for r in results] == ["vision-test", "reason-test"]
    assert runtime.settings.claude_model == "deepseek-test"
    assert vision.environment["ANTHROPIC_MODEL"] == "stale"


@pytest.mark.parametrize("misuse", ["session", "mount", "extra", "outside", "metadata", "empty"])
def test_vision_rejects_nonisolated_inputs_before_launch(tmp_path, vision, misuse):
    if misuse == "session":
        vision.runtime_session_id = "previous"
    elif misuse == "mount":
        vision.additional_dirs = [str(tmp_path)]
    elif misuse == "extra":
        (Path(vision.workspace) / "private.txt").write_text("private", encoding="utf-8")
    elif misuse == "outside":
        vision.attachment_paths = [str(tmp_path / "photo.png")]
    elif misuse == "metadata":
        vision.root_projects = {str(tmp_path): "A"}
    else:
        vision.attachment_paths.clear()
    runner = Mock()
    with pytest.raises(ClaudeCodeError, match="识图"):
        ClaudeCodeRuntime(_settings(tmp_path), runner=runner).run(vision)
    runner.assert_not_called()


def _replay(tmp_path, events):
    def popen(command, **kwargs):
        assert _option_value(command, "--model") == kwargs["env"]["ANTHROPIC_MODEL"]
        encoded = "\n".join(json.dumps(item) for item in events)
        return subprocess.Popen([sys.executable, "-c", f"print({encoded!r})"], **kwargs)

    return ClaudeCodeRuntime(_settings(tmp_path, agent_max_model_calls_per_run=10),
                             popen_factory=popen)


def test_vision_evidence_requires_image_block_and_matching_read(tmp_path, vision):
    events = []
    for index in (1, 0):
        events.extend([
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Read", "id": str(index),
                 "input": {"file_path": vision.attachment_paths[index]}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": str(index),
                 "content": [{"type": "image" if index == 1 else "text"}]},
            ]}},
        ])
    events.extend([
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "StructuredOutput", "id": "return", "input": {}},
        ]}},
        {"type": "result", "session_id": "real-id",
         "structured_output": {"status": "completed", "message": "done"}},
    ])
    activities = []
    _replay(tmp_path, events).run_structured_observed(vision, AgentDecision, "r", activities.append)
    assert [(event.data["image_number"], event.data["image_delivered"]) for event in activities
            if "image_delivered" in event.data] == [(2, True), (1, False)]


def test_vision_does_not_accept_another_read(tmp_path, vision):
    events = [{"type": "assistant", "message": {"content": [{
        "type": "tool_use", "name": "Read", "id": "bad",
        "input": {"file_path": str(tmp_path / "other.png")},
    }]}}]
    with pytest.raises(RuntimePolicyBlockedError, match="图片范围"):
        _replay(tmp_path, events).run_observed(vision, "run", lambda event: None)


def test_remaining_turn_budget_is_shared_between_roles(tmp_path, vision):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("role", encoding="utf-8")
    events = [{"type": "assistant", "message": {"content": []}}] * 3
    runtime = _replay(tmp_path, events)
    for turn in (vision, _turn(tmp_path)):
        turn.model_call_offset = 8
        turn.cost_offset_usd = 0.25
        command = runtime.build_command(turn, system_prompt_file=prompt)
        assert _option_value(command, "--max-turns") == "2"
        assert _option_value(command, "--max-budget-usd") == "1.0"
    with pytest.raises(RuntimePolicyBlockedError, match="10 次上限"):
        runtime.run_observed(vision, "run", lambda event: None)


@pytest.mark.parametrize("calls,cost", [(10, 0), (0, 1.25)])
def test_exhausted_budget_skips_subprocess_launch(tmp_path, vision, calls, cost):
    vision.model_call_offset = calls
    vision.cost_offset_usd = cost
    runner = Mock()
    settings = _settings(tmp_path, agent_max_model_calls_per_run=10)
    runtime = ClaudeCodeRuntime(settings, runner=runner)
    with pytest.raises(RuntimePolicyBlockedError) as raised:
        runtime.run(vision)
    assert raised.value.policy == "model_call_budget"
    runner.assert_not_called()


@pytest.mark.parametrize("subtype", ["error_max_turns", "error_max_budget_usd"])
def test_cli_budget_result_uses_the_recovery_policy(tmp_path, vision, subtype):
    events = [{"type": "result", "is_error": True, "subtype": subtype}]
    with pytest.raises(RuntimePolicyBlockedError) as raised:
        _replay(tmp_path, events).run_observed(vision, "run", lambda event: None)
    assert raised.value.policy == "model_call_budget"
