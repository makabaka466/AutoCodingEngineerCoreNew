"""验证阶段裁剪只改变发送给模型的契约，保留合法的证据、权限与恢复分支。"""

import json
import re

import pytest
from pydantic import ValidationError
from test_claude_runtime import _settings, _turn

from autocoding_agent.adapters.claude_code import ClaudeCodeRuntime
from autocoding_agent.model.development.decision import AgentDecision, AgentStatus
from autocoding_agent.model.incident.decision import IncidentContinuationDecision, IncidentDecision
from autocoding_agent.model.investigation.image import ImageReadings
from autocoding_agent.model.runtime.turn import AgentMode
from autocoding_agent.services.model_runtime.response_schema import response_schema


@pytest.mark.parametrize("model,mode", [
    (AgentDecision, AgentMode.INSPECT),
    (AgentDecision, AgentMode.IMPLEMENT),
    (AgentDecision, AgentMode.VERIFY),
    (IncidentDecision, AgentMode.INSPECT),
])
def test_phase_contract_keeps_referenced_definitions_and_public_evidence(tmp_path, model, mode):
    runtime = ClaudeCodeRuntime(_settings(tmp_path, compact_phase_prompts=True))
    turn = _turn(tmp_path)
    turn.mode = mode
    prompt = tmp_path / "prompt.md"
    prompt.write_text(turn.system_prompt, encoding="utf-8")
    baseline = response_schema(model, mode, compact=False)
    command = runtime.build_command(turn, model, system_prompt_file=prompt)
    encoded = command[command.index("--json-schema") + 1]
    assert len(encoded) < len(baseline) * 0.9
    schema = json.loads(encoded)
    defs = schema["$defs"]
    assert set(re.findall(r'"\$ref":"#/\$defs/([^"]+)"', encoded)) == set(defs)
    assert "call_summary" in schema["required"]
    assert "analysis" in defs["WorkflowAssessment"]["properties"]
    assert set(defs["WorkflowEvidence"]["properties"]) == {"kind", "reference", "project_id"}
    assert "excluded_event_count" not in defs["InvestigationEntry"]["properties"]
    assert "rollback_sql" in defs["DataRepairPlan"]["required"]
    assert "source" not in defs["DataRepairPlan"]["properties"]
    assert "QuerySource" not in defs
    assert schema["properties"]["options"]["maxItems"] == 3
    assert response_schema(model, mode, compact=False) == baseline

    if model is IncidentDecision:
        assert {"trace", "queries", "entry", "page", "write_claim"} <= schema["properties"].keys()
        assert {"operation_event", "state_event"} <= defs["WriteLink"]["properties"].keys()
        return
    assert "title" in defs["CapabilityDraft"]["properties"]
    assert defs["ChangeProposal"]["properties"]["changes"]["minItems"] == 1
    assert set(defs["ApprovalScope"]["enum"]) == {"modify", "verify"}
    assert "approval" in schema["properties"]
    assert ("changed_files" in schema["properties"]) == (mode == AgentMode.IMPLEMENT)
    inspect = mode == AgentMode.INSPECT
    for field in ("queries", "hermes_skill", "image_review"):
        assert (field in schema["properties"]) == inspect
    for name in ("DataQuery", "ProcedureRead", "ImageReview", "HermesSkillRequest"):
        assert (name in defs) == inspect
    expected = set(AgentStatus)
    if not inspect:
        expected -= {AgentStatus.QUERY_REQUIRED, AgentStatus.HERMES_SKILL_REQUIRED}
    assert set(defs["AgentStatus"]["enum"]) == expected


@pytest.mark.parametrize("model", [ImageReadings, IncidentContinuationDecision])
def test_auxiliary_turns_keep_their_own_contract(model):
    assert response_schema(model, AgentMode.INSPECT, compact=True) == response_schema(
        model, AgentMode.INSPECT, compact=False,
    )


def test_historical_decisions_and_host_validators_stay_unchanged():
    response_schema(AgentDecision, AgentMode.VERIFY, compact=True)
    prior = AgentDecision.model_validate({"status": "completed", "message": "done"})
    assert prior.call_summary is None
    with pytest.raises(ValidationError, match="approval is required"):
        AgentDecision.model_validate({"status": "approval_required", "message": "approve"})
