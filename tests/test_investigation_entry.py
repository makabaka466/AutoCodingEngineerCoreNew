"""入口身份与执行边界的回归；不调用真实模型或业务库。"""

import pytest
from test_agent_flows import ScriptedRuntime
from test_incident_flow import ScriptedStructuredRuntime

from autocoding_agent.adapters.capability_store import CapabilityStore
from autocoding_agent.adapters.json_incident_store import JsonIncidentStore
from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.application import build_application
from autocoding_agent.config import Settings
from autocoding_agent.core.investigation import (
    InvestigationEntry,
    accept_entry,
    entry_verification_gaps,
)
from autocoding_agent.core.models import AgentEvent, EventType
from autocoding_agent.core.runtime.models import RuntimeActivity, RuntimeEventKind
from autocoding_agent.core.state_machine.models import TaskState
from autocoding_agent.core.workflow import WorkflowEvidence, read_fingerprint
from autocoding_agent.database_models import DataQuery, QueryObservation
from autocoding_agent.incident.engine import IncidentEngine
from autocoding_agent.incident.models import IncidentDecision, IncidentSession, IncidentStatus
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.services.incident.entry_review import defer_unresolved_page_conflict
from autocoding_agent.services.incident.tracing import supported_write_claim
from autocoding_agent.workspace_knowledge import KnowledgeDomain, MarkdownKnowledgeService


def entry(kind="api", **updates):
    values = dict(
        kind=kind,
        state="confirmed",
        label="POST /orders",
        source_paths=["handler.py"],
        reason="用户明确的 POST /orders 与路由注册及处理方法一致。",
        evidence=[WorkflowEvidence(kind="code", reference="handler.py")],
    )
    values.update(updates)
    return InvestigationEntry(**values)


def record_read(session, workspace):
    (workspace / "handler.py").write_text("route = '/orders'", encoding="utf-8")
    session.events.append(
        AgentEvent(
            type=EventType.TOOL_FINISHED,
            message="Read handler",
            data={
                "tool_name": "Read",
                "path": "handler.py",
                "is_error": False,
                "content_sha256": read_fingerprint(str(workspace), "handler.py"),
            },
        )
    )


@pytest.mark.parametrize("kind", ["page", "api", "background", "code"])
def test_confirmed_code_entry_requires_actual_current_read(tmp_path, kind):
    session = IncidentSession(workspace=str(tmp_path), problem="异常")
    (tmp_path / "handler.py").write_text("route = '/orders'", encoding="utf-8")
    forged = entry(kind)
    forged.evidence[0].verified = True
    assert accept_entry(session, forged).state == "candidate"
    record_read(session, tmp_path)
    assert accept_entry(session, entry(kind)).state == "confirmed"
    (tmp_path / "handler.py").write_text("route = '/other'", encoding="utf-8")
    assert accept_entry(session, entry(kind)).state == "candidate"


@pytest.mark.parametrize("citation", ["handler.py:1", "handler.py:1-2"])
def test_line_reference_binds_only_to_current_successful_file_read(tmp_path, citation):
    session = IncidentSession(workspace=str(tmp_path), problem="异常")
    record_read(session, tmp_path)
    proposed = entry(evidence=[WorkflowEvidence(kind="code", reference=citation)])
    checked = accept_entry(session, proposed)
    assert checked.state == "confirmed"
    assert [(item.reference, item.event_id) for item in checked.evidence] == [
        ("handler.py", session.events[0].id)
    ]
    (tmp_path / "handler.py").write_text("changed", encoding="utf-8")
    assert accept_entry(session, proposed).state == "candidate"


def test_omitted_source_reference_binds_real_read_but_never_promotes_candidate(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="异常")
    record_read(session, tmp_path)
    checked = accept_entry(session, entry(evidence=[]))
    assert checked.state == "confirmed"
    assert checked.evidence[0].event_id == session.events[0].id
    assert checked.evidence[0].verified
    assert accept_entry(session, entry(state="candidate", evidence=[])).state == "candidate"
    (tmp_path / "handler.py").write_text("changed", encoding="utf-8")
    checked = accept_entry(session, entry(evidence=[]))
    assert checked.state == "candidate"
    from autocoding_agent.core.investigation import entry_text
    assert "尚未关联当前有效的源码读取记录：handler.py" in entry_text(checked)


