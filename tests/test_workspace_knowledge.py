from __future__ import annotations

from pathlib import Path

import pytest

from autocoding_agent.adapters.capability_store import CapabilityStore
from autocoding_agent.incident.capability_store import IncidentCapabilityStore
from autocoding_agent.workspace_knowledge import (
    KnowledgeDomain,
    MarkdownKnowledgeService,
    WorkspaceKnowledgeError,
)


def test_markdown_knowledge_is_project_local_and_separate_by_domain(
    tmp_path: Path,
) -> None:
    service = MarkdownKnowledgeService(tmp_path / "state")
    development_document = service.create_branch(KnowledgeDomain.DEVELOPMENT, "生物")
    service.create_branch(KnowledgeDomain.DEVELOPMENT, "组装")
    incident_document = service.create_branch(KnowledgeDomain.INCIDENT, "生物")

    saved = service.save_branch(
        KnowledgeDomain.DEVELOPMENT,
        "生物",
        "# Development handoff\n\nCurrent facts.",
    )

    assert saved == development_document
    assert service.list_branches(KnowledgeDomain.DEVELOPMENT) == ["生物", "组装"]
    assert service.list_branches(KnowledgeDomain.INCIDENT) == ["生物"]
    assert development_document == (
        tmp_path / "state" / "knowledge" / "development" / "生物" / "生物.md"
    )
    assert incident_document == (
        tmp_path / "state" / "knowledge" / "incident" / "生物" / "生物.md"
    )


def test_project_knowledge_is_synced_into_each_workspace_memory(tmp_path: Path) -> None:
    state = tmp_path / "state"
    service = MarkdownKnowledgeService(state)
    service.create_branch(KnowledgeDomain.DEVELOPMENT, "生物")
    service.create_branch(KnowledgeDomain.DEVELOPMENT, "组装")
    service.create_branch(KnowledgeDomain.INCIDENT, "生物")
    workspace = tmp_path / "project"
    workspace.mkdir()

    development = CapabilityStore(
        state, knowledge_root=service.knowledge_root / "development"
    ).prepare(workspace, "生物")
    incident = IncidentCapabilityStore(
        state, knowledge_root=service.knowledge_root / "incident"
    ).prepare(workspace, "生物")

    assert (development / "pinned" / "生物" / "生物.md").is_file()
    assert not (development / "pinned" / "组装" / "组装.md").exists()
    assert (incident / "pinned" / "生物" / "生物.md").is_file()
    assert "pinned/生物/生物.md" in (development / "CAPABILITIES.md").read_text(
        encoding="utf-8"
    )
    assert "pinned/生物/生物.md" in (incident / "CAPABILITIES.md").read_text(
        encoding="utf-8"
    )

    switched = CapabilityStore(
        state, knowledge_root=service.knowledge_root / "development"
    ).prepare(workspace, "组装")
    assert switched != development
    assert "pinned/生物/生物.md" in (development / "CAPABILITIES.md").read_text(encoding="utf-8")
    switched_index = (switched / "CAPABILITIES.md").read_text(encoding="utf-8")
    assert "pinned/组装/组装.md" in switched_index
    assert "pinned/生物/生物.md" not in switched_index


@pytest.mark.parametrize("unsafe", ["../escape", "bad/name", "CON", "name."])
def test_markdown_knowledge_rejects_unsafe_branch_names(
    tmp_path: Path,
    unsafe: str,
) -> None:
    service = MarkdownKnowledgeService(tmp_path / "state")

    with pytest.raises(WorkspaceKnowledgeError):
        service.create_branch(KnowledgeDomain.DEVELOPMENT, unsafe)


@pytest.mark.parametrize(("store_type", "workflow"), [
    (CapabilityStore, KnowledgeDomain.DEVELOPMENT),
    (IncidentCapabilityStore, KnowledgeDomain.INCIDENT),
])
def test_business_flow_knowledge_is_optional_shared_and_project_scoped(
    tmp_path, store_type, workflow,
):
    knowledge = MarkdownKnowledgeService(tmp_path / "ace")
    project = "business_flow"  # 旧知识分支可自定义名字，不能覆盖该分支的工作流文档。
    knowledge.ensure_project(project)
    knowledge.ensure_project("two")
    knowledge.save_branch(workflow, project, "# workflow rules")
    store = store_type(tmp_path / "data", knowledge_root=knowledge.knowledge_root / workflow.value)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    view = store.prepare(workspace, project)
    index = view / "CAPABILITIES.md"
    link = f"pinned/{project}/shared/business_flow.md"
    assert link not in index.read_text(encoding="utf-8")

    knowledge.save_branch(KnowledgeDomain.BUSINESS_FLOW, project, "上游按业务类型写入")
    store.prepare(workspace, project)
    assert (view / link).read_text(encoding="utf-8").strip() == "上游按业务类型写入"
    rendered = index.read_text(encoding="utf-8")
    assert f"[业务流程与数据流转]({link})" in rendered
    assert "上游按业务类型写入" not in rendered
    assert (view / "pinned" / project / f"{project}.md").read_text(encoding="utf-8").strip() == (
        "# workflow rules"
    )
    other = store.prepare(workspace, "two")
    assert not (other / link).exists()
    assert "业务流程与数据流转" not in (other / "CAPABILITIES.md").read_text(encoding="utf-8")

    knowledge.save_branch(KnowledgeDomain.BUSINESS_FLOW, project, "")
    store.prepare(workspace, project)
    assert not (view / link).exists()
    assert link not in index.read_text(encoding="utf-8")
