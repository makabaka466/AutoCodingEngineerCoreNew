"""Exercise the incident command surface without opening the configured workspace."""

from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from autocoding_agent.adapters.execution_scheduler import TaskAlreadyRunning
from autocoding_agent.incident.application import IncidentApplication
from autocoding_agent.incident.models import IncidentOutcome
from autocoding_agent.interfaces import incident_cli


@pytest.mark.parametrize("running", [False, True])
def test_finish_trace_targets_same_cycle_and_preserves_task(monkeypatch, running):
    application = Mock(spec=IncidentApplication)
    outcome = IncidentOutcome(
        session_id="incident-1", workspace=".", status="needs_input" if running else "completed",
        message="调查中" if running else "方案已生成",
    )
    if running:
        application.finish_trace.side_effect = TaskAlreadyRunning("busy")
        application.outcome.return_value = outcome
    else:
        application.finish_trace.return_value = outcome
    monkeypatch.setattr(incident_cli, "build_incident_application", lambda: application)

    result = CliRunner().invoke(
        incident_cli.app, ["finish-trace", "-s", "incident-1", "--expected-cycle", "2"]
    )

    assert result.exit_code == 0, result.output
    assert outcome.message in result.output
    application.finish_trace.assert_called_once_with("incident-1", expected_cycle=2)
    if running:
        assert "已记录结束追查请求" in result.output
        application.request_finish_trace.assert_called_once_with("incident-1", expected_cycle=2)
    else:
        application.request_finish_trace.assert_not_called()
    application.cancel.assert_not_called()


def test_finish_trace_propagates_missing_direct_evidence(monkeypatch):
    application = Mock(spec=IncidentApplication)
    application.finish_trace.side_effect = ValueError("当前任务没有可结束的上游追查。")
    monkeypatch.setattr(incident_cli, "build_incident_application", lambda: application)

    result = CliRunner().invoke(incident_cli.app, ["finish-trace", "-s", "incident-1"])

    assert result.exit_code == 1
    assert "没有可结束的上游追查" in result.output
    application.request_finish_trace.assert_not_called()
