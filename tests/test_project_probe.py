"""按候选项目生成入口探测计划；共享菜单源只读取一次。"""

import json

from autocoding_agent.services.investigation.project_probe import ProjectProbeService
from autocoding_agent.workspace_knowledge import KnowledgeDomain, MarkdownKnowledgeService


def write_navigation(project_root, project, *, source_id="ds-menu", namespace="CKClient"):
    service = MarkdownKnowledgeService(project_root)
    path = service.branch_path(KnowledgeDomain.NAVIGATION, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    config = {
        "catalogs": [{
            "datasource_id": source_id,
            "sql": "SELECT menu_id, menu_name, menu_path FROM menu",
        }],
        "path_mappings": [{
            "namespace_prefix": namespace,
            "relative_directory": "src",
        }],
    }
    path.write_text(
        "```ace-navigation\n" + json.dumps(config) + "\n```\n", encoding="utf-8",
    )


def test_plan_matches_namespace_and_deduplicates_projects(tmp_path):
    write_navigation(tmp_path, "ace-interface", namespace="CKClient")
    write_navigation(tmp_path, "ace-mes", namespace="MesClient")
    service = ProjectProbeService(tmp_path / "knowledge")

    plans = service.plan(
        ["ace-interface", "ace-mes", "ace-interface"], "CKClient 采集页保存失败",
    )

    assert [plan.project_id for plan in plans] == ["ace-interface", "ace-mes"]
    assert plans[0].namespace_matches == ("CKClient",)
    assert plans[1].namespace_matches == ()
    assert plans[0].menu_source_ids == ("ds-menu",)
    assert service.namespace_projects(plans) == ["ace-interface"]


def test_shared_menu_source_is_read_once_across_projects(tmp_path):
    write_navigation(tmp_path, "ace-interface", source_id="ds-menu")
    write_navigation(tmp_path, "ace-mes", source_id="ds-menu")
    write_navigation(tmp_path, "ace-tool", source_id="ds-tool")
    service = ProjectProbeService(tmp_path / "knowledge")

    probes = service.menu_sources(service.plan(
        ["ace-interface", "ace-mes", "ace-tool"], "页面数据不对",
    ))

    by_source = {probe.datasource_id: probe for probe in probes}
    assert set(by_source) == {"ds-menu", "ds-tool"}
    assert by_source["ds-menu"].project_ids == ("ace-interface", "ace-mes")
    assert len(by_source["ds-menu"].configs) == 1
    assert by_source["ds-tool"].project_ids == ("ace-tool",)


def test_invalid_navigation_config_does_not_block_other_candidates(tmp_path):
    write_navigation(tmp_path, "ace-mes")
    service = MarkdownKnowledgeService(tmp_path)
    broken = service.branch_path(KnowledgeDomain.NAVIGATION, "ace-broken")
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text(
        "```ace-navigation\n{not-json}\n```\n", encoding="utf-8",
    )
    probe = ProjectProbeService(tmp_path / "knowledge")

    plans = probe.plan(["ace-broken", "ace-mes"], "页面")

    assert [plan.project_id for plan in plans] == ["ace-broken", "ace-mes"]
    assert plans[0].namespace_matches == () and plans[0].menu_source_ids == ()
    assert plans[1].menu_source_ids == ("ds-menu",)
