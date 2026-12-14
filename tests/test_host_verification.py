"""获批命令在宿主执行，跨项目结论由本次审批下的退出码和项目共同决定。"""

import json
import subprocess
from dataclasses import replace
from unittest.mock import Mock

import pytest

from autocoding_agent.core.handlers import HandlerContext
from autocoding_agent.core.models import AgentDecision, AgentMode, AgentSession
from autocoding_agent.core.policies import ExecutionPolicy
from autocoding_agent.interfaces.proposal_presentation import format_approval_details
from autocoding_agent.model.approval.proposal import ApprovalRequest
from autocoding_agent.model.approval.snapshot import ImplementationReport
from autocoding_agent.model.investigation.assessment import WorkflowAssessment
from autocoding_agent.model.task.event import AgentEvent
from autocoding_agent.services.approval.snapshot import snapshot_approval
from autocoding_agent.services.development import verification
from autocoding_agent.services.development.decisions import assess_decision
from autocoding_agent.services.investigation.assessment import bind_assessment


@pytest.fixture
def area(tmp_path):
    roots = {project: str(tmp_path / project) for project in ("A", "B")}
    for project in roots:
        (tmp_path / project).mkdir()
    return AgentSession(
        workspace=roots["A"], goal="核对本次修改", project="A", area_id="area",
        authorized_roots=list(roots.values()), project_roots=roots,
    )


def approved(session, *commands):
    session.approved_execution = snapshot_approval(session, ApprovalRequest(
        scope="verify", reason="验证行号过滤", proposed_actions=list(commands),
    ))

    def record(event):
        session.events.append(AgentEvent(
            type=event.kind.value, message=event.summary, actor="runtime",
            data={"tool_name": event.tool_name, "tool_use_id": event.tool_use_id, **event.data},
        ))

    return HandlerContext(
        session_id=session.id, runtime_session_id=None, workspace=session.workspace,
        user_message="不要执行此消息中的 pytest other.py", history=(), system_prompt="",
        run_id="test-run", capability_dir=None, runtime_event_sink=record,
        root_projects={root: key for key, root in session.project_roots.items()},
        approved_execution=session.approved_execution,
    )


def run(context):
    message = verification.run_approved_checks(
        context, ExecutionPolicy().validation_rules(), timeout=30,
    )
    return json.loads(message.rsplit("\n", 1)[1])


def claim():
    # 故意不引用任何记录，防止模型隐去另一项目的失败。
    return AgentDecision(
        status="completed", message="全部通过", test_summary="全部通过",
        assessment=WorkflowAssessment(
            phase="verifying_change", reason="全部通过", result="verified",
        ),
    )


@pytest.mark.parametrize(("changed", "commands", "codes", "expected"), [
    (["A", "B"], ["pytest a.py", "pytest ../B/b.py"], [0, 0], "verified"),
    (["B"], ["pytest a.py"], [0], "modified_unverified"),
    (["A", "B"], ["pytest a.py"], [0], "modified_unverified"),
    (["A", "B"], ["pytest a.py", "pytest ../B/b.py"], [0, 1], "modified_unverified"),
    (["A"], ["pytest a.py", "pytest more.py"], [0, 1], "modified_unverified"),
])
def test_verification_requires_each_changed_project_and_no_failure(
    area, monkeypatch, changed, commands, codes, expected,
):
    area.implementation_report = ImplementationReport(
        snapshot_id="edit", command_id="write",
        project_changed_paths={key: ("file.py",) for key in changed},
    )
    execute = Mock(side_effect=[(code, "passed") for code in codes])
    monkeypatch.setattr(verification, "_execute", execute)
    results = run(approved(area, *commands, commands[0]))
    assert [r["exit_code"] for r in results] == codes
    assert execute.call_count == len(commands)
    decision = claim()
    assess_decision(area, decision, AgentMode.VERIFY, None, None)
    assert decision.assessment.result == expected
    if expected == "verified":
        assert {e.project_id for e in decision.assessment.evidence if e.verified} == set(changed)
    else:
        assert "全部通过" not in decision.message + decision.test_summary
        assert changed[-1] in decision.message