def test_missing_related_file_read_names_the_file_in_entry_repair(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="异常")
    record_read(session, tmp_path)
    proposed = entry(evidence=[
        WorkflowEvidence(kind="code", reference="handler.py:1"),
        WorkflowEvidence(kind="code", reference="designer.py:329"),
    ])
    checked = accept_entry(session, proposed)
    assert checked.state == "candidate"
    assert entry_verification_gaps(checked) == ["尚未关联当前有效的源码读取记录：designer.py"]


@pytest.mark.parametrize("workflow", ["development", "incident"])
@pytest.mark.parametrize("reads_on_turn", [1, 2, 99])
def test_entry_bookkeeping_repairs_or_pauses_without_asking_for_user_intent(
    tmp_path, workflow, reads_on_turn,
):
    from test_agent_flows import _approval

    from autocoding_agent.core.models import AgentUsage, ApprovalScope, RuntimeResult
    from autocoding_agent.incident.application import build_incident_application
    from autocoding_agent.ports.structured_runtime import StructuredRuntimeResult

    (tmp_path / "handler.py").write_text("route = '/orders'", encoding="utf-8")

    class Runtime:
        def __init__(self):
            self.turns = []

        def run_observed(self, turn, run_id, sink):
            result = self.run_structured_observed(turn, None, run_id, sink)
            return RuntimeResult(decision=result.output, runtime_session_id=turn.session_id)

        def run_structured_observed(self, turn, model, run_id, sink):
            self.turns.append(turn)
            if len(self.turns) >= reads_on_turn:
                sink(RuntimeActivity(
                    run_id=run_id, kind=RuntimeEventKind.TOOL_FINISHED,
                    summary="Read handler", tool_name="Read",
                    data={"path": "handler.py", "is_error": False},
                ))
            if workflow == "development":
                decision = _approval(ApprovalScope.MODIFY)
                decision.entry = entry(evidence=[])
            else:
                decision = IncidentDecision(
                    status="completed", entry=entry(evidence=[]), message="分析完成",
                    diagnosis="尚待验证的原因", recommended_actions=["核对日志"],
                )
            return StructuredRuntimeResult(
                output=decision, runtime_session_id=turn.session_id, usage=AgentUsage(),
            )

    runtime = Runtime()
    build = build_application if workflow == "development" else build_incident_application
    app = build(settings=Settings(data_dir=tmp_path / "state"), runtime=runtime)
    result = app.start(tmp_path, "调查 POST /orders")
    assert len(runtime.turns) == min(reads_on_turn, 2)
    saved = app.get_session(result.session_id)
    if reads_on_turn == 99:
        assert result.task_state == TaskState.PAUSED
        assert "handler.py" in result.message
        assert "无需重复说明需求" in result.message
    else:
        assert result.task_state == (TaskState.WAITING_MODIFY_APPROVAL
                                    if workflow == "development" else TaskState.COMPLETED)
        assert saved.investigation_entry.state == "confirmed"
    if reads_on_turn > 1:
        assert "Host verification gaps" in runtime.turns[1].user_message
        assert any(e.data.get("policy") == "investigation_entry" for e in saved.events)


def test_missing_new_entry_source_repairs_once_then_pauses_without_user_question(tmp_path):
    from test_agent_flows import _app, _approval

    from autocoding_agent.core.models import AgentStatus, ApprovalScope
    from autocoding_agent.model.investigation.entry import InvestigationEntry

    missing = _approval(ApprovalScope.MODIFY)
    missing.entry = InvestigationEntry(
        kind="page", state="confirmed",
        label="工单层别与线体绑定（新增 WinForms 功能界面）",
        source_paths=["qtmes/MESClient/CKClient/NewForm.cs"],
        reason="新增窗体功能界面。",
    )
    runtime = ScriptedRuntime(missing.model_copy(deep=True), missing.model_copy(deep=True))
    app = _app(tmp_path / "state", runtime)
    result = app.start(tmp_path, "新增工单层别与线体绑定功能界面")
    assert len(runtime.turns) == 2
    assert result.task_state == TaskState.PAUSED
    assert result.status == AgentStatus.FAILED
    assert "源码路径不存在" in result.message
    assert "无需重复说明需求" in result.message
    assert app.get_session(result.session_id).investigation_entry.conflicts


