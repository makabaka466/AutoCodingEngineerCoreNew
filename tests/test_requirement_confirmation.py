"""存在实质歧义才单独确认需求，清晰的跨项目任务仍须走修改审批。"""

from __future__ import annotations

from pathlib import Path

from test_agent_flows import ScriptedRuntime, _settings

from autocoding_agent.application import build_application
from autocoding_agent.core.models import (
    AgentDecision,
    AgentStatus,
    ApprovalRequest,
    ApprovalScope,
    ChangeProposal,
    ProposedChange,
    WorkflowAssessment,
)
from autocoding_agent.model.investigation.assessment import (
    RequirementItem,
    TaskAnalysis,
)
from autocoding_agent.model.task.progress import ProgressPhase
from autocoding_agent.model.task.state import TaskState


def _analysis(*, requires_confirmation: bool) -> TaskAnalysis:
    return TaskAnalysis(
        goal="生产过账页面增加线体录入并写入 T_RESUME_LINE",
        expected="命中条件时强制录入，过账成功后保存线体",
        requirements=[
            RequirementItem(
                requirement="PAD 生产过账页按条件显示线体输入框并校验必填",
                scope=["生物PAD：生产过账页"],
                acceptance=["超声波开头且工序匹配时显示，空值阻止提交"],
            ),
            RequirementItem(
                requirement="后端过账接口保存流程卡与线体到 T_RESUME_LINE",
                scope=["指纹MES：TwipNew_CoreNew.cs"],
                acceptance=["过账成功写入，同流程卡不重复插入"],
            ),
        ],
        requires_confirmation=requires_confirmation,
    )


def _approval() -> ApprovalRequest:
    return ApprovalRequest(
        scope=ApprovalScope.MODIFY,
        reason="需要修改多个项目",
        proposal=ChangeProposal(
            summary="补充线体录入与保存",
            changes=[
                ProposedChange(
                    path="src/page.js", area="PAD 过账页",
                    current="没有线体输入框", proposed="新增线体输入与必填校验",
                ),
                ProposedChange(
                    path="src/api.cs", area="后端过账接口",
                    current="不保存线体", proposed="按流程卡写入 T_RESUME_LINE",
                ),
            ],
            expected_result="目标场景必须录入线体并正确保存",
            impact=["生产过账流程"],
            validation=["PAD 页面回归", "后端编译"],
        ),
    )


def test_multi_requirement_proposal_waits_for_user_confirmation(tmp_path: Path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = ScriptedRuntime(
        AgentDecision(
            status=AgentStatus.APPROVAL_REQUIRED, message="请批准",
            assessment=WorkflowAssessment(
                phase=ProgressPhase.PLANNING_CHANGE, reason="方案已就绪",
                analysis=_analysis(requires_confirmation=True),
            ),
            approval=_approval(),
        ),
        AgentDecision(
            status=AgentStatus.APPROVAL_REQUIRED, message="请批准",
            assessment=WorkflowAssessment(
                phase=ProgressPhase.PLANNING_CHANGE, reason="按确认后的需求提交方案",
                analysis=_analysis(requires_confirmation=True),
            ),
            approval=_approval(),
        ),
    )
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)

    first = app.start(workspace, "生产过账页加线体输入并保存到表里")
    session = app.get_session(first.session_id)
    assert first.status == AgentStatus.NEEDS_INPUT
    assert session.task_state == TaskState.WAITING_INPUT
    assert session.awaiting_requirement_confirmation is True
    assert session.requirements_confirmed is False
    assert session.last_decision.approval is None
    assert session.last_decision.options == []
    assert "请确认以下需求理解" in session.last_decision.message
    assert "1. PAD 生产过账页" in session.last_decision.message
    assert "2. 后端过账接口" in session.last_decision.message
    assert "回复“继续”" in session.last_decision.message
    assert len(runtime.turns) == 1

    approved = app.send(session.id, "继续")
    saved = app.get_session(session.id)
    assert approved.status == AgentStatus.APPROVAL_REQUIRED
    assert saved.requirements_confirmed is True
    assert saved.awaiting_requirement_confirmation is False
    assert saved.pending_approval is not None
    assert saved.task_state == TaskState.WAITING_MODIFY_APPROVAL
    assert "继续同一轮只读调查" in runtime.turns[1].user_message


