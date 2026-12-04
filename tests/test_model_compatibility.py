"""同一会话在存储、审批与工作流边界使用同一个类型，而非复制模型后重建实例。"""

from importlib import import_module

import pytest

from autocoding_agent.core.models import AgentSession as LegacyDevelopmentSession
from autocoding_agent.incident.models import IncidentSession as LegacyIncidentSession
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.incident.session import IncidentSession
from autocoding_agent.model.task.state import TaskState


@pytest.mark.parametrize(("previous", "current", "symbol"), [
    ("core.models", "model.development.decision", "AgentDecision"),
    ("incident.models", "model.incident.decision", "IncidentContinuationDecision"),
    ("core.models", "model.conversation.message", "ChatMessage"),
    ("core.models", "model.runtime.turn", "RuntimeTurn"),
    ("core.runtime.models", "model.runtime.activity", "RuntimeRunRecord"),
    ("database_models", "model.database.query", "QueryObservation"),
    ("datasource_models", "model.database.datasource", "TaskDataSources"),
    ("core.approval_execution_models", "model.approval.snapshot", "ApprovalSnapshot"),
])
def test_legacy_import_returns_canonical_type(previous, current, symbol):
    old = import_module("autocoding_agent." + previous)
    new = import_module("autocoding_agent." + current)
    assert getattr(old, symbol) is getattr(new, symbol)


def test_development_snapshot_without_plan_or_task_state_reads_across_paths():
    historical = {
        "workspace": "repo",
        "goal": "检查工单录入",
        "status": "approval_required",
        "pending_approval": {"scope": "modify", "reason": "业务确认后修改"},
    }
    migrated = AgentSession.model_validate(historical)
    assert type(migrated) is LegacyDevelopmentSession
    assert migrated.task_state is TaskState.WAITING_MODIFY_APPROVAL
    assert migrated.pending_approval.proposal is None
    assert LegacyDevelopmentSession.model_validate_json(migrated.model_dump_json()) == migrated


def test_incident_snapshot_without_page_evidence_reads_across_paths():
    historical = {
        "workspace": "repo",
        "problem": "查找工单页面",
        "located_page": {"name": "工单录入", "explanation": "唯一匹配的菜单"},
    }
    migrated = LegacyIncidentSession.model_validate(historical)
    assert type(migrated) is IncidentSession
    assert migrated.located_page.matched_evidence == ["唯一匹配的菜单"]
    assert IncidentSession.model_validate_json(migrated.model_dump_json()) == migrated