def test_unverified_entry_returns_to_model_instead_of_host_confirmation_question(tmp_path):
    from test_agent_flows import _app, _approval

    from autocoding_agent.core.models import AgentDecision, AgentStatus, ApprovalScope
    from autocoding_agent.model.investigation.entry import InvestigationEntry

    candidate = _approval(ApprovalScope.MODIFY)
    candidate.entry = InvestigationEntry(
        kind="page", state="candidate",
        label="工单层别与线体绑定（新增 WinForms 功能界面）",
        source_paths=["qtmes/MESClient/CKClient/NewForm.cs"],
        reason="新增窗体功能界面。",
    )
    ask = AgentDecision(
        status=AgentStatus.NEEDS_INPUT,
        message="新增界面应挂在哪个既有页面下？",
        entry=candidate.entry,
    )
    runtime = ScriptedRuntime(candidate.model_copy(deep=True), ask)
    app = _app(tmp_path / "state", runtime)
    result = app.start(tmp_path, "新增工单层别与线体绑定功能界面")
    assert len(runtime.turns) == 2
    assert "Host verification gaps" in runtime.turns[1].user_message
    assert result.status == AgentStatus.NEEDS_INPUT
    assert result.message == ask.message


def test_incident_question_is_visible_in_conversation_and_gaps_are_not_hidden():
    from autocoding_agent.core.workflow import WorkflowAssessment
    from autocoding_agent.incident.engine import format_incident_summary

    decision = IncidentDecision(
        status="needs_input", message="已核对回车事件，现场复现条件尚不明确。",
        question="未选择仓位时应禁止所有提交，还是仅禁止扫码回车？请回复其中一种。",
        assessment=WorkflowAssessment(
            phase="waiting_input", reason="两种行为影响不同入口。",
            confirmed=["扫码事件已定位"], user_questions=["非扫码提交是否也需要卡控"],
            missing=["现场错误日志尚未核对"],
        ),
    )
    rendered = format_incident_summary(decision)
    assert decision.question in rendered
    assert "已完成：扫码事件已定位" in rendered
    assert "需要你确认：非扫码提交是否也需要卡控" in rendered
    assert "待补查证据：现场错误日志尚未核对" in rendered


@pytest.mark.parametrize("path", ["../outside.py", "C:/Windows/system.ini", "missing.py"])
def test_entry_rejects_outside_or_missing_source(tmp_path, path):
    session = IncidentSession(workspace=str(tmp_path), problem="异常")
    record_read(session, tmp_path)
    checked = accept_entry(session, entry(source_paths=[path]))
    assert checked.state == "candidate"
    assert checked.conflicts


def test_excluded_entry_is_persisted_and_cannot_be_silently_revived(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="异常")
    record_read(session, tmp_path)
    accept_entry(session, entry())
    accept_entry(session, entry(state="excluded", reason="用户确认此接口不属于目标系统。"))
    store = JsonIncidentStore(tmp_path / "state")
    store.create(session)
    restored = store.load(session.id)
    assert restored.investigation_entry.state == "excluded"
    assert restored.entry_history[0].state == "confirmed"
    assert accept_entry(restored, entry()).state == "candidate"
    assert restored.investigation_entry.conflicts


def test_data_identity_requires_query_from_the_declared_source(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="订单状态异常")
    session.events.append(
        AgentEvent(
            type=EventType.DATABASE_QUERIES_EXECUTED,
            message="Query",
            data={
                "queries": [
                    {"query_name": "orders", "status": "succeeded", "datasource_id": "test"}
                ]
            },
        )
    )
    session.query_observations = [
        QueryObservation(query_name="orders", datasource_id="test", purpose="确认订单对象")
    ]
    candidate = entry(
        "data",
        source_paths=[],
        data_source="production",
        data_object="ORDERS",
        evidence=[WorkflowEvidence(kind="query", reference="orders")],
    )
    assert accept_entry(session, candidate).state == "candidate"
    candidate.data_source = "test"
    assert accept_entry(session, candidate).state == "confirmed"


