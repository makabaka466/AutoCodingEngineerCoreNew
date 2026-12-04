"""历史导入入口，沿用同一组类型和实现。"""

from autocoding_agent.services.knowledge.retrieval import (
    KnowledgeAggregate,
    retrieve_knowledge_context,
)

__all__ = [
    "KnowledgeAggregate",
    "retrieve_knowledge_context",
]
