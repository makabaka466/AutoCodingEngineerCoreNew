"""异常会话快照、历史方案选择与恢复兼容规则。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from autocoding_agent.model.audit.artifact import ArtifactRecord
from autocoding_agent.model.common import utc_now
from autocoding_agent.model.conversation.message import ChatMessage, MessageRole
from autocoding_agent.model.database.datasource import TaskDataSources
from autocoding_agent.model.database.query import QueryEvidenceSnapshot, QueryObservation
from autocoding_agent.model.incident.decision import (
    IncidentCompletionKind,
    IncidentDecision,
    IncidentQueryStage,
    IncidentStatus,
)
from autocoding_agent.model.incident.findings import LocatedPage
from autocoding_agent.model.incident.trace import IncidentTrace
from autocoding_agent.model.investigation.assessment import TaskAnalysis
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.investigation.image import ImageEvidence
from autocoding_agent.model.knowledge.hermes import HermesSkillObservation
from autocoding_agent.model.runtime.activity import RuntimeRunRecord
from autocoding_agent.model.runtime.turn import AgentUsage
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.state import CommandReceipt, TaskState


def selected_solution_number(message: str) -> int | None:
    """只把单独的执行指令作为桌面操作，例如“执行方案1”。"""
    match = re.fullmatch(r"(?:请\s*)?执行\s*方案\s*([0-9０-９]{1,3})\s*[。！!]?", message.strip())
    return int(match[1]) if match else None


class IncidentSession(BaseModel):
    trace: IncidentTrace | None = None
    trace_entry: InvestigationEntry | None = None
    trace_contract_version: int = Field(default=0, ge=0, le=2)
    trace_budget_exhausted: bool = False
    trace_closed_by_user: bool = False
    # 显式继续预算暂停后启用新的查询额度。累计审计计数跨续查保留。
    page_budget_start: int = 0
    business_budget_start: int = 0
    repair_budget_start: int = 0

    @property
    def can_finish_trace(self) -> bool:
        return bool(self.trace and not self.trace.root_cause and self.task_state in {
            TaskState.INSPECTING, TaskState.QUERYING_DATA, TaskState.WAITING_INPUT,
            TaskState.PAUSED, TaskState.RECOVERY_REQUIRED,
        })

    entry_contract_version: int = Field(
        default=0, ge=0, le=1,
        description="入口契约版本；0 兼容旧任务及旧运行时，1 禁止遗漏入口绕过核验。"
    )
    investigation_entry: InvestigationEntry | None = Field(
        default=None, description="当前入口及宿主核验状态。"
    )
    entry_history: list[InvestigationEntry] = Field(
        default_factory=list, description="已替换或撤销的入口历史。"
    )
    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace: str
    problem: str
    project: str | None = None
    authorized_roots: list[str] = Field(
        default_factory=list, description="区域授权的只读根快照；为空时仅 workspace 可用。"
    )
    project_roots: dict[str, str] = Field(
        default_factory=dict, description="候选项目 ID 到规范根目录的映射；跨区扩展只增不减地追加。"
    )
    area_id: str | None = None
    preferred_project_ids: list[str] = Field(
        default_factory=list, description="用户勾选的优先项目；空列表表示自动判断，不是权限边界。"
    )
    candidate_project_ids: list[str] = Field(
        default_factory=list, description="本次可调查的区域成员快照，按优先级排序。"
    )
    touched_project_ids: list[str] = Field(
        default_factory=list, description="宿主按真实读取和查询归属的项目；可跨区域扩展。"
    )
    expanded_project_ids: list[str] = Field(
        default_factory=list, description="经核准加入任务的区域外项目。"
    )
    allowed_project_ids: list[str] = Field(
        default_factory=list, description="调用人可扩展的区域外项目 ID；空表示不允许跨区。"
    )
    # 旧版本逐次确认字段；绑定即授权后不再读写，仅保留以兼容已保存的会话。
    cross_area_query_approvals: list[str] = Field(default_factory=list)
    cross_area_query_denials: list[str] = Field(default_factory=list)
    pending_cross_area: dict[str, Any] | None = Field(default=None)
    approved_write_project_ids: list[str] = Field(
        default_factory=list, description="由当前有效审批快照推导的可写项目。"
    )
    page_hint: str | None = None
    database_binding: TaskDataSources | None = None
    project_bindings: dict[str, TaskDataSources] = Field(
        default_factory=dict, description="候选项目各自冻结的数据源绑定；查询按项目选择。"
    )
    query_defaults: dict[str, dict[str, str | None]] = Field(
        default_factory=dict,
        description="按项目冻结的有效默认源：区域默认优先于项目默认；菜单与业务分开。",
    )
    project_labels: dict[str, dict[str, str | None]] = Field(
        default_factory=dict, description="区域中的项目别名与业务角色，用于模型项目索引。",
    )
    database_reference: str | None = None
    source: str = "manual"
    external_reference: str | None = None
    task_state: TaskState = TaskState.CREATED
    version: int = Field(default=0, ge=0)
    revision: int = Field(default=0, ge=0)
    runtime_session_id: str | None = None
    reasoning_model: str = Field(default="", description="创建任务时选用的主模型。")
    vision_model: str = Field(default="", description="独立识图模型，空值复用原单模型流程。")
    status: IncidentStatus | None = None
    last_decision: IncidentDecision | None = None
    located_page: LocatedPage | None = None
    last_usage: AgentUsage = Field(default_factory=AgentUsage)
    messages: list[ChatMessage] = Field(default_factory=list)
    query_observations: list[QueryObservation] = Field(default_factory=list)
    query_evidence: list[QueryEvidenceSnapshot] = Field(
        default_factory=list, description="本会话可供报告选用的有界业务数据样本，历史会话可为空。"
    )
    hermes_skill_observations: list[HermesSkillObservation] = Field(default_factory=list)
    query_rounds: int = 0
    page_query_rounds: int = Field(default=0, ge=0)
    business_query_rounds: int = Field(default=0, ge=0)
    query_repair_rounds: int = Field(default=0, ge=0)
    db_tool_query_calls: int = Field(
        default=0, ge=0,
        description="本轮异常通过 ace-db 只读工具执行的成功查询数；用于限制工具查询总量。",
    )
    cycle_number: int = Field(default=1, ge=1)
    cycle_objective: str | None = None
    task_analysis: TaskAnalysis | None = Field(
        default=None, description="本周期任务理解与调查计划；随快照保存，不作为审批依据。"
    )
    image_evidence: list[ImageEvidence] = Field(
        default_factory=list,
        description="截图的可持久化观察与路径；新会话可按路径重新读取原图。",
    )
    cycle_query_observation_start: int = Field(default=0, ge=0)
    cycle_hermes_observation_start: int = Field(default=0, ge=0)
    capability_document: str | None = None
    events: list[AgentEvent] = Field(default_factory=list)
    artifacts: list[ArtifactRecord] = Field(default_factory=list)
    runs: list[RuntimeRunRecord] = Field(default_factory=list)
    command_receipts: list[CommandReceipt] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def can_remediate(self) -> bool:
        """只有完成诊断且有解决方向的当前轮次可以被用户手动交接。"""
        decision = self.last_decision
        return bool(
            self.status == IncidentStatus.COMPLETED
            and self.task_state == TaskState.COMPLETED
            and decision and decision.status == IncidentStatus.COMPLETED
            and decision.completion_kind == IncidentCompletionKind.DIAGNOSIS
            and (self.trace_contract_version == 0 or self.trace_closed_by_user
                 or (self.trace is not None and self.trace.root_cause))
            and decision.diagnosis and decision.recommended_actions
            and (self.investigation_entry is None or self.investigation_entry.state == "confirmed")
        )

    @property
    def previous_solution_choice(self) -> tuple[int, str] | None:
        """按来源周期恢复方案原文，兼容仅有展示文本的旧调查记录。"""
        number = selected_solution_number(self.cycle_objective or "")
        if self.cycle_number < 2 or not number:
            return None
        reopened = next((event for event in reversed(self.events)
                         if event.type == EventType.TASK_REOPENED
                         and event.data.get("to_cycle") == self.cycle_number), None)
        if reopened and "previous_actions" in reopened.data:
            actions = reopened.data["previous_actions"]
            if (reopened.data.get("from_cycle") != self.cycle_number - 1
                    or not isinstance(actions, list) or number > len(actions)):
                return None
            action = actions[number - 1]
            return (number, action) if isinstance(action, str) and action.strip() else None
        completed = next((e for e in reversed(self.events) if e.type == EventType.TASK_COMPLETED
                          and e.data.get("cycle_number") == self.cycle_number - 1), None)
        if not completed:
            return None
        if not any(e.type == EventType.DECISION_RECORDED and e.command_id == completed.command_id
                   and e.data.get("decision_type") == "completed"
                   and e.data.get("completion_kind") == "diagnosis" for e in reversed(self.events)):
            return None
        report = next((m.content for m in reversed(self.messages) if m.role == MessageRole.ASSISTANT
                       and m.created_at <= completed.created_at), "")
        _, marker, actions = report.partition("\n\n解决方案\n")
        if not marker:
            return None
        # 旧快照只保留展示文本。仅恢复每项单行、从 1 连续编号的列表；
        # 子步骤或多段说明无法可靠区分层级，交给正常诊断重新确认。
        body = re.split(
            r"\n\n(?:影响范围|待验证|数据修复草案（未执行）|## 数据修复方案（仅供审阅，未执行）)\n",
            actions, maxsplit=1,
        )[0]
        choices = []
        for index, line in enumerate(body.splitlines(), 1):
            prefix = f"{index}. "
            if not line.startswith(prefix):
                return None
            action = line[len(prefix):].strip()
            if not action or action.endswith(("：", ":")):
                return None
            choices.append(action)
        return (number, choices[number - 1]) if number <= len(choices) else None

    @property
    def solution_to_recheck(self) -> int | None:
        """复核只适用于误重开的选项。后续真实澄清仍沿用正常对话。"""
        if self.task_state != TaskState.WAITING_INPUT or self.status != IncidentStatus.NEEDS_INPUT:
            return None
        latest_user = next((m for m in reversed(self.messages) if m.role == MessageRole.USER), None)
        if not latest_user or latest_user.content.strip() != self.cycle_objective:
            return None
        choice = self.previous_solution_choice
        return choice[0] if choice else None

    @model_validator(mode="before")
    @classmethod
    def infer_lifecycle_for_legacy_sessions(cls, data: Any) -> Any:
        """Load pre-runtime incident JSON without mutating the source file."""

        if not isinstance(data, dict):
            return data
        restored = {**data}
        if "task_state" not in restored:
            status = str(restored.get("status") or "")
            restored["task_state"] = {
                IncidentStatus.NEEDS_INPUT.value: TaskState.WAITING_INPUT,
                IncidentStatus.QUERY_REQUIRED.value: TaskState.QUERYING_DATA,
                IncidentStatus.COMPLETED.value: TaskState.COMPLETED,
                IncidentStatus.FAILED.value: TaskState.FAILED,
            }.get(status, TaskState.CREATED)
        last_decision = restored.get("last_decision")
        located_page = restored.get("located_page")
        if isinstance(located_page, dict) and "matched_evidence" not in located_page:
            restored["located_page"] = {
                **located_page,
                "matched_evidence": [
                    str(located_page.get("explanation") or "Legacy verified page evidence.")
                ],
            }
        if (
            isinstance(last_decision, dict)
            and str(last_decision.get("status") or "") == IncidentStatus.QUERY_REQUIRED.value
            and "query_stage" not in last_decision
        ):
            restored["last_decision"] = {
                **last_decision,
                "query_stage": (
                    IncidentQueryStage.BUSINESS_DATA.value
                    if last_decision.get("page")
                    else IncidentQueryStage.PAGE_LOOKUP.value
                ),
            }
            last_decision = restored["last_decision"]
        if isinstance(last_decision, dict):
            legacy_page = last_decision.get("page")
            if isinstance(legacy_page, dict) and "matched_evidence" not in legacy_page:
                restored["last_decision"] = {
                    **last_decision,
                    "page": {
                        **legacy_page,
                        "matched_evidence": [
                            str(
                                legacy_page.get("explanation")
                                or "Legacy verified page evidence."
                            )
                        ],
                    },
                }
        restored.setdefault("version", 0)
        restored.setdefault("revision", 0)
        restored.setdefault("events", [])
        restored.setdefault("runs", [])
        restored.setdefault("command_receipts", [])
        return restored

    @model_validator(mode="after")
    def validate_cycle_observation_offset(self) -> IncidentSession:
        if self.cycle_query_observation_start > len(self.query_observations):
            raise ValueError("cycle query observation offset exceeds stored observations")
        if self.cycle_hermes_observation_start > len(self.hermes_skill_observations):
            raise ValueError("cycle Hermes observation offset exceeds stored observations")
        return self