def test_data_can_collect_evidence_without_page_but_cannot_query_another_source():
    candidate = entry(
        "data",
        state="candidate",
        source_paths=[],
        data_source="test",
        data_object="ORDERS",
        evidence=[],
    )
    decision = IncidentDecision(
        status="query_required",
        message="确认对象",
        entry=candidate,
        query_stage="business_data",
        queries=[
            DataQuery(
                name="orders",
                datasource_id="test",
                purpose="确认对象",
                sql="SELECT id FROM ORDERS",
                max_rows=1,
            )
        ],
    )
    allowed, deferred = IncidentEngine._defer_unresolved_page_conflict(decision)
    assert not deferred and allowed.page is None
    decision.queries[0].datasource_id = None
    assert not IncidentEngine._defer_unresolved_page_conflict(decision, business_default="test")[1]
    assert IncidentEngine._defer_unresolved_page_conflict(decision, business_default="other")[1]
    decision.queries[0].datasource_id = "production"
    for state in ("candidate", "confirmed"):
        decision.entry.state = state
        blocked, deferred = IncidentEngine._defer_unresolved_page_conflict(decision)
        assert deferred and blocked.status == IncidentStatus.NEEDS_INPUT


class ObservedEntryRuntime(ScriptedStructuredRuntime):
    investigation_entry_version = 1

    def run_structured_observed(self, turn, response_model, run_id, activity_sink):
        activity_sink(
            RuntimeActivity(
                run_id=run_id,
                kind=RuntimeEventKind.TOOL_FINISHED,
                summary="Read API handler",
                tool_name="Read",
                data={"path": "handler.py", "is_error": False},
            )
        )
        return self.run_structured(turn, response_model)


@pytest.mark.parametrize("kind", ["api", "background"])
def test_non_page_investigation_completes_and_survives_reload(tmp_path, kind):
    (tmp_path / "handler.py").write_text("route = '/orders'", encoding="utf-8")
    runtime = ObservedEntryRuntime(
        [
            IncidentDecision(
                status="completed",
                entry=entry(kind),
                message="已核对入口，原因尚待现场日志验证。",
                diagnosis="处理分支可能未覆盖空状态。",
                recommended_actions=["核对现场日志。"],
            )
        ]
    )
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), None)
    outcome = engine.start(tmp_path, "POST /orders 返回异常，请分析接口。")
    assert outcome.status == IncidentStatus.COMPLETED
    assert outcome.page is None
    assert outcome.entry.state == "confirmed"
    assert "调查入口" in outcome.message
    assert engine.get_session(outcome.session_id).investigation_entry == outcome.entry
    assert runtime.turns[0].tools == ["Read", "Glob", "Grep", "Bash"]
    assert len(runtime.turns) == 1  # 不新增独立的入口分类模型调用。


def test_forged_completion_is_deferred_without_querying_or_claiming_success(tmp_path):
    runtime = ScriptedStructuredRuntime(
        [
            IncidentDecision(
                status="completed",
                entry=entry(),
                message="完成",
                diagnosis="猜测原因",
            )
        ]
    )
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), None)
    outcome = engine.start(tmp_path, "POST /orders 异常")
    assert outcome.status == IncidentStatus.NEEDS_INPUT
    assert not engine.get_session(outcome.session_id).can_remediate


@pytest.mark.parametrize("second_state", ["confirmed", "candidate"])
def test_read_candidate_can_review_identity_separately_from_missing_history(tmp_path, second_state):
    (tmp_path / "handler.py").write_text("route = '/orders'", encoding="utf-8")
    runtime = ObservedEntryRuntime([
        IncidentDecision(status="completed", entry=entry(state=state), message="已核对读取逻辑",
                         diagnosis="接口只取最新行，旧行身份仍未知。")
        for state in ["candidate", second_state]
    ])
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), None)
    result = engine.start(tmp_path, "POST /orders 显示了旧记录，是从哪一条来的？")
    assert len(runtime.turns) == 2
    assert "单独判断入口身份" in runtime.turns[1].user_message
    if second_state == "candidate":
        assert result.status == IncidentStatus.NEEDS_INPUT and "POST /orders" in result.question
        assert not engine.get_session(result.session_id).can_remediate
    else:
        assert result.status == IncidentStatus.COMPLETED and result.entry.state == "confirmed"


@pytest.mark.parametrize("description", [
    "保存时发生异常，已定位 handler.py。", "保存时堆栈指向 CheckStandard()。",
    "POST /orders 保存失败。", "工单提交提示“未找到检验标准”。",
])
def test_incident_uses_available_clue_before_requesting_screenshot(tmp_path, description):
    (tmp_path / "handler.py").write_text("def check(): pass", encoding="utf-8")
    runtime = ScriptedStructuredRuntime([
        IncidentDecision(status="needs_input", message="请上传截图。", question="请提供页面截图。"),
        IncidentDecision(status="needs_input", message="需要区分环境。",
                         clarification_kind="environment", question="问题发生在测试还是生产？"),
    ])
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), None)
    result = engine.start(tmp_path, description)
    assert result.question == "问题发生在测试还是生产？"
    assert len(runtime.turns) == 2
    assert "one focused read/search" in runtime.turns[-1].user_message
    messages = engine.get_session(result.session_id).messages
    assert all(msg.content != "请上传截图。" for msg in messages)
    assert any(event.data.get("policy") == "investigation_entry" for event in result.events)


