"""交接和开发验收使用独立知识目录，不依赖机器上登记的项目。"""

import pytest

from autocoding_agent.workspace_knowledge import MarkdownKnowledgeService


@pytest.fixture
def development_knowledge(tmp_path_factory, monkeypatch):
    knowledge = MarkdownKnowledgeService(tmp_path_factory.mktemp("flow-knowledge"))
    knowledge.ensure_project("生物")
    monkeypatch.setattr(
        "autocoding_agent.application.PROJECT_KNOWLEDGE_ROOT", knowledge.knowledge_root,
    )
