"""两条流程共用的调查结论、证据和任务理解。"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from autocoding_agent.model.task.progress import ProgressPhase


class ResultKind(StrEnum):
    """轮次结束的交付含义，与任务生命周期分开。"""

    UNSPECIFIED = "unspecified"
    ANALYSIS = "analysis"
    PAGE_LOCATED = "page_located"
    HYPOTHESIS = "hypothesis"
    CAUSE_CONFIRMED = "cause_confirmed"
    MODIFIED_UNVERIFIED = "modified_unverified"
    VERIFIED = "verified"
    PARTIAL = "partial"


RESULT_LABELS = {
    ResultKind.UNSPECIFIED: "本轮结束，结果等级未声明",
    ResultKind.ANALYSIS: "只读分析完成",
    ResultKind.PAGE_LOCATED: "页面定位完成",
    ResultKind.HYPOTHESIS: "候选原因，尚待验证",
    ResultKind.CAUSE_CONFIRMED: "原因已确认",
    ResultKind.MODIFIED_UNVERIFIED: "修改完成，尚未验证",
    ResultKind.VERIFIED: "修改验证完成",
    ResultKind.PARTIAL: "调查暂止，证据尚不充分",
}


class WorkflowEvidence(BaseModel):
    """引用实际操作记录；verified 仅表示来源已核对，不表示因果已证明。"""

    kind: Literal["code", "query", "validation"] = Field(
        description="证据来源：已读源码、已执行查询或验证命令。"
    )
    reference: str = Field(min_length=1, description="源码相对路径、查询名称或工具调用 ID。")
    project_id: str | None = Field(
        default=None, description="源码或查询归属的项目；单项目任务可为空。"
    )
    event_id: str | None = Field(default=None, description="宿主绑定的实际操作事件 ID。")
    verified: bool = Field(default=False, description="宿主是否找到本轮成功操作记录。")

    @property
    def source_path(self) -> str:
        """提取源码引用的文件部分。行号用于定位，Read 记录只为文件来源背书。"""
        return re.sub(r":[1-9][0-9]*(?:-[1-9][0-9]*)?\Z", "", self.reference)


AnalysisText = Annotated[str, Field(max_length=240)]


class RequirementItem(BaseModel):
    """拆分后的单个需求项；用于让用户一次确认完整理解。"""

    requirement: AnalysisText = Field(description="该需求项要实现的行为或结果，简短一段。")
    scope: list[AnalysisText] = Field(
        default_factory=list, max_length=5,
        description="涉及的页面、接口、文件或项目。",
    )
    acceptance: list[AnalysisText] = Field(
        default_factory=list, max_length=5,
        description="该需求项可观察的验收条件。",
    )
    open_questions: list[AnalysisText] = Field(
        default_factory=list, max_length=3,
        description="该需求项仍需用户确认的业务点；已明确则留空。",
    )


class CallSummary(BaseModel):
    """一次模型调用可公开核对的工作摘要。"""
    checked: str = Field(min_length=1, max_length=240, description="本次检查对象或沿用证据。")
    finding: str = Field(min_length=1, max_length=240, description="本次发现或证据缺口。")
    next_step: str = Field(min_length=1, max_length=240, description="下一步操作或结束原因。")


class TaskObservation(BaseModel):
    """模型标注的信息来源；来源标签不等于宿主已核验证据。"""

    source: Literal["user", "image", "code", "data", "inference"] = Field(
        description="用户描述、图片可见内容、源码、数据或推测；不得相互冒充。"
    )
    summary: AnalysisText = Field(description="与当前目标有关的公开事实摘要，不含原始数据或秘密。")
    reference: AnalysisText = Field(default="", description="图片、文件或查询引用；未知时留空。")


class InvestigationItem(BaseModel):
    """围绕问题组织调查，不作为独立调度器或审批凭据。"""

    question: AnalysisText = Field(description="此次调查要回答的具体问题。")
    scope: AnalysisText = Field(description="拟检查的入口、事件、文件或数据源，避免全仓探索。")
    done_when: AnalysisText = Field(description="何种证据足以停止此项调查。")
    status: Literal["pending", "active", "done", "blocked"] = Field(
        default="pending", description="模型报告的调查进度，不代表宿主认可结论。"
    )


class TaskAnalysis(BaseModel):
    """当前工作周期的有界任务理解；旧会话可缺省，停止后随任务快照保留。"""

    goal: AnalysisText = Field(description="用户本次要解决的问题或开发目标。")
    expected: AnalysisText = Field(default="", description="期望行为；未明确时不自行虚构业务规则。")
    requirements: list[RequirementItem] = Field(
        default_factory=list, max_length=6,
        description="拆分后的编号需求项；多页面、跨项目或多步骤任务逐项列出行为、目标和验收。",
    )
    requires_confirmation: bool = Field(
        default=False,
        description=(
            "只有实质歧义需要用户确认整体需求理解时设为 true。"
            "明确的多项、跨页面或跨项目需求可直接提交方案审批。"
        ),
    )
    scope: list[AnalysisText] = Field(default_factory=list, max_length=5,
                                    description="涉及的入口、事件和字段范围。")
    constraints: list[AnalysisText] = Field(default_factory=list, max_length=5,
                                          description="约束及明确不修改的范围。")
    acceptance: list[AnalysisText] = Field(default_factory=list, max_length=5,
                                         description="可观察的验收条件，不等于已完成验证。")
    observations: list[TaskObservation] = Field(default_factory=list, max_length=6,
                                               description="带来源的现状摘要；冲突需保留并核实。")
    investigation: list[InvestigationItem] = Field(default_factory=list, max_length=5,
                                                  description="围绕关键问题的短调查计划。")

    def display_text(self, *, compact: bool = False) -> str:
        """桌面、Web 和任务详情使用同一份公开摘要。"""
        lines = ["任务理解：" + self.goal]
        if compact:
            lines = ["任务理解：" + self.goal[:60] + ("…" if len(self.goal) > 60 else "")]
            current = next((item for status in ("active", "blocked", "pending")
                            for item in self.investigation if item.status == status), None)
            if current:
                lines.append("当前调查：" + current.question[:60]
                             + ("…" if len(current.question) > 60 else ""))
            return "\n".join(lines)
        if self.expected:
            lines.append("期望行为：" + self.expected)
        if self.requirements:
            lines.append("需求拆分：")
            for index, item in enumerate(self.requirements, 1):
                lines.append(f"{index}. {item.requirement}")
                if item.scope:
                    lines.append("   涉及：" + "；".join(item.scope))
                if item.acceptance:
                    lines.append("   验收：" + "；".join(item.acceptance))
                if item.open_questions:
                    lines.append("   待确认：" + "；".join(item.open_questions))
        for label, values in (("范围", self.scope), ("约束/排除", self.constraints),
                              ("验收条件", self.acceptance)):
            if values:
                lines.append(label + "：" + "；".join(values))
        sources = {"user": "用户描述", "image": "图片观察", "code": "代码线索",
                   "data": "数据线索", "inference": "待证实推测"}
        for item in self.observations:
            lines.append(f"{sources[item.source]}：{item.summary}"
                         + (f"（{item.reference}）" if item.reference else ""))
        statuses = {"pending": "待调查", "active": "调查中", "done": "已调查", "blocked": "受阻"}
        for item in self.investigation:
            lines.append(f"[{statuses[item.status]}] {item.question}\n"
                         f"  范围：{item.scope}；收束条件：{item.done_when}")
        return "\n".join(lines)


class WorkflowAssessment(BaseModel):
    """当前阶段、推进理由及证据缺口；只返回简短结论，不返回思维链。"""

    phase: ProgressPhase = Field(description="当前业务阶段；执行工具时由实际工具事件更新 UI。")
    analysis: TaskAnalysis | None = Field(
        default=None, description="任务理解或范围变化时返回完整简短快照；无变化可省略。"
    )
    confirmed: list[str] = Field(
        default_factory=list,
        max_length=6,
        description="模型已确认的关键事实摘要，不得包含原始业务数据。",
    )
    reason: str = Field(min_length=1, description="为何继续、回退、提问或结束的简短可核对依据。")
    missing: list[str] = Field(
        default_factory=list,
        max_length=6,
        description="尚缺的关键证据或验证条件；为空不代表宿主认可因果。",
    )
    user_questions: list[AnalysisText] = Field(
        default_factory=list, max_length=3,
        description="尚未澄清且影响方案的业务问题，写明影响和具体选项；不含工具故障或实施后验证。",
    )
    causal_chain: list[AnalysisText] = Field(
        default_factory=list, max_length=5,
        description="公开因果链：触发条件、执行分支、失败点和现象；依据引用在evidence，不是私有推理。",
    )
    verification_pending: list[AnalysisText] = Field(
        default_factory=list, max_length=5,
        description="实施后仍需完成的验证，不作为需求澄清问题；不代表已经验证。",
    )
    evidence: list[WorkflowEvidence] = Field(
        default_factory=list, max_length=12, description="关键结论引用的本轮源码、查询或验证记录。"
    )
    result: ResultKind = Field(
        default=ResultKind.UNSPECIFIED, description="本轮交付等级；completed 不自动表示问题已解决。"
    )