def test_candidate_with_unread_target_cannot_submit_sql_but_can_investigate(tmp_path):
    from test_incident_flow import FakeDatabase

    (tmp_path / "handler.py").write_text("def save(): pass", encoding="utf-8")
    runtime = ScriptedStructuredRuntime([
        IncidentDecision(
            status="query_required", entry=entry(state="candidate"),
            message="查业务数据。", query_stage="business_data",
            queries=[DataQuery(name="too_early", purpose="尚未核对入口", sql="SELECT 1")],
        ),
        IncidentDecision(status="needs_input", message="两个现场入口。",
                         clarification_kind="business_choice", question="手工录入还是导入？"),
    ])
    db = FakeDatabase()
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), db)
    result = engine.start(tmp_path, "保存按钮失败")
    assert len(runtime.turns) == 2 and not db.queries
    assert result.question == "手工录入还是导入？"


def test_no_clue_asks_immediately_and_duplicate_clue_check_stops(tmp_path):
    ask = IncidentDecision(status="needs_input", message="需补线索。", question="有页面截图吗？")
    runtime = ScriptedStructuredRuntime([ask.model_copy(deep=True) for _ in range(3)])
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), None)
    first = engine.start(tmp_path, "出错了")
    assert first.task_state == TaskState.WAITING_INPUT and len(runtime.turns) == 1
    second = engine.send(first.session_id, "堆栈在 CheckStandard()。")
    assert second.task_state == TaskState.PAUSED and len(runtime.turns) == 3


def test_navigation_is_shared_but_other_projects_are_not_indexed(tmp_path):
    service = MarkdownKnowledgeService(tmp_path / "knowledge-state")
    service.ensure_project("one")
    service.ensure_project("two")
    service.save_branch(KnowledgeDomain.NAVIGATION, "one", "# One navigation\nCurrent routes")
    service.save_branch(KnowledgeDomain.NAVIGATION, "two", "# Other project secrets")
    for domain in ("development", "incident"):
        store = CapabilityStore(tmp_path / domain, service.knowledge_root / domain)
        directory = store.prepare(tmp_path, "one")
        index = (directory / "CAPABILITIES.md").read_text(encoding="utf-8")
        assert "navigation.md" in index
        assert "Other project" not in index
        assert (
            (directory / "pinned/one/navigation.md")
            .read_text(encoding="utf-8")
            .rstrip()
            .endswith("Current routes")
        )
    assert service.load_branch(KnowledgeDomain.DEVELOPMENT, "one")[1] == ""


def test_remediation_source_revision_is_checked_before_approval(tmp_path):
    settings = Settings(data_dir=tmp_path / "state")
    app = build_application(settings, runtime=ScriptedRuntime())
    incident = IncidentSession(
        workspace=str(tmp_path),
        problem="异常",
        status="completed",
        task_state=TaskState.COMPLETED,
        investigation_entry=entry(),
        last_decision=IncidentDecision(
            status="completed",
            entry=entry(),
            message="诊断",
            diagnosis="待验证",
            recommended_actions=["修复处理分支"],
        ),
    )
    store = SQLiteIncidentStore(settings.data_dir)
    store.create(incident)
    from autocoding_agent.core.models import AgentSession

    task = AgentSession(
        workspace=str(tmp_path),
        goal="处理异常",
        source_incident_key=f"{incident.id}:1",
        source_incident_revision=incident.revision,
    )
    app._engine.sessions.create(task)
    assert app._engine._remediation_source_current(task)
    incident.cycle_number += 1
    store.save(incident)
    assert not app._engine._remediation_source_current(task)
    with pytest.raises(ValueError, match="原审批失效"):
        app.approve(task.id)
    assert app.get_session(task.id).pending_approval is None