def test_proactive_requirement_question_has_no_options_and_accepts_changes(tmp_path: Path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = ScriptedRuntime(
        AgentDecision(
            status=AgentStatus.NEEDS_INPUT, message="请先确认需求",
            options=["按原方案", "只改 PAD"],
            assessment=WorkflowAssessment(
                phase=ProgressPhase.WAITING_INPUT, reason="等待需求确认",
                analysis=_analysis(requires_confirmation=True),
                user_questions=["前后端是否必须同一轮一起修改？"],
            ),
        ),
        AgentDecision(
            status=AgentStatus.APPROVAL_REQUIRED, message="已按修改后的需求提交方案",
            assessment=WorkflowAssessment(
                phase=ProgressPhase.PLANNING_CHANGE, reason="需求已确认",
                analysis=_analysis(requires_confirmation=True),
            ),
            approval=_approval(),
        ),
    )
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)

    first = app.start(workspace, "生产过账页加线体输入并保存到表里")
    session = app.get_session(first.session_id)
    assert first.status == AgentStatus.NEEDS_INPUT
    assert session.last_decision.options == []
    assert "前后端是否必须同一轮一起修改" in session.last_decision.message
    assert session.awaiting_requirement_confirmation is True

    approved = app.send(session.id, "需要修改：先只改 PAD，后端下一轮再做")
    saved = app.get_session(session.id)
    assert approved.status == AgentStatus.APPROVAL_REQUIRED
    assert saved.requirements_confirmed is True
    assert saved.awaiting_requirement_confirmation is False
    assert saved.pending_approval is not None


def test_clear_cross_project_requirements_keep_modify_approval_without_extra_question(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    runtime = ScriptedRuntime(AgentDecision(
        status=AgentStatus.APPROVAL_REQUIRED, message="请审阅",
        assessment=WorkflowAssessment(
            phase=ProgressPhase.PLANNING_CHANGE, reason="目标和范围明确",
            analysis=_analysis(requires_confirmation=False),
        ),
        approval=_approval(),
    ))
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)
    result = app.start(workspace, "PAD 页面新增线体并在对应过账接口保存，按约定规则去重")
    session = app.get_session(result.session_id)
    assert result.status == AgentStatus.APPROVAL_REQUIRED
    assert session.task_state == TaskState.WAITING_MODIFY_APPROVAL
    assert not session.awaiting_requirement_confirmation
    assert len(runtime.turns) == 1
    assert "Write" not in runtime.turns[0].tools


def test_open_business_choice_still_blocks_approval(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    analysis = _analysis(requires_confirmation=False)
    analysis.requirements[0].open_questions = ["线体是否允许为空？"]
    runtime = ScriptedRuntime(AgentDecision(
        status=AgentStatus.APPROVAL_REQUIRED, message="请批准",
        assessment=WorkflowAssessment(
            phase=ProgressPhase.PLANNING_CHANGE, reason="有未解决的问题", analysis=analysis,
        ),
        approval=_approval(),
    ))
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)
    result = app.start(workspace, "新增线体")
    session = app.get_session(result.session_id)
    assert result.status == AgentStatus.NEEDS_INPUT
    assert session.pending_approval is None
    assert "线体是否允许为空" in session.last_decision.message


def test_single_clear_requirement_skips_confirmation(tmp_path: Path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    single = TaskAnalysis(
        goal="修复页面标题拼写",
        requirements=[RequirementItem(
            requirement="把页面标题中的错别字改正",
            scope=["src/page.js"],
            acceptance=["页面显示正确标题"],
        )],
    )
    runtime = ScriptedRuntime(AgentDecision(
        status=AgentStatus.APPROVAL_REQUIRED, message="请批准",
        assessment=WorkflowAssessment(
            phase=ProgressPhase.PLANNING_CHANGE, reason="方案已就绪",
            analysis=single,
        ),
        approval=ApprovalRequest(
            scope=ApprovalScope.MODIFY, reason="修正标题",
            proposal=ChangeProposal(
                summary="修正标题",
                changes=[ProposedChange(
                    path="src/page.js", area="页面标题",
                    current="标题拼写错误", proposed="改为正确拼写",
                )],
                expected_result="标题正确",
            ),
        ),
    ))
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)

    outcome = app.start(workspace, "修正页面标题拼写")
    session = app.get_session(outcome.session_id)

    assert outcome.status == AgentStatus.APPROVAL_REQUIRED
    assert session.awaiting_requirement_confirmation is False
    assert session.pending_approval is not None
    assert len(runtime.turns) == 1


def test_a_new_material_question_after_confirmation_still_blocks_the_draft(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    scope = _analysis(requires_confirmation=True)
    update = _analysis(requires_confirmation=False)
    update.requirements[1].open_questions = ["历史流程卡也要补录吗？"]
    runtime = ScriptedRuntime(*[
        AgentDecision(
            status="approval_required", message="提交审批", approval=_approval(),
            assessment=WorkflowAssessment(
                phase=ProgressPhase.PLANNING_CHANGE, reason="待审", analysis=analysis,
            ),
        ) for analysis in [scope, update, _analysis(requires_confirmation=False)]
    ])
    app = build_application(settings=_settings(tmp_path / "state"), runtime=runtime)
    first = app.start(repo, "生产过账页增加线体")
    followup = app.send(first.session_id, "继续")
    assert followup.status == AgentStatus.NEEDS_INPUT
    assert "历史流程卡也要补录吗" in followup.message
    assert app.get_session(first.session_id).pending_approval is None
    ready = app.send(first.session_id, "只处理新流程卡")
    assert ready.status == AgentStatus.APPROVAL_REQUIRED
