"""诊断提示按入口、溯源阶段和授权选择，不能混入历史任务结论。"""

import json

import pytest

from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.services.incident.model_turn import _entry_context
from autocoding_agent.services.incident.prompting import investigation_profile, investigation_prompt


def _prompt(session, *, database=True, compact=True):
    return investigation_prompt(
        "bound" if database else "unavailable", None,
        prompt_profile=investigation_profile(session, allow_compact=True) if compact else "full",
        session=session, database_available=database,
    )


@pytest.mark.parametrize("kind", ["api", "background", "code", "data"])
def test_nonpage_entry_overrides_old_page_hint_without_triggering_writer_rules(kind):
    session = IncidentSession(workspace=".", problem="为何报错", page_hint="旧页面")
    session.investigation_entry = InvestigationEntry(
        kind=kind, label="Save", reason="实际线索来自另一项目",
    )
    compact = _prompt(session)
    full = _prompt(session, compact=False)
    assert "## 1. Assess" not in compact and "menu_catalog" not in compact
    assert "## Historical write attribution" not in compact
    assert "procedure_definition" in compact and "assessment.causal_chain" in compact
    assert "## 1. Assess" in full and "## Historical write attribution" in full
    assert len(compact) < len(full) * 0.75


def test_unknown_target_and_confirmed_page_do_not_require_sql():
    session = IncidentSession(workspace=".", problem="无法保存")
    initial = _prompt(session, database=False)
    assert "Only if a page is relevant" in initial
    assert "procedure_definition" not in initial and "ace-db" not in initial
    assert "local_confirmed" in initial and "needs_upstream" in initial
    session.investigation_entry = InvestigationEntry(
        kind="page", state="confirmed", label="保存", reason="表单及控件相符",
        source_paths=["Page.cs"],
    )
    confirmed = _prompt(session, database=False)
    assert "## Previously checked page identity" in confirmed
    assert "page_lookup" not in confirmed and "<database_context>" not in confirmed
    # 收到新命令或新的身份冲突时，重新提供完整定位指引。
    assert investigation_profile(session, allow_compact=False) == "page"
    session.investigation_entry.conflicts.append("标题不符")
    assert "## 1. Assess" in _prompt(session)
    assert "menu_catalog" not in _prompt(session, database=False)
    session.investigation_entry.state = "excluded"
    assert "## 1. Assess" in _prompt(session)


def test_recheck_upstream_and_historical_writes_only_while_relevant():
    session = IncidentSession(workspace=".", problem="为何未保存")
    assert "gap_resolution" not in _prompt(session)
    session.trace = IncidentTrace(
        cause_status="needs_upstream", direct_basis="database_state",
        direct_cause="目标行缺少明细", next_step="核对明细写入条件",
        evidence=[{"kind": "query", "reference": "order_state"}],
    )
    assert "gap_resolution" in _prompt(session)
    assert "## Historical write attribution" not in _prompt(session)
    session.trace.direct_basis = "historical_write"
    assert "## Historical write attribution" in _prompt(session)
    assert "operation_query" not in _prompt(session, database=False)
    session.trace = None
    session.events.append(AgentEvent(
        type=EventType.DECISION_RECORDED, message="已核实目标行", actor="host",
        data={"writer_target": {"source": "prod", "object": "orders"}},
    ))
    assert "## Historical write attribution" in _prompt(session)
    session.events.append(AgentEvent(type=EventType.TASK_REOPENED, message="新问题"))
    assert "## Historical write attribution" not in _prompt(session)


def test_entry_context_deduplicates_snapshots_without_merging_projects_or_rejections():
    session = IncidentSession(workspace=".", problem="保存报错")
    current = InvestigationEntry(
        kind="code", label="Save", reason="调用链一致", source_paths=["Save.cs"],
        source_project_ids=["A"], state="confirmed",
    )
    session.investigation_entry = current
    other = current.model_copy(update={"source_project_ids": ["B"]})
    rejected = current.model_copy(update={"state": "excluded", "conflicts": ["标题不符"]})
    session.entry_history = [other, rejected, *[current.model_copy() for _ in range(10)]]
    context = json.loads(_entry_context(session).split(": ", 1)[1])
    assert context["entry"]["source_project_ids"] == ["A"]
    assert [item["projects"] for item in context["history"]] == [["B"], ["A"]]
    assert context["history"][-1]["state"] == "excluded"
    assert context["history"][-1]["conflicts"] == ["标题不符"]
    assert len(session.entry_history) == 12
