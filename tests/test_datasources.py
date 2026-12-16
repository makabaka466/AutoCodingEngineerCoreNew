"""项目隔离、来源审计、配置漂移和旧任务兼容的行为验证。"""

from types import SimpleNamespace

import pytest
from test_agent_flows import ScriptedRuntime, _approval
from test_incident_flow import ScriptedStructuredRuntime

from autocoding_agent.application import build_application
from autocoding_agent.config import Settings
from autocoding_agent.core.models import (
    AgentDecision,
    AgentSession,
    AgentStatus,
    ApprovalScope,
)
from autocoding_agent.database_models import DataQuery, QueryResult
from autocoding_agent.datasource_models import DataSourceDefinition, ProjectDataSources
from autocoding_agent.datasources import DataSourceService, TaskDatabaseAccess
from autocoding_agent.incident.application import build_incident_application
from autocoding_agent.incident.models import IncidentDecision, IncidentQueryStage, IncidentStatus
from autocoding_agent.sqlserver_config import (
    KeyringSecretStore,
    SQLServerAuthentication,
    SQLServerConnectionConfig,
)
from autocoding_agent.sqlserver_service import SQLServerConnectionService


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    credentials = {}
    calls = []
    monkeypatch.setattr(KeyringSecretStore, "get", lambda self: credentials.get(self.account))
    monkeypatch.setattr(
        KeyringSecretStore, "set", lambda self, value: credentials.update({self.account: value})
    )
    monkeypatch.setattr(
        KeyringSecretStore, "delete", lambda self: credentials.pop(self.account, None)
    )
    monkeypatch.setattr(SQLServerConnectionService, "_validate_driver", lambda *args: None)

    class Reader:
        def __init__(self, config):
            self.config = config

        def execute(self, query):
            calls.append((self.config.database, query.datasource_id))
            return QueryResult(
                query_name=query.name, columns=["id"], rows=[{"id": 1}], returned_rows=1
            )

    monkeypatch.setattr(
        SQLServerConnectionService, "_reader", lambda self, config, password: Reader(config)
    )
    settings = Settings(data_dir=tmp_path / "state", rag_enabled=False)
    service = DataSourceService(settings)
    for key, env in [("ds-menu", "test"), ("ds-business", "production"), ("ds-other", "test")]:
        service.save_source(
            DataSourceDefinition(datasource_id=key, name=key, environment=env, schema_name="dbo"),
            SQLServerConnectionConfig(server="example", database=key),
        )
    service.bind_project(
        "project-a",
        ProjectDataSources(
            source_ids=["ds-menu", "ds-business"],
            menu_default="ds-menu",
            business_default="ds-business",
        ),
    )
    service.bind_project("project-b", ProjectDataSources(source_ids=["ds-other"]))
    return service, calls, credentials


def test_development_inspect_exposes_the_controlled_ace_db_tool(catalog, tmp_path):
    """开发只读调查也必须能用受控 ace-db 工具，而不是只能提交查询计划。"""
    service, _calls, _credentials = catalog
    runtime = ScriptedRuntime(
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="请补充订单号"),
    )
    app = build_application(service.settings, runtime=runtime)
    app._engine.capabilities.knowledge_root = None

    app.start(tmp_path, "核对业务数据", "project-a")

    turn = runtime.turns[0]
    assert "Bash(ace-db:*)" in turn.allowed_tools
    assert "ace-db" in turn.environment.get("PATH", "")
    assert turn.environment.get("ACE_DB_BINDING", "").endswith("binding.json")
    assert "ace-db sources" in turn.system_prompt


def test_development_write_phase_does_not_expose_ace_db(catalog, tmp_path):
    """ ace-db 只在只读调查阶段注入，写阶段不开放数据库能力。"""
    service, _calls, _credentials = catalog
    runtime = ScriptedRuntime(
        _approval(ApprovalScope.MODIFY),
        AgentDecision(status=AgentStatus.COMPLETED, message="已完成。", changed_files=[]),
    )
    app = build_application(service.settings, runtime=runtime)
    app._engine.capabilities.knowledge_root = None
    pending = app.start(tmp_path, "核对业务数据", "project-a")
    app.approve(pending.session_id)

    assert "Bash(ace-db:*)" in runtime.turns[0].allowed_tools
    assert "ACE_DB_BINDING" not in runtime.turns[1].environment
    assert "ace-db" not in runtime.turns[1].system_prompt
    assert "ds-business" not in runtime.turns[1].system_prompt


def query(source=None):
    return DataQuery(
        name="lookup", purpose="核对数据", sql="SELECT id FROM dbo.orders", datasource_id=source
    )


