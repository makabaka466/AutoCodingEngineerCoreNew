"""交接和开发验收使用独立知识目录，不依赖机器上登记的项目。"""

import pytest

from autocoding_agent.workspace_knowledge import MarkdownKnowledgeService


@pytest.fixture(autouse=True)
def isolate_vision_setting(request, monkeypatch):
    """本机启用独立识图后，离线用例仍由自身显式选择测试模型。"""
    if not request.node.get_closest_marker("live"):
        monkeypatch.delenv("AUTO_CODING_VISION_MODEL", raising=False)


@pytest.fixture
def development_knowledge(tmp_path_factory, monkeypatch):
    knowledge = MarkdownKnowledgeService(tmp_path_factory.mktemp("flow-knowledge"))
    knowledge.ensure_project("生物")
    monkeypatch.setattr(
        "autocoding_agent.application.PROJECT_KNOWLEDGE_ROOT", knowledge.knowledge_root,
    )
