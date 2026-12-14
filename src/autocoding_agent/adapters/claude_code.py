"""Claude Code CLI runtime with structured output and exact session resume."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from autocoding_agent.adapters.process_options import hidden_window_options
from autocoding_agent.config import Settings, resolve_claude_command
from autocoding_agent.core.command_policy import BashCommandGuard, BashPolicyViolation
from autocoding_agent.core.models import (
    AgentDecision,
    AgentMode,
    AgentUsage,
    RuntimeResult,
    RuntimeTurn,
)
from autocoding_agent.core.runtime.models import RuntimeActivity, RuntimeEventKind
from autocoding_agent.core.search_policy import BoundedSearchGuard, SearchPolicyViolation
from autocoding_agent.core.validation_targets import command_project as _bash_command_project
from autocoding_agent.incident_attachments import SUPPORTED_IMAGE_SUFFIXES
from autocoding_agent.ports.runtime import (
    RuntimeEventSink,
    RuntimeInterruptedError,
    RuntimePolicyBlockedError,
    RuntimeTurnTimeoutError,
)
from autocoding_agent.ports.structured_runtime import StructuredRuntimeResult


class ClaudeCodeError(RuntimeError):
    """A recoverable, user-facing runtime failure."""


class ClaudeCodeTimeoutError(ClaudeCodeError, RuntimeTurnTimeoutError):
    """A CLI turn reached its deadline without delivering a final response."""


class ClaudeCodeSearchPolicyError(ClaudeCodeError, RuntimePolicyBlockedError):
    """A native source-search call was blocked before ACE accepted its result."""

    def __init__(self, violation: SearchPolicyViolation) -> None:
        message = (
            "本轮源码调查预算已用完，已保存读取与搜索记录。"
            "可点击继续任务，先核对已有证据，再处理未解决的问题；无需重复提供页面路径。"
        ) if violation.budget_exhausted else (
            f"ACE 已拦截 {violation.tool_name} 搜索：{violation.reason}。"
        )
        RuntimePolicyBlockedError.__init__(
            self,
            message,
            policy=("source_search_budget" if violation.budget_exhausted
                    else "bounded_source_search"),
            operation=violation.tool_name,
            reason=violation.reason,
            retryable=violation.retryable,
        )


class ClaudeCodeCommandPolicyError(ClaudeCodeError, RuntimePolicyBlockedError):
    """A Bash command fell outside ACE's read-only allowlist."""

    def __init__(self, violation: BashPolicyViolation) -> None:
        RuntimePolicyBlockedError.__init__(
            self,
            "ACE 拦截了一条不在只读白名单内的 Bash 命令。",
            policy="bounded_command",
            operation="Bash",
            reason=violation.reason,
            retryable=violation.retryable,
            operation_detail=_redact(violation.command[:200]),
        )


class ClaudeCodeModelCallBudgetError(ClaudeCodeError, RuntimePolicyBlockedError):
    """A run reached the host's model-call budget before the agent stopped."""

    def __init__(self, limit: int, *, cost: bool = False) -> None:
        reached = "本轮模型费用预算已用完" if cost else f"本轮模型调用已达 {limit} 次上限"
        RuntimePolicyBlockedError.__init__(
            self,
            f"{reached}，已保存当前进展。"
            "可点击继续任务，先核对已有证据，再处理未解决的问题；无需重复提供上下文。",
            policy="model_call_budget",
            operation="model",
            reason="model cost budget exhausted" if cost else f"model calls exceeded {limit}",
            retryable=False,
        )


class ClaudeCodeToolOutputBudgetError(ClaudeCodeError, RuntimePolicyBlockedError):
    """A run reached the host's cumulative tool-output budget."""

    def __init__(self, limit: int) -> None:
        RuntimePolicyBlockedError.__init__(
            self,
            f"本轮工具输出已达 {limit:,} 字符上限，已保存当前进展。"
            "可点击继续任务，先核对已有证据；继续时请用 Grep 定位后只读目标区间，"
            "避免整文件或重复读取。",
            policy="tool_output_budget",
            operation="Read",
            reason=f"tool output exceeded {limit} chars",
            retryable=False,
        )


class ClaudeCodeInvalidDecisionError(ClaudeCodeError, RuntimePolicyBlockedError):
    """The model returned structured output that violated the decision contract."""

    def __init__(self, detail: str) -> None:
        # 契约问题可以靠一次明确纠正修好，因此可重试；不丢失已核对证据。
        RuntimePolicyBlockedError.__init__(
            self,
            "ACE 拒绝了本轮模型决策：输出不符合约定结构，已保存进展。",
            policy="invalid_decision",
            operation="decision",
            reason=detail,
            retryable=True,
        )


Runner = Callable[..., subprocess.CompletedProcess[str]]
PopenFactory = Callable[..., subprocess.Popen[str]]
StructuredOutputT = TypeVar("StructuredOutputT", bound=BaseModel)
logger = logging.getLogger("autocoding_agent.runtime.claude_code")
_WINDOWS_COMMAND_LINE_LIMIT = 32_767


@dataclass
class _TurnTiming:
    """记录宿主观测时间，不记录提示词/业务值，不把等待时间当成模型计算时间。"""

    started_at: float
    launch_ms: int | None = None
    first_event_ms: int | None = None
    first_feedback_ms: int | None = None
    result_ms: int | None = None
    tool_calls: int = 0
    _active_tools: set[str] = field(default_factory=set)
    _seen_tool_ids: set[str] = field(default_factory=set)
    _tool_start: float | None = None
    _tool_seconds: float = 0.0

    def mark_event(self, now: float) -> None:
        if self.first_event_ms is None:
            self.first_event_ms = self.elapsed(now)

    def record(self, activity: RuntimeActivity, now: float) -> None:
        if activity.kind in {RuntimeEventKind.ASSISTANT_MESSAGE, RuntimeEventKind.TOOL_STARTED}:
            if self.first_feedback_ms is None:
                self.first_feedback_ms = self.elapsed(now)
        tool_id = activity.tool_use_id
        if activity.kind == RuntimeEventKind.TOOL_STARTED:
            if tool_id and tool_id in self._seen_tool_ids:
                return
            self.tool_calls += 1
            if tool_id:
                self._seen_tool_ids.add(tool_id)
            if tool_id and tool_id not in self._active_tools:
                if not self._active_tools:
                    self._tool_start = now
                self._active_tools.add(tool_id)
        elif activity.kind == RuntimeEventKind.TOOL_FINISHED and tool_id in self._active_tools:
            self._active_tools.remove(tool_id)
            if not self._active_tools and self._tool_start is not None:
                self._tool_seconds += max(0.0, now - self._tool_start)
                self._tool_start = None

    def elapsed(self, now: float) -> int:
        return max(0, int((now - self.started_at) * 1000))

    def summary(self, now: float) -> dict[str, int | None]:
        # 并行工具只累计时间区间的并集；被中断的未结束工具计到观测终点。
        pending = max(0.0, now - self._tool_start) if self._tool_start is not None else 0.0
        return {
            "total_ms": self.elapsed(now), "launch_ms": self.launch_ms,
            "first_event_ms": self.first_event_ms, "first_feedback_ms": self.first_feedback_ms,
            "result_ms": self.result_ms, "tool_calls": self.tool_calls,
            "tool_span_ms": int((self._tool_seconds + pending) * 1000),
            "unfinished_tools": len(self._active_tools),
        }