def test_entry_contract_cannot_be_bypassed_by_omitting_entry(tmp_path):
    from test_incident_flow import _page

    runtime = ScriptedStructuredRuntime(
        [
            IncidentDecision(
                status="completed",
                page=_page(),
                message="完成",
                diagnosis="无操作证据的旧页面",
            )
        ]
    )
    runtime.investigation_entry_version = 1
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), None)
    result = engine.start(tmp_path, "调查异常")
    assert result.status == IncidentStatus.NEEDS_INPUT
    assert result.entry.kind == "unknown"


def test_reconsider_excluded_requires_explicit_correction_and_fresh_evidence(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="异常")
    record_read(session, tmp_path)
    accept_entry(session, entry(state="excluded", reason="用户否认所属系统"))
    changed_name = entry(label="Alias /orders")
    assert accept_entry(session, changed_name).state == "candidate"
    changed_name.reconsider_excluded = True
    assert accept_entry(session, changed_name).state == "candidate"
    record_read(session, tmp_path)
    changed_name.reason = "用户纠正系统说明，新读取的路由注册证明原排除依据不成立。"
    assert accept_entry(session, changed_name).state == "confirmed"

    changed_name.reconsider_excluded = False
    assert accept_entry(session, changed_name).state == "confirmed"


def test_changed_diagnosis_during_runtime_pauses_before_next_operation(tmp_path):
    from test_agent_flows import _app

    from autocoding_agent.core.models import AgentDecision

    runtime = ScriptedRuntime(AgentDecision(status="needs_input", message="等待现场信息"))
    app = _app(tmp_path / "state", runtime)
    app._engine.source_incident_current = lambda session: not runtime.turns
    result = app._engine.start(
        tmp_path, "按诊断修复", source_incident_key="source:1", source_incident_revision=1
    )
    saved = app.get_session(result.session_id)
    assert saved.task_state == TaskState.PAUSED
    assert saved.pending_approval is None
    assert len(runtime.turns) == 1
    assert saved.runs[-1].status.value == "completed"
    assert any("原方案及审批已失效" in item.content for item in saved.messages)


def test_remediation_handoff_carries_candidate_and_requires_fresh_inspection(
    tmp_path, development_knowledge,
):
    from test_agent_flows import _app, _approval, _diagnosed_incident

    from autocoding_agent.core.models import AgentDecision, AgentStatus, ApprovalScope

    runtime = ScriptedRuntime(
        _approval(ApprovalScope.MODIFY),
        AgentDecision(
            status=AgentStatus.NEEDS_INPUT,
            message="需要重新核对入口源码，请确认是否为 POST /orders。",
        ),
    )
    app = _app(tmp_path / "state", runtime)
    app._engine.source_incident_current = lambda session: True
    incident = _diagnosed_incident(tmp_path)
    incident.investigation_entry = entry()
    result = app.start_incident_remediation(incident)
    assert result.status.value == "needs_input"
    saved = app.get_session(result.session_id)
    assert saved.investigation_entry.state == "candidate"
    assert saved.pending_approval is None
    assert "POST /orders" in runtime.turns[0].user_message
    assert "Host verification gaps" in runtime.turns[1].user_message


def test_legacy_page_conflict_cannot_be_hidden_by_confirmed_entry(tmp_path):
    from test_incident_flow import _page

    (tmp_path / "handler.py").write_text("route = '/orders'", encoding="utf-8")
    page = _page().model_copy(
        update={"source_paths": ["handler.py"], "unresolved_conflicts": ["截图标题与候选冲突"]}
    )
    runtime = ObservedEntryRuntime(
        [
            IncidentDecision(
                status="completed",
                entry=entry("page"),
                page=page,
                message="完成",
                diagnosis="尚未验证的原因",
            )
        ]
    )
    result = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), None).start(
        tmp_path,
        "核对异常页面",
    )
    assert result.status == IncidentStatus.NEEDS_INPUT
    assert result.entry.conflicts == page.unresolved_conflicts


def test_missing_entry_does_not_implicitly_reuse_old_identity(tmp_path):
    (tmp_path / "handler.py").write_text("route = '/orders'", encoding="utf-8")
    runtime = ObservedEntryRuntime(
        [
            IncidentDecision(
                status="needs_input", entry=entry(), message="入口已核对", question="异常何时发生？"
            ),
            IncidentDecision(status="completed", message="完成", diagnosis="旧入口原因"),
        ]
    )
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "state"), None)
    first = engine.start(tmp_path, "调查接口")
    result = engine.send(first.session_id, "那不是我的接口")
    assert result.status == IncidentStatus.NEEDS_INPUT
    assert result.entry.state == "candidate"
    assert not engine.get_session(result.session_id).can_remediate


