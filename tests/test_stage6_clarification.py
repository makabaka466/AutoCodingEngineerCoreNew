"""澄清门槛覆盖真实持久化流程，不能靠隐藏按钮绕过。"""

import json

import pytest
from test_agent_flows import ScriptedRuntime, _approval, _completed, _settings
from test_incident_flow import ScriptedStructuredRuntime, _page
from test_workflow_assessment import _assessment, _incident, _read_event

from autocoding_agent.application import build_application
from autocoding_agent.core.models import AgentDecision, AgentSession, AgentStatus, ApprovalScope
from autocoding_agent.core.progress import ProgressPhase
from autocoding_agent.core.runtime.models import RuntimeActivity, RuntimeEventKind
from autocoding_agent.core.workflow import (
    ResultKind,
    WorkflowAssessment,
    bind_assessment,
)
from autocoding_agent.incident.application import build_incident_application
from autocoding_agent.incident.models import IncidentDecision
from autocoding_agent.model.investigation.entry import InvestigationEntry


def test_questions_block_proposal_until_answer_after_restart(tmp_path):
    pending = _approval(ApprovalScope.MODIFY)
    pending.assessment = WorkflowAssessment(
        phase=ProgressPhase.WAITING_APPROVAL, reason="确认清空范围。",
        user_questions=["清空会影响历史绑定：只清界面，还是删除已保存记录？"],
    )
    ready = _approval(ApprovalScope.MODIFY)
    ready.assessment = WorkflowAssessment(
        phase=ProgressPhase.WAITING_APPROVAL, reason="用户已选择只清界面。",
        verification_pending=["实施后编译并检查清空行为。"],
    )
    runtime = ScriptedRuntime(pending, ready)
    settings = _settings(tmp_path / "state")
    app = build_application(settings=settings, runtime=runtime)
    outcome = app.start(tmp_path, "给页面增加清空按钮")
    assert outcome.task_state.value == "waiting_input"
    assert "只清界面" in outcome.message
    assert app.get_session(outcome.session_id).pending_approval is None
    with pytest.raises(ValueError, match="no pending approval"):
        app.approve(outcome.session_id)
    assert len(runtime.turns) == 1
    app = build_application(settings=settings, runtime=runtime)
    outcome = app.send(outcome.session_id, "只清界面，不删除记录")
    assert outcome.task_state.value == "waiting_modify_approval"
    assert len(runtime.turns) == 2  # 不增加固定的澄清或规划模型调用。


@pytest.mark.parametrize(("case", "reply", "expected_state"), [
    ("confirmed", "是的，就是这个页面", "waiting_modify_approval"),
    ("stale", "是的，就是这个页面", "paused"),
])
def test_followup_passes_visible_question_and_interprets_reply_after_restart(
    tmp_path, case, reply, expected_state,
):
    path = "downstream.cs"
    source = tmp_path / path
    source.write_text("MatchFirst();", encoding="utf-8")
    objective = "下游扫码要匹配任一主码头"
    candidate = InvestigationEntry(kind="page", label="车载生产过账", state="candidate",
                                   reason="已找到下游校验，用户未点名页面。", source_paths=[path])
    ask = AgentDecision(
        status=AgentStatus.NEEDS_INPUT,
        message="你说的页面是车载生产过账吗？",
        entry=candidate,
    )
    plan = _approval(ApprovalScope.MODIFY)
    plan.entry = candidate.model_copy(update={"state": "confirmed"})
    plan.approval.proposal.changes[0].path = path

    class Runtime(ScriptedRuntime):
        def run_observed(self, turn, run_id, sink):
            if turn.user_message == objective:
                sink(RuntimeActivity(
                    run_id=run_id, kind=RuntimeEventKind.TOOL_FINISHED,
                    summary="已读取下游校验", tool_name="Read",
                    data={"path": path, "is_error": False},
                ))
            return self.run(turn)

    runtime = Runtime(_completed(), ask, plan, plan.model_copy(deep=True))
    settings = _settings(tmp_path / "state")
    app = build_application(settings=settings, runtime=runtime)
    first = app.start(tmp_path, "维护页添加主板码、灯板码")
    question = app.send(first.session_id, objective)
    assert question.task_state.value == "waiting_input" and question.approval is None
    assert question.message == ask.message
    app = build_application(settings=settings, runtime=runtime)
    if case == "stale":
        source.write_text("MatchAll();", encoding="utf-8")
    result = app.send(first.session_id, reply)
    sent = json.loads(runtime.turns[2].user_message.split("\n", 1)[1])
    assert sent == {"当前开发目标": objective, "上一条实际展示给用户的内容": ask.message,
                    "用户原话": reply}
    assert all(turn.mode.value == "inspect" for turn in runtime.turns)
    assert result.task_state.value == expected_state
    session = app.get_session(result.session_id)
    assert session.cycle_number == 2 and session.approved_execution is None
    if expected_state == "waiting_modify_approval":
        assert session.pending_approval_snapshot
        assert session.pending_approval_snapshot.cycle_number == 2
        assert session.investigation_entry.evidence[0].verified
        assert len(runtime.turns) == 3
    else:
        assert "无需重复说明需求" in result.message
        assert len(runtime.turns) == 4


def test_incident_with_unresolved_choice_cannot_complete_or_remediate(tmp_path):
    assessment = WorkflowAssessment(
        phase=ProgressPhase.DIAGNOSING_CAUSE, reason="需要确认现场规则。",
        user_questions=["该工序是否允许重复绑定？允许或不允许会改变处理方案。"],
    )
    decision = IncidentDecision(status="completed", message="草案", diagnosis="尚有业务歧义",
                                page=_page(), recommended_actions=["修改校验"],
                                assessment=assessment)
    app = build_incident_application(settings=_settings(tmp_path / "state"),
                                    runtime=ScriptedStructuredRuntime([decision]))
    result = app.start(tmp_path, "调查绑定问题")
    assert result.task_state.value == "waiting_input"
    assert "是否允许重复绑定" in result.message
    assert "修改校验" not in result.message
    assert not app.get_session(result.session_id).can_remediate


def test_persisted_approval_with_questions_cannot_bypass_gate(tmp_path):
    app = build_application(settings=_settings(tmp_path / "state"),
                            runtime=ScriptedRuntime(_approval(ApprovalScope.MODIFY)))
    outcome = app.start(tmp_path, "修改页面")
    saved = app.get_session(outcome.session_id)
    saved.last_decision.assessment.user_questions = ["是否删除历史绑定？"]
    app._engine.sessions.save(saved)
    with pytest.raises(ValueError, match="仍有未澄清"):
        app.approve(outcome.session_id)
    assert len(app._engine.runtime.turns) == 1


def test_causal_chain_is_required_but_does_not_replace_read_evidence(tmp_path):
    (tmp_path / "page.py").write_text("raise ValueError('invalid')", encoding="utf-8")
    session = AgentSession(workspace=str(tmp_path), goal="调查异常")
    session.events.append(_read_event(session))
    decision = _incident(_assessment(ResultKind.CAUSE_CONFIRMED))
    decision.assessment.causal_chain = []
    assert bind_assessment(session, decision, mode="inspect").result == ResultKind.HYPOTHESIS
    decision.assessment.causal_chain = ["输入触发校验", "校验抛出错误"]
    assert bind_assessment(session, decision, mode="inspect").result == ResultKind.CAUSE_CONFIRMED
    session.events.clear()
    assert bind_assessment(session, decision, mode="inspect").result == ResultKind.HYPOTHESIS