class ClaudeCodeRuntime:
    """Run one turn through Claude Code without reimplementing its agent loop."""

    investigation_entry_version = 1
    incident_trace_version = 2
    # 新契约要求每条面向用户的决策都带 assessment；缺失时宿主补问一次。
    incident_assessment_version = 1

    def __init__(
        self,
        settings: Settings,
        runner: Runner = subprocess.run,
        popen_factory: PopenFactory = subprocess.Popen,
    ) -> None:
        self.settings = settings
        self._runner = runner
        self._popen_factory = popen_factory
        self._uses_default_runner = runner is subprocess.run
        self._uses_default_popen = popen_factory is subprocess.Popen
        self._active: dict[str, subprocess.Popen[str]] = {}
        self._interrupted: set[str] = set()
        self._active_lock = threading.Lock()

    def run(self, turn: RuntimeTurn) -> RuntimeResult:
        result = self.run_structured(turn, AgentDecision)
        return RuntimeResult(
            decision=result.output,
            runtime_session_id=result.runtime_session_id,
            usage=result.usage,
        )

    def run_observed(
        self,
        turn: RuntimeTurn,
        run_id: str,
        event_sink: RuntimeEventSink,
    ) -> RuntimeResult:
        """Run stream-json and emit sanitized lifecycle evidence as it arrives."""

        result = self.run_structured_observed(turn, AgentDecision, run_id, event_sink)
        return RuntimeResult(
            decision=result.output,
            runtime_session_id=result.runtime_session_id,
            usage=result.usage,
        )

    def run_structured_observed(
        self,
        turn: RuntimeTurn,
        response_model: type[StructuredOutputT],
        run_id: str,
        event_sink: RuntimeEventSink,
    ) -> StructuredRuntimeResult[StructuredOutputT]:
        """Run any structured contract through stream-json with live activity events."""

        with self._launch_invocation(
            turn,
            response_model,
            stream=True,
            validate=self._uses_default_popen,
        ) as command:
            return self._execute_structured_observed(
                command,
                turn,
                response_model,
                run_id,
                event_sink,
            )

    def _execute_structured_observed(
        self,
        command: list[str],
        turn: RuntimeTurn,
        response_model: type[StructuredOutputT],
        run_id: str,
        event_sink: RuntimeEventSink,
    ) -> StructuredRuntimeResult[StructuredOutputT]:
        """Execute one prepared streaming invocation while its prompt file remains alive."""

        started_at = time.monotonic()
        timing = _TurnTiming(started_at)
        timing_status = "failed_or_interrupted"
        logger.info(
            "observed_turn_started session_id=%s run_id=%s mode=%s model=%s resumed=%s "
            "command=%s workspace=%s",
            turn.session_id,
            run_id,
            turn.mode.value,
            turn.model_override or self.settings.claude_model,
            bool(turn.runtime_session_id),
            command[0],
            turn.workspace,
        )
        try:
            process = self._popen_factory(
                command,
                cwd=turn.workspace,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_turn_environment(turn),
                text=True,
                encoding="utf-8",
                errors="replace",
                **hidden_window_options(),
            )
        except FileNotFoundError as exc:
            logger.error(
                "observed_turn_failed session_id=%s run_id=%s "
                "reason=runtime_launch_target_not_found command=%s workspace=%s",
                turn.session_id,
                run_id,
                command[0],
                turn.workspace,
            )
            raise self._launch_not_found_error(command[0], turn.workspace, exc) from exc
        except OSError as exc:
            detail = _log_safe_detail(_redact(str(exc)))
            logger.error(
                "observed_turn_failed session_id=%s run_id=%s reason=runtime_os_error "
                "command=%s workspace=%s detail=%s",
                turn.session_id,
                run_id,
                command[0],
                turn.workspace,
                detail,
            )
            raise ClaudeCodeError(f"Claude Code 进程启动失败：{detail}") from exc

        if process.stdin is None or process.stdout is None or process.stderr is None:
            self._terminate_process(process)
            raise ClaudeCodeError("Claude Code streaming pipes were not created.")
        timing.launch_ms = timing.elapsed(time.monotonic())
        with self._active_lock:
            self._active[run_id] = process
            self._interrupted.discard(run_id)

        line_queue: Queue[str | None] = Queue()
        stderr_chunks: list[str] = []

        def write_stdin() -> None:
            assert process.stdin is not None
            try:
                process.stdin.write(turn.user_message)
            except (BrokenPipeError, OSError):
                # The process error/result envelope remains the authoritative failure signal.
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        def read_stdout() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                line_queue.put(line)
            line_queue.put(None)

        def read_stderr() -> None:
            assert process.stderr is not None
            stderr_chunks.append(process.stderr.read())

        stdin_thread = threading.Thread(target=write_stdin, daemon=True)
        stdout_thread = threading.Thread(target=read_stdout, daemon=True)
        stderr_thread = threading.Thread(target=read_stderr, daemon=True)
        stdin_thread.start()
        stdout_thread.start()
        stderr_thread.start()
        deadline = started_at + self.settings.claude_timeout_seconds
        last_heartbeat = started_at
        stdout_done = False
        result_envelope: dict[str, Any] | None = None
        tool_context: dict[str, tuple[str, dict[str, Any]]] = {}
        model_calls = turn.model_call_offset
        tool_output_chars = 0
        workspace_roots = tuple(turn.workspace_roots or [turn.workspace])
        root_projects = dict(turn.root_projects or {})
        search_guard = BoundedSearchGuard(
            turn.workspace,
            [item for item in [turn.capability_dir, *workspace_roots] if item],
            max_calls=self.settings.agent_search_budget,
            hard_limit=self.settings.agent_search_hard_limit,
            extension=self.settings.agent_search_extension,
        )
        command_guard = BashCommandGuard(turn.allowed_tools)
        try:
            if isinstance(getattr(process, "pid", None), int):
                event_sink(RuntimeActivity(
                    run_id=run_id, kind=RuntimeEventKind.SYSTEM_INIT,
                    summary="Runtime process launched.", data={"runtime_pid": process.pid},
                ))
            while not (stdout_done and process.poll() is not None):
                now = time.monotonic()
                if now >= deadline:
                    self._terminate_process(process)
                    raise ClaudeCodeTimeoutError(
                        f"Claude Code exceeded the {self.settings.claude_timeout_seconds}s "
                        "turn timeout."
                    )
                try:
                    line = line_queue.get(timeout=min(0.25, max(0.01, deadline - now)))
                except Empty:
                    if now - last_heartbeat >= 5:
                        event_sink(
                            RuntimeActivity(
                                run_id=run_id,
                                kind=RuntimeEventKind.HEARTBEAT,
                                summary="Claude Code process is still running.",
                            )
                        )
                        last_heartbeat = now
                    continue
                if line is None:
                    stdout_done = True
                    continue
                try:
                    envelope = json.loads(line)
                except json.JSONDecodeError:
                    event_sink(
                        RuntimeActivity(
                            run_id=run_id,
                            kind=RuntimeEventKind.PROTOCOL_WARNING,
                            summary="Ignored one invalid stream-json line.",
                        )
                    )
                    continue
                if not isinstance(envelope, dict):
                    continue
                timing.mark_event(time.monotonic())
                if envelope.get("type") == "result":
                    result_envelope = envelope
                    timing.result_ms = timing.elapsed(time.monotonic())
                if envelope.get("type") == "assistant":
                    model_calls += 1
                    limit = self.settings.agent_max_model_calls_per_run
                    if model_calls > limit:
                        event_sink(
                            RuntimeActivity(
                                run_id=run_id,
                                kind=RuntimeEventKind.POLICY_BLOCKED,
                                summary=f"模型调用已达 {limit} 次上限，已保存进展。",
                                tool_name="model",
                                data={
                                    "model_calls": model_calls,
                                    "model_call_limit": limit,
                                    "budget_exhausted": True,
                                },
                            )
                        )
                        logger.warning(
                            "model_call_budget_blocked session_id=%s run_id=%s "
                            "model_calls=%d limit=%d",
                            turn.session_id,
                            run_id,
                            model_calls,
                            limit,
                        )
                        self._terminate_process(process)
                        raise ClaudeCodeModelCallBudgetError(limit)
                if envelope.get("type") == "user":
                    tool_output_chars += _tool_result_chars(
                        envelope,
                        tool_context,
                        exempt_read=turn.mode in {AgentMode.IMPLEMENT, AgentMode.VERIFY},
                    )
                    limit = self.settings.agent_max_tool_output_chars_per_run
                    if tool_output_chars > limit:
                        event_sink(
                            RuntimeActivity(
                                run_id=run_id,
                                kind=RuntimeEventKind.POLICY_BLOCKED,
                                summary=f"工具输出已达 {limit:,} 字符上限，已保存进展。",
                                tool_name="Read",
                                data={
                                    "tool_output_chars": tool_output_chars,
                                    "tool_output_limit": limit,
                                    "budget_exhausted": True,
                                },
                            )
                        )
                        logger.warning(
                            "tool_output_budget_blocked session_id=%s run_id=%s "
                            "tool_output_chars=%d limit=%d",
                            turn.session_id,
                            run_id,
                            tool_output_chars,
                            limit,
                        )
                        self._terminate_process(process)
                        raise ClaudeCodeToolOutputBudgetError(limit)
                # 同一消息的工具逐个审计，后一个被拦截时也保留前一个的记录。
                message = envelope.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                parts = [envelope]
                if envelope.get("type") == "assistant" and isinstance(content, list):
                    parts = [
                        {**envelope, "message": {**message, "content": [block]}}
                        for block in content
                    ]
                for part in parts:
                    blocked_search = _search_policy_violation(part, search_guard)
                    if blocked_search is not None:
                        violation, blocked_input = blocked_search
                        audit_data = _safe_tool_data(
                            violation.tool_name,
                            blocked_input,
                            turn.workspace,
                            workspace_roots,
                            root_projects,
                        )
                        event_sink(
                            RuntimeActivity(
                                run_id=run_id,
                                kind=RuntimeEventKind.POLICY_BLOCKED,
                                summary=(
                                    "源码调查预算已用完，已保留进展。"
                                    if violation.budget_exhausted
                                    else f"ACE blocked an invalid {violation.tool_name} search."
                                ),
                                tool_name=violation.tool_name,
                                data={**audit_data, **search_guard.progress_data(),
                                      "reason": violation.reason,
                                      "budget_exhausted": violation.budget_exhausted},
                            )
                        )
                        logger.warning(
                            "search_policy_blocked session_id=%s run_id=%s tool=%s reason=%s",
                            turn.session_id,
                            run_id,
                            violation.tool_name,
                            violation.reason,
                        )
                        self._terminate_process(process)
                        raise ClaudeCodeSearchPolicyError(violation)
                    blocked_command = _command_policy_violation(part, command_guard)
                    if blocked_command is not None:
                        event_sink(
                            RuntimeActivity(
                                run_id=run_id,
                                kind=RuntimeEventKind.POLICY_BLOCKED,
                                summary="ACE blocked a Bash command outside the allowlist.",
                                tool_name="Bash",
                                data={
                                    "reason": blocked_command.reason,
                                    "command_chars": len(blocked_command.command),
                                    "budget_exhausted": False,
                                },
                            )
                        )
                        logger.warning(
                            "command_policy_blocked session_id=%s run_id=%s reason=%s "
                            "command=%s",
                            turn.session_id,
                            run_id,
                            blocked_command.reason,
                            _log_safe_detail(blocked_command.command[:200], limit=200),
                        )
                        self._terminate_process(process)
                        raise ClaudeCodeCommandPolicyError(blocked_command)
                    for activity in _stream_activities(
                        part,
                        run_id=run_id,
                        workspace=turn.workspace,
                        workspace_roots=workspace_roots,
                        root_projects=root_projects,
                        tool_context=tool_context, attachment_paths=turn.attachment_paths,
                    ):
                        if turn.vision_only and activity.kind == RuntimeEventKind.TOOL_STARTED:
                            # CLI 已限制目录及工具。再核对事件归属，绝不采纳其他来源的图证。
                            if activity.tool_name != "StructuredOutput" and not (
                                activity.tool_name == "Read" and activity.data.get("image_number")
                            ):
                                raise RuntimePolicyBlockedError(
                                    "识图调用超出本次图片范围，已停止并放弃该结果。",
                                    policy="vision_only", operation=activity.tool_name or "unknown",
                                    reason="unexpected vision tool or file",
                                )
                        if (activity.kind == RuntimeEventKind.TOOL_STARTED
                                and (activity.tool_name or "").casefold() in {"glob", "grep"}):
                            activity.data.update(search_guard.progress_data())
                        timing.record(activity, time.monotonic())
                        event_sink(activity)

            returncode = process.wait(timeout=5)
            stderr_thread.join(timeout=1)
            interrupted = self._was_interrupted(run_id)
            if interrupted:
                raise RuntimeInterruptedError("Claude Code run was interrupted by the host.")
            if result_envelope:
                self._check_budget_result(turn, result_envelope)
            if returncode != 0:
                detail = _redact("".join(stderr_chunks).strip())
                raise ClaudeCodeError(detail or "Claude Code returned a non-zero exit code.")
            if result_envelope is None:
                raise ClaudeCodeError("Claude Code stream ended without a result envelope.")
            result = _structured_result_from_envelope(result_envelope, response_model)
            timing_status = "completed"
            logger.info(
                "observed_turn_completed session_id=%s run_id=%s runtime_session_id=%s "
                "elapsed_ms=%d input_tokens=%d output_tokens=%d cache_read_tokens=%d "
                "cost_usd=%s turns=%s model_calls=%d tool_output_chars=%d",
                turn.session_id,
                run_id,
                result.runtime_session_id,
                _elapsed_ms(started_at),
                result.usage.input_tokens,
                result.usage.output_tokens,
                result.usage.cache_read_tokens,
                result.usage.cost_usd,
                result.usage.turns,
                model_calls,
                tool_output_chars,
            )
            return result
        except Exception as exc:
            logger.warning(
                "observed_turn_failed session_id=%s run_id=%s cause=%s type=%s "
                "policy=%s elapsed_ms=%d stderr_tail=%s",
                turn.session_id,
                run_id,
                _failure_cause(exc, result_envelope, self._was_interrupted(run_id)),
                type(exc).__name__,
                getattr(exc, "policy", "-"),
                _elapsed_ms(started_at),
                _log_safe_detail(_redact("".join(stderr_chunks)[-400:]), limit=400),
            )
            raise
        finally:
            logger.info(
                "runtime_timing session_id=%s run_id=%s status=%s metrics=%s",
                turn.session_id, run_id, timing_status,
                json.dumps(timing.summary(time.monotonic()), separators=(",", ":")),
            )
            if process.poll() is None:
                self._terminate_process(process)
            stdin_thread.join(timeout=1)
            with self._active_lock:
                self._active.pop(run_id, None)
                self._interrupted.discard(run_id)

    def interrupt(self, run_id: str) -> bool:
        with self._active_lock:
            process = self._active.get(run_id)
            if process is None or process.poll() is not None:
                return False
            self._interrupted.add(run_id)
        self._terminate_process(process)
        return True

    def run_structured(
        self,
        turn: RuntimeTurn,
        response_model: type[StructuredOutputT],
    ) -> StructuredRuntimeResult[StructuredOutputT]:
        """Run Claude Code with any project-owned Pydantic output contract."""

        with self._launch_invocation(
            turn,
            response_model,
            validate=self._uses_default_runner,
        ) as command:
            return self._execute_structured(command, turn, response_model)

    def _execute_structured(
        self,
        command: list[str],
        turn: RuntimeTurn,
        response_model: type[StructuredOutputT],
    ) -> StructuredRuntimeResult[StructuredOutputT]:
        """Execute one prepared JSON invocation while its prompt file remains alive."""

        started_at = time.monotonic()
        logger.info(
            "turn_started session_id=%s mode=%s model=%s resumed=%s command=%s workspace=%s",
            turn.session_id,
            turn.mode.value,
            turn.model_override or self.settings.claude_model,
            bool(turn.runtime_session_id),
            command[0],
            turn.workspace,
        )
        try:
            completed = self._runner(
                command,
                cwd=turn.workspace,
                input=turn.user_message,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.settings.claude_timeout_seconds,
                check=False,
                env=_turn_environment(turn),
                **hidden_window_options(),
            )
        except FileNotFoundError as exc:
            logger.error(
                "turn_failed session_id=%s reason=runtime_launch_target_not_found "
                "command=%s workspace=%s elapsed_ms=%d",
                turn.session_id,
                command[0],
                turn.workspace,
                _elapsed_ms(started_at),
            )
            raise self._launch_not_found_error(command[0], turn.workspace, exc) from exc
        except OSError as exc:
            detail = _log_safe_detail(_redact(str(exc)))
            logger.error(
                "turn_failed session_id=%s reason=runtime_os_error command=%s workspace=%s "
                "elapsed_ms=%d detail=%s",
                turn.session_id,
                command[0],
                turn.workspace,
                _elapsed_ms(started_at),
                detail,
            )
            raise ClaudeCodeError(f"Claude Code 进程启动失败：{detail}") from exc
        except subprocess.TimeoutExpired as exc:
            logger.warning(
                "turn_timeout session_id=%s mode=%s timeout_seconds=%d elapsed_ms=%d",
                turn.session_id,
                turn.mode.value,
                self.settings.claude_timeout_seconds,
                _elapsed_ms(started_at),
            )
            raise ClaudeCodeTimeoutError(
                f"Claude Code exceeded the {self.settings.claude_timeout_seconds}s turn timeout."
            ) from exc

        if completed.returncode != 0:
            if completed.stdout and completed.stdout.lstrip().startswith("{"):
                try:
                    self._check_budget_result(turn, json.loads(completed.stdout))
                except json.JSONDecodeError:
                    pass
            detail = _redact((completed.stderr or completed.stdout).strip())
            logger.error(
                "turn_failed session_id=%s reason=nonzero_exit returncode=%d elapsed_ms=%d "
                "detail=%s",
                turn.session_id,
                completed.returncode,
                _elapsed_ms(started_at),
                _log_safe_detail(detail),
            )
            raise ClaudeCodeError(detail or "Claude Code returned a non-zero exit code.")

        try:
            envelope: dict[str, Any] = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            logger.error(
                "turn_failed session_id=%s reason=invalid_json elapsed_ms=%d",
                turn.session_id,
                _elapsed_ms(started_at),
            )
            raise ClaudeCodeError(
                "Claude Code did not return a valid JSON result envelope."
            ) from exc

        self._check_budget_result(turn, envelope)
        if envelope.get("is_error") is True or envelope.get("subtype") not in {
            None,
            "success",
        }:
            detail = _redact(str(envelope.get("result") or "Claude Code reported an error."))
            logger.error(
                "turn_failed session_id=%s reason=model_error subtype=%s elapsed_ms=%d detail=%s",
                turn.session_id,
                envelope.get("subtype"),
                _elapsed_ms(started_at),
                _log_safe_detail(detail),
            )
            raise ClaudeCodeError(detail)

        structured = envelope.get("structured_output")
        if structured is None:
            logger.error(
                "turn_failed session_id=%s reason=missing_structured_output elapsed_ms=%d",
                turn.session_id,
                _elapsed_ms(started_at),
            )
            raise ClaudeCodeError(
                "Claude Code completed without the structured result required by the "
                "agent contract."
            )
        try:
            output = response_model.model_validate(structured)
        except ValidationError as exc:
            label = "agent decision" if response_model is AgentDecision else "structured decision"
            logger.error(
                "turn_failed session_id=%s reason=invalid_%s elapsed_ms=%d",
                turn.session_id,
                label.replace(" ", "_"),
                _elapsed_ms(started_at),
            )
            raise ClaudeCodeError(f"Claude Code returned an invalid {label}: {exc}") from exc

        runtime_session_id = envelope.get("session_id")
        if not isinstance(runtime_session_id, str) or not runtime_session_id:
            logger.error(
                "turn_failed session_id=%s reason=missing_runtime_session elapsed_ms=%d",
                turn.session_id,
                _elapsed_ms(started_at),
            )
            raise ClaudeCodeError("Claude Code result did not include a resumable session id.")

        usage_data = envelope.get("usage") or {}
        usage = AgentUsage(
            input_tokens=int(usage_data.get("input_tokens", 0) or 0),
            output_tokens=int(usage_data.get("output_tokens", 0) or 0),
            cache_read_tokens=int(usage_data.get("cache_read_input_tokens", 0) or 0),
            cost_usd=_optional_float(envelope.get("total_cost_usd")),
            duration_ms=_optional_int(envelope.get("duration_ms")),
            turns=_optional_int(envelope.get("num_turns")),
        )
        logger.info(
            "turn_completed session_id=%s runtime_session_id=%s status=%s elapsed_ms=%d "
            "input_tokens=%d output_tokens=%d cache_read_tokens=%d cost_usd=%s turns=%s",
            turn.session_id,
            runtime_session_id,
            getattr(output, "status", "unknown"),
            _elapsed_ms(started_at),
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_read_tokens,
            usage.cost_usd,
            usage.turns,
        )
        return StructuredRuntimeResult(
            output=output,
            runtime_session_id=runtime_session_id,
            usage=usage,
        )

    def _check_budget_result(self, turn: RuntimeTurn, envelope: dict[str, Any]) -> None:
        """CLI 触达预算时有时直接返回错误终态，沿用主流程的暂停恢复入口。"""
        subtype = envelope.get("subtype")
        limit = self.settings.agent_max_model_calls_per_run
        if subtype == "error_max_budget_usd":
            raise ClaudeCodeModelCallBudgetError(limit, cost=True)
        if subtype == "error_max_turns" or (
            (turn.vision_only or turn.model_call_offset)
            and (_optional_int(envelope.get("num_turns")) or 0) + turn.model_call_offset > limit
        ):
            raise ClaudeCodeModelCallBudgetError(limit)

    def build_command(
        self,
        turn: RuntimeTurn,
        response_model: type[BaseModel] = AgentDecision,
        *,
        system_prompt_file: str | Path,
        stream: bool = False,
    ) -> list[str]:
        prompt_path = Path(system_prompt_file)
        if not prompt_path.is_file():
            raise ValueError(f"System prompt file does not exist: {prompt_path}")
        limit = self.settings.agent_max_model_calls_per_run
        if turn.model_call_offset >= limit:
            raise ClaudeCodeModelCallBudgetError(limit)
        budget = self.settings.max_budget_usd
        if budget is not None and turn.cost_offset_usd >= budget:
            raise ClaudeCodeModelCallBudgetError(limit, cost=True)
        allowed_tools = _vision_read_rules(turn) if turn.vision_only else turn.allowed_tools
        contract = response_model.model_json_schema()
        # 新模型调用必须返回小结，持久化模型仍允许读取没有该字段的历史任务。
        summary = contract.get("properties", {}).get("call_summary", {})
        reference = {"$ref": "#/$defs/CallSummary"}
        if reference in summary.get("anyOf", []):
            contract["properties"]["call_summary"] = reference
            contract.setdefault("required", []).append("call_summary")
        schema = json.dumps(contract, ensure_ascii=False, separators=(",", ":"))
        command = [
            self.settings.claude_command,
            "-p",
            "--safe-mode",
            "--no-chrome",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--setting-sources",
            "",
            "--output-format",
            "stream-json" if stream else "json",
            "--input-format",
            "text",
            "--model",
            turn.model_override or self.settings.claude_model,
            "--permission-mode",
            "dontAsk" if turn.vision_only else turn.permission_mode,
            "--tools",
            "Read" if turn.vision_only else ",".join(turn.tools),
        ]
        if turn.vision_only:
            command.extend(["--restricted", "--no-session-persistence"])
        if allowed_tools:
            command.extend(["--allowedTools", *allowed_tools])
        command.extend(
            [
                "--append-system-prompt-file",
                str(prompt_path),
                "--json-schema",
                schema,
            ]
        )
        if stream:
            command.extend(["--verbose", "--include-hook-events"])
        read_directories = [
            item
            for item in [turn.capability_dir, *turn.additional_dirs]
            if item
        ]
        for directory in dict.fromkeys(read_directories):
            command.extend(["--add-dir", directory])
        if turn.vision_only or turn.model_call_offset:
            command.extend(["--max-turns", str(limit - turn.model_call_offset)])
        if budget is not None:
            command.extend(["--max-budget-usd", str(budget - turn.cost_offset_usd)])
        if turn.runtime_session_id:
            command.extend(["--resume", turn.runtime_session_id])
        else:
            command.extend(["--session-id", turn.new_session_id or turn.session_id])
        return command

    @contextmanager
    def _launch_invocation(
        self,
        turn: RuntimeTurn,
        response_model: type[BaseModel],
        *,
        stream: bool = False,
        validate: bool,
    ) -> Iterator[list[str]]:
        """Keep large prompts out of argv and remove the temporary file after the run."""

        with TemporaryDirectory(prefix="ace-claude-") as prompt_dir:
            prompt_path = Path(prompt_dir) / "system-prompt.md"
            prompt_path.write_text(turn.system_prompt, encoding="utf-8")
            command = self.build_command(
                turn,
                response_model,
                system_prompt_file=prompt_path,
                stream=stream,
            )
            command = self._prepare_launch_command(command, turn, validate=validate)
            command_chars = _command_line_chars(command)
            schema_chars = len(command[command.index("--json-schema") + 1])
            logger.info(
                "runtime_input_prepared session_id=%s transport=prompt_file+stdin "
                "command_chars=%d system_prompt_chars=%d user_message_chars=%d "
                "json_schema_chars=%d",
                turn.session_id,
                command_chars,
                len(turn.system_prompt),
                len(turn.user_message),
                schema_chars,
            )
            _validate_command_line_length(command, command_chars)
            yield command

    def _prepare_launch_command(
        self,
        command: list[str],
        turn: RuntimeTurn,
        *,
        validate: bool,
    ) -> list[str]:
        """Recover stale executable settings and validate real process launch targets."""

        if not validate:
            return command
        configured = command[0]
        resolved = resolve_claude_command(configured)
        if resolved != configured:
            logger.warning(
                "runtime_command_recovered configured=%s resolved=%s",
                configured,
                resolved,
            )
        prepared = [resolved, *command[1:]]
        workspace = Path(turn.workspace).expanduser()
        if not workspace.is_dir():
            error = ClaudeCodeError(
                f"项目目录不存在或不可访问：{workspace}。请在系统配置中重新选择项目目录。"
            )
            logger.error(
                "runtime_launch_preflight_failed reason=workspace_not_found command=%s "
                "workspace=%s",
                resolved,
                workspace,
            )
            raise error
        executable = Path(resolved).expanduser()
        if not executable.is_file():
            error = ClaudeCodeError(
                f"Claude Code 程序不存在或不可访问：{resolved}。"
                "请在系统配置中重新选择真实的 claude.exe。"
            )
            logger.error(
                "runtime_launch_preflight_failed reason=runtime_not_found command=%s "
                "workspace=%s",
                resolved,
                workspace,
            )
            raise error
        return prepared

    @staticmethod
    def _launch_not_found_error(
        command: str,
        workspace: str,
        cause: FileNotFoundError,
    ) -> ClaudeCodeError:
        """Differentiate an invalid executable from an invalid subprocess working directory."""

        workspace_path = Path(workspace).expanduser()
        if not workspace_path.is_dir():
            return ClaudeCodeError(
                f"项目目录不存在或不可访问：{workspace_path}。"
                "请在系统配置中重新选择项目目录。"
            )
        executable = Path(command).expanduser()
        if not executable.is_file():
            return ClaudeCodeError(
                f"Claude Code 程序不存在或不可访问：{command}。"
                "请在系统配置中重新选择真实的 claude.exe。"
            )
        detail = " ".join(str(cause).split())[:500]
        return ClaudeCodeError(
            "Claude Code 进程启动失败，但程序和项目目录均存在。"
            f"系统错误：{detail or 'FileNotFoundError'}"
        )

    def _was_interrupted(self, run_id: str) -> bool:
        with self._active_lock:
            return run_id in self._interrupted

    @staticmethod
    def _terminate_process(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def _turn_environment(turn: RuntimeTurn) -> dict[str, str]:
    """模型选择只影响当前子进程，保留调用方配置的服务地址与凭据。"""
    env = {**os.environ, **turn.environment}
    if turn.model_override:
        env["ANTHROPIC_MODEL"] = turn.model_override
    if turn.vision_only:
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def _vision_read_rules(turn: RuntimeTurn) -> list[str]:
    """读权限仅适用于专用空白会话，工作区内不得混入其他文件或目录。"""
    root = Path(turn.workspace).resolve(strict=True)
    if (turn.mode != AgentMode.INSPECT or turn.history or turn.runtime_session_id
            or turn.additional_dirs or turn.capability_dir or turn.root_projects
            or any(Path(item).resolve() != root for item in turn.workspace_roots)):
        raise ClaudeCodeError("识图必须使用独立会话和仅包含本次图片的临时目录。")
    images = [Path(path) for path in turn.attachment_paths]
    if not images or any(
        not image.is_absolute() or image.parent != root or image.is_symlink()
        or not image.is_file() or image.suffix.casefold() not in SUPPORTED_IMAGE_SUFFIXES
        or not re.fullmatch(r"[a-zA-Z0-9_.-]+", image.name)
        for image in images
    ) or set(root.iterdir()) != set(images):
        raise ClaudeCodeError("识图临时目录与本次授权图片不一致。")
    return [f"Read(./{image.name})" for image in images]


def _runtime_result_from_envelope(envelope: dict[str, Any]) -> RuntimeResult:
    result = _structured_result_from_envelope(envelope, AgentDecision)
    return RuntimeResult(
        decision=result.output,
        runtime_session_id=result.runtime_session_id,
        usage=result.usage,
    )


def _structured_result_from_envelope(
    envelope: dict[str, Any],
    response_model: type[StructuredOutputT],
) -> StructuredRuntimeResult[StructuredOutputT]:
    if envelope.get("is_error") is True or envelope.get("subtype") not in {
        None,
        "success",
    }:
        raise ClaudeCodeError(
            _redact(str(envelope.get("result") or "Claude Code reported an error."))
        )
    structured = envelope.get("structured_output")
    if structured is None:
        raise ClaudeCodeError(
            "Claude Code completed without the structured result required by the agent contract."
        )
    try:
        output = response_model.model_validate(structured)
    except ValidationError as exc:
        # 结构契约问题可依靠一次明确纠正修好；按可重试的错误上抛，避免整轮调查作废。
        logger.warning(
            "invalid_decision session_id=%s errors=%d detail=%s",
            envelope.get("session_id"),
            len(exc.errors()),
            _log_safe_detail(str(exc), limit=400),
        )
        raise ClaudeCodeInvalidDecisionError(str(exc)) from exc
    runtime_session_id = envelope.get("session_id")
    if not isinstance(runtime_session_id, str) or not runtime_session_id:
        raise ClaudeCodeError("Claude Code result did not include a resumable session id.")
    usage_data = envelope.get("usage") or {}
    return StructuredRuntimeResult(
        output=output,
        runtime_session_id=runtime_session_id,
        usage=AgentUsage(
            input_tokens=int(usage_data.get("input_tokens", 0) or 0),
            output_tokens=int(usage_data.get("output_tokens", 0) or 0),
            cache_read_tokens=int(usage_data.get("cache_read_input_tokens", 0) or 0),
            cost_usd=_optional_float(envelope.get("total_cost_usd")),
            duration_ms=_optional_int(envelope.get("duration_ms")),
            turns=_optional_int(envelope.get("num_turns")),
        ),
    )


def _stream_activities(
    envelope: dict[str, Any],
    *,
    run_id: str,
    workspace: str,
    workspace_roots: tuple[str, ...] | list[str] = (),
    root_projects: dict[str, str] | None = None,
    tool_context: dict[str, tuple[str, dict[str, Any]]],
    attachment_paths: tuple[str, ...] | list[str] = (),
) -> list[RuntimeActivity]:
    event_type = str(envelope.get("type") or "")
    activities: list[RuntimeActivity] = []
    if event_type == "system" and envelope.get("subtype") == "init":
        activities.append(
            RuntimeActivity(
                run_id=run_id,
                kind=RuntimeEventKind.SYSTEM_INIT,
                summary="Claude Code initialized the Runtime session.",
                data={
                    "model": _safe_runtime_text(
                        str(envelope.get("model") or ""), workspace,
                        roots=workspace_roots,
                    ),
                },
            )
        )
        return activities

    message = envelope.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return activities
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if event_type == "assistant" and block_type == "text":
            summary = _safe_runtime_text(
                str(block.get("text") or ""), workspace,
                roots=workspace_roots, limit=1600,
            )
            if summary:
                activities.append(
                    RuntimeActivity(
                        run_id=run_id,
                        kind=RuntimeEventKind.ASSISTANT_MESSAGE,
                        summary=summary,
                    )
                )
        elif event_type == "assistant" and block_type == "tool_use":
            tool_name = str(block.get("name") or "unknown")
            tool_use_id = str(block.get("id") or "") or None
            data = _safe_tool_data(
                tool_name, block.get("input"), workspace, workspace_roots, root_projects,
            )
            if tool_name.casefold() == "read" and attachment_paths:
                raw = block.get("input")
                path = raw.get("file_path") if isinstance(raw, dict) else None
                if isinstance(path, str) and Path(path).is_absolute():
                    for number, attached in enumerate(attachment_paths, 1):
                        if Path(path) == Path(attached):
                            data["image_number"] = number
                            break
            if tool_use_id:
                tool_context[tool_use_id] = (tool_name, data)
            activities.append(
                RuntimeActivity(
                    run_id=run_id,
                    kind=RuntimeEventKind.TOOL_STARTED,
                    summary=f"Claude Code started {tool_name}.",
                    tool_name=tool_name,
                    tool_use_id=tool_use_id,
                    data=data,
                )
            )
        elif event_type == "user" and block_type == "tool_result":
            tool_use_id = str(block.get("tool_use_id") or "") or None
            tool_name, data = tool_context.get(tool_use_id or "", ("unknown", {}))
            is_error = bool(block.get("is_error", False))
            if data.get("image_number"):
                blocks = block.get("content")
                data = {**data, "image_delivered": not is_error and isinstance(blocks, list)
                        and any(isinstance(item, dict) and item.get("type") == "image"
                                for item in blocks)}
            # 仅认可 Runtime 明确提供的退出码，不从模型文本或自然语言输出猜测成功。
            tool_result = envelope.get("tool_use_result")
            exit_code = None
            if isinstance(tool_result, dict):
                candidate = tool_result.get("exit_code", tool_result.get("exitCode"))
                if isinstance(candidate, int) and not isinstance(candidate, bool):
                    exit_code = candidate
            activities.append(
                RuntimeActivity(
                    run_id=run_id,
                    kind=RuntimeEventKind.TOOL_FINISHED,
                    summary=(
                        f"Claude Code {tool_name} failed."
                        if is_error
                        else f"Claude Code finished {tool_name}."
                    ),
                    tool_name=tool_name,
                    tool_use_id=tool_use_id,
                    data={**data, "is_error": is_error, "exit_code": exit_code},
                )
            )
    return activities


def _tool_result_chars(
    envelope: dict[str, Any],
    tool_context: dict[str, tuple[str, dict[str, Any]]] | None = None,
    *,
    exempt_read: bool = False,
) -> int:
    """Count text returned to the model so the host can bound cumulative context growth.

    In write/verify modes, Read results are exempted: the agent must inspect target files
    before editing, so blocking on Read output defeats the write turn.
    """

    message = envelope.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return 0
    total = 0
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        if exempt_read and tool_context is not None:
            tool_use_id = str(block.get("tool_use_id") or "") or None
            tool_name = tool_context.get(tool_use_id or "", ("unknown", {}))[0]
            if tool_name.casefold() == "read":
                continue
        value = block.get("content")
        if isinstance(value, str):
            total += len(value)
        elif isinstance(value, list):
            total += sum(
                len(item.get("text", ""))
                for item in value
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            )
    return total


def _command_policy_violation(
    envelope: dict[str, Any],
    guard: BashCommandGuard,
) -> BashPolicyViolation | None:
    if envelope.get("type") != "assistant":
        return None
    message = envelope.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        violation = guard.inspect(str(block.get("name") or ""), block.get("input"))
        if violation is not None:
            return violation
    return None


def _search_policy_violation(
    envelope: dict[str, Any],
    guard: BoundedSearchGuard,
) -> tuple[SearchPolicyViolation, Any] | None:
    if envelope.get("type") != "assistant":
        return None
    message = envelope.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        violation = guard.inspect(
            str(block.get("name") or "unknown"),
            block.get("input"),
            tool_use_id=block.get("id"),
        )
        if violation is not None:
            return violation, block.get("input")
    return None


def _safe_tool_data(
    tool_name: str,
    raw_input: Any,
    workspace: str,
    workspace_roots: tuple[str, ...] | list[str] = (),
    root_projects: dict[str, str] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw_input, dict):
        return {}
    if tool_name.casefold() == "bash":
        data = {
            "command": _safe_runtime_text(
                str(raw_input.get("command") or ""), workspace,
                roots=workspace_roots, limit=800,
            )
        }
        # 用原始命令识别验证目标。命令摘要会截断并隐藏路径，不能作为归属依据。
        project_id = _bash_command_project(
            str(raw_input.get("command") or ""), workspace, root_projects,
        )
        if project_id:
            data["project_id"] = project_id
        return data
    data: dict[str, Any] = {}
    for key in ("file_path", "path"):
        if raw_input.get(key):
            hint, project_id = _safe_path_hint(
                str(raw_input[key]), workspace, workspace_roots, root_projects,
            )
            data["path"] = hint
            if project_id:
                data["project_id"] = project_id
            break
    if raw_input.get("pattern"):
        data["pattern"] = _safe_runtime_text(
            str(raw_input["pattern"]), workspace,
            roots=workspace_roots, limit=300,
        )
    for key in ("glob", "type", "output_mode"):
        if raw_input.get(key):
            data[key] = _safe_runtime_text(
                str(raw_input[key]), workspace, roots=workspace_roots, limit=100,
            )
    head_limit = raw_input.get("head_limit")
    if isinstance(head_limit, int) and not isinstance(head_limit, bool):
        data["head_limit"] = head_limit
    return data


def _safe_path_hint(
    value: str,
    workspace: str,
    workspace_roots: tuple[str, ...] | list[str] = (),
    root_projects: dict[str, str] | None = None,
) -> tuple[str, str | None]:
    """返回相对路径和项目归属；越界路径仍以占位符隐藏真实位置。"""
    candidate = Path(value).expanduser()
    primary = str(Path(workspace).resolve())
    roots = [str(Path(root).resolve()) for root in (workspace_roots or (primary,)) if root]
    root_projects = root_projects or {}
    if candidate.is_absolute():
        try:
            resolved = candidate.resolve()
        except (OSError, ValueError):
            return "<OUTSIDE_WORKSPACE>", None
        matched: str | None = None
        for root in roots:
            if resolved.is_relative_to(root) and (
                matched is None or len(Path(root).parts) > len(Path(matched).parts)
            ):
                matched = root
        if matched is None:
            return "<OUTSIDE_WORKSPACE>", None
        return resolved.relative_to(matched).as_posix(), root_projects.get(matched)
    if ".." in candidate.parts:
        return "<OUTSIDE_WORKSPACE>", None
    return candidate.as_posix(), root_projects.get(primary)


def _safe_runtime_text(
    value: str,
    workspace: str,
    *,
    roots: tuple[str, ...] | list[str] = (),
    limit: int = 300,
) -> str:
    text = _redact(value)
    primary = str(Path(workspace).resolve())
    candidates = {primary, *[
        str(Path(root).resolve()) for root in roots if root
    ]}
    for root in sorted(candidates, key=len, reverse=True):
        placeholder = "<WORKSPACE>" if root == primary else "<PROJECT_ROOT>"
        text = re.sub(re.escape(root), placeholder, text, flags=re.I)
    text = re.sub(re.escape(str(Path.home())), "<USER_HOME>", text, flags=re.I)
    text = " ".join(text.split())
    return text[:limit] + ("…（已截短）" if len(text) > limit else "")


def _optional_int(value: Any) -> int | None:
    return int(value) if value is not None else None


def _optional_float(value: Any) -> float | None:
    return float(value) if value is not None else None


def _command_line_chars(command: list[str]) -> int:
    """Return the Windows CreateProcess command-line size without exposing its content."""

    return len(subprocess.list2cmdline(command))


def _validate_command_line_length(command: list[str], command_chars: int | None = None) -> None:
    """Fail before CreateProcess when the remaining argv still exceeds Windows limits."""

    if os.name != "nt":
        return
    measured = command_chars if command_chars is not None else _command_line_chars(command)
    if measured < _WINDOWS_COMMAND_LINE_LIMIT:
        return
    logger.error(
        "runtime_launch_preflight_failed reason=command_line_too_long command_chars=%d "
        "limit=%d",
        measured,
        _WINDOWS_COMMAND_LINE_LIMIT,
    )
    raise ClaudeCodeError(
        "Claude Code 启动参数仍超过 Windows 命令行长度限制。"
        "请减少挂载目录或升级 Runtime 传输配置。"
    )


def _failure_cause(
    exc: BaseException,
    result_envelope: dict[str, Any] | None,
    interrupted: bool,
) -> str:
    """归类一次运行失败，供日志快速区分宿主中断、超时、策略拦截与进程异常。"""

    if isinstance(exc, RuntimeInterruptedError) or interrupted:
        return "host_interrupt"
    if isinstance(exc, RuntimeTurnTimeoutError):
        return "timeout"
    if isinstance(exc, RuntimePolicyBlockedError):
        return f"policy_blocked:{exc.policy}"
    if result_envelope is None:
        return "no_result_envelope"
    return "process_error"


def _elapsed_ms(started_at: float) -> int:
    return round((time.monotonic() - started_at) * 1000)


def _log_safe_detail(detail: str, limit: int = 1000) -> str:
    """Keep provider diagnostics useful without allowing multiline log injection."""

    compact = " ".join(_redact(detail).split())
    return compact[:limit] or "none"


def _redact(text: str) -> str:
    text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", text)
    text = re.sub(
        r"(?i)(api[_-]?key|auth(?:orization)?|token|password|secret)\s*[:=]\s*\S+",
        r"\1=[REDACTED]",
        text,
    )
    return re.sub(r"(?i)\bsk-[A-Za-z0-9_-]{16,}\b", "[REDACTED_API_KEY]", text)
