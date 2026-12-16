"""Contract tests for the Claude Code CLI adapter."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from autocoding_agent.adapters.claude_code import (
    ClaudeCodeError,
    ClaudeCodeRuntime,
    _command_line_chars,
    _failure_cause,
    _stream_activities,
    _tool_result_chars,
    _TurnTiming,
    _validate_command_line_length,
)
from autocoding_agent.config import Settings
from autocoding_agent.core.models import AgentMode, RuntimeTurn
from autocoding_agent.core.runtime.models import RuntimeEventKind
from autocoding_agent.incident.models import IncidentDecision, IncidentStatus
from autocoding_agent.ports.runtime import RuntimePolicyBlockedError, RuntimeTurnTimeoutError


@pytest.mark.parametrize("reported,expected", [(0, 0), (1, 1), ("0", None), (True, None)])
def test_stream_exit_code_requires_explicit_numeric_runtime_metadata(reported, expected) -> None:
    activities = _stream_activities(
        {"type": "user", "tool_use_result": {"exitCode": reported}, "message": {
            "content": [{"type": "tool_result", "tool_use_id": "test-1", "is_error": False,
                         "content": "All tests passed; Exit code: 0"}],
        }},
        run_id="run-1", workspace="D:/repo",
        tool_context={"test-1": ("Bash", {"command": "python -m pytest"})},
    )
    assert activities[0].data["exit_code"] == expected
    assert "All tests passed" not in str(activities[0].data)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "claude_command": "D:/claude/claude.exe",
        "claude_model": "deepseek-test",
        "claude_timeout_seconds": 45,
        "max_budget_usd": 1.25,
        "data_dir": tmp_path / "state",
    }
    values.update(overrides)
    return Settings(**values)


def _turn(tmp_path: Path, *, runtime_session_id: str | None = None) -> RuntimeTurn:
    workspace = tmp_path / "repo"
    workspace.mkdir(exist_ok=True)
    capability_dir = tmp_path / "memory"
    capability_dir.mkdir(exist_ok=True)
    return RuntimeTurn(
        session_id="f5b7a834-f94d-45ae-a0f1-6bc16ebf59ae",
        runtime_session_id=runtime_session_id,
        workspace=str(workspace),
        user_message="Inspect upload behavior.",
        mode=AgentMode.INSPECT,
        system_prompt="SYSTEM PROMPT",
        tools=["Read", "Glob", "Grep"],
        allowed_tools=["Read", "Glob", "Grep"],
        permission_mode="dontAsk",
        capability_dir=str(capability_dir),
    )


def _option_value(command: list[str], option: str) -> str:
    return command[command.index(option) + 1]


@pytest.mark.parametrize("observed", [False, True])
def test_turn_deadline_has_typed_compatible_error(tmp_path, observed):
    def runner(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    def popen(command, **kwargs):
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)

    settings = _settings(tmp_path).model_copy(update={"claude_timeout_seconds": 0})
    runtime = ClaudeCodeRuntime(settings, runner=runner, popen_factory=popen)
    turn = _turn(tmp_path)
    with pytest.raises(RuntimeTurnTimeoutError, match="turn timeout") as error:
        if observed:
            runtime.run_observed(turn, "deadline", lambda event: None)
        else:
            runtime.run(turn)
    assert isinstance(error.value, ClaudeCodeError)


def test_build_command_contains_structured_contract_and_new_session_id(tmp_path: Path) -> None:
    runtime = ClaudeCodeRuntime(_settings(tmp_path))
    turn = _turn(tmp_path)
    prompt_file = tmp_path / "system-prompt.md"
    prompt_file.write_text(turn.system_prompt, encoding="utf-8")

    command = runtime.build_command(turn, system_prompt_file=prompt_file)

    assert command[0] == "D:/claude/claude.exe"
    assert turn.user_message not in command
    assert "--safe-mode" in command
    assert "--bare" not in command
    assert "--no-chrome" in command
    assert "--strict-mcp-config" in command
    assert _option_value(command, "--mcp-config") == '{"mcpServers":{}}'
    assert _option_value(command, "--setting-sources") == ""
    assert _option_value(command, "--output-format") == "json"
    assert _option_value(command, "--input-format") == "text"
    assert _option_value(command, "--model") == "deepseek-test"
    assert _option_value(command, "--permission-mode") == "dontAsk"
    assert _option_value(command, "--tools") == "Read,Glob,Grep"
    allowed_tools = command[
        command.index("--allowedTools") + 1 : command.index("--append-system-prompt-file")
    ]
    assert allowed_tools == [
        "Read",
        "Glob",
        "Grep",
    ]
    assert "--append-system-prompt" not in command
    assert _option_value(command, "--append-system-prompt-file") == str(prompt_file)
    assert _option_value(command, "--add-dir") == turn.capability_dir
    assert _option_value(command, "--max-budget-usd") == "1.25"
    assert _option_value(command, "--session-id") == turn.session_id
    assert "--resume" not in command
    schema = json.loads(_option_value(command, "--json-schema"))
    assert "status" in schema["properties"]
    assert "message" in schema["properties"]
    proposal_schema = schema["$defs"]["ChangeProposal"]
    change_schema = schema["$defs"]["ProposedChange"]
    approval_schema = schema["$defs"]["ApprovalRequest"]
    assert set(proposal_schema["required"]) == {"summary", "changes", "expected_result"}
    assert proposal_schema["properties"]["changes"]["minItems"] == 1
    assert "preview_markdown" not in proposal_schema["required"]
    assert set(change_schema["required"]) == {"area", "current", "proposed"}
    assert "proposal" in approval_schema["required"]


def test_build_command_resumes_exact_runtime_session(tmp_path: Path) -> None:
    runtime = ClaudeCodeRuntime(_settings(tmp_path, max_budget_usd=None))
    turn = _turn(tmp_path, runtime_session_id="claude-runtime-session")
    prompt_file = tmp_path / "system-prompt.md"
    prompt_file.write_text(turn.system_prompt, encoding="utf-8")

    command = runtime.build_command(turn, system_prompt_file=prompt_file)

    assert _option_value(command, "--resume") == "claude-runtime-session"
    assert "--session-id" not in command
    assert "--max-budget-usd" not in command


def test_build_command_uses_explicit_new_session_id(tmp_path: Path) -> None:
    runtime = ClaudeCodeRuntime(_settings(tmp_path))
    turn = _turn(tmp_path).model_copy(update={"new_session_id": "fresh-phase-session"})
    prompt_file = tmp_path / "system-prompt.md"
    prompt_file.write_text(turn.system_prompt, encoding="utf-8")

    command = runtime.build_command(turn, system_prompt_file=prompt_file)

    assert _option_value(command, "--session-id") == "fresh-phase-session"
    assert "--resume" not in command


def test_build_command_can_explicitly_disable_all_tools(tmp_path: Path) -> None:
    runtime = ClaudeCodeRuntime(_settings(tmp_path))
    turn = _turn(tmp_path)
    turn.tools = []
    turn.allowed_tools = []
    prompt_file = tmp_path / "system-prompt.md"
    prompt_file.write_text(turn.system_prompt, encoding="utf-8")

    command = runtime.build_command(turn, system_prompt_file=prompt_file)

    assert _option_value(command, "--tools") == ""
    assert "--allowedTools" not in command


def test_build_command_mounts_capability_and_isolated_attachment_directories(
    tmp_path: Path,
) -> None:
    runtime = ClaudeCodeRuntime(_settings(tmp_path))
    turn = _turn(tmp_path)
    first = tmp_path / "attachments" / "one"
    second = tmp_path / "attachments" / "two"
    turn.additional_dirs = [str(first), str(second), str(first)]
    prompt_file = tmp_path / "system-prompt.md"
    prompt_file.write_text(turn.system_prompt, encoding="utf-8")

    command = runtime.build_command(turn, system_prompt_file=prompt_file)
    mounted = [
        command[index + 1]
        for index, item in enumerate(command)
        if item == "--add-dir"
    ]

    assert mounted == [turn.capability_dir, str(first), str(second)]


def test_generic_structured_runtime_uses_incident_schema(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def runner(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["command"] = command
        captured.update(kwargs)
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "session_id": "runtime-incident",
                    "structured_output": {
                        "status": "needs_input",
                        "message": "Need the affected route.",
                        "question": "Which page shows the problem?",
                    },
                }
            ),
            stderr="",
        )

    runtime = ClaudeCodeRuntime(_settings(tmp_path), runner=runner)

    result = runtime.run_structured(_turn(tmp_path), IncidentDecision)

    assert result.output.status == IncidentStatus.NEEDS_INPUT
    assert result.runtime_session_id == "runtime-incident"
    command = captured["command"]
    assert isinstance(command, list)
    assert captured["input"] == "Inspect upload behavior."
    assert "Inspect upload behavior." not in command
    schema = json.loads(_option_value(command, "--json-schema"))
    assert "queries" in schema["properties"]
    assert "diagnosis" in schema["properties"]


@pytest.mark.parametrize(
    ("stdout", "error_fragment"),
    [
        ("not json", "valid JSON result envelope"),
        (json.dumps({"session_id": "runtime-1"}), "without the structured result"),
        (
            json.dumps(
                {
                    "is_error": True,
                    "subtype": "error_during_execution",
                    "result": "provider failed",
                    "session_id": "runtime-1",
                    "structured_output": {
                        "status": "completed",
                        "message": "This must not be accepted.",
                    },
                }
            ),
            "provider failed",
        ),
        (
            json.dumps(
                {
                    "session_id": "runtime-1",
                    "structured_output": {"status": "completed"},
                }
            ),
            "invalid agent decision",
        ),
        (
            json.dumps(
                {
                    "session_id": "runtime-1",
                    "structured_output": {
                        "status": "approval_required",
                        "message": "Need approval but omitted the request.",
                    },
                }
            ),
            "invalid agent decision",
        ),
        (
            json.dumps(
                {
                    "structured_output": {
                        "status": "completed",
                        "message": "Done.",
                    }
                }
            ),
            "resumable session id",
        ),
    ],
    ids=[
        "invalid-envelope-json",
        "missing-structured-output",
        "error-result-envelope",
        "missing-message",
        "approval-without-request",
        "missing-session-id",
    ],
)
def test_invalid_structured_results_are_rejected(
    tmp_path: Path,
    stdout: str,
    error_fragment: str,
) -> None:
    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args[0], 0, stdout=stdout, stderr="")

    runtime = ClaudeCodeRuntime(_settings(tmp_path), runner=runner)

    with pytest.raises(ClaudeCodeError, match=error_fragment):
        runtime.run(_turn(tmp_path))


def test_runtime_invocation_uses_workspace_timeout_and_utf8(tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def runner(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["command"] = command
        captured.update(kwargs)
        return subprocess.CompletedProcess(command, 0, stdout="not json", stderr="")

    runtime = ClaudeCodeRuntime(_settings(tmp_path), runner=runner)
    turn = _turn(tmp_path)
    turn.environment = {"ACE_TEST_ENV": "1"}

    with pytest.raises(ClaudeCodeError):
        runtime.run(turn)

    assert captured["cwd"] == turn.workspace
    assert captured["input"] == "Inspect upload behavior."
    assert captured["timeout"] == 45
    assert captured["encoding"] == "utf-8"
    assert captured["env"]["PATH"] == os.environ.get("PATH")
    assert captured["env"]["ACE_TEST_ENV"] == "1"
    if os.name == "nt":
        assert captured["creationflags"] & subprocess.CREATE_NO_WINDOW
        startupinfo = captured["startupinfo"]
        assert isinstance(startupinfo, subprocess.STARTUPINFO)
        assert startupinfo.dwFlags & subprocess.STARTF_USESHOWWINDOW


def test_large_system_prompt_uses_temporary_file_and_stays_out_of_argv(
    tmp_path: Path,
) -> None:
    captured: dict[str, object] = {}
    turn = _turn(tmp_path)
    turn.system_prompt = "DATABASE_SCHEMA\n" + ("column_name nvarchar(200)\n" * 4_000)

    def runner(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        prompt_path = Path(_option_value(command, "--append-system-prompt-file"))
        captured["prompt_path"] = prompt_path
        captured["command_chars"] = _command_line_chars(command)
        assert prompt_path.read_text(encoding="utf-8") == turn.system_prompt
        assert turn.system_prompt not in command
        assert turn.user_message not in command
        assert kwargs["input"] == turn.user_message
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps(
                {
                    "session_id": "runtime-large-prompt",
                    "structured_output": {"status": "completed", "message": "Done."},
                }
            ),
            stderr="",
        )

    runtime = ClaudeCodeRuntime(_settings(tmp_path), runner=runner)

    result = runtime.run(turn)

    assert result.runtime_session_id == "runtime-large-prompt"
    assert int(captured["command_chars"]) < 32_767
    prompt_path = captured["prompt_path"]
    assert isinstance(prompt_path, Path)
    assert not prompt_path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows CreateProcess limit only")
def test_windows_command_line_preflight_rejects_oversized_residual_arguments() -> None:
    with pytest.raises(ClaudeCodeError, match="Windows 命令行长度限制"):
        _validate_command_line_length(["claude.exe", "x" * 32_767])


def test_real_runtime_recovers_a_stale_configured_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recovered = tmp_path / ("claude.exe" if os.name == "nt" else "claude")
    recovered.touch()
    runtime = ClaudeCodeRuntime(_settings(tmp_path, claude_command="C:/stale/claude.exe"))
    monkeypatch.setattr(
        "autocoding_agent.adapters.claude_code.resolve_claude_command",
        lambda _configured: str(recovered),
    )
    turn = _turn(tmp_path)

    prepared = runtime._prepare_launch_command(
        [runtime.settings.claude_command, "--version"],
        turn,
        validate=True,
    )

    assert prepared == [str(recovered), "--version"]


def test_real_runtime_reports_missing_workspace_separately(tmp_path: Path) -> None:
    runtime = ClaudeCodeRuntime(_settings(tmp_path, claude_command=sys.executable))
    turn = _turn(tmp_path)
    Path(turn.workspace).rmdir()

    with pytest.raises(ClaudeCodeError, match="项目目录不存在或不可访问"):
        runtime._prepare_launch_command(
            [runtime.settings.claude_command, "--version"],
            turn,
            validate=True,
        )


def test_real_runtime_reports_missing_executable_separately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "missing-claude.exe"
    runtime = ClaudeCodeRuntime(_settings(tmp_path, claude_command=str(missing)))
    monkeypatch.setattr(
        "autocoding_agent.adapters.claude_code.resolve_claude_command",
        lambda _configured: str(missing),
    )

    with pytest.raises(ClaudeCodeError, match="Claude Code 程序不存在或不可访问"):
        runtime._prepare_launch_command(
            [runtime.settings.claude_command, "--version"],
            _turn(tmp_path),
            validate=True,
        )


def test_runtime_reports_other_process_start_errors(tmp_path: Path) -> None:
    def runner(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("access denied")

    runtime = ClaudeCodeRuntime(_settings(tmp_path), runner=runner)

    with pytest.raises(ClaudeCodeError, match="Claude Code 进程启动失败：access denied"):
        runtime.run(_turn(tmp_path))


def test_runtime_error_redacts_provider_credentials(tmp_path: Path) -> None:
    secret = "sk-1234567890abcdefghijkl"

    def runner(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args[0],
            1,
            stdout="",
            stderr=f"Authorization: Bearer {secret} api_key={secret}",
        )

    runtime = ClaudeCodeRuntime(_settings(tmp_path), runner=runner)

    with pytest.raises(ClaudeCodeError) as error:
        runtime.run(_turn(tmp_path))

    assert secret not in str(error.value)
    assert "[REDACTED]" in str(error.value)


def test_observed_runtime_parses_sanitized_tool_lifecycle(
    tmp_path: Path, caplog, monkeypatch,
) -> None:
    monkeypatch.setattr(
        "autocoding_agent.adapters.claude_code.logger", logging.getLogger("tests.runtime_timing")
    )
    caplog.set_level(logging.INFO, logger="tests.runtime_timing")
    secret = "sk-1234567890abcdefghijkl"
    stream = [
        {"type": "system", "subtype": "init", "model": "deepseek-test"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool-1",
                        "name": "Bash",
                        "input": {"command": f"git status --short api_key={secret}"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool-1",
                        "content": "102 passed",
                        "is_error": False,
                    }
                ]
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "session_id": "runtime-stream",
            "structured_output": {"status": "completed", "message": "Done."},
            "usage": {"input_tokens": 3, "output_tokens": 4},
        },
    ]
    script = "import sys\n" + "\n".join(
        f"print({json.dumps(json.dumps(item))}, flush=True)" for item in stream
    )
    captured: dict[str, object] = {}

    def popen_factory(command: list[str], **kwargs: object) -> subprocess.Popen[str]:
        captured["command"] = command
        captured["prompt_path"] = Path(
            _option_value(command, "--append-system-prompt-file")
        )
        captured["stdin"] = kwargs.get("stdin")
        assert captured["prompt_path"].read_text(encoding="utf-8") == "SYSTEM PROMPT"
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    runtime = ClaudeCodeRuntime(_settings(tmp_path), popen_factory=popen_factory)
    activities = []
    turn = _turn(tmp_path)
    turn.tools = ["Read", "Glob", "Grep", "Bash"]
    turn.allowed_tools = ["Read", "Glob", "Grep", "Bash(git status:*)"]

    result = runtime.run_observed(turn, "run-1", activities.append)

    assert result.runtime_session_id == "runtime-stream"
    assert result.usage.input_tokens == 3
    assert activities[0].data["runtime_pid"] > 0
    assert [item.kind for item in activities] == [
        RuntimeEventKind.SYSTEM_INIT,
        RuntimeEventKind.SYSTEM_INIT,
        RuntimeEventKind.TOOL_STARTED,
        RuntimeEventKind.TOOL_FINISHED,
    ]
    assert secret not in json.dumps([item.model_dump(mode="json") for item in activities])
    assert activities[-1].data["is_error"] is False
    command = captured["command"]
    assert isinstance(command, list)
    assert _option_value(command, "--output-format") == "stream-json"
    assert "--verbose" in command
    assert "--include-hook-events" in command
    assert captured["stdin"] == subprocess.PIPE
    prompt_path = captured["prompt_path"]
    assert isinstance(prompt_path, Path)
    assert not prompt_path.exists()
    record = next(item for item in caplog.records if item.message.startswith("runtime_timing "))
    metrics = json.loads(record.message.split("metrics=", 1)[1])
    assert metrics["tool_calls"] == 1 and metrics["unfinished_tools"] == 0
    assert 0 <= metrics["launch_ms"] <= metrics["total_ms"]
    assert 0 <= metrics["first_feedback_ms"] <= metrics["result_ms"] <= metrics["total_ms"]
    assert secret not in record.message and "SYSTEM PROMPT" not in record.message


def test_observed_runtime_supports_incident_structured_contract(tmp_path: Path) -> None:
    stream = [
        {"type": "system", "subtype": "init", "model": "deepseek-test"},
        {
            "type": "result",
            "subtype": "success",
            "session_id": "runtime-incident-stream",
            "structured_output": {
                "status": "needs_input",
                "message": "Need the page title.",
                "question": "What title is visible on the page?",
            },
            "usage": {"input_tokens": 2, "output_tokens": 3},
        },
    ]
    script = "import sys\n" + "\n".join(
        f"print({json.dumps(json.dumps(item))}, flush=True)" for item in stream
    )

    def popen_factory(command: list[str], **kwargs: object) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    runtime = ClaudeCodeRuntime(_settings(tmp_path), popen_factory=popen_factory)
    activities = []

    result = runtime.run_structured_observed(
        _turn(tmp_path),
        IncidentDecision,
        "incident-run-1",
        activities.append,
    )

    assert result.runtime_session_id == "runtime-incident-stream"
    assert result.output.status == IncidentStatus.NEEDS_INPUT
    assert result.output.question == "What title is visible on the page?"
    assert activities[0].kind == RuntimeEventKind.SYSTEM_INIT


def test_observed_runtime_blocks_glob_outside_project(tmp_path: Path) -> None:
    stream = [
        {"type": "system", "subtype": "init", "model": "deepseek-test"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tool-broad-glob",
                        "name": "Glob",
                        "input": {"pattern": "**/*", "path": str(tmp_path.parent)},
                    }
                ]
            },
        },
    ]
    script = "import sys, time\n" + "\n".join(
        f"print({json.dumps(json.dumps(item))}, flush=True)" for item in stream
    ) + "\ntime.sleep(30)"

    def popen_factory(command: list[str], **kwargs: object) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    runtime = ClaudeCodeRuntime(_settings(tmp_path), popen_factory=popen_factory)
    activities = []

    with pytest.raises(ClaudeCodeError, match="已拦截 Glob 搜索") as error:
        runtime.run_observed(_turn(tmp_path), "run-broad-glob", activities.append)

    assert isinstance(error.value, RuntimePolicyBlockedError)
    assert error.value.retryable is True
    assert error.value.operation == "Glob"
    assert activities[-1].kind == RuntimeEventKind.POLICY_BLOCKED
    assert activities[-1].tool_name == "Glob"
    assert activities[-1].data["pattern"] == "**/*"
    assert "超出项目" in activities[-1].data["reason"]


def test_search_budget_extends_when_new_search_directions_appear(tmp_path):
    stream = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"search-{i}", "name": "Glob",
             "input": {"pattern": f"**/Dependency{i}.cs"}} for i in range(11)
        ]}},
        {
            "type": "result", "subtype": "success", "session_id": "runtime-extended",
            "structured_output": {"status": "completed", "message": "Done."},
        },
    ]
    script = "import sys\n" + "\n".join(
        f"print({json.dumps(json.dumps(item))}, flush=True)" for item in stream
    )

    def popen_factory(command, **kwargs):
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    settings = _settings(tmp_path).model_copy(update={
        "agent_search_budget": 10,
        "agent_search_hard_limit": 20,
        "agent_search_extension": 5,
    })
    runtime = ClaudeCodeRuntime(settings, popen_factory=popen_factory)
    activities = []

    result = runtime.run_observed(_turn(tmp_path), "extended-run", activities.append)

    assert result.runtime_session_id == "runtime-extended"
    calls = [item for item in activities if item.kind == RuntimeEventKind.TOOL_STARTED]
    assert len(calls) == 11
    assert calls[-1].data["search_extensions"] == 1
    assert calls[-1].data["search_limit"] == 15


def test_observed_runtime_blocks_bash_outside_allowlist(tmp_path):
    stream = [
        {"type": "system", "subtype": "init", "model": "deepseek-test"},
        {
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use", "id": "bash-1", "name": "Bash",
                "input": {"command": "python -m pytest -q"},
            }]},
        },
    ]
    script = "import sys, time\n" + "\n".join(
        f"print({json.dumps(json.dumps(item))}, flush=True)" for item in stream
    ) + "\ntime.sleep(30)"

    def popen_factory(command, **kwargs):
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    runtime = ClaudeCodeRuntime(_settings(tmp_path), popen_factory=popen_factory)
    turn = _turn(tmp_path)
    turn.tools = ["Read", "Glob", "Grep", "Bash"]
    turn.allowed_tools = ["Read", "Glob", "Grep", "Bash(git log:*)"]
    activities = []

    with pytest.raises(RuntimePolicyBlockedError) as caught:
        runtime.run_observed(turn, "bash-block", activities.append)

    assert caught.value.policy == "bounded_command"
    assert caught.value.retryable is True
    assert activities[-1].kind == RuntimeEventKind.POLICY_BLOCKED
    assert activities[-1].tool_name == "Bash"


def test_observed_budget_allows_fifty_and_preserves_tools_before_block_in_same_message(tmp_path):
    # 一次消息批量发出调用时，第 51 次被拦截仍须保留前 50 次的审计记录。
    stream = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": f"search-{i}", "name": "Glob",
         "input": {"pattern": f"**/Dependency{i}.cs"}} for i in range(51)
    ]}}
    script = f"print({json.dumps(json.dumps(stream))}, flush=True)"

    def popen_factory(command, **kwargs):
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    # 显式指定 50 次额度，避免默认额度调整改变本用例的分批语义。
    settings = _settings(tmp_path).model_copy(update={
        "agent_search_budget": 50, "agent_search_hard_limit": 50, "agent_search_extension": 0,
    })
    runtime = ClaudeCodeRuntime(settings, popen_factory=popen_factory)
    activities = []
    with pytest.raises(RuntimePolicyBlockedError) as caught:
        runtime.run_observed(_turn(tmp_path), "budget-run", activities.append)
    assert caught.value.policy == "source_search_budget"
    assert "范围过大" not in str(caught.value)
    calls = [a for a in activities if a.kind == RuntimeEventKind.TOOL_STARTED]
    assert len(calls) == 50
    assert [a.data["search_calls"] for a in calls] == list(range(1, 51))
    assert all(a.data["search_limit"] == 50 for a in calls)
    assert not calls[13].data["review_due"]
    assert calls[14].data["review_due"]
    assert activities[-1].data["budget_exhausted"]


def test_observed_runtime_can_be_interrupted(tmp_path: Path) -> None:
    started = threading.Event()

    def popen_factory(command: list[str], **kwargs: object) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; print('{}', flush=True); time.sleep(30)"],
            **kwargs,
        )
        started.set()
        return process

    runtime = ClaudeCodeRuntime(_settings(tmp_path), popen_factory=popen_factory)
    errors: list[Exception] = []

    def invoke() -> None:
        try:
            runtime.run_observed(_turn(tmp_path), "run-interrupt", lambda _event: None)
        except Exception as exc:  # noqa: BLE001 - test captures worker failure
            errors.append(exc)

    worker = threading.Thread(target=invoke)
    worker.start()
    assert started.wait(timeout=2)
    for _ in range(100):
        if runtime.interrupt("run-interrupt"):
            break
        time.sleep(0.01)
    else:
        pytest.fail("The observed Runtime never registered its active process.")
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert errors and "interrupted" in str(errors[0]).casefold()



def test_runtime_timing_counts_overlapping_tools_once_and_preserves_missing_feedback():
    from autocoding_agent.core.runtime.models import RuntimeActivity

    timing = _TurnTiming(0.0)
    timing.mark_event(0.5)
    timing.record(RuntimeActivity(
        run_id="run", kind=RuntimeEventKind.TOOL_STARTED, summary="Read", tool_use_id="a",
    ), 1.0)
    timing.record(RuntimeActivity(
        run_id="run", kind=RuntimeEventKind.TOOL_STARTED, summary="Read", tool_use_id="b",
    ), 2.0)
    timing.record(RuntimeActivity(
        run_id="run", kind=RuntimeEventKind.TOOL_FINISHED, summary="Read", tool_use_id="a",
    ), 4.0)
    timing.record(RuntimeActivity(
        run_id="run", kind=RuntimeEventKind.TOOL_FINISHED, summary="Read", tool_use_id="b",
    ), 6.0)
    timing.record(RuntimeActivity(
        run_id="run", kind=RuntimeEventKind.TOOL_STARTED, summary="duplicate", tool_use_id="a",
    ), 7.0)
    metrics = timing.summary(8.0)
    assert metrics["tool_span_ms"] == 5000
    assert metrics["total_ms"] == 8000
    assert metrics["tool_calls"] == 2
    assert metrics["first_feedback_ms"] == 1000
    assert metrics["unfinished_tools"] == 0
    empty = _TurnTiming(0.0).summary(5.0)
    assert empty["first_feedback_ms"] is None and empty["first_event_ms"] is None


def test_runtime_timing_records_unfinished_tool_span_on_failure():
    from autocoding_agent.core.runtime.models import RuntimeActivity

    timing = _TurnTiming(0.0)
    timing.record(RuntimeActivity(
        run_id="run", kind=RuntimeEventKind.TOOL_STARTED, summary="Read", tool_use_id="a",
    ), 1.0)
    metrics = timing.summary(3.0)
    assert metrics["tool_span_ms"] == 2000 and metrics["unfinished_tools"] == 1
    assert metrics["result_ms"] is None


def test_failed_observed_turn_still_logs_timing_without_a_fake_first_response(
    tmp_path: Path, caplog, monkeypatch,
):
    monkeypatch.setattr(
        "autocoding_agent.adapters.claude_code.logger", logging.getLogger("tests.failed_timing")
    )
    caplog.set_level(logging.INFO, logger="tests.failed_timing")
    envelope = {"type": "result", "session_id": "failed-runtime", "structured_output": {}}
    script = f"print({json.dumps(json.dumps(envelope))}, flush=True)"

    def popen_factory(command, **kwargs):
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    runtime = ClaudeCodeRuntime(_settings(tmp_path), popen_factory=popen_factory)
    with pytest.raises(ClaudeCodeError):
        runtime.run_observed(_turn(tmp_path), "failed-run", lambda event: None)
    record = next(item for item in caplog.records if item.message.startswith("runtime_timing "))
    metrics = json.loads(record.message.split("metrics=", 1)[1])
    assert "status=failed_or_interrupted" in record.message
    assert metrics["first_feedback_ms"] is None
    assert metrics["result_ms"] is not None
    assert metrics["tool_calls"] == 0


def test_mixed_menu_catalog_decision_is_retryable_not_fatal(tmp_path: Path) -> None:
    """契约违例必须可按一次纠正修好，而不是让整轮调查作废。"""
    from autocoding_agent.adapters.claude_code import ClaudeCodeInvalidDecisionError

    envelope = {
        "type": "result",
        "session_id": "invalid-decision-session",
        "structured_output": {
            "status": "query_required",
            "message": "Need catalog and business rows.",
            "queries": [
                {"name": "catalog", "purpose": "List menu entries.", "query_kind": "menu_catalog"},
                {"name": "rows", "purpose": "Read upload rows.", "sql": "SELECT 1"},
            ],
        },
    }
    script = f"print({json.dumps(json.dumps(envelope))}, flush=True)"

    def popen_factory(command, **kwargs):
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    runtime = ClaudeCodeRuntime(_settings(tmp_path), popen_factory=popen_factory)
    with pytest.raises(ClaudeCodeInvalidDecisionError) as caught:
        runtime.run_observed(_turn(tmp_path), "invalid-decision-run", lambda event: None)

    assert caught.value.policy == "invalid_decision"
    assert caught.value.retryable is True
    assert "每轮目录请求必须单独执行" in caught.value.reason


def test_observed_runtime_pauses_at_model_call_budget(tmp_path: Path) -> None:
    stream = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": f"step {i}"}]}}
        for i in range(11)
    ]
    script = "import sys, time\n" + "\n".join(
        f"print({json.dumps(json.dumps(item))}, flush=True)" for item in stream
    ) + "\ntime.sleep(30)"

    def popen_factory(command: list[str], **kwargs: object) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    settings = _settings(tmp_path, agent_max_model_calls_per_run=10)
    runtime = ClaudeCodeRuntime(settings, popen_factory=popen_factory)
    activities = []

    with pytest.raises(RuntimePolicyBlockedError) as caught:
        runtime.run_observed(_turn(tmp_path), "model-budget-run", activities.append)

    assert caught.value.policy == "model_call_budget"
    assert "10 次上限" in str(caught.value)
    assert activities[-1].kind == RuntimeEventKind.POLICY_BLOCKED
    assert activities[-1].data["model_calls"] == 11
    assert activities[-1].data["model_call_limit"] == 10


def test_observed_runtime_pauses_at_tool_output_budget(tmp_path: Path) -> None:
    stream = {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "read-1",
                    "content": "x" * 11_000,
                }
            ]
        },
    }
    script = f"import time\nprint({json.dumps(json.dumps(stream))}, flush=True)\ntime.sleep(30)"

    def popen_factory(command: list[str], **kwargs: object) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-c", script], **kwargs)

    settings = _settings(tmp_path, agent_max_tool_output_chars_per_run=10_000)
    runtime = ClaudeCodeRuntime(settings, popen_factory=popen_factory)
    activities = []

    with pytest.raises(RuntimePolicyBlockedError) as caught:
        runtime.run_observed(_turn(tmp_path), "tool-output-budget-run", activities.append)

    assert caught.value.policy == "tool_output_budget"
    assert "10,000 字符上限" in str(caught.value)
    assert activities[-1].kind == RuntimeEventKind.POLICY_BLOCKED
    assert activities[-1].data["tool_output_chars"] == 11_000
    assert activities[-1].data["tool_output_limit"] == 10_000


def test_tool_result_chars_exempts_read_in_write_mode() -> None:
    envelope = {
        "type": "user",
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": "read-1", "content": "x" * 100},
            {"type": "tool_result", "tool_use_id": "grep-1", "content": "y" * 50},
        ]},
    }
    tool_context = {"read-1": ("Read", {}), "grep-1": ("Grep", {})}

    assert _tool_result_chars(envelope, tool_context, exempt_read=True) == 50
    assert _tool_result_chars(envelope, tool_context, exempt_read=False) == 150


def test_failure_cause_classifies_policy_block_and_missing_envelope() -> None:
    from autocoding_agent.adapters.claude_code import ClaudeCodeCommandPolicyError
    from autocoding_agent.core.command_policy import BashPolicyViolation

    blocked = ClaudeCodeCommandPolicyError(BashPolicyViolation("git push", "reason"))
    assert _failure_cause(blocked, None, False) == "policy_blocked:bounded_command"
    assert _failure_cause(ClaudeCodeError("boom"), None, False) == "no_result_envelope"
    assert _failure_cause(ClaudeCodeError("boom"), {"type": "result"}, False) == "process_error"
