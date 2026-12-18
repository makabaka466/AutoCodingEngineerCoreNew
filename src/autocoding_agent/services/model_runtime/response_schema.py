"""按本轮职责投影模型的输出契约，宿主仍用原始 Pydantic 模型校验和持久化。"""

import json

from pydantic import BaseModel

from autocoding_agent.model.development.decision import AgentDecision, AgentStatus
from autocoding_agent.model.incident.decision import IncidentDecision
from autocoding_agent.model.runtime.turn import AgentMode


def response_schema(response_model: type[BaseModel], mode: AgentMode, *, compact: bool) -> str:
    """只裁剪两条主流程的决策，识图、续问和外部模型各自保留原契约。"""
    contract = response_model.model_json_schema()
    properties = contract.get("properties", {})
    # 新调用必须有公开小结，历史任务允许没有该字段。
    reference = {"$ref": "#/$defs/CallSummary"}
    if reference in properties.get("call_summary", {}).get("anyOf", []):
        properties["call_summary"] = reference
        contract.setdefault("required", []).append("call_summary")

    if compact and response_model in (AgentDecision, IncidentDecision):
        definitions = contract.pop("$defs")
        # 这些字段由宿主根据操作记录、文件指纹与冻结绑定回填。
        for name, fields in (
            ("WorkflowEvidence", ("event_id", "verified")),
            ("InvestigationEntry", ("excluded_event_count",)),
            ("DataRepairPlan", ("source", "review_notes")),
        ):
            for field in fields:
                definitions[name]["properties"].pop(field)

        if response_model is AgentDecision:
            if mode != AgentMode.IMPLEMENT:
                properties.pop("changed_files")
                properties.pop("implementation_review", None)
            if mode != AgentMode.INSPECT:
                for field in ("queries", "hermes_skill", "image_review"):
                    properties.pop(field)
                # 与 validate_decision 同步，保留修改和验证两类重新审批路径。
                statuses = definitions["AgentStatus"]["enum"]
                statuses.remove(AgentStatus.QUERY_REQUIRED)
                statuses.remove(AgentStatus.HERMES_SKILL_REQUIRED)

        # 从根沿引用收集仍可达的定义，避免留下孤立的查询/工具说明。
        # 仅移除元数据，不能把 CapabilityDraft.title 这样的业务字段一起删掉。
        used = {}
        pending = [contract]
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node)
            elif isinstance(node, dict):
                if isinstance(node.get("title"), str):
                    node.pop("title")
                if node.get("default") in (None, ""):
                    node.pop("default", None)
                pending.extend(node.values())
                if "$ref" in node:
                    name = node["$ref"].removeprefix("#/$defs/")
                    if name not in used:
                        used[name] = definitions[name]
                        pending.append(used[name])
        contract["$defs"] = used
    return json.dumps(contract, ensure_ascii=False, separators=(",", ":"))