@pytest.mark.parametrize("incident", [True, False])
def test_budget_summary_cannot_switch_to_the_live_database_tool(catalog, tmp_path, incident):
    service, calls, _ = catalog
    settings = service.settings.model_copy(update={
        "database_max_query_rounds": 1, "incident_max_page_query_rounds": 1,
    })
    if incident:
        request = IncidentDecision(
            status="query_required", message="定位页面", query_stage="page_lookup",
            queries=[query()],
        )
        runtime = ScriptedStructuredRuntime([
            request, request.model_copy(deep=True),
            IncidentDecision(status="needs_input", message="需要入口", question="是哪一页？"),
        ])
        app = build_incident_application(settings, runtime=runtime)
    else:
        request = AgentDecision(status="query_required", message="核对", queries=[query()])
        runtime = ScriptedRuntime(
            request, request.model_copy(deep=True),
            AgentDecision(status="completed", message="暂时只能确认第一项"),
        )
        app = build_application(settings, runtime=runtime)
    app._engine.capabilities.knowledge_root = None
    app.start(tmp_path, "核对保存入口", project="project-a")
    assert len(calls) == 1
    assert "Bash(ace-db:*)" in runtime.turns[0].allowed_tools
    assert "<database_context>" in runtime.turns[0].system_prompt
    summary = runtime.turns[-1]
    assert "budget exhausted" in summary.system_prompt
    assert "Bash(ace-db:*)" not in summary.allowed_tools
    assert "ACE_DB_BINDING" not in summary.environment
    assert "ace-db sources" not in summary.system_prompt
    assert "<database_context>" not in summary.system_prompt
    assert "menu_catalog" not in summary.system_prompt
    assert '"reference":"lookup"' in summary.system_prompt


def test_defaults_and_explicit_sources_are_routed_with_provenance(catalog):
    service, calls, _ = catalog
    snapshot = service.snapshot("project-a")
    menu = service.execute(snapshot, query(), "page_lookup")
    business = service.execute(snapshot, query(), "business_data")
    service.execute(snapshot, query("ds-menu"), "business_data")
    assert calls == [("ds-menu", "ds-menu"), ("ds-business", "ds-business"), ("ds-menu", "ds-menu")]
    assert menu.source.environment == "test"
    assert business.source.environment == "production"
    assert business.source.schema_name == "dbo"


def test_cross_project_selection_never_executes(catalog):
    service, calls, _ = catalog
    with pytest.raises(ValueError, match="不属于"):
        service.execute(service.snapshot("project-a"), query("ds-other"), None)
    assert calls == []


def test_procedure_metadata_requires_authorized_business_source(catalog):
    service, calls, _ = catalog
    snapshot = service.snapshot("project-a")
    q = DataQuery(name="read_rule", purpose="只读定义", query_kind="procedure_definition",
                  procedure={"schema_name": "dbo", "name": "rule"})
    with pytest.raises(ValueError, match="仅适用于项目业务查询"):
        service.execute(snapshot, q, "page_lookup")
    with pytest.raises(ValueError, match="不属于"):
        service.execute(snapshot, q.model_copy(update={"datasource_id": "ds-other"}), None)
    access = TaskDatabaseAccess(service, object(), None)
    with pytest.raises(ValueError, match="项目绑定"):
        access.execute(AgentSession(workspace=".", goal="legacy"), q)
    assert not calls


def test_ambiguous_sources_do_not_choose_first(catalog):
    service, calls, _ = catalog
    service.bind_project("project-a", ProjectDataSources(source_ids=["ds-menu", "ds-business"]))
    with pytest.raises(ValueError, match="不明确"):
        service.execute(service.snapshot("project-a"), query(), None)
    assert calls == []


@pytest.mark.parametrize("change", ["environment", "connection", "binding", "default"])
def test_configuration_drift_blocks_restored_task(catalog, change):
    service, calls, _ = catalog
    snapshot = service.snapshot("project-a")
    if change == "binding":
        service.bind_project("project-a", ProjectDataSources(source_ids=["ds-menu"]))
    elif change == "default":
        service.bind_project(
            "project-a",
            ProjectDataSources(
                source_ids=["ds-menu", "ds-business"],
                menu_default="ds-business",
                business_default="ds-business",
            ),
        )
    else:
        definition = service.load().sources["ds-business"]
        if change == "environment":
            definition.environment = "different"
        service.save_source(
            definition,
            SQLServerConnectionConfig(
                server="changed" if change == "connection" else "example",
                database="ds-business",
            ),
        )
    with pytest.raises(ValueError, match="变化"):
        service.execute(snapshot, query("ds-business"), None)
    assert calls == []


def test_new_unbound_task_cannot_fall_back_to_legacy(catalog):
    service, calls, _ = catalog
    access = TaskDatabaseAccess(service, SimpleNamespace(execute=lambda q: calls.append(q)), "old")
    session = AgentSession(workspace=".", goal="test", project="unbound", database_reference="old")
    access.bind(session)
    assert session.database_binding is not None
    assert not access.available(session)
    with pytest.raises(ValueError):
        access.execute(session, query())
    assert calls == []