@pytest.mark.parametrize("scenario", ["query", "reuse", "environment", "repeated"])
def test_database_fact_investigation_uses_bound_evidence(tmp_path, scenario):
    from test_navigation_integration import configured

    from autocoding_agent.database_models import QueryResult

    context, _, access = configured(tmp_path)
    source = context.database_binding.sources["ds-menu"]
    calls = []

    def execute(snapshot, query, stage, **kwargs):
        assert snapshot.project == context.project and stage == "business_data"
        assert query.datasource_id == source.datasource_id
        calls.append(query.name)
        return QueryResult(query_name=query.name, rows=[{"n": 9}], columns=["n"],
                           returned_rows=1, source=source)

    access.service.execute = execute
    table = "B_TestItemStandard_GX"
    target = entry("data", state="candidate", label=table, data_source=source.datasource_id,
                   data_object=table, evidence=[], source_paths=[])
    ask = IncidentDecision(status="needs_input", entry=target, message="需要确认表数据。",
                           question="该组有几条标准？", clarification_kind="database_fact")
    query = IncidentDecision(
        status="query_required", entry=target, message="核对标准条数。",
        query_stage="business_data",
        queries=[DataQuery(name="group_count", datasource_id=source.datasource_id,
                           purpose="按组统计", sql=f"SELECT COUNT(*) AS n FROM {table}")],
    )
    confirmed = target.model_copy(update={
        "state": "confirmed", "source_paths": ["src/Order1.cs"],
        "evidence": [WorkflowEvidence(kind="query", reference="group_count")],
    })
    done = IncidentDecision(status="completed", entry=confirmed, message="当前库返回 9 条标准。",
                            diagnosis="代码原因待核实。", recommended_actions=["核对调用位置"])
    options = {"query": [ask, query, done], "reuse": [query, ask, done],
               "repeated": [ask, ask], "environment": [
                   ask.model_copy(update={"clarification_kind": "environment",
                                          "question": "需要核对哪一个生产环境？"})]}
    runtime = ScriptedStructuredRuntime(options[scenario])
    engine = IncidentEngine(runtime, JsonIncidentStore(tmp_path / "tasks"), None)
    engine.database_access = access
    result = engine.start(context.workspace, f"只查数据库表 {table}", project=context.project)
    assert len(runtime.turns) == len(options[scenario])
    assert "Bash(ace-db:*)" in runtime.turns[0].allowed_tools
    assert "ACE_DB_AUDIT" in runtime.turns[0].environment
    if scenario == "environment":
        assert result.status == IncidentStatus.NEEDS_INPUT and not calls
    elif scenario == "repeated":
        assert result.task_state == TaskState.PAUSED and not calls
    else:
        assert result.status == IncidentStatus.COMPLETED and calls == ["group_count"]
        assert "已查询数据源：菜单（test）" in result.message
        assert "源码关联待核验：src/Order1.cs" in result.message
        saved = engine.get_session(result.session_id)
        assert saved.investigation_entry.state == "confirmed"
        assert saved.last_decision.assessment.result != "cause_confirmed"
        assert len(saved.query_observations) == 1


@pytest.mark.parametrize("kind", ["page", "api", "background", "code"])
def test_candidate_with_current_read_may_collect_business_data(tmp_path, kind):
    session = IncidentSession(workspace=str(tmp_path), problem="巡检保存页带出的数据不对")
    record_read(session, tmp_path)
    candidate = accept_entry(session, entry(kind, state="candidate", label="Collect"))
    assert candidate.state == "candidate"
    assert candidate.evidence and candidate.evidence[0].verified
    decision = IncidentDecision(
        status="query_required", entry=candidate, query_stage="business_data",
        message="核对目标行的键值",
        queries=[DataQuery(name="rows", sql="SELECT 1", purpose="核对目标行")],
    )

    checked, deferred = defer_unresolved_page_conflict(decision)

    assert deferred is False and checked is decision