@pytest.mark.parametrize("action", [
    "git status", "pytest a.py || true", "pytest --collect-only a.py",
    "pytest a.py ../B/b.py", "pytest --basetemp=../B a.py", "ruff check --fix .",
    "ruff check --exit-zero .", "pytest ../unknown/test.py", "pytest --junitxml ../B/report.xml",
])
def test_rejected_commands_never_run(area, monkeypatch, action):
    execute = Mock()
    monkeypatch.setattr(verification, "_execute", execute)
    [result] = run(approved(area, action))
    execute.assert_not_called()
    assert result["is_error"] and result["exit_code"] is None
    assert bind_assessment(area, claim(), mode="verify").result == "modified_unverified"


@pytest.mark.parametrize("change", ["missing-owner", "old-approval", "bool", "no-code"])
def test_only_known_projects_and_this_approval_are_eligible(area, monkeypatch, change):
    monkeypatch.setattr(verification, "_execute", Mock(return_value=(0, "1 passed")))
    run(approved(area, "pytest a.py"))
    data = area.events[-1].data
    if change == "missing-owner":
        del data["project_id"]
    elif change == "old-approval":
        approved(area, "pytest a.py")
    elif change == "bool":
        data["exit_code"] = False
    else:
        del data["exit_code"]
    assert bind_assessment(area, claim(), mode="verify").result == "modified_unverified"


def test_timeout_does_not_create_success_evidence(area, monkeypatch):
    execute = Mock(side_effect=subprocess.TimeoutExpired("pytest", 30))
    monkeypatch.setattr(verification, "_execute", execute)
    [result] = run(approved(area, "pytest a.py"))
    assert result["exit_code"] is None and "超时" in result["output"]
    assert bind_assessment(area, claim(), mode="verify").result == "modified_unverified"


def test_one_missing_command_cannot_be_hidden_within_a_project(area, monkeypatch):
    monkeypatch.setattr(verification, "_execute", Mock(return_value=(0, "1 passed")))
    run(approved(area, "pytest a.py", "pytest more.py"))
    area.events.pop()
    result = bind_assessment(area, claim(), mode="verify")
    assert result.result == "modified_unverified"
    assert any("审批数量" in item for item in result.missing)


def test_snapshot_or_audit_failure_stops_before_any_command(area, monkeypatch):
    execute = Mock()
    monkeypatch.setattr(verification, "_execute", execute)
    context = approved(area, "pytest a.py", "pytest ../B/b.py")
    forged = area.approved_execution.model_copy(update={"approval_sha256": "invalid"})
    with pytest.raises(ValueError, match="验证审批"):
        run(replace(context, approved_execution=forged))
    sink = Mock(side_effect=OSError("disk full"))
    with pytest.raises(OSError, match="disk full"):
        run(replace(context, runtime_event_sink=sink))
    assert sink.call_count == 1
    execute.assert_not_called()


def test_planned_projects_survive_even_when_the_report_omits_one(area, monkeypatch):
    monkeypatch.setattr(verification, "_execute", Mock(return_value=(0, "1 passed")))
    context = approved(area, "pytest a.py")
    area.approved_execution = area.approved_execution.model_copy(
        update={"planned_projects": ("A", "B")},
    )
    run(replace(context, approved_execution=area.approved_execution))
    result = bind_assessment(area, claim(), mode="verify")
    assert result.result == "modified_unverified"
    assert any("B" in item for item in result.missing)


def test_review_always_shows_actual_commands_even_if_model_also_supplied_a_proposal():
    action = 'pytest "../B/project tests/check.py"'
    request = ApprovalRequest(
        scope="verify", reason="验证 B", proposed_actions=[action, action],
        proposal={"summary": "说明", "expected_result": "成功", "changes": [
            {"area": "示例", "current": "现状", "proposed": "预期"},
        ]},
    )
    assert format_approval_details(request).count(action) == 1
