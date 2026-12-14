"""双模型公开进度只显示宿主记录的图号、状态和调用统计。"""

import pytest

from autocoding_agent.core.models import AgentEvent, EventType
from autocoding_agent.interfaces.analysis_trace import AnalysisTrace


def vision(status: str, **data) -> AgentEvent:
    return AgentEvent(
        type=EventType.RUNTIME_ACTIVITY, actor="host", message="PRIVATE MESSAGE",
        data={"kind": "vision", "status": status, "image_numbers": [1, 2],
              "model": "deepseek-v4-flash-vision-exp", **data},
    )


def test_vision_and_reasoning_steps_keep_their_roles_and_replay_once():
    trace = AnalysisTrace()
    turn = AgentEvent(type=EventType.TURN_STARTED, message="开始")
    start = vision("started")
    result = vision("recognized", image_numbers=[1], duration_ms=234, usage={
        "input_tokens": 88, "output_tokens": 7, "cost_usd": 0.00008, "other": "PRIVATE",
    })
    cached = vision("cached", image_numbers=[2], usage={"input_tokens": 500})
    main = AgentEvent(type=EventType.RUNTIME_STARTED, message="PRIVATE",
                      data={"model": "deepseek-v4-pro"})
    review = vision("reviewed", image_numbers=[2])
    trace.append([turn, start, result])
    trace.append([result, cached, main, review])
    steps = trace.sections[turn.id].steps
    assert [s.summary for s in steps] == [
        "图1、图2 · 正在识别", "图1 · 识别完成", "图2 · 复用已有识别结果",
        "开始推理 · deepseek-v4-pro", "图2 · 定向复核完成",
    ]
    assert steps[1].title == "图片识别" and steps[3].title == "推理模型"
    assert all(item in steps[1].detail for item in (
        "deepseek-v4-flash-vision-exp", "234 毫秒", "输入 88", "输出 7", "0.000080 美元",
    ))
    assert "tokens" not in steps[2].detail
    assert all(not s.failed and "PRIVATE" not in s.detail + s.summary for s in steps)


@pytest.mark.parametrize(("reason", "expected"), [
    ("unavailable", "附件不可用"), ("changed", "图片已变化"),
    ("incomplete", "未取得完整识别结果"), ("runtime", "识图调用失败"),
    ("budget", "本轮识图额度已用完"), ("interrupted", "识图已停止"),
    ("PRIVATE traceback", "识别失败"),
])
def test_failed_image_does_not_expose_file_credentials_or_raw_reply(reason, expected):
    trace = AnalysisTrace()
    trace.append([vision(
        "failed", reason=reason, image_numbers=[2], path="PRIVATE.png",
        model="https://PRIVATE.invalid/?token=secret", output="PRIVATE DATA",
        usage={"input_tokens": "PRIVATE"}, duration_ms="PRIVATE",
    )])
    [step] = trace.sections["legacy"].steps
    assert step.failed and step.summary == f"图2 · {expected}"
    assert step.detail == step.summary


def test_older_runtime_and_untrusted_or_invalid_vision_events_are_not_new_steps():
    trace = AnalysisTrace()
    bad_actor = vision("recognized")
    bad_actor.actor = "model"
    assert not trace.append([
        AgentEvent(type=EventType.RUNTIME_STARTED, message="旧会话"),
        bad_actor, vision("unknown"), vision("started", image_numbers=None),
    ])


def test_empty_result_charges_one_call_and_retry_is_not_a_final_failure():
    trace = AnalysisTrace()
    trace.append([
        AgentEvent(type=EventType.RUNTIME_STARTED, message="启动",
                   data={"mode": "vision", "model": "vision-model"}),
        vision("started", duration_ms=0),
        AgentEvent(type=EventType.RUNTIME_COMPLETED, message="完成",
                   data={"mode": "vision", "call_number": 1, "model_message": "PRIVATE"}),
        vision("incomplete", duration_ms=67, usage={"input_tokens": 190}),
        vision("retrying", image_numbers=[2]),
        AgentEvent(type=EventType.RUNTIME_FAILED, message="PRIVATE", data={"mode": "vision"}),
        vision("failed", image_numbers=[2], reason="runtime"),
    ])
    start, empty, retry, failed = trace.sections["legacy"].steps
    assert "耗时" not in start.detail
    assert "本次未取得识别结果" in empty.summary and "输入 190" in empty.detail
    assert not empty.failed and not retry.failed and failed.failed
    assert retry.summary == "图2 · 正在补读"


def test_image_read_detail_keeps_number_without_temporary_path():
    trace = AnalysisTrace()
    trace.append([AgentEvent(type=EventType.TOOL_FINISHED, actor="runtime", message="已读取",
                             data={"tool_name": "Read", "image_number": 1,
                                   "path": "PRIVATE.png", "image_delivered": True,
                                   "is_error": False})])
    [step] = trace.sections["legacy"].steps
    assert "图1" in step.detail and "PRIVATE" not in step.detail
