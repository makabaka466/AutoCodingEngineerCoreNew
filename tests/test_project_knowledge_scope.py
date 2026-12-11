"""区域索引、会话摘要与按项目检索的接线。"""

from __future__ import annotations

from autocoding_agent.incident.models import IncidentSession
from autocoding_agent.knowledge_rag.models import KnowledgeDomain, KnowledgeRetrievalResult
from autocoding_agent.model.task.progress import ProgressWorkflow
from autocoding_agent.services.incident.session_brief import build_brief_payload
from autocoding_agent.services.investigation.project_scope import scope_prompt
from autocoding_agent.services.knowledge.business_flow import business_flow_context
from autocoding_agent.services.knowledge.retrieval import retrieve_knowledge_context


def make_session(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    return IncidentSession(
        workspace=str(first),
        problem="包装时提示没有有效测试记录",
        area_id="ace-area-vehicle",
        project="ace-one",
        authorized_roots=[str(first), str(second)],
        candidate_project_ids=["ace-one", "ace-two"],
        preferred_project_ids=["ace-one"],
        touched_project_ids=["ace-two"],
        project_roots={"ace-one": str(first), "ace-two": str(second)},
    )


def test_scope_prompt_marks_preferred_and_touched(tmp_path):
    prompt = scope_prompt(make_session(tmp_path))

    assert "<project_scope>" in prompt
    assert "ace-area-vehicle" in prompt
    assert "- ace-one (first) [primary, preferred]" in prompt
    assert "- ace-two (second) [touched]" in prompt


def test_brief_payload_keeps_scope_across_session_restart(tmp_path):
    payload = build_brief_payload(make_session(tmp_path), "查询后重开会话")

    assert payload["scope"] == {
        "area_id": "ace-area-vehicle",
        "primary_project_id": "ace-one",
        "preferred": ["ace-one"],
        "candidates": ["ace-one", "ace-two"],
        "touched": ["ace-two"],
        "expanded": [],
    }


def test_business_flow_context_reads_touched_project_docs(tmp_path):
    root = tmp_path / "knowledge"
    folder = root / "business_flow" / "ace-two"
    folder.mkdir(parents=True)
    (folder / "ace-two.md").write_text(
        "# 包装流程\n\n包装前先写入测试记录。", encoding="utf-8",
    )

    text = business_flow_context(None, ["ace-two"], knowledge_root=root)

    assert "[ace-two]" in text
    assert "包装前先写入测试记录" in text


def test_retrieval_scopes_to_touched_projects(tmp_path):
    captured = {}

    class Retriever:
        def retrieve(
            self, query, *, domain, project=None, projects=None,
            workspace_id=None, limit=6,
        ):
            captured.update(
                projects=projects, project=project, domain=domain,
                workspace_id=workspace_id,
            )
            return KnowledgeRetrievalResult(
                query=query, embedding_model="fake", simulated=True,
            )

    session = make_session(tmp_path)
    retrieve_knowledge_context(
        Retriever(), session, "包装页面",
        domain=KnowledgeDomain.INCIDENT, workflow=ProgressWorkflow.INCIDENT,
        command_id="command-1", progress_sink=None,
    )

    assert captured["projects"] == ["ace-two"]
    assert captured["project"] == "ace-one"
    # 区域任务不能用主项目工作区过滤，否则其他项目的知识会被丢弃。
    assert captured["workspace_id"] is None
