"""截图识别回执只能证明已看到图片，不能替代明确的源码线索调查。"""

import pytest
from test_vision_flows import VisionRuntime, attachment

from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
from autocoding_agent.config import Settings
from autocoding_agent.incident.engine import IncidentEngine
from autocoding_agent.incident.models import IncidentDecision, IncidentStatus


@pytest.mark.parametrize(("message", "should_check_source"), [
    ("请检查 Order1.cs", True),
    ("POST /orders/save 提交失败", True),
    ("请看看截图里的订单号", False),
])
def test_vision_read_does_not_replace_source_check(tmp_path, message, should_check_source):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Order1.cs").write_text("class Order1 {}", encoding="utf-8")
    settings = Settings(data_dir=tmp_path / "state", vision_model="vision-test", _env_file=None)
    runtime = VisionRuntime(
        settings,
        IncidentDecision(
            status="needs_input", message="待确认页面。", clarification_kind="source_fact",
            question="请提供页面名称或截图。",
        ),
        IncidentDecision(
            status="needs_input", message="待确认操作。", clarification_kind="business_choice",
            question="当时是新增还是编辑？",
        ),
    )
    engine = IncidentEngine(
        runtime, JsonIncidentStore(settings.data_dir), None, vision_model=settings.vision_model,
    )
    result = engine.start(repo, message, attachments=[attachment(tmp_path, "order.png")])

    assert result.status == IncidentStatus.NEEDS_INPUT
    assert len(runtime.vision_turns) == 1
    assert len(runtime.turns) == (2 if should_check_source else 1)
    if should_check_source:
        assert "focused read/search" in runtime.turns[1].user_message
        assert "新增还是编辑" in result.message