def test_candidate_page_without_current_read_still_needs_verification(tmp_path):
    session = IncidentSession(workspace=str(tmp_path), problem="异常")
    candidate = accept_entry(session, entry("page", state="candidate", evidence=[]))
    decision = IncidentDecision(
        status="query_required", entry=candidate, query_stage="business_data",
        message="核对目标行的键值",
        queries=[DataQuery(name="rows", sql="SELECT 1", purpose="核对目标行")],
    )

    _, deferred = defer_unresolved_page_conflict(decision)

    assert deferred is True


@pytest.mark.parametrize("use_saved_trace", [False, True])
@pytest.mark.parametrize("has_writer", [True, False])
def test_page_read_write_mismatch_requires_the_relevant_code(tmp_path, use_saved_trace, has_writer):
    session = IncidentSession(workspace=str(tmp_path), problem="巡检保存页带出的数据不对")
    files = {
        "handler.py": "item = TestItem()\nitem.key = csv.full_name\nrepo.save(item)" if has_writer
                      else "def render_label(): return 'hello'",
        "reader.py": "hits = [item for item in items if item.key == short_key]",
    }
    for name, code in files.items():
        (tmp_path / name).write_text(code, encoding="utf-8")
        session.events.append(AgentEvent(
            type=EventType.TOOL_FINISHED, message="Read", data={
                "tool_name": "Read", "path": name, "is_error": False,
                "content_sha256": read_fingerprint(str(tmp_path), name),
            },
        ))
    page = accept_entry(session, entry("page", label="采集页"))
    trace = IncidentTrace(
        direct_cause="采集页写入 TestItem.key，巡检页按短键匹配。",
        evidence=[WorkflowEvidence(kind="code", reference=name) for name in files],
        next_step="",
    )
    if use_saved_trace:
        session.trace_entry, session.trace = page, trace
    decision = IncidentDecision(
        status="needs_input", entry=page, write_claim="function", trace=None if use_saved_trace
        else trace,
        message="采集页把整串项目名写入，保存页按测试项名精确匹配。",
        question="这次采集是否执行了保存？",
    )

    assert supported_write_claim(session, decision, "function") is has_writer
    assert not supported_write_claim(session, decision, "execution")


@pytest.mark.parametrize("old_sample", ["absent", "verified", "wrong_fingerprint"])
def test_page_mismatch_cannot_locate_old_record_in_unrelated_query(tmp_path, old_sample):
    from autocoding_agent.model.database.query import QueryEvidenceSnapshot, QuerySource

    session = IncidentSession(workspace=str(tmp_path), problem="保存页匹配不到旧记录")
    refs = []
    for path, code in [("handler.py", "item.key = csv.full_name"),
                       ("reader.py", "found = item.key == short_key")]:
        (tmp_path / path).write_text(code)
        session.events.append(AgentEvent(type=EventType.TOOL_FINISHED, message="Read", data={
            "tool_name": "Read", "path": path, "is_error": False,
            "content_sha256": read_fingerprint(str(tmp_path), path),
        }))
        refs.append(WorkflowEvidence(kind="code", reference=path))
    source = QuerySource(datasource_id="qa", name="QA", environment="test")
    for name, date in [("recent", "2026-12-02"), ("older", "2026-11-29")]:
        if name == "older" and old_sample == "absent":
            continue
        event = AgentEvent(type=EventType.DATABASE_QUERIES_EXECUTED, message="只读查询", data={
            "query_stage": "business_data", "queries": [{
                "name": name, "source": source.model_dump(), "sql_fingerprint": name,
                "returned_rows": 1, "truncated": False,
            }],
        })
        session.events.append(event)
        session.query_evidence.append(QueryEvidenceSnapshot(
            event_id=event.id, cycle_number=1, query_name=name, datasource_id=source.datasource_id,
            sql_fingerprint="other" if name == "older" and old_sample == "wrong_fingerprint"
            else name, source=source, columns=["key", "saved_at"],
            rows=[{"key": "sample", "saved_at": date}], returned_rows=1,
            truncated=False, sample_truncated=False,
        ))
        refs.append(WorkflowEvidence(kind="query", reference=name))
    decision = IncidentDecision(
        status="needs_input", entry=accept_entry(session, entry("page", label="保存页")),
        write_claim="function", message="核对采集与读取规则。", question="需要按短键匹配吗？",
        trace=IncidentTrace(direct_basis="database_state", evidence=refs, next_step="",
                            direct_cause="两页按不同格式匹配 TestItem.key，涉及 2026-11-29 旧行。"),
    )

    assert supported_write_claim(session, decision, "function") is (old_sample == "verified")
