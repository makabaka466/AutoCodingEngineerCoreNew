"""执行一次已准备好的模型回合，保留提供方的结构化结果与运行标识。"""

from __future__ import annotations

from typing import cast, overload

from autocoding_agent.model.runtime.result import RuntimeResult
from autocoding_agent.model.runtime.turn import RuntimeTurn
from autocoding_agent.ports.runtime import AgentRuntime, RuntimeEventSink
from autocoding_agent.ports.structured_runtime import (
    StructuredOutputT,
    StructuredRuntime,
    StructuredRuntimeResult,
)


@overload
def invoke_model(
    runtime: AgentRuntime, turn: RuntimeTurn, *,
    run_id: str | None = None, event_sink: RuntimeEventSink | None = None,
) -> RuntimeResult: ...


@overload
def invoke_model(
    runtime: StructuredRuntime, turn: RuntimeTurn, response_model: type[StructuredOutputT], *,
    run_id: str | None = None, event_sink: RuntimeEventSink | None = None,
) -> StructuredRuntimeResult[StructuredOutputT]: ...


def invoke_model(
    runtime: AgentRuntime | StructuredRuntime,
    turn: RuntimeTurn,
    response_model: type[StructuredOutputT] | None = None,
    *,
    run_id: str | None = None,
    event_sink: RuntimeEventSink | None = None,
) -> RuntimeResult | StructuredRuntimeResult[StructuredOutputT]:
    """按调用方约定的结果类型选取入口；有完整观测上下文时优先转发活动事件。

    旧开发运行时只实现 run，异常运行时按给定 schema 返回结果。选择完入口只调用一次，
    让模型错误和中断直接交给流程处理，避免一次失败触发第二次执行。
    """
    if run_id is not None and event_sink is not None:
        method = "run_observed" if response_model is None else "run_structured_observed"
        observed = getattr(runtime, method, None)
        if callable(observed):
            if response_model is None:
                return observed(turn, run_id, event_sink)
            return observed(turn, response_model, run_id, event_sink)
    if response_model is None:
        return cast(AgentRuntime, runtime).run(turn)
    return cast(StructuredRuntime, runtime).run_structured(turn, response_model)