def test_old_task_keeps_legacy_connection_after_catalog_enabled(catalog):
    service, _, _ = catalog
    access = TaskDatabaseAccess(service, SimpleNamespace(execute=lambda q: "legacy"), "old")
    session = AgentSession(workspace=".", goal="test", database_reference="old")
    assert access.execute(session, query()) == "legacy"
    with pytest.raises(ValueError, match="旧单连接"):
        access.execute(session, query("ds-menu"))
    session.database_reference = "different"
    with pytest.raises(ValueError, match="变化"):
        access.execute(session, query())


def test_named_passwords_are_isolated_and_not_in_snapshot(catalog):
    service, _, credentials = catalog
    for key, password in [("ds-menu", "secret-menu"), ("ds-business", "secret-business")]:
        service.save_source(
            service.load().sources[key],
            SQLServerConnectionConfig(
                server="example",
                database=key,
                authentication=SQLServerAuthentication.SQL_PASSWORD,
                username="reader",
            ),
            password,
        )
    assert credentials["ds-menu"] != credentials["ds-business"]
    assert "secret-" not in service.snapshot("project-a").model_dump_json()
    assert "secret-" not in service.path.read_text(encoding="utf-8")
    for path in service.path.parent.joinpath("connections").glob("*.json"):
        assert "secret-" not in path.read_text(encoding="utf-8")


def test_binding_rejects_unknown_source_and_unbound_default(catalog):
    service, _, _ = catalog
    with pytest.raises(ValueError):
        service.bind_project("project-a", ProjectDataSources(source_ids=["ds-unknown"]))
    with pytest.raises(ValueError):
        ProjectDataSources(source_ids=["ds-menu"], business_default="ds-other")
    assert service.load().projects["project-a"].business_default == "ds-business"


def test_development_routes_persists_and_returns_evidence(catalog, tmp_path):
    service, calls, _ = catalog
    runtime = ScriptedRuntime(
        AgentDecision(status=AgentStatus.QUERY_REQUIRED, message="核对", queries=[query()]),
        AgentDecision(
            status=AgentStatus.NEEDS_INPUT, message="请提供业务目标", reason="需要明确范围"
        ),
    )
    app = build_application(service.settings, runtime=runtime)
    app._engine.capabilities.knowledge_root = None
    outcome = app.start(tmp_path, "分析订单状态", "project-a")
    session = app.get_session(outcome.session_id)
    assert calls == [("ds-business", "ds-business")]
    assert session.database_binding.project == "project-a"
    assert session.query_observations[0].source.environment == "production"
    assert "production" in runtime.turns[0].system_prompt
    assert "datasource_id" in runtime.turns[1].user_message
    assert '"server":' not in session.database_binding.model_dump_json()


def test_incident_menu_query_uses_project_default(catalog, tmp_path):
    service, calls, _ = catalog
    runtime = ScriptedStructuredRuntime(
        [
            IncidentDecision(
                status=IncidentStatus.QUERY_REQUIRED,
                message="定位页面",
                query_stage=IncidentQueryStage.PAGE_LOOKUP,
                queries=[query()],
            ),
            IncidentDecision(
                status=IncidentStatus.NEEDS_INPUT, message="请确认页面", question="是订单页吗？"
            ),
        ]
    )
    app = build_incident_application(service.settings, runtime=runtime)
    app._engine.capabilities.knowledge_root = None
    outcome = app.start(tmp_path, "订单页面异常", project="project-a")
    session = app.get_session(outcome.session_id)
    assert calls == [("ds-menu", "ds-menu")]
    assert session.query_observations[0].source.datasource_id == "ds-menu"
    assert session.database_binding.project == "project-a"


def test_one_application_handles_two_projects_without_switching_global_reader(catalog, tmp_path):
    service, calls, _ = catalog
    runtime = ScriptedRuntime(*[
        decision for _ in range(2) for decision in [
            AgentDecision(status=AgentStatus.QUERY_REQUIRED, message="核对", queries=[query()]),
            AgentDecision(status=AgentStatus.NEEDS_INPUT, message="请补充目标"),
        ]
    ])
    app = build_application(service.settings, runtime=runtime)
    app._engine.capabilities.knowledge_root = None
    app.start(tmp_path, "核对业务数据", "project-a")
    app.start(tmp_path, "核对业务数据", "project-b")
    assert calls == [("ds-business", "ds-business"), ("ds-other", "ds-other")]


