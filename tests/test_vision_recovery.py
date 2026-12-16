"""中断恢复只补充尚未处理的材料，不重放实施授权或已完成的识图。"""

import json

import pytest
from test_agent_flows import _approval
from test_vision_flows import VisionRuntime, attachment
from test_vision_flows import settings as settings

from autocoding_agent.application import build_application
from autocoding_agent.core.models import AgentDecision, AgentMode, ApprovalScope
from autocoding_agent.incident.application import build_incident_application
from autocoding_agent.incident.models import IncidentDecision
from autocoding_agent.model.investigation.image import ImageReadings
from autocoding_agent.ports.runtime import RuntimeInterruptedError


class InterruptedRuntime(VisionRuntime):
    """在指定调用返回结果前中断，后续由重新创建的应用读取落盘会话。"""

    def __init__(self, settings, stage, *decisions):
        super().__init__(settings, *decisions)
        self.stage = stage

    def run_structured_observed(self, turn, response_model, run_id, event_sink):
        if self.stage == ("vision" if response_model is ImageReadings else "inspect"):
            raise RuntimeInterruptedError("模拟停止")
        return super().run_structured_observed(turn, response_model, run_id, event_sink)

    def run(self, turn):
        if self.stage == turn.mode:
            raise RuntimeInterruptedError("模拟停止")
        return super().run(turn)


@pytest.mark.parametrize("build", [build_application, build_incident_application])
@pytest.mark.parametrize("stage", ["vision", "inspect"])
def test_resume_initial_input_after_stop(tmp_path, settings, build, stage):
    image = attachment(tmp_path, "order.png")
    log = attachment(tmp_path, "order.txt")
    app = build(settings, runtime=InterruptedRuntime(settings, stage))
    paused = app.start(tmp_path / "repo", "核对订单提交失败。", attachments=[image, log])
    assert paused.task_state == "paused"
    before = app.get_session(paused.session_id).image_evidence

    question = "请确认订单日期。"
    decision = (
        IncidentDecision(status="needs_input", message=question, question=question)
        if build is build_incident_application
        else AgentDecision(status="needs_input", message=question)
    )
    runtime = VisionRuntime(settings, decision)
    restarted = build(settings, runtime=runtime)
    result = restarted.resume(paused.session_id)
    assert result.task_state == "waiting_input", result.message
    turn, = runtime.turns
    assert turn.mode == AgentMode.INSPECT and not turn.attachment_paths
    assert "核对订单提交失败。" in turn.user_message and "order-note-475" in turn.user_message
    assert "SN-00042" in turn.user_message and image.path not in turn.user_message
    session = restarted.get_session(paused.session_id)
    evidence, = session.image_evidence
    if stage == "vision":
        assert not before and len(runtime.vision_turns) == 1
    else:
        assert not runtime.vision_turns and evidence.read_event_id == before[0].read_event_id
    assert sum(bool(message.attachments) for message in session.messages) == 1


def test_resume_interrupted_supplement_keeps_text_and_image(tmp_path, settings):
    question = AgentDecision(status="needs_input", message="哪一条订单？")
    app = build_application(settings, runtime=InterruptedRuntime(settings, "vision", question))
    first = app.start(tmp_path / "repo", "检查订单。")
    image = attachment(tmp_path, "order.png")
    paused = app.send(first.session_id, "第九行，订单补录。", attachments=[image])
    assert paused.task_state == "paused"

    runtime = VisionRuntime(settings, question)
    restarted = build_application(settings, runtime=runtime)
    restarted.resume(paused.session_id)
    turn, = runtime.turns
    target, = json.loads(runtime.vision_turns[0].user_message)
    assert target["attachment_id"] == image.id
    assert "第九行，订单补录。" in turn.user_message and "SN-00042" in turn.user_message
    assert "检查订单。" not in turn.user_message


def test_resume_interrupted_implementation_does_not_repeat_approval(tmp_path, settings):
    approval = _approval(ApprovalScope.MODIFY)
    app = build_application(settings, runtime=InterruptedRuntime(settings, "implement", approval))
    pending = app.start(tmp_path / "repo", "调整订单上传。")
    paused = app.approve(pending.session_id)
    assert paused.task_state == "recovery_required"

    runtime = VisionRuntime(settings, approval)
    restarted = build_application(settings, runtime=runtime)
    result = restarted.resume(paused.session_id)
    assert result.task_state == "waiting_modify_approval", result.message
    turn, = runtime.turns
    assert turn.mode == AgentMode.INSPECT and "Edit" not in turn.allowed_tools
    assert "The user approved" not in turn.user_message
    assert restarted.get_session(paused.session_id).approved_execution is None
