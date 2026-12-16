"""输出瘦身以信息完整为前提：软建议在提示词，硬上限仅防极端失控。"""

import pytest
from pydantic import ValidationError

from autocoding_agent.core.models import (
    AgentDecision,
    AgentMode,
    AgentStatus,
    ApprovalRequest,
    ChangeProposal,
    ProposedChange,
)
from autocoding_agent.skills import SkillRegistry


def test_generous_hard_caps_preserve_complete_long_content():
    message = "## 结论\n" + "关键说明、风险与验证边界。" * 450
    current = "当前行为说明与兼容性边界。" * 250
    proposed = "修改后行为、边界条件与数据影响。" * 250
    decision = AgentDecision(
        status=AgentStatus.NEEDS_INPUT,
        message=message,
        assessment=None,
    )
    proposal = ChangeProposal(
        summary="方案概述与关键取舍。" * 80,
        changes=[ProposedChange(
            path="src/page.py", area="生产过账页面",
            current=current, proposed=proposed,
        )],
        expected_result="目标效果与验收条件。" * 80,
        impact=["兼容性、数据与项目边界说明。" * 30],
        validation=["验证步骤与预期结果说明。" * 30],
        preview_markdown="实施前预览内容。" * 400,
    )
    approval = ApprovalRequest(scope="modify", reason="请审阅", proposal=proposal)

    assert decision.message == message
    assert proposal.changes[0].current == current
    assert proposal.changes[0].proposed == proposed
    assert approval.proposal.preview_markdown == proposal.preview_markdown


def test_hard_caps_reject_only_extreme_runaway_output():
    with pytest.raises(ValidationError):
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="x" * 12001)
    with pytest.raises(ValidationError):
        ProposedChange(path="a.py", area="模块", current="x" * 8001, proposed="ok")
    with pytest.raises(ValidationError):
        ProposedChange(path="a.py", area="模块", current="ok", proposed="x" * 8001)


def test_schema_descriptions_carry_soft_guidance_not_tight_limits():
    decision = AgentDecision.model_json_schema()
    assert decision["properties"]["message"]["maxLength"] == 12000
    assert "不要重复 proposal" in decision["properties"]["message"]["description"]
    assert "完整信息保留在结构化字段里" in decision["properties"]["message"]["description"]

    defs = ApprovalRequest.model_json_schema()["$defs"]
    change = defs["ProposedChange"]["properties"]
    assert change["current"]["maxLength"] == 8000
    assert "不要粘贴整文件" in change["current"]["description"]
    assert "不要为了缩短而省略重要信息" in change["proposed"]["description"]
    assert defs["ChangeProposal"]["properties"]["summary"]["maxLength"] == 4000
    preview = defs["ChangeProposal"]["properties"]["preview_markdown"]
    assert 16000 in [item.get("maxLength") for item in preview.get("anyOf", [preview])]


def test_skills_keep_completeness_while_removing_proposal_repetition():
    skills = dict(SkillRegistry().load_all())
    propose = skills["propose_change"]
    assert "must summarize the proposal" not in propose
    assert "never justify omitting important information" in propose
    assert "do not paste whole files" in propose
    assert "rather than dropping information" in skills["clarify_requirement"]
    assert "do not repeat the approved" in skills["implement_change"]

    prompt = SkillRegistry().build_system_prompt(AgentMode.INSPECT, None)
    assert "emergency safety ceilings" in prompt
    assert "never omit a material" in prompt