def test_development_partial_batch_failure_keeps_successful_source(catalog, tmp_path):
    service, calls, _ = catalog
    runtime = ScriptedRuntime(AgentDecision(
        status=AgentStatus.QUERY_REQUIRED, message="核对",
        queries=[query("ds-menu"), query("ds-other")],
    ))
    app = build_application(service.settings, runtime=runtime)
    app._engine.capabilities.knowledge_root = None
    outcome = app.start(tmp_path, "核对业务数据", "project-a")
    session = app.get_session(outcome.session_id)
    assert outcome.status == AgentStatus.FAILED
    assert calls == [("ds-menu", "ds-menu")]
    assert len(session.query_observations) == 2
    assert session.query_observations[0].source.datasource_id == "ds-menu"
    assert session.query_observations[1].status == "failed"
    assert session.query_observations[1].datasource_id == "ds-other"


def test_incident_partial_batch_failure_keeps_stage_and_completed_evidence(catalog, tmp_path):
    service, calls, _ = catalog
    runtime = ScriptedStructuredRuntime([
        IncidentDecision(
            status=IncidentStatus.QUERY_REQUIRED, message="核对候选",
            query_stage=IncidentQueryStage.PAGE_LOOKUP,
            queries=[query(), query("ds-other").model_copy(update={"name": "other"})],
        ),
        IncidentDecision(
            status=IncidentStatus.NEEDS_INPUT, message="请确认页面", question="是订单页吗？"
        ),
    ])
    app = build_incident_application(service.settings, runtime=runtime)
    app._engine.capabilities.knowledge_root = None

    outcome = app.start(tmp_path, "订单页面异常", project="project-a")
    session = app.get_session(outcome.session_id)
    assert calls == [("ds-menu", "ds-menu")]
    completed, failed = session.query_observations
    assert (completed.status, completed.source.datasource_id, completed.returned_rows) == (
        "succeeded", "ds-menu", 1,
    )
    assert (failed.status, failed.datasource_id, failed.source) == ("failed", "ds-other", None)
    assert completed.stage == failed.stage == "page_lookup"
    assert session.query_rounds == session.query_repair_rounds == 1
    assert session.page_query_rounds == 0


def test_restart_reads_snapshot_and_blocks_changed_connection(catalog, tmp_path):
    service, calls, _ = catalog
    app = build_application(service.settings, runtime=ScriptedRuntime(
        AgentDecision(status=AgentStatus.NEEDS_INPUT, message="请补充订单号"),
    ))
    app._engine.capabilities.knowledge_root = None
    outcome = app.start(tmp_path, "核对业务数据", "project-a")
    service.save_source(service.load().sources["ds-business"], SQLServerConnectionConfig(
        server="another-server", database="ds-business",
    ))
    restored = build_application(service.settings, runtime=ScriptedRuntime(
        AgentDecision(status=AgentStatus.QUERY_REQUIRED, message="核对", queries=[query()]),
    ))
    restored._engine.capabilities.knowledge_root = None
    result = restored.send(outcome.session_id, "订单号 123")
    assert result.status == AgentStatus.FAILED
    assert "变化" in result.message
    assert calls == []


def test_connection_is_not_reloaded_between_validation_and_execution(catalog, monkeypatch):
    service, calls, _ = catalog
    snapshot = service.snapshot("project-a")
    original = service._configuration
    business_reads = 0

    def change_after_read(source, expected):
        nonlocal business_reads
        result = original(source, expected)
        if source.datasource_id == "ds-business":
            business_reads += 1
            # 阶段9获得查询额度后会再次复核；这里模拟最后一次复核刚完成即被外部改配置。
            if business_reads == 2:
                service.save_source(
                    source, SQLServerConnectionConfig(server="new", database="new-db"),
                )
        return result

    monkeypatch.setattr(service, "_configuration", change_after_read)
    service.execute(snapshot, query("ds-business"), None)
    assert calls == [("ds-business", "ds-business")]
    monkeypatch.setattr(service, "_configuration", original)
    with pytest.raises(ValueError, match="变化"):
        service.execute(snapshot, query("ds-business"), None)


def test_interrupted_source_save_cannot_create_mixed_environment_snapshot(catalog, monkeypatch):
    service, calls, _ = catalog
    original = service._save

    def fail_write(_catalog):
        raise OSError("simulated interrupted catalog write")

    monkeypatch.setattr(service, "_save", fail_write)
    definition = service.load().sources["ds-menu"]
    definition.environment = "production"
    with pytest.raises(OSError):
        service.save_source(definition, SQLServerConnectionConfig(server="prod", database="prod"))
    with pytest.raises(ValueError, match="不一致"):
        service.snapshot("project-a")
    assert calls == []
    monkeypatch.setattr(service, "_save", original)
    service.save_source(definition, SQLServerConnectionConfig(server="prod", database="prod"))
    assert service.snapshot("project-a").sources["ds-menu"].environment == "production"
