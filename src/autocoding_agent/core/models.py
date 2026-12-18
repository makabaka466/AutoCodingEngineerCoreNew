"""旧调用方的模型导入入口。"""

# ruff: noqa: F401 -- 保留历史路径可显式导入的数据类型。
from autocoding_agent.model.approval.proposal import (
    ApprovalRequest,
    ApprovalScope,
    ChangeProposal,
    ProposedChange,
)
from autocoding_agent.model.approval.snapshot import (
    ApprovalSnapshot,
    ImplementationReport,
    RequirementOutcome,
)
from autocoding_agent.model.audit.artifact import ArtifactRecord
from autocoding_agent.model.audit.decision import DecisionRecord, RiskLevel
from autocoding_agent.model.common import NonEmptyText, utc_now
from autocoding_agent.model.conversation.message import (
    AttachmentKind,
    ChatMessage,
    MessageAttachment,
    MessageRole,
)
from autocoding_agent.model.database.datasource import TaskDataSources
from autocoding_agent.model.database.query import DataQuery, QueryObservation
from autocoding_agent.model.database.repair import DataRepairPlan
from autocoding_agent.model.development.decision import (
    AgentDecision,
    AgentStatus,
    CapabilityDraft,
    Evidence,
    ImplementationReview,
    RequirementReview,
)
from autocoding_agent.model.development.outcome import AgentOutcome
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.model.investigation.assessment import (
    CallSummary,
    RequirementItem,
    TaskAnalysis,
    WorkflowAssessment,
)
from autocoding_agent.model.investigation.entry import InvestigationEntry
from autocoding_agent.model.knowledge.hermes import HermesSkillObservation, HermesSkillRequest
from autocoding_agent.model.runtime.activity import RuntimeRunRecord
from autocoding_agent.model.runtime.result import RuntimeResult
from autocoding_agent.model.runtime.turn import AgentMode, AgentUsage, RuntimeTurn
from autocoding_agent.model.task.event import AgentEvent, EventType
from autocoding_agent.model.task.state import CommandReceipt, TaskState
