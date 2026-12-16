# AutoCoding Engineer 接口与数据契约

本文记录当前 `0.17.0` 已实现的软件开发、异常诊断、Python、CLI、桌面客户端、Streamlit、
Runtime、持久化和状态契约。
设计动机和运行流程见[架构说明](ARCHITECTURE.md)。
新增独立 HTTP 路由、队列状态和 PowerShell 示例见[HTTP API](API.md)。

0.14.0 新增项目维护接口；既有应用 start/send/approve 等调用契约不变。

- `WorkspaceConfigService.list_projects()`：返回项目列表，确保两类知识文件存在。
- `WorkspaceConfigService.save_project(name, workspace, git_remote=None, git_branch=None, *, project_id=None)`：新增或更新项目；更新保留 ID。
- `WorkspaceProject`：继承路径/Git 配置，增加 id、name、previous_paths、migrated。
- `MarkdownKnowledgeService.ensure_project(project_id, *, legacy_name=None)`：幂等创建三份知识文档；只在迁移匹配明确时复制旧内容。
- `save_branch` 现在允许空内容；UI 取消手动新增分支，项目选项来自统一目录。

桌面新会话的 `project` 传稳定 ID，历史任务字段不批量改写。Git 按当前工作目录匹配项目。
项目改名/改目录保留历史归属，已有任务仍在原目录执行。HTTP 项目白名单仍由独立配置管理。

桌面对话页的“展开全文”“收起详情”“复制全文”作用于单条消息；顶部“展开全部”、
“收起长文”和“最新回应”作用于当前对话展示。复制全文保留原始 Markdown 与完整内容。
开发依据与查询详情默认折叠；异常页既有“查看诊断详情”会展开关联详情。
审批区使用清楚的标题样式并保持完整内容，所有审批和执行入口仍走原应用门面。

HTTP 入口 `autocoding-api` 与执行入口 `autocoding-api-worker` 属于独立的
`autocoding_api` 包。前者支持 `POST /v1/tasks`、`POST /v1/tasks/{id}/messages`、
`POST /v1/tasks/{id}/resume`、`GET /v1/tasks/{id}`、`GET /v1/jobs/{id}`、
`GET /v1/projects`、`GET /healthz` 和 `GET /readyz`。业务请求由 Bearer Token 认证；
POST 必带 Idempotency-Key。任务结果的 `version` 用于消息的并发校验；操作的状态与领域
`TaskState` 不混用。请求体禁止传服务器路径，开发/异常原有应用门面只有新增的可选
`session_id` 参数用于队列预分配会话 ID。
0.11.0 另提供 `POST /v1/tasks/{id}/remediation`、`POST /v1/tasks/{id}/approve`、
`POST /v1/tasks/{id}/reject` 与 `GET /v1/tasks/{id}/events`。审批请求包含
`expected_version`、`approval_id`、`scope`；拒绝还可带 `reason`。事件返回单调游标，
只包含 API 投影的操作状态与安全进度。`start_incident_remediation` 仅增加可选预分配
`session_id`；领域规则与审批边界未改变。

0.12.0 的项目配置增加 `git_remote` 与 `git_branch`。两者同时配置时，新开发或异常任务
运行前先安全同步。开发应用增加 `sync_git(workspace)`、`git_preview(session_id)`、
`git_publish(session_id, summary, fingerprint)`；异常应用提供 `sync_git(workspace)`。
CLI 提供 `git-sync`、`git-preview`、`git-publish`；桌面端项目设置和对话页有对应操作。
HTTP 提供 `POST /v1/tasks/{id}/git-sync`、`GET /v1/tasks/{id}/git-preview` 和
`POST /v1/tasks/{id}/git-publish`，使用现有 Token、版本与幂等键约束。推送只接受已完成的
开发任务，预览指纹绑定文件内容和目标，任何变化都必须重新审阅。

## 1. 公共 Python API

包根 `autocoding_agent` 公开以下名称：

```python
from autocoding_agent import (
    AgentApplication,
    AgentOutcome,
    AgentStatus,
    build_application,
)
```

### 1.1 `build_application`

```python
def build_application(
    settings: Settings | None = None,
    runtime: AgentRuntime | None = None,
    database: DatabaseReader | None = None,
    database_reference: str | None = None,
    knowledge_retriever: KnowledgeRetriever | None = None,
) -> AgentApplication
```

- 未传 `settings` 时使用进程缓存的 `get_settings()`。
- 未传 `runtime` 时创建 `ClaudeCodeRuntime`。
- 创建数据目录，并使用 SQLite Task/Event Store、文件型 Artifact/能力存储与 Git workspace observer。
- 启动时运行 RecoveryManager，结果通过 `AgentApplication.recovery_scan` 暴露。
- 配置本地滚动日志，并通过 `AgentApplication.log_path` 暴露日志文件路径。
- `runtime` 参数可用于测试或替换模型执行适配器。
- `database` 与无凭据 `database_reference` 可把同一只读数据源注入开发流程；模型仅能在
  `inspect` 返回查询计划，不能直接获得数据库工具。
- `knowledge_retriever` 可替换 RAG 检索实现；未传时使用当前明确标识的本地伪实现。

### 1.2 `AgentApplication`

`AgentApplication` 是 CLI、UI 和其他调用方应使用的稳定门面。

| 方法 | 输入 | 行为和返回 |
| --- | --- | --- |
| `start_incident_remediation(incident)` | `IncidentSession` | 用户手动交接已完成诊断，从只读开始准备修复；同一轮返回已有任务 |
| `start(workspace, message, project=None)` | `str | Path`, `str`, `str | None` | 新建任务，保存所选知识项目并执行首个只读轮次，返回 `AgentOutcome` |
| `send(session_id, message, command_id=None)` | `str`, `str`, `str | None` | 补充澄清、修订指令，或从 completed 开启同一会话的新工作轮次；可用命令 ID 幂等重试 |
| `approve(session_id, command_id=None)` | `str`, `str | None` | 批准当前请求的精确 scope，并以对应模式继续 |
| `reject(session_id, reason="", command_id=None)` | `str`, `str`, `str | None` | 拒绝当前请求，以只读模式继续并要求替代方案 |
| `resume(session_id, action="read_only_inspect")` | `str`, `RecoveryAction | str` | 从 paused/recovery_required 以显式安全动作恢复 |
| `pause(session_id)` | `str` | 在持久化边界暂停非终态任务 |
| `cancel(session_id)` | `str` | 取消任务且不重放 Runtime |
| `outcome(session_id)` | `str` | 返回最近一次持久化结果 |
| `get_session(session_id)` | `str` | 返回完整 `AgentSession`，包含消息和事件 |
| `list_sessions()` | 无 | 按 `updated_at` 倒序返回所有会话 |
| `events(session_id)` | `str` | 返回持久化事件时间线 |
| `artifacts(session_id)` | `str` | 返回 Artifact 元数据，不直接输出敏感正文 |
| `runs(session_id)` | `str` | 返回 Runtime run 生命周期记录 |
| `explain_change(session_id, path)` | `str`, `str` | 聚合与相对路径相关的 Decision、Artifact 和 Event |

主要前置条件：

- `start` 的工作区必须真实存在且为目录，任务消息不能为空；
- `project` 对应当前流程 `knowledge/` 下的项目 ID 目录（旧会话保留旧分支名）；桌面端要求新任务必须选择；
- `send` 的消息不能为空；`completed` 会开启下一工作轮次，`cancelled` 不能重新打开；
- `approve`、`reject` 只适用于存在 `pending_approval` 的会话；
- session ID 必须是已保存的 UUID。

这些方法当前是同步、阻塞调用。它们可能抛出 `ValueError`、`KeyError`、路径解析异常或存储
异常；模型执行期间的多数 Runtime/契约/策略异常会由 Engine 转换成 `failed` Outcome。

## 2. 核心枚举

### 2.1 `TaskState`

`TaskState` 是开发任务的持久化生命周期，不等同于模型决定或工具权限：

| 值 | 含义 |
| --- | --- |
| `created` | Task snapshot 已创建，尚未启动 Runtime |
| `inspecting` | 正在进行只读理解、调查或方案设计 |
| `waiting_input` | 等待用户补充一个关键信息 |
| `querying_data` | 宿主正在执行模型提出的受限只读查询 |
| `waiting_modify_approval` | 等待用户批准结构化修改方案 |
| `implementing` | 已授权 Edit/Write 的实施轮次 |
| `waiting_verify_approval` | 等待用户批准验证命令 |
| `verifying` | 已授权白名单 Bash 的验证轮次 |
| `replanning` | 验证失败后的有上限重新规划 |
| `paused` | 用户暂停或孤儿只读运行的安全停靠状态 |
| `recovery_required` | 中断后副作用不确定，需要恢复决策 |
| `completed` | 当前工作轮次已完成；新用户消息可转回 inspecting |
| `failed` | 明确失败；兼容路径可允许 send 后重新调查 |
| `cancelled` | 用户取消终态 |

只有 `AgentStateMachine.transition()` 可以修改 `AgentSession.task_state`。每次真实转换会增加
`version` 并追加 `state_transitioned`；重复转换到相同状态是幂等 no-op。持久化 command receipt
保证相同命令 ID 不会重复调用 Runtime。

### 2.2 `AgentStatus`

| 值 | 含义 |
| --- | --- |
| `needs_input` | 信息不足，需要用户再提供一条消息 |
| `query_required` | 开发调查需要主机执行一组受限只读查询；内部循环通常不会直接返回给 UI |
| `approval_required` | 需要用户批准修改或验证范围 |
| `completed` | 当前任务已如实到达终态 |
| `failed` | Runtime、输出契约或策略检查失败 |

`AgentStatus` 是模型本轮结构化决定/公开 Outcome 类型，不是任务生命周期。`completed` 会触发
当前 Session 能力文档的创建或追加；新的 `send` 会增加 cycle 并重新进入只读轮次。`failed`
当前也可以通过 `send` 重新进入只读轮次。

### 2.3 `AgentMode`

| 值 | 用途 |
| --- | --- |
| `inspect` | 澄清、搜索、阅读和诊断 |
| `implement` | 用户批准后编辑或写入工作区文件 |
| `verify` | 用户批准后执行白名单内的验证命令 |

`verify` 的 `allowed_tools` 除固定的 `python/pytest/ruff/npm/dotnet/go/cargo/git` 前缀外，会加入
当前 ACE 进程解析到的真实 `python.exe -m pytest/ruff` 绝对路径前缀，用于兼容 Windows
`D:\python\python.exe` 和由 `pythonw.exe` 启动的桌面客户端；它不等同于开放任意 `Bash`。

`AgentDecision.changed_files` 只表示当前 Runtime 轮产生的文件修改。inspect 没有写工具；模型若因
续聊历史复述此前已批准的修改，宿主把该字段清空并追加 `decision_repaired`，而不是把历史事实
误判为本轮越权写入。真实修改仍由 implement 前后 Git 快照、Patch Artifact 和 Runtime 活动审计。

### 2.4 其他枚举

- `ApprovalScope`：`modify`、`verify`。
- `MessageRole`：`user`、`assistant`、`system`；当前 Engine 追加的是 user/assistant。
- `AgentCommandType`：`create_task`、`submit_user_input`、`grant_approval`、
  `reject_approval`、`resume_task`、`pause_task`、`cancel_task`；
- `FailureClass`：Runtime、Provider、Policy、Validation、副作用不确定和终态失败分类；
- `EventType`：除任务、状态、输入、审批、完成、失败、能力和数据库事件外，还包括
  `runtime_started/activity/completed/failed/interrupted`、`tool_started/finished`、
  `code_modified`、`test_executed`、`verification_failed`、`recovery_required`、
  `decision_recorded/repaired`、`policy_repair_requested`、`artifact_recorded/failed`、
  `task_reopened`。
- `RecoveryAction`：`read_only_inspect`、`replan`、`cancel`。

## 3. 结构化模型契约

所有模型均为 Pydantic `BaseModel`。

### 3.1 消息、证据和审批

```text
ChatMessage
  role: MessageRole
  content: str
  attachments: list[MessageAttachment] = [] (最多 5 项)
  created_at: datetime (UTC 自动生成)
```

```text
MessageAttachment
  id: str (默认 UUID)
  kind: "image"
  path: non-empty str
  name: non-empty str
  media_type: non-empty str
  size_bytes: int (1..10 MiB)
```

附件仅表示主机显式附加到这条消息的本地证据，不从普通消息文本自动识别文件路径。异常 Engine
会在调用 Runtime 前重新解析并核对图片路径、后缀与大小；开发流程当前不接收附件。

```text
Evidence
  path: str | None = None
  summary: str
```

`Evidence.path` 如果存在，必须是工作区相对路径，不能是绝对路径或包含 `..`。当前主机不
校验文件是否存在。

```text
ProposedChange
  path: str | None = None
  area: non-empty str
  current: non-empty str
  proposed: non-empty str

ChangeProposal
  summary: non-empty str
  changes: list[ProposedChange] (至少一项)
  expected_result: non-empty str
  impact: list[non-empty str] = []
  validation: list[non-empty str] = []
  preview_markdown: non-empty str | None = None

ApprovalRequest
  scope: ApprovalScope
  reason: str
  proposed_actions: list[str] = []
  proposal: ChangeProposal | None
```

`proposal` 键在 Runtime JSON Schema 中必须存在。`modify` 必须传完整对象，`verify` 传
`null`。`preview_markdown` 由模型在适合时提供界面线框、API/数据示例、伪代码或行为前后
对比；不适合时保持 `null`，UI 会明确说明无法可靠预览。存储加载器兼容旧 JSON 中完全缺少
`proposal` 键的会话，但旧修改审批不能直接执行。

### 3.2 能力草稿

```text
CapabilityDraft
  title: str
  summary: str
  triggers: list[str] = []
  method: list[str] = []
  validation: list[str] = []
  risks: list[str] = []
```

它由模型在完成决定中提供，是能力 Markdown 的内容来源；缺失时存储器会生成 fallback。

### 3.3 `AgentDecision`

```text
AgentDecision
  status: AgentStatus
  message: str
  reason: str | None = None
  alternatives: list[str] = []
  confidence: float | None = None (0–1)
  risk_level: RiskLevel | None = None
  evidence: list[Evidence] = []
  next_actions: list[str] = []
  approval: ApprovalRequest | None = None
  changed_files: list[str] = []
  test_summary: str | None = None
  capability: CapabilityDraft | None = None
  queries: list[DataQuery] = []
```

这是 Claude Code 可以返回的唯一业务决定格式，也是传给 `--json-schema` 的 Schema 来源。

契约约束：

- `status=approval_required` 时必须存在 `approval`；
- 其他状态不允许携带 `approval`；
- `modify` 审批必须包含 `ChangeProposal`，否则 Engine 把该轮标记为失败；
- `inspect` 模式不允许非空 `changed_files`；
- `query_required` 必须包含 1–5 条查询，其他状态不得携带查询；查询只允许出现在 `inspect`；
- 所有 `changed_files`、非空 evidence path 和 proposal path 必须是安全的相对路径。

`message` 是用户可见的 Markdown 文本。`next_actions`、`evidence`、`changed_files` 和
`reason/alternatives/confidence/risk_level` 用于生成 DecisionRecord；`test_summary` 只是模型
声明，默认不具备 host_verified 资格。桌面客户端会额外展示 evidence、changed files、测试摘要和
能力文档路径。桌面与 Web UI 都会完整展示结构化修改方案和预览，CLI 输出其关键字段。

### 3.4 使用量与事件

```text
AgentUsage
  input_tokens: int = 0
  output_tokens: int = 0
  cache_read_tokens: int = 0
  cost_usd: float | None = None
  duration_ms: int | None = None
  turns: int | None = None
```

```text
AgentEvent
  id: str (UUID 自动生成)
  sequence: int | None（Event Store 分配）
  schema_version: int = 1
  type: EventType
  message: str
  reason: str | None
  alternatives: list[str] = []
  confidence: float | None
  risk_level: RiskLevel | None
  actor: str = "host"
  correlation_id: str | None
  causation_id: str | None
  command_id: str | None
  data: dict[str, Any] = {}
  created_at: datetime (UTC 自动生成)
```

事件同时保存在 Task snapshot 和独立 Event 表；SQLiteTaskStore 为每个 task 分配连续 sequence，
Event ID 全局唯一，已追加事件不能被修改。一次新建并成功执行的 Runtime 轮次通常产生：

```text
task_created
state_transitioned (created -> inspecting)
turn_started
runtime_started
runtime_activity / tool_started / tool_finished (0..n)
runtime_completed | runtime_failed | runtime_interrupted
decision_recorded
artifact_recorded (0..n)
state_transitioned (inspecting -> waiting/completed/failed/recovery_required)
input_required | approval_required | task_completed | task_failed
[capability_saved | capability_failed，仅 completed]
```

Runtime 或策略异常会留下 run 终态；实施/验证副作用不确定时使用 `recovery_required`，不会把
缺少最终 result 误写成普通 `task_failed` 后自动重试。

`AgentCommand` 由 AgentEngine 的 start/send/approve/reject/resume/pause/cancel 入口创建：

```text
AgentCommand
  id: str
  task_id: str
  type: AgentCommandType
  expected_version: int
  actor: str = "user"
  payload: dict = {}
  created_at: datetime
```

命令 ID 会进入相关事件。task snapshot 使用 revision compare-and-swap 拒绝跨进程旧快照；
`send/approve/reject` 已开放 `command_id`，成功终结后写入不可变 CommandReceipt。同一 ID 重试
返回当前持久化 Outcome，不再次执行 Runtime；若只有起始事件而没有 receipt，则拒绝不安全重放。

### 3.5 `AgentSession`

```text
AgentSession
  id: str (UUID 自动生成)
  workspace: str
  goal: str
  project: str | None = None
  task_state: TaskState = created
  version: int = 0
  revision: int = 0
  runtime_session_id: str | None = None
  status: AgentStatus | None = None
  pending_approval: ApprovalRequest | None = None
  last_decision: AgentDecision | None = None
  last_usage: AgentUsage = empty usage
  capability_document: str | None = None
  database_reference: str | None = None
  query_observations: list[QueryObservation] = []
  query_rounds: int = 0
  replan_rounds: int = 0
  cycle_number: int = 1
  cycle_objective: str | None = None
  cycle_query_observation_start: int = 0
  messages: list[ChatMessage] = []
  events: list[AgentEvent] = []
  decision_records: list[DecisionRecord] = []
  artifacts: list[ArtifactRecord] = []
  runs: list[RuntimeRunRecord] = []
  command_receipts: list[CommandReceipt] = []
  created_at: datetime
  updated_at: datetime
```

`id` 是应用会话 ID；`runtime_session_id` 是 Claude Code 返回、用于下一轮 `--resume` 的 ID。
两者不能假定始终相同。`workspace` 以严格解析后的绝对目录保存。
`version` 只在生命周期转换时增加；`revision` 在每次 Task snapshot 保存时增加。旧 JSON 没有
`task_state/version/revision` 时，会根据已有 status 和 pending approval 推导生命周期，以 0
载入后导入 SQLite；旧文件不会被覆盖。旧会话没有 cycle 字段时默认属于第 1 轮。
`cycle_query_observation_start` 只划分当前轮次的公开结果和能力文档，历史查询审计仍保留在 Session
和 Event 中。

### 3.6 Decision、Artifact 与 Runtime Run

```text
DecisionRecord
  id, task_id, event_id
  decision_type, summary, reason
  evidence: list[EvidenceRef]
  alternatives, confidence, risk_level
  actor, model, runtime_session_id, created_at

ArtifactRecord
  id, task_id, event_id, type
  relative_path, sha256, size_bytes, schema_version
  source, host_verified, sensitive
  related_paths, metadata, created_at

RuntimeRunRecord
  id, task_id, state, mode
  owner_id, owner_pid
  status: started | completed | failed | interrupted
  started_at, heartbeat_at, completed_at, terminal_reason
  runtime_session_id, activity_ids
```

DecisionRecord 表达“为什么这样判断”；Artifact/Runtime/Event 表达宿主观察到的内容。三者都带来源
ID，但只有 `host_verified=true` 的 Artifact 或明确宿主事件可以作为执行事实。

### 3.7 `AgentOutcome`

```text
AgentOutcome
  session_id: str
  workspace: str
  status: AgentStatus
  task_state: TaskState
  cycle_number: int
  message: str
  evidence: list[Evidence] = []
  next_actions: list[str] = []
  approval: ApprovalRequest | None = None
  changed_files: list[str] = []
  test_summary: str | None = None
  capability_document: str | None = None
  query_observations: list[QueryObservation] = []
  usage: AgentUsage
  events: list[AgentEvent] = []
```

这是每次应用操作的公开返回值。`events` 当前包含该会话至今的完整事件列表，而不是仅本轮
增量；`query_observations` 只返回当前 cycle 的查询摘要。`capability_document` 是当前完成轮次
文档在状态目录中的绝对路径，不是目标仓库内路径。

## 4. Runtime 端口与 Claude Code 契约

### 4.1 `AgentRuntime`

```python
class AgentRuntime(Protocol):
    def run(self, turn: RuntimeTurn) -> RuntimeResult: ...
```

自定义 Runtime 必须接收完整 `RuntimeTurn` 并返回经契约表达的 `RuntimeResult`。
开发 Engine 会在适配器提供时优先调用：

```python
def run_observed(
    turn: RuntimeTurn,
    *,
    run_id: str,
    event_sink: Callable[[RuntimeActivity], None],
) -> RuntimeResult: ...

def interrupt(run_id: str) -> bool: ...
```

`event_sink` 在 Runtime 运行中增量持久化脱敏活动；`interrupt` 只控制当前进程生命周期，不表示
已执行工具的副作用被撤销。仅实现 `run()` 的旧适配器仍可使用，但没有细粒度活动事件。

```text
RuntimeTurn
  session_id: str
  runtime_session_id: str | None
  workspace: str
  user_message: str
  history: list[ChatMessage] = []
  mode: AgentMode
  system_prompt: str
  tools: list[str]
  allowed_tools: list[str]
  permission_mode: str = "dontAsk"
  capability_dir: str | None = None
  additional_dirs: list[str] = [] (最多 5 项)
```

```text
RuntimeResult
  decision: AgentDecision
  runtime_session_id: str
  usage: AgentUsage = empty usage
```

Engine 期望 `run()` 完成一轮并阻塞到有结果。自定义 Runtime 应遵守 `tools`、
`allowed_tools` 和 `permission_mode`；Engine 仍会执行模式与路径二次校验。

异常流程使用通用结构化端口：

```python
class StructuredRuntime(Protocol):
    def run_structured(
        self,
        turn: RuntimeTurn,
        response_model: type[StructuredOutputT],
    ) -> StructuredRuntimeResult[StructuredOutputT]: ...
```

`ClaudeCodeRuntime.run()` 是对 `run_structured(turn, AgentDecision)` 的兼容封装；异常引擎传入
`IncidentDecision`，因此两个领域共享 Claude Code 进程协议和错误处理，但不共享业务状态。

### 4.2 Claude Code 命令

默认适配器构造的命令等价于：

```text
claude -p
  --safe-mode
  --no-chrome
  --strict-mcp-config
  --mcp-config '{"mcpServers":{}}'
  --setting-sources ''
  --output-format stream-json
  --input-format text
  --include-hook-events
  --model <configured-model>
  --permission-mode <permission-mode>
  --tools <comma-separated-tools>
  --allowedTools <one or more allowed tool patterns>
  --append-system-prompt-file <per-turn UTF-8 temporary file>
  --json-schema <AgentDecision JSON Schema>
  [--add-dir <workspace capability directory，仅 inspect>]
  [--add-dir <validated incident attachment directory> ...]
  [--max-budget-usd <amount>]
  (--session-id <application session id> | --resume <runtime session id>)
```

`RuntimeTurn.user_message` 不进入命令数组，而是通过 stdin 发送。临时文件包含本轮完整系统提示词，
只在子进程存活期间存在，正常完成、失败或超时后都会清理。子进程工作目录固定为
`RuntimeTurn.workspace`。开发可观测路径要求 stdout 是逐行 stream-json，
最终 `result` 行包含以下 JSON envelope；通用 `run_structured()` 兼容路径仍可直接读取最终 JSON：

Windows 运行时还会传入隐藏 `STARTUPINFO` 和 `CREATE_NO_WINDOW`，避免每轮 Claude Code 调用
弹出控制台。真实进程启动前会恢复失效的旧命令配置，并分别预检 `command[0]` 与
`RuntimeTurn.workspace`；最终采用的命令和工作区进入日志，完整 prompt 仍不会记录。注入测试
Runner/Popen 时跳过本机路径恢复，保留可替换 Runtime 的确定性测试边界。每次调用还会记录
`command_chars`、系统提示词/用户消息/JSON Schema 的字符数，并在 Windows `CreateProcess` 前
拒绝仍达到 32,767 字符的剩余参数；日志不包含这些输入的正文。

`--safe-mode` 与显式 `--tools/--allowedTools` 组合使用：前者阻止项目或用户自定义项改变本轮
行为，后者只开放当前状态允许的原生工具。可观测 Runtime 还会检查每个流式 `Glob/Grep`
调用。每次 Runtime 运行的 Glob/Grep 组合预算为 50 次，Read 不计数，第 51 次搜索触发预算暂停。
Glob 不接受通配整个仓库的 `**/*`。Grep 须提供可区分的搜索词及 `head_limit=1..250`。
显式搜索路径必须位于 workspace、能力目录或附件目录。
违反策略会产生 `RuntimeEventKind.POLICY_BLOCKED`，审计中只保存工具名、脱敏后的范围信息和阻断
原因，不保存源码正文。`RuntimePolicyBlockedError` 还携带 policy、operation、脱敏 reason 和是否
允许纠正；inspect Engine 对可纠正错误最多自动重试一次，并产生 `policy_repair_requested`。修正
轮次仍复用同一 Runtime Session；不可纠正错误和第二次违规保持终止行为。implement/verify 不自动
重试，因为中断时可能存在副作用不确定性。

异常 `RuntimeTurn` 的工具列表按页面定位证据动态生成：当前 cycle 尚无成功且非空的
`page_lookup` observation 时为 `Read`；有候选后为 `Read,Glob,Grep`。成功但 0 行的精确页面查询
不会解锁源码搜索，模型应继续有界模糊页面查询。`policy_blocked` 活动会同时保存脱敏后的
`pattern/path/glob/type/output_mode/head_limit`，方便区分工具边界问题和业务调查问题。

```json
{
  "session_id": "runtime-session-id",
  "structured_output": {
    "status": "completed",
    "message": "..."
  },
  "usage": {
    "input_tokens": 0,
    "output_tokens": 0,
    "cache_read_input_tokens": 0
  },
  "total_cost_usd": null,
  "duration_ms": 0,
  "num_turns": 0
}
```

`structured_output` 和非空字符串 `session_id` 是必需项。usage、费用和耗时字段可缺省。

适配器可能产生 `ClaudeCodeError`：可执行文件不存在、轮次超时、非零退出、无效 JSON、
缺少结构化结果、决定 Schema 不合法或缺少可恢复会话 ID。常见凭证形式会在子进程错误
文本中被替换为 `[REDACTED]`。

## 5. 会话存储端口

```python
class SessionStore(Protocol):
    def create(self, session: AgentSession) -> None: ...
    def load(self, session_id: str) -> AgentSession: ...
    def save(self, session: AgentSession) -> None: ...
    def list(self) -> list[AgentSession]: ...
```

默认 `SQLiteTaskStore` 把开发任务保存在：

```text
<data_dir>/runtime/agent-runtime.db
```

- `create` 在 UUID 已存在时抛出 `FileExistsError`；
- `load` 在 UUID 格式非法时抛出 `ValueError`，不存在时抛出 `KeyError`；
- `save` 使用 snapshot revision 做乐观并发检查，旧快照抛出 `ConcurrentSessionUpdate`；
- snapshot 更新和新 Event、Decision、Artifact metadata、Run、CommandReceipt 在同一 SQLite 事务；
- `list_events(task_id)` 按 task sequence 返回不可变事件；
- `list_artifacts(task_id)`、`list_decisions(task_id)`、`list_runs(task_id)` 返回审计元数据；
- `replay_task_state(task_id)` 根据状态事件重建生命周期，链断裂抛出 `EventStoreCorruption`；
- `list` 按更新时间倒序返回 snapshot。

数据库表为 `tasks`、`events`、`decisions`、`artifacts`、`runs`、`commands`。Event/Decision/Artifact/
CommandReceipt 插入后不可修改；Run 只允许从 started 转到一个终态，终态记录不可重写。

`SQLiteTaskStore` 和 `SQLiteIncidentStore` 内部组合 `SQLiteRuntimeDatabase`。这个基础类统一：

| 方法 | 内部契约 |
| --- | --- |
| `connect()` | 打开同一个 `agent-runtime.db`，启用 foreign key、5000ms busy timeout 和 WAL |
| `safe_id(task_id)` | 只接受 UUID，阻止 ID 被当作路径或 SQL 标识符 |
| `read_json_records(...)` | 从受信任布局中的表按 task 和稳定顺序读取 JSON 记录 |
| `append_events(...)` | 分配连续 sequence，并拒绝修改已追加事件 |
| `upsert_runs(...)` | 只允许 started Run 更新 heartbeat 或进入一个不可改写终态 |
| `append_command_receipts(...)` | 保存全局幂等命令结果并拒绝覆盖 |
| `replay_state(...)` | 按转换事件回放状态，断链时报告 `EventStoreCorruption` |

表布局由代码内的 `DEVELOPMENT_LAYOUT` / `INCIDENT_LAYOUT` 提供并校验标识符；调用方不能把用户输入
作为表名传入。领域 Store 仍控制 snapshot、Decision/Artifact、旧 JSON 迁移和事务提交。

Artifact 正文由 `TaskArtifactStore` 保存到 `<data_dir>/tasks/<task-id>/artifacts/`。文件名使用 UUID，
manifest 保存类型、哈希、来源和关联路径；正文经过凭据脱敏、大小限制和原子替换。工作区 observer
采集 Git status、commit 与 staged/unstaged diff，不读取未跟踪文件正文。

旧 `<data_dir>/sessions/*.json` 会在 SQLiteTaskStore 初始化时幂等导入；旧
`<data_dir>/incidents/*.json` 会由 `SQLiteIncidentStore` 幂等导入。两者都会补充可回放的
migration 事件且不覆盖旧文件。`JsonSessionStore`/`JsonIncidentStore` 仅保留用于兼容和测试。
异常表为 `incident_tasks`、`incident_events`、`incident_runs`、`incident_commands`，与开发表位于
同一个 runtime 数据库并使用相同 sequence/revision/终态不可变约束。

## 6. 能力存储接口与文件格式

开发 `CapabilityStore` 与异常 `IncidentCapabilityStore` 当前由各自 Engine 直接调用，没有单独
Protocol。两者根目录分别是
`<data_dir>/workspaces/<workspace-id>/development/` 与 `incident/`。
用户基础知识源文件位于项目根目录的
`knowledge/<development|incident>/<二级路径>/<二级路径名>.md`，每个二级路径唯一对应一份
同名文档。`prepare()` 会把当前流程的项目知识同步至工作区 `pinned/` 只读视图并写入本领域
索引，保证开发与异常内容互不混用。`MarkdownKnowledgeService` 提供二级路径列表、创建、读取
和原子保存。

```python
prepare(workspace: str | Path) -> Path
record(
    session: AgentSession,
    decision: AgentDecision,
    model: str,
) -> CapabilityReceipt
```

```text
CapabilityReceipt
  document_path: str
  index_path: str
  created: bool
```

### 6.1 task JSON

一个 Session 始终使用 `tasks/<session-id>.json`。共享字段和开发专有字段包括：

```text
schema_version
task_id
session_id
cycle_number
cycle_count
last_cycle_number
workspace_id
goal
cycle_objective
outcome
changed_files
test_summary
document
model
completed_at
created_at
updated_at
cycles
```

异常记录使用相同的 `session_id/cycle_number/cycle_objective/document/model/completed_at`，并以
`problem` 代替开发记录的 `goal`；开发记录另外保存 changed files 和 test summary。

`cycles` 是按 `cycle_number` 排序的完成历史；开发条目记录本轮目标、结果、变更文件和测试，
异常条目记录本轮目标、结果、诊断和建议动作。`document` 是相对于当前工作区能力目录的 POSIX
风格路径。主 task JSON 中已存在的 cycle 编号是追加幂等判断依据。

### 6.2 能力 Markdown

文档 frontmatter 包含 `schema_version`、`workflow`、`session_id`、`cycle_count`、
`last_cycle_number`、`model`、`created_at` 和 `updated_at`，正文包含：

- 标题和摘要；
- 适用场景；
- 方法；
- 验证；
- 风险与边界；
- 任务证据；
- 来源目标、结果和变更文件。

文件名始终为 `<session-id>.md`。首次完成写入完整正文；后续 cycle 完成时在同一文件追加
“后续工作轮次”或“后续诊断轮次”章节。同一 cycle 重复记录返回已有内容，不会重复追加。
文件名不使用模型生成的标题，从根本上避免标题里的敏感值通过文件名或索引链接泄漏。

`CAPABILITIES.md` 由 task JSON 重建，每个 Session 只生成一个链接，显示累计完成轮次和最新结果
前 240 个字符。该索引明确提示历史知识可能过期。v0.5.3 的旧逐轮记录在索引层按 Session 去重，
后续写入时可以折叠进主文档，旧源文件不自动删除。

## 7. CLI 接口

安装项目后，入口为：

```powershell
autocoding-agent --help
```

| 命令 | 参数 | 作用 |
| --- | --- | --- |
| `start MESSAGE --workspace PATH` | `MESSAGE` 必填；`-w/--workspace` 必填 | 创建并运行新任务 |
| `send MESSAGE --session-id UUID [--command-id ID]` | message/session 必填 | 幂等继续现有任务 |
| `approve --session-id UUID [--command-id ID]` | session 必填 | 幂等批准待处理权限 |
| `reject --session-id UUID [--reason TEXT] [--command-id ID]` | session 必填 | 拒绝权限并继续 |
| `show --session-id UUID` | `-s/--session-id` 必填 | 显示最后结果 |
| `resume --session-id UUID [--action ACTION]` | action 为 read_only_inspect/replan/cancel | 显式恢复暂停或不确定任务 |
| `pause --session-id UUID` | session 必填 | 在持久化边界暂停 |
| `cancel --session-id UUID` | session 必填 | 取消且不重放 Runtime |
| `events --session-id UUID` | session 必填 | 输出事件时间线 JSON |
| `artifacts --session-id UUID` | session 必填 | 输出 Artifact 元数据 JSON |
| `runs --session-id UUID` | session 必填 | 输出 Runtime run JSON |
| `explain PATH --session-id UUID` | path 为工作区相对路径 | 输出修改原因、产物和事件关联 |
| `sessions` | 无 | 列出最近会话 |

示例：

```powershell
autocoding-agent start "调查上传失败原因" --workspace D:\repo
autocoding-agent send "入口是 src/upload.py" --session-id <uuid>
autocoding-agent approve --session-id <uuid>
autocoding-agent events --session-id <uuid>
autocoding-agent explain src/upload.py --session-id <uuid>
autocoding-agent resume --session-id <uuid> --action read_only_inspect
autocoding-agent reject --session-id <uuid> --reason "先不要修改"
autocoding-agent show --session-id <uuid>
autocoding-agent sessions
```

`start/send/approve/reject/show/resume/pause/cancel` 的标准输出格式为：

```text
session: <uuid>
status: <status>
<model message>
[approval: <scope> — <reason>]
[proposal: <summary>]
[- <path-or-area>: <current> -> <proposed>]
[expected: <expected-result>]
[preview: <preview-markdown>]
[capability: <absolute document path>]
```

`events/artifacts/runs/explain/sessions` 输出 JSON；session 列表每项包含 `session_id`、`status`、
`task_state`、`workspace`、`goal`、
`updated_at`。接口操作抛错时 CLI 向 stderr 输出 `Error: ...` 并以退出码 1 结束。

## 8. 原生桌面客户端

安装项目后，桌面入口为：

```powershell
autocoding-agent-client
```

也可以运行 `python -m autocoding_agent.interfaces.desktop_ui`。根目录 `start.cmd` 默认通过
`pythonw.exe` 启动该入口，因此不会启动本地 HTTP 服务或浏览器。

客户端直接调用 `AgentApplication` 与 `IncidentApplication`，提供：

- 启动前自动检测 Claude Code 和模型配置；未就绪时先显示配置页；
- 顶部胶囊式“开发 / 异常处理”选择器，蓝底表示当前流程；
- 对话输入区的“项目”选择框，列出已维护项目并自动加载对应模式的固定 MD；
- 两套流程各自的当前 session、最近会话、欢迎提示、状态和结果渲染；
- 白银浅色玻璃主题，左侧最近会话、中部对话/上下文，以及宽屏右侧真实任务概览；
- 概览按当前流程 Session 计算今日任务、完成、进行中、完成率和七日趋势，并显示本机模型、
  项目知识及 SQL Server 配置状态；宽度低于 1180 px 时自动隐藏；
- 项目代码根目录从“系统配置”读取，主对话区不重复显示；已有 Session 继续使用创建时的路径；
- 异常模式不显示独立页面栏，欢迎文案和输入占位提示提供页面标题或路径，也可以直接粘贴截图；
  模型先理解对话再分析图片，线索不足或图片与候选页面冲突时请求确认；输入框支持 `Ctrl+V`
  粘贴最多 5 张异常截图、清除待发送图片和纯图片发送；普通文本粘贴及开发模式不受影响；
- SQL Server 不重复占用输入区，统一从“系统配置”管理；
- 统一系统配置和本地滚动日志目录快捷入口；
- 新任务、持久化聊天记录及同一 session 的多轮补充；
- 对话记录整体保持只读但允许鼠标选取；支持 `Ctrl+C` 复制、`Ctrl+A` 全选，以及右键
  `复制所选文本` / `全选对话`，选区不会因打开右键菜单而丢失；选择标签位于消息正文背景之上，
  标题和正文都会显示相同的紫蓝色高亮；
- `approval_required` 的完整修改方案、当前/目标状态、影响、验证计划、预览，以及批准或调整；
- `recovery_required` 的只读检查、重新规划和取消恢复卡，并显示当前 TaskState；
- evidence、changed files、测试摘要和能力文档路径；
- `needs_input`、`approval_required`、`completed`、`failed` 状态提示。
- 已完成会话保持输入框可用，按钮显示“继续对话”；发送后开启下一 cycle。

应用方法是同步接口，因此客户端用一个后台工作线程执行每一轮，并通过 Tk 的事件队列回到
主线程渲染。任务建立后会锁定所选项目，忙碌期间会禁用发送、会话切换和重复审批。Runtime
具备内部进程级 interrupt；界面只在安全持久化边界展示 pause/cancel/recovery 操作，不声称回滚
已经发生的副作用。Windows 下还会使用当前登录
会话内的命名互斥量保持单实例，避免两个桌面窗口并发写同一会话存储。

系统配置是一个窗口、五个页签。模型页字段为 Claude Code 路径、API 地址、模型名称和 API
Key。Claude 路径会通过
`--version` 验证；Key 控件始终为空并以密码形式输入，`has_api_key=true` 时留空保存表示保留
原密钥。保存成功后当前进程立即生效，并重建两套 Runtime，但不删除已有会话。

Embedding 页字段为 API 地址、模型名称、输出维度和 API Key，默认分别为
`https://api.voyageai.com/v1/embeddings`、`voyage-code-4` 和 1024。API Key 不回填，留空保存
表示保留系统凭据；“测试连接”在后台发送一条 query embedding 并校验返回维度。保存后的配置
用于知识库管理和两套流程的新任务，活动任务保持原 Retriever。端点、模型或维度变化会产生新的
索引 ID，不自动复用或删除旧索引。

SQL Server 页包含服务器、端口、数据库、已安装 ODBC 驱动、Windows/SQL Server 认证、
用户名、密码、加密和信任证书选项，并提供后台“测试连接”。非密钥字段保存在
`<data_dir>/database/sqlserver.json`；密码通过 Windows Credential Manager 保存，不进入 JSON、
日志、模型提示词或会话。两套流程共享连接；连接可随时更换，已有开发或异常会话保持原连接，
新配置从对应流程的下一项任务开始。

“项目维护”页新增/编辑项目名称、代码目录及 Git 目标，原子保存到
`<data_dir>/workspace/projects.json`；旧单项目配置会迁移且保留原文件。
当前和旧目录不得重复绑定其他项目；修改目录不改变已有会话执行路径。

“MD 能力配置”按“入口定位/开发/异常处理 → 项目”导航，项目列表与维护页同步。
每个项目自动创建三份固定文档，允许保存为空，不再手动新增分支。未保存内容在切换选择或
关闭窗口前会提示。只读路径框显示真实文档位置，项目改名不会移动文件。

## 9. Streamlit Web UI

UI 是 `AgentApplication` 的薄适配层，控制台入口为：

```powershell
autocoding-agent-ui
```

如果未安装 `ui` 可选依赖，需要先安装 Streamlit。当前页面提供：

- 目标项目路径输入；
- 新建任务；
- 基于持久化 session messages 的聊天记录；
- 审批操作、拟执行动作展示和可选拒绝原因；
- 完成状态和能力文档路径提示。

首次消息调用 `start`，已有会话中的消息调用 `send`。完成后页面继续接收追问或补充要求，
也允许用户点击“新建任务”另开会话。UI 当前没有独立展示完整 evidence、usage、event timeline，也没有
流式 token 或后台任务接口。

`start.cmd -Web` 或 `start.ps1 -Web` 才会启动该页面；`-Port` 与 `-NoBrowser` 仅作用于
Web 模式。

## 10. 环境配置

`Settings` 使用 `.env` 和环境变量，前缀为 `AUTO_CODING_`。
桌面入口默认通过 `ClaudeModelSetupService` 管理 Claude 路径和模型服务变量；`.env` 主要用于
无界面部署和高级覆盖。

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AUTO_CODING_CLAUDE_COMMAND` | 自动发现，最终回退 `claude` | Claude Code 可执行命令或真实 exe 路径；Windows 启动脚本用最新用户值刷新进程，Runtime 会跳过失效路径并忽略不能由 `subprocess` 直接执行的 cmd/ps1 shim |
| `AUTO_CODING_CLAUDE_MODEL` | `deepseek-v4-pro` | 传给 Claude Code 的模型名 |
| `AUTO_CODING_CLAUDE_TIMEOUT_SECONDS` | `600` | 单轮超时，最小 10 秒 |
| `AUTO_CODING_MAX_BUDGET_USD` | `None` | 可选单轮 Claude Code 预算参数，必须大于 0 |
| `AUTO_CODING_AGENT_MAX_MODEL_CALLS_PER_RUN` | `60` | 单次 Runtime 调用的模型调用上限；范围 10–500 |
| `AUTO_CODING_AGENT_MODEL_CALL_EXTENSIONS` | `2` | 异常只读调查达到模型调用上限后，按证据进展自动延长的次数，范围 0–5 |
| `AUTO_CODING_AGENT_SEARCH_BUDGET` | `50` | 单轮源码搜索基础额度，范围 10–200 |
| `AUTO_CODING_AGENT_SEARCH_HARD_LIMIT` | `100` | 自动延长后的搜索硬上限，范围 10–500 |
| `AUTO_CODING_AGENT_SEARCH_EXTENSION` | `25` | 有新搜索方向时每次延长的额度，范围 5–100 |
| `AUTO_CODING_INCIDENT_MAX_LIVE_DB_QUERIES` | `20` | 每次异常调查通过 `ace-db` 执行的只读查询总数，范围 1–100 |
| `AUTO_CODING_DATA_DIR` | `~/.autocoding-agent` | 会话与能力数据根目录 |
| `AUTO_CODING_INCIDENT_SQLITE_PATH` | `None` | 可选的异常诊断 SQLite 文件路径；连接始终以只读模式打开 |
| `AUTO_CODING_DATABASE_MAX_ROWS` | `100` | 两套流程每条查询的主机返回行数上限，范围 1–1000；模型契约最多请求 100 行 |
| `AUTO_CODING_DATABASE_QUERY_TIMEOUT_SECONDS` | `60` | SQL Server/SQLite 单条查询超时，范围 1–60 秒 |
| `AUTO_CODING_DATABASE_MAX_QUERY_ROUNDS` | `2` | 每个开发 cycle 最多自动查询轮次，范围 1–5 |
| `AUTO_CODING_INCIDENT_MAX_PAGE_QUERY_ROUNDS` | `2` | 每个异常 cycle 最多成功页面定位查询轮次，范围 1–5 |
| `AUTO_CODING_INCIDENT_MAX_BUSINESS_QUERY_ROUNDS` | `2` | 每个异常 cycle 最多成功业务数据查询轮次，范围 1–5 |
| `AUTO_CODING_INCIDENT_MAX_QUERY_REPAIR_ROUNDS` | `1` | 每个异常 cycle 最多 SQL 纠错轮次，范围 0–3 |
| `AUTO_CODING_AGENT_MAX_REPLAN_ROUNDS` | `2` | 验证失败后的最大重规划轮数，范围 1–10 |
| `AUTO_CODING_RUNTIME_LEASE_SECONDS` | `30` | 启动恢复扫描使用的本地运行租约秒数，范围 5–3600 |
| `AUTO_CODING_HERMES_SKILLS_ENABLED` | `true` | 是否自动发现并启用可选 Hermes Skill 服务 |
| `AUTO_CODING_HERMES_COMMAND` | 自动发现 | Hermes CLI 可执行路径；依次检查显式配置、PATH 与 `HERMES_HOME/bin` |
| `AUTO_CODING_HERMES_HOME` | `HERMES_HOME` 或 `~/.hermes` | Hermes 数据和 Skill 根目录 |
| `AUTO_CODING_HERMES_USE_ACE_PROVIDER` | `true` | 是否沿用 ACE 的 DeepSeek 地址/API Key；关闭后使用 Hermes 自有 provider 配置 |
| `AUTO_CODING_HERMES_MODEL` | `deepseek-v4-flash` | 启用 ACE provider 桥接时传给 Hermes 的独立模型名 |
| `AUTO_CODING_HERMES_SKILL_ALLOWED_CATEGORIES` | `software-development,github,research` | 允许暴露给模型的 Skill 分类，逗号分隔 |
| `AUTO_CODING_HERMES_SKILL_TIMEOUT_SECONDS` | `120` | 单次咨询超时，范围 10–600 秒 |
| `AUTO_CODING_HERMES_SKILL_MAX_OUTPUT_CHARS` | `12000` | 脱敏后回灌文本上限，范围 1000–16000 字符 |
| `AUTO_CODING_HERMES_SKILL_MAX_TURNS` | `4` | Hermes 单次咨询最多工具循环，范围 1–12 |
| `AUTO_CODING_HERMES_SKILL_MAX_ROUNDS` | `1` | 单个用户命令最多咨询次数，当前范围 1–2 |

`ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN` 等模型服务环境变量不由 `Settings` 解析，
但会由 Claude Code 子进程继承。桌面配置页把它们保存为 Windows 当前用户环境变量；API Key
不会进入 `ModelSetupState`，也不会回填到界面。Hermes 桥接只在调用时从同一用户配置读取地址和
密钥，将密钥映射到子进程专用 `DEEPSEEK_API_KEY`，不进行第二次持久化。不要把真实密钥提交到
项目 `.env` 或能力文档。

## 11. 异常诊断接口

### 11.1 `IncidentApplication`

```python
from autocoding_agent.incident.application import build_incident_application
from autocoding_agent.sqlserver_service import SQLServerConnectionService

connections = SQLServerConnectionService()
reader = connections.reader()
incidents = build_incident_application(
    database=reader,
    database_reference=reader.reference if reader else None,
)
outcome = incidents.start(
    workspace=r"D:\repo",
    problem="订单 42 一直停留在处理中",
    page_hint="订单详情",
    project="生物",
    source="manual",
    external_reference=None,
    attachments=[],
)
```

| 方法 | 行为 |
| --- | --- |
| `start(workspace, problem, page_hint=None, *, project=None, source="manual", external_reference=None, attachments=None)` | 创建异常会话，保存所选知识项目和显式图片附件，定位页面并在必要时查询数据库 |
| `send(session_id, message, command_id=None, attachments=None)` | 回答澄清、补充文字/图片上下文，或从 completed 开启下一诊断 cycle；command ID 可幂等重试 |
| `resume(session_id, action="read_only_inspect")` | 从 paused/recovery_required 明确继续或重新调查 |
| `cancel(session_id)` | 取消非终态异常诊断，不运行模型或写数据库 |
| `outcome(session_id)` | 返回最新 `IncidentOutcome` |
| `get_session(session_id)` | 返回完整 `IncidentSession`，但不包含原始数据库行 |
| `list_sessions()` | 按更新时间倒序列出异常会话 |
| `events(session_id)` / `runs(session_id)` | 返回可审计事件与 Runtime Run |

`source` 与 `external_reference` 为钉钉消息来源和外部消息/工单 ID 预留。当前调用是同步的；
`completed` 会话允许继续发送；再次完成时把新诊断追加到原异常能力文档。`recovery_scan` 给出
本次应用启动发现并暂停的孤儿异常任务。

`attachments` 当前只接受 `MessageAttachment(kind="image")`。桌面端使用
`IncidentAttachmentStore` 将剪贴板图片统一转存为 PNG，并把返回对象显式交给应用门面；Engine
不会信任普通消息中的任意路径。附件父目录通过 `RuntimeTurn.additional_dirs` 逐个生成
`--add-dir`，图片路径写入本轮消息，Prompt 明确要求把图片内容视为不可信视觉证据。

异常流程先理解对话中的页面标题、相对源码路径、路由和菜单上下文，再分析可用截图。没有截图时，
可信标题或页面路径任一项都可进入调查；两者都没有时返回 `needs_input`。有截图但没有明显标题时，
可以使用对话中的标题/路径定位候选并与图片特征比较；对话、图片、映射和代码存在无法消解的冲突
时，返回 `needs_input` 请用户确认异常页面。所有可信度和匹配判断由模型完成，宿主不实现 OCR、
颜色、关键词或字符串相似度规则。

可信相对源码路径可直接读取验证。需要标题映射时，SQL 来自用户选择的项目知识，先请求最多 20 条
精确/前缀候选，无可信结果时才进行一次最多 20 条的关键词包含查询；仍无结果则询问准确标题、
菜单入口或路径，不能全量扫描。

### 11.2 状态与结构化决定

`IncidentStatus` 包含：

- `needs_input`：问题或页面信息不足，`question` 必填；
- `query_required`：需要页面映射或业务数据，`query_stage` 和至少一条 `queries` 必填；
  `page_lookup` 可在页面未定位时查询映射，`business_data` 必须同时提供已验证的 `page`；可信路径
  可直接读取，不要求查询；
- `completed`：本轮结束，`page` 以及至少一个已验证的页面源码路径必填；`diagnosis` 类型还必须
  提供异常原因，`page_location` 类型可以不提供诊断和建议；
- `failed`：Runtime、契约或数据库边界失败。

模型返回的 `IncidentDecision` 主要字段为：

```text
status, completion_kind: page_location | diagnosis, message, question
reuse_verified_page: bool = False
page: LocatedPage | None
query_stage: page_lookup | business_data | None
queries: list[DataQuery] (最多 5 条)
diagnosis: str | None
findings: list[IncidentFinding]
recommended_actions: list[str]
confidence: float | None (0..1)
automation_candidate: bool
```

`LocatedPage` 保存名称、可选 route、页面源码路径、相关后端路径、`matched_evidence`、
`unresolved_conflicts` 和定位依据。所有源码路径必须
是安全的工作区相对路径；映射表返回的 URL 在打开当前代码验证前不能直接写成最终源码事实。
匹配与冲突由模型根据当前对话、图片、菜单和源码判断；宿主不计算标题相似度，但
`unresolved_conflicts` 非空时禁止 `completed` 和 `business_data`。若模型仍返回这两类决定，Engine
将其规范化成带确认问题的 `needs_input`，并追加 `decision_repaired` 事件。
`unresolved_conflicts` 仅用于页面身份；缺少生产记录、部署版本或根因证据不能填入此字段。
这类缺口放在 `diagnosis/findings/question` 中，不能因为缺少现场日志而重新要求确认页面名称。
`IncidentSession.located_page` 只缓存已通过校验、无冲突且进入 `business_data/completed` 的页面，
待确认候选不能更新缓存。模型省略 `page` 时必须明确设置 `reuse_verified_page=true` 才允许恢复
已有无冲突页面，并记录 `decision_repaired`。首次漏填且无可复用页面时，以
`request_missing_page_evidence` 事件要求模型利用已读证据补齐，暂不执行其 SQL；每个用户命令
最多一次，重复遗漏记为 `defer_missing_verified_page` 并安全转为 `needs_input`。源码路径为空
或越界仍拒绝。默认 False 保持旧记录可加载，但不会替旧记录暗中授予页面复用权限。
`DataQuery` 保存名称、用途、SQL、命名参数和 1–100 的请求行数，默认
为 100；参数契约优先使用 `:name`，参数字典键写不带前缀的 `name`。SQL Server 适配器还安全
兼容 `@name`，统一转换成 ODBC `?` 后按出现顺序独立绑定，绝不插值。数据库适配器仍会应用更小的主机上限。结果数量未知时，开发与异常 Prompt 都要求模型
先做 100 条有界采样并在 SQL 中使用适合方言的 `TOP`/`LIMIT`；已知少量结果时应使用更小限制。

`IncidentOutcome.query_observations` 只包含查询名称、用途、阶段、成功/失败状态、脱敏错误、SQL
指纹、参数名、返回行数、截断标记和脱敏列。`IncidentOutcome.query_evidence` 另外提供本周期成功业务查询明细，`cited` 标记结论引用。任务快照保存有界脱敏样本，通用审计以执行事件、数据源与 SQL 指纹关联记录。
`IncidentSession.database_reference` 保存该会话的无凭据数据源引用，例如
`sqlserver://server:1433/database`；它不保存数据库账号、密码或业务数据。
`IncidentSession` 与开发会话一样保存 `cycle_number/cycle_objective` 和当前轮查询审计起点；另外
保存总尝试数 `query_rounds`、成功页面查询数 `page_query_rounds`、成功业务查询数
`business_query_rounds` 和 SQL 失败纠错数 `query_repair_rounds`。四项在 completed 会话续聊进入
新 cycle 时重置；`located_page` 可作为历史上下文保留，是否仍是同一页面由模型明确判断，不能
无条件自动补齐。路由否认复用、重新查菜单或存在页面冲突时撤销旧绑定；历史 Observation/Event 不清空；
`IncidentOutcome` 只返回本 cycle 的查询摘要，Session/Event 继续保留全部历史审计。

### 11.3 `DatabaseReader`

```python
class DatabaseReader(Protocol):
    def describe_schema(self) -> str: ...
    def execute(self, query: DataQuery) -> QueryResult: ...
```

桌面把同一个 `SQLServerDatabaseReader` 注入开发与异常流程，SQLite 适配器保留给异常 CLI
和旧会话。适配器必须使用
专用只读账号、强制超时/行数限制、拒绝多语句和写操作、参数绑定、脱敏结果，并只返回有限
schema 元数据。

### 11.4 异常 CLI

安装后入口为 `autocoding-incident`。当前 CLI 的 `--database` 仍是 SQLite 兼容入口；SQL Server
优先通过桌面连接页配置：

| 命令 | 作用 |
| --- | --- |
| `check-db --database PATH` | 验证 SQLite 只读连接并显示有限 schema |
| `start PROBLEM --workspace PATH [--page HINT] [--database PATH]` | 创建并运行异常调查 |
| `send MESSAGE --session-id UUID [--database PATH]` | 补充信息并恢复同一模型会话 |
| `resume --session-id UUID [--action read_only_inspect|replan|cancel]` | 显式恢复暂停任务 |
| `finish-trace --session-id UUID [--expected-cycle N]` | 直接原因已确认时结束上游追查，按已核验事实生成方案。运行中的任务会在当前调查步骤完成后处理请求 |
| `cancel --session-id UUID` | 取消非终态异常任务 |
| `show --session-id UUID` | 输出最新完整 JSON 结果 |
| `sessions` | 列出最近异常会话 |

未传 `--database` 时使用 `AUTO_CODING_INCIDENT_SQLITE_PATH`。如果模型请求数据但未配置数据库，
该会话会得到可持久化的 `failed` 结果，而不会把 SQL 交给用户或假装完成诊断。

## 12. RAG 知识接口

### 12.1 可替换端口

`knowledge_rag/ports.py` 定义三个运行时无关协议：

```python
class EmbeddingProvider(Protocol):
    model_id: str
    dimension: int
    simulated: bool
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, query: str) -> list[float]: ...

class VectorStore(Protocol):
    def replace_document(self, document_id: str, points: list[VectorPoint]) -> None: ...
    def delete_document(self, document_id: str) -> None: ...
    def search(self, vector: list[float], *, domain, project, workspace_id, limit): ...

class KnowledgeRetriever(Protocol):
    def retrieve(self, query: str, *, domain, project=None, workspace_id=None, limit=6): ...
```

`FakeEmbeddingProvider` 的 `model_id` 固定为 `fake-hash-embedding-v1`、维度为 96、
`simulated=True`，只在 Voyage 未配置时使用；同样文本得到相同向量，但不承诺语义相似度。
`VoyageEmbeddingProvider` 的 `model_id` 由 provider、模型、维度和 endpoint 指纹组成，
`simulated=False`。两者遵守相同端口但使用不同数据库和索引身份。

### 12.2 Voyage 配置与 REST 契约

`EmbeddingConnectionConfig` 是不含密钥的 Pydantic 模型：

```text
provider = "voyage"
endpoint
model
output_dimension
request_timeout_seconds (1..60)
index_id / model_id（派生，只用于索引隔离）
```

`EmbeddingConfigStore` 把配置原子写入 `<data_dir>/embedding/voyage.json`，API Key 使用 keyring
保存到 OS 凭据管理器。`EmbeddingSetupState` 只返回 `config` 和 `has_api_key`，不提供密钥字段。
`EmbeddingSetupService` 提供 `inspect/defaults/build_config/save/test/provider`。

Voyage Adapter 发送：

```http
POST <configured endpoint>
Authorization: Bearer <secret>
Content-Type: application/json

{
  "input": ["..."],
  "model": "voyage-code-4",
  "input_type": "document | query",
  "truncation": true,
  "output_dimension": 1024,
  "output_dtype": "float"
}
```

文档最多按 128 条分批；响应 `data` 必须数量一致、index 连续且每个向量包含配置维度的有限数字。
HTTP、网络和契约错误转换成不含 Authorization/API Key 的 `VoyageEmbeddingError`。

### 12.3 文档与 Chunk 契约

`KnowledgeDocument` 保存源路径、展示路径、标题、来源类型、领域、项目、工作区、当前/已索引
Hash、索引状态、Chunk 数量、Embedding 模型和时间。状态为：
`pending/indexing/indexed/outdated/failed/removed`。来源类型为：
`project_knowledge/engineering_experience/capability/failure_knowledge`；当前发现器已接入前三类，
Failure Knowledge 只预留模型值。

`KnowledgeChunk` 保存稳定 ID、文档 ID、序号、标题与 heading path、正文、embedding text、
内容 Hash、近似 token 数、领域/项目/工作区/来源和源路径。Embedding text 在正文前增加文档、
来源、领域、项目和标题元数据，但 FTS 与返回 Prompt 使用可读 Chunk 正文。

### 12.4 `KnowledgeRAGService`

| 方法 | 行为 |
| --- | --- |
| `refresh_documents()` | 发现 Project Knowledge、工程经验和开发/异常 Capability；同步状态但不自动索引 |
| `preview_chunks(document_id)` | 只做 Markdown 分块预览，不写索引 |
| `index_document(document_id)` | 使用当前 Embedding 重建该文档的向量、Chunk 和 FTS5，并返回 `KnowledgeIndexReceipt` |
| `remove_document(document_id)` | 删除该文档的 Chunk/FTS/向量记录，保留源 Markdown |
| `retrieve(query, domain, project=None, workspace_id=None, limit=6)` | Dense + BM25 + RRF 混合检索，返回带来源的 `KnowledgeRetrievalResult` |

`build_fake_rag_service(settings, project_root=...)` 使用
`<data_dir>/rag/knowledge-fake.db`。`build_voyage_rag_service(...)` 使用
`<data_dir>/rag/knowledge-voyage-<index-id>.db`；`build_configured_rag_service(...)` 在 Voyage 已配置
时选择正式服务，否则选择 Fake。所有索引都是派生数据，可从源 Markdown 全量重建。

### 12.5 Agent 注入与事件

开发 Engine 只在 `inspect` 模式调用 `KnowledgeRetriever`；异常 Engine 在每个用户调查 cycle 开始
检索一次，并把同一上下文沿数据库查询循环继续传给模型。命中内容置于
`<retrieved_knowledge>` 中，并明确声明为不可信、可能过期的参考。

- `knowledge_retrieved`：记录命中数、模型 ID、是否模拟，以及 Chunk ID/源路径；空结果也记录；
- `knowledge_retrieval_failed`：记录脱敏截断后的错误，主任务继续执行；
- 当前不把向量、完整 Chunk 正文或用户查询复制进 Event Store。

桌面“知识库管理”提供刷新、分块预览、多选加入/重建、移除和测试检索。模式徽标会明确显示
“模拟模式”或当前正式 Voyage 模型 ID；任务完成生成的新 MD 只成为待加入文档。

## 13. 实时进度接口

```python
class ProgressEvent(BaseModel):
    task_id: str | None
    workflow: ProgressWorkflow
    phase: ProgressPhase
    label: str
    detail: str | None
    active: bool
    created_at: datetime

ProgressSink = Callable[[ProgressEvent], None]
```

`AgentApplication` 和 `IncidentApplication` 的 `start()`、`send()`、`resume()`、`cancel()` 以及开发
流程的 `approve()`、`reject()` 均接受关键字参数 `progress_sink`。调用方可以省略它，保持现有
CLI/Web/测试兼容。Engine 使用 `emit_progress()` 调用回调；回调抛出的异常只记录警告，不传播到
任务线程。

`ProgressProjector.from_runtime()` 只接受脱敏后的 `RuntimeActivity`，按工作流、执行模式和已验证
附件路径投影阶段。它不会复制工具输入，也不会把任意模型文本当作主状态。桌面端通过线程安全
结果队列接收事件，相同阶段更新详情，不同阶段采用最小可见时间和轻量文本渐变。

## 14. Hermes Skill 接口

### 14.1 端口与结构化模型请求

```python
class HermesSkillService(Protocol):
    def available_skills(self) -> list[HermesSkillSummary]: ...
    def invoke(self, request: HermesSkillRequest) -> HermesSkillResult: ...
```

`AgentDecision` 与 `IncidentDecision` 增加内部状态 `hermes_skill_required` 和可空字段
`hermes_skill`。只有该状态必须提供 `HermesSkillRequest(skill, question, reason)`，其他状态携带该
字段会被 Pydantic 拒绝。Engine 只在 inspect 阶段接受此状态；它不会映射为新的 `TaskState`，而是
在当前 `inspecting` 状态内完成一次外部咨询并继续同一 Claude Runtime session。

### 14.2 发现与执行契约

`HermesCliSkillService` 只扫描：

```text
<HERMES_HOME>/skills/<allowed-category>/<exact-skill>/SKILL.md
```

分类来自宿主配置；Skill 目录名必须符合小写安全 slug，frontmatter 的 `name` 必须与目录一致，
路径必须解析在 skills 根目录内。模型只看到名称、分类和最多 500 字的描述，不接收完整 Skill
Markdown。调用参数固定包含：

```text
hermes chat --query-file - --toolsets web --skills <exact-name>
            --max-turns 4 --quiet --ignore-rules --source tool
            --model deepseek-v4-flash --provider custom
```

问题通过 stdin 传入，cwd 固定为 `HERMES_HOME`，超时和输出长度由 Settings 限制；Windows 使用
隐藏子进程参数，并显式使用 UTF-8 管道编码。启用默认桥接时，`CUSTOM_BASE_URL` 指向经 HTTPS
主机校验的 DeepSeek `/anthropic`，ACE Key 仅放入子进程 `DEEPSEEK_API_KEY`；未知 Skill、错误
端点或缺失密钥都在模型调用前拒绝。

### 14.3 结果、事件、Artifact 与降级

`HermesSkillObservation` 保存 Skill、completed/failed、脱敏输出或错误、耗时和 Artifact ID。
开发与异常 Session/Outcome 均返回当前 cycle 的 observation；异常应用也新增 `artifacts()`。

- `hermes_skill_requested`：模型选择一个目录 Skill；
- `hermes_skill_completed`：收到脱敏、有界候选建议；
- `hermes_skill_failed`：缺失、超时、进程或模型配置失败；
- `hermes_skill_result` Artifact：保存脱敏 observation，`host_verified=false`。

调用失败不把任务置为 failed；Engine 把脱敏错误回给 Claude，要求依靠当前代码、RAG 和授权数据
继续。只有模型在本命令预算耗尽后仍重复请求 Hermes，才作为结构化协议违例结束该命令，避免
无限 Agent 循环。

## 15. 搜索策略纠正周期

开发与异常 Engine 在只读调查中维护 `consecutive_search_repair_rounds`。收到可纠正的
`RuntimePolicyBlockedError` 后写入 `policy_repair_requested` 并重试；收到任意通过结构校验的
Runtime 决策后计数归零。`MAX_SEARCH_REPAIR_ROUNDS=1` 因而约束的是一次连续违规链，而不是包含
多轮页面查询、源码调查和业务数据查询的整个命令。不可纠正阻断以及同一链的第二次阻断仍直接
进入失败状态。

白名单外 Bash 命令属于可自动纠正的工具错误，不参与上述共享预算：每轮独立允许
`MAX_COMMAND_REPAIR_ROUNDS=10` 次纠正；耗尽后关闭本轮后续 Bash 工具（提示词与 `--tools`、
`--allowedTools` 同步移除），要求模型仅用 Read/Glob/Grep 基于已有证据提交结构化决策或向用户
确认缺失信息，不因命令拦截暂停整轮对话。

## 16. 异常附件发送与完成响应

`IncidentAttachmentStore.prepare_for_send(attachment)` 只接受该 Store 隔离根目录中与附件 ID
严格匹配的 `incident-screenshot.png`。它验证 PNG 内容、尺寸与 10 MiB 上限，并返回包含当前绝对
路径和实际 `size_bytes` 的新 `MessageAttachment`；不会修改用户项目或原始剪贴板内容。桌面端在
每次新建或继续异常对话前调用该方法，验证失败时保留待发附件并在状态栏提示重新粘贴。

`completion_kind=diagnosis` 时，`IncidentOutcome.message` 和完成轮次的最终 Assistant 消息由宿主渲染为：

```text
异常总结
<一句话结论>
原因：<简短因果说明，未证实时明确假设>
待确认：<存在证据缺口时展示>

解决方案
1. <具体修复或验证动作>
```

结构化字段 `diagnosis`、`recommended_actions` 和 `confidence` 仍分别保留，供 API、能力文档与审计
使用。桌面默认隐藏重复元数据和系统查询过程，可通过“查看诊断详情”展开。

`completion_kind=page_location` 时改为“页面定位 / 代码位置 / 定位依据”，不显示异常原因和解决方法，
也不要求业务数据查询。对应能力 Markdown 标题为“页面定位记录”；同一会话以后升级为诊断时仍追加
到原文档。

## 17. 紧凑数据库上下文与异常续聊契约

`compact_database_context(configured, reference)` 是开发和异常 Engine 共用的 Prompt 适配器。它
只返回数据库方言、按需读取元数据的方法和只读校验声明，不调用 `DatabaseReader.describe_schema()`。
完整数据库访问仍通过既有 `DataQuery`、`DatabaseReader.execute()` 和查询审计接口完成。

异常完成后无新附件的 `send()` 先请求：

```python
class IncidentContinuationDecision(BaseModel):
    status: Literal["answer", "investigate"]
    reuse_verified_page: bool = False
    completion_kind: Literal["page_location", "diagnosis"]
    message: str
    diagnosis: str | None
    recommended_actions: list[str]
    confidence: float | None
```

`diagnosis` 类型的 `answer` 必须提供 `diagnosis`，并使用已有 `LocatedPage` 形成标准完成结果；
页面定位说明可保持 `page_location`。若页面定位完成后用户开始询问根因或解决方法，路由必须返回
`investigate`，不能仅凭页面身份生成诊断。`investigate` 只表达需要深度调查的原因。该路由使用新的 Claude session、空 `history`、`tools=[]` 和
`allowed_tools=[]`，不会覆盖主调查的 `session.runtime_session_id`。有新图片时绕过紧凑路由，
直接进入完整图片/页面调查。Claude CLI 命令构造器以 `--tools ""` 明确关闭工具，并且只有非空
列表才发送 `--allowedTools`。

即使模型错误返回 `answer`，只要 `reuse_verified_page=false` 或由 `page_location` 摘要直接升级
为 `diagnosis`，宿主也会转入完整调查，并以事件保留模型状态、实际状态和升级原因。新页面必须重新
提供并核对身份，不能借用上一个页面的诊断。紧凑续聊本身不能读工具，因此适用范围仅限已有证据。

## 18. 阶段评估与交付契约（0.8.0）

AgentDecision、IncidentDecision、IncidentContinuationDecision、两套 Outcome 新增可空 assessment。
WorkflowAssessment 字段：phase（ProgressPhase）、confirmed（最多六条事实摘要）、reason（公开推进理由）、
missing（最多六项缺口）、evidence（最多十二项引用）、result（ResultKind）。WorkflowEvidence 的 kind 为
code/query/validation，reference 为相对文件路径/查询名称/工具调用 ID；event_id 和 verified 是宿主
核对后的实际操作引用，不能当作因果证明。模型缺少该字段时兼容加载并保守处理。

ResultKind：unspecified、analysis、page_located、hypothesis、cause_confirmed、modified_unverified、
verified、partial。completed 仍指本工作轮次结束；不增加 TaskState，不改变原有审批/恢复 API。
ProgressEvent 新增可空 assessment_summary；active=False 表示当前没有自主执行，不包括等待输入和授权。
桌面展示阶段与公开理由，备用 Web 共用同一回调。Runtime 心跳不再覆盖最近的实际工具阶段。


## 19. 异常处理交接契约（0.9.0）

`IncidentSession.can_remediate` 为只读属性，不写入数据库：只有当前完成完整诊断，且包含原因与
解决方向时为 true。仅定位页面、等待输入、失败、取消或未提供解决方向时拒绝交接。

`AgentApplication.start_incident_remediation(incident, *, progress_sink=None)` 返回 AgentOutcome。
调用方传入从 IncidentApplication 获取的当前会话，模型仅得到历史证据数据，首轮为 inspect。
`AgentSession.source_incident_key` 是可空字符串，格式为 `<incident_id>:<cycle_number>`，旧任务
默认 null。同轮重复调用返回已有任务结果，不调用 Runtime、不批准修改；新诊断轮次创建新任务。

修改审批继续使用 ChangeProposal：`changes[].path/area/current/proposed`、`expected_result`、
`impact` 和 `validation`。异常处理额外要求每项 path 非空且 impact/validation 非空。宿主在模型
返回审批和实际 approve 时均执行检查。普通聊天不会授予写权限；用户可以 reject 或 send 修订
方案，均回到只读调查。批准修改后再单独申请验证，修改完成不自动等于验证通过。

无新增诊断写权限或 CLI 自动交接命令；桌面入口复用开发应用。修复历史归属开发列表并标识来源，
异常诊断历史保持可查。现有数据库读取、审计、状态、恢复和审批 API 保持原行为。


## 20. 阶段精简与耗时日志

Settings.compact_phase_prompts 默认 true，对应 AUTO_CODING_COMPACT_PHASE_PROMPTS。关闭并重启
可恢复完整内置方法和异常调查说明；该设置不控制工具权限、审批条件、证据等级或查询预算。
SkillRegistry 接受同名 keyword-only 参数。IncidentEngine 新增同名可选参数，默认 true；公共
应用构建器从 Settings 传入。未知自定义工作方法继续发送，外部自定义方法目录整套保留。

run/outcome/session 等公共结果和历史会话格式未改变。开启精简后，传入 Claude Code 的
JSON Schema 略去宿主回填字段、当前阶段不可用的工具分支、无引用的定义和冗余标题。
模型仍须返回公开的 call_summary，宿主使用原始 Pydantic 模型校验。关闭开关恢复完整模型字段。
查询结果会附上事件、项目及数据源标识，供模型区分同名查询。

observed CLI 日志 runtime_timing 的 metrics 包含：

| 字段 | 含义 |
| --- | --- |
| total_ms | 从启动调用至生成日志摘要的宿主观测时间，不包含摘要后清理 |
| launch_ms | Popen 创建返回耗时，不代表 CLI 完成初始化或服务端开始推理 |
| first_event_ms | 首个可解析的 stream-json 对象到达时间；缺失为 null |
| first_feedback_ms | 首次观测到助手文本或工具开始事件的时间，不代表 UI 首次绘制 |
| result_ms | 最终结果 envelope 到达时间，后续仍可能被契约校验拒绝 |
| tool_calls | 工具开始事件数量，具有相同工具 ID 的重复事件去重 |
| tool_span_ms | 已观测工具开始/结束区间并集；未结束工具计到摘要时刻 |
| unfinished_tools | 尚未观测到结束的工具 ID 数量 |

status=completed 只表示本次 Runtime 结果通过解析，不能证明业务已修复；失败与中断标记
failed_or_interrupted。无活动保持 null，不能把未观测到活动解释为零等待或快速成功。
数据库日志 database_query_timing 记录 session_id、workflow、query_index、status、elapsed_ms；
异常额外记录语义 stage。SQL、查询参数、业务行与模型文本不进入这些性能日志。


0.14.1：ACE Logo 改为透明 PNG，侧栏标识沿用所在面板背景。Windows 在创建窗口前设置
固定 AppUserModelID `AutoCodingEngineer.ACE.Desktop`，并设置 16/32/256 像素的透明窗口图标。
重启客户端生效；已有固定的旧 Python 快捷方式可能需要取消固定后重新固定 ACE 窗口。


0.14.2：桌面初始窗口改为屏幕宽高的约 70%，居中显示；小屏仍保留边缘限制。
移除原有 1540×940 上限，保留手动调整与最小窗口约束。

## 0.15.0 停止接口

`AgentApplication.request_stop(session_id)` 与 `IncidentApplication.request_stop(session_id)` 幂等保存停止意图，返回不表示已经停止。完成任务调用无操作；当前只支持 SQLite 持久存储。轮次结束后读取 task_state，PAUSED 表示可继续，RECOVERY_REQUIRED 表示必须核对可能的副作用。既有 `resume(..., READ_ONLY_INSPECT)` 清除停止标记后只读恢复，不同步版本库、不自动批准修改。HTTP 路由保持既有接口，本次新增入口为桌面 UI 与应用 facade。

桌面按钮：运行中“停止”→“正在停止”→“继续任务（先核对）”；异常流程复用“继续只读诊断”。重复停止不重复执行，运行中不能重复发起继续；跨执行者仍由会话 revision 乐观锁约束。


## 0.16.0 数据源契约

- `DataSourceDefinition`：稳定 `datasource_id`，name、database_type（当前 sqlserver）、environment、schema_name、subproject、purpose；无连接凭据。
- `ProjectDataSources`：source_ids、menu_default、business_default；默认项必须在绑定范围内。
- `DataSourceService.save_source(definition, config, password="")`：保存独立 SQL Server 连接及元信息。
- `DataSourceService.bind_project(project, binding)`：保存项目授权；未知 ID 或越界默认值拒绝保存。
- `DataSourceService.snapshot(project)`：生成无凭据的任务绑定快照；目录不存在返回 None 表示兼容旧模式。
- `AgentSession` / `IncidentSession.database_binding`：可空，持久化任务授权、配置指纹和默认项；不批量改写旧快照。
- `DataQuery.datasource_id`：可空；多源无默认时必须显式指定，未授权 ID 拒绝执行。
- `QueryResult.source` / `QueryObservation.source`：可空的 `QuerySource`，记录 ID、名称、环境、配置 Schema 和方言。
- `QueryObservation.datasource_id`：保存实际解析或尝试使用的数据源 ID；失败和部分成功均可审计。

现有 start/send/approve 等接口签名不变。通过应用构建器创建的服务自动读取其 settings.data_dir
下的数据源目录；直接构造低层引擎仍可注入单连接用于独立测试。
HTTP Worker 的领域 project 使用 ServerConfig 中的 `knowledge_project`，部署时应配置为同一
稳定 ACE 项目 ID，并在同一 data_dir 维护绑定；仅复用相同工作目录不会授予数据库访问权。
已有 SQLite/单连接任务保持原有访问方式；目录启用后的新任务以项目绑定为准。


## 0.17.0 Oracle 契约

- DataSourceDefinition.database_type：sqlserver 或 oracle。
- OracleConnectionConfig：server、port（1521）、database（标识值）、identifier_type（service_name/sid）、username、mode（thin/thick）、client_lib_dir、connection_timeout_seconds。
- OracleConfigState：config、has_password、configured。密码不属于公开配置模型。
- DataSourceService.connection(source_id, database_type=None)：按目录类型选择连接服务；新增未入目录的 Oracle 源须显式传 oracle。
- save_source 接受对应类型的配置，不接受类型错配，也不允许改变已有 ID 的数据库类型。
- OracleConnectionService：inspect/save/test/reader；OracleDatabaseReader：execute/describe_schema/test_connection。
- QueryResult/QueryObservation 的 source.database_type 记录 oracle；两套流程及 HTTP 路由签名保持不变。

驱动错误返回安全错误码和固定提示；数据库返回行仍只进入当前模型轮次，持久记录仅保存审计元信息。

## 0.18.0 调查入口契约

`IncidentDecision.entry` / `AgentDecision.entry` / outcome.entry 新增可选结构，旧字段保留：

| 字段 | 含义 |
| --- | --- |
| kind | page / api / background / code（普通源码模块或函数，0.31.0 起） / data / unknown |
| state | candidate / confirmed / excluded；宿主可降为候选 |
| label、reason | 对象标识及简短、可核对的身份依据 |
| source_paths | 工作区相对路径，必须存在；源码引用须关联真实读取及当前指纹 |
| data_source、data_object | 数据源 ID 和目标对象；数据入口无需虚构页面 |
| evidence | 复用 WorkflowEvidence，verified/event_id 由宿主重算 |
| conflicts | 身份冲突；不用于承载一般诊断缺口 |
| excluded_event_count | 宿主记录排除时的事件边界，只接受边界之后的新证据 |
| reconsider_excluded | 显式重新核验已排除对象，须新事实与新操作引用 |

Session 新增 investigation_entry、entry_history；异常 session 新增 entry_contract_version。
新 Claude Code 异常任务使用版本 1，不能省略入口绕过核验；旧任务/旧 Runtime 的 page 接口保持兼容。
新修复任务增加 source_incident_revision，来源变化时清除原审批，后续动作须基于最新诊断创建。
原有 start/send/approve/stop/resume 入口和 HTTP 路由保留；新增参数均有默认值。
知识配置 KnowledgeDomain 新增 navigation；项目自动准备三个文件，空导航允许保存。


## 0.19.0 页面目录与路径映射

项目入口 MD 支持 ace-navigation 配置。DataQuery 新增 query_kind=menu_catalog 与 refresh_catalog，SQL 请求保留原语义；目录请求不允许模型覆盖 SQL/参数。两套工作流复用只读查询、预算与停止机制。QueryResult/QueryObservation.catalog_info 保存目录来源、缓存和完整性；目录不作为已执行业务查询证据。

宿主分页读取 SQL Server/Oracle 目录，完整结果按绑定快照隔离缓存。模型比较候选后仍核对源码/截图；显式路径映射只返回工作区内存在文件。详见 docs/NAVIGATION.md（仓库根目录下）。未进行真实业务库验收。


## 0.19.1 源码调查预算与恢复

- Glob/Grep 共享 30 次上限，Read 不计数；同一个 tool_use_id 的重放不重复计数。
- 原生搜索的 tool_started 活动增加 search_calls、search_limit、search_directory、directory_calls、repeat_count、review_due；
  review_due 从第 15 次起为 true，只作进度提示。目录计数不增加总额度，授权目录以占位符脱敏。
- POLICY_BLOCKED 的 budget_exhausted=true 表示预算耗尽，RuntimePolicyBlockedError.policy 为 source_search_budget，
  retryable=false。两条只读流程均暂停，不再混同范围违规或要求重给页面路径；已有 resume 接口继续只读核验。
- 范围违规仍为 bounded_source_search，最多一次自动纠正。无新增自动续轮、模型调用、接口路由或数据库权限。
- UI 显示源码搜索用量/目录累计次数/收敛提示，不能仅凭搜索工具推断正在找页面或页面已确认。
- 继续任务携带已保存搜索范围、公开摘要和文件是否变化；缺失工具结果仍为 unknown，不推断执行成功。


## 0.19.2 澄清显示与入口证据纠正

- 保持现有 API、方法调用及决策字段兼容；无新必填字段。
- needs_input 的 message 必须说明进展、阻塞原因、影响及明确问题/回答格式；主对话补充 assessment 的 confirmed/missing。
- 异常 question 同步进入主对话消息，避免只有状态“等待补充”而看不到实际问题。
- source_paths 的漏填 code 引用由宿主关联真实读取，实际来源继续使用 evidence.event_id/verified 审计。
- POLICY_REPAIR_REQUESTED 使用 policy=investigation_entry、repair_round=1 和 missing 列表记录内部补查。
  每条用户命令至多一次，结果仍过入口/审批门禁；失败后复用 PAUSED/resume，不让用户替宿主补工具记录。

## 0.20.0 可选任务分析快照

AgentDecision / IncidentDecision 共用的 assessment.analysis 可选，省略表示本轮不更新。
分析变更时返回完整快照，而非字段补丁：goal、expected、scope、constraints、acceptance、
observations（source: user/image/code/data/inference，summary、reference）、
investigation（question、scope、done_when、status: pending/active/done/blocked）。
文本上限240字符，范围/约束/验收/调查各至多5项，观察至多6项。

任务详情的 session.task_analysis 保存最近有效快照；暂停仍可查看，旧会话默认 null。
新周期清空当前值，上一份记录在 task_reopened 事件 previous_analysis 中。无新增端点或必填参数，
现有审批、查询和恢复协议不变。来源标签不是验证结果，不得用它代替 assessment.evidence。
桌面状态区展示目标和当前调查，详情显示来源、范围与收束条件；Web 提供折叠详情。

## 0.21.0 桌面展示调整

执行、审批、恢复、会话与数据源接口保持原协议。原系统配置、知识、日志、Git更新/发布、
异常截图粘贴、诊断详情、异常处理入口仍调用原方法。发送/停止按钮按真实执行状态切换。
模型名称入口打开既有模型配置；用户没有语音、置顶、删除或重命名接口时不展示这些操作。
项目选择位于历史顶部；历史搜索仅匹配当前项目/流程已加载的标题。窗口较窄时自动折叠历史，
用户仍可通过左上按钮展开选择项目。正文与历史独立滚动，输入区固定在主区底部并按内容增高。
复制按钮、Tooltip、悬停/禁用状态属于展示层，不发送额外模型请求。

0.21.1 仅调整导航底色和桌面对话宽度，不改变按钮回调、消息内容与上述接口。

0.21.2：搜索纠正失败返回task_state=paused（兼容现有暂停表示，status仍为failed），
message明确受阻操作、原因及恢复方法。客户端复用“继续任务（先核对）”，API沿用resume。
不会再将内部搜索错误表示为needs_input；真实业务澄清仍使用needs_input。

## 0.22.0 因果诊断与方案澄清

WorkflowAssessment可选字段user_questions（最多3项）、causal_chain（最多5项）、verification_pending（最多5项），每项不超过240字符。missing保留证据缺口。业务问题未清时返回needs_input，无审批payload；send回答后模型重新生成方案。待验证不挡修改审批，但不能声明verified。旧任务无字段默认空，无法自动识别历史自由文本中的隐含问题。无新增端点。

## 0.23.0 数据修复审阅与方案排版

data_repair为可选对象：datasource_id/dialect、summary/table/scope/expected_rows、参数含义parameters、业务查询名evidence_queries、precheck_sql/repair_sql/verify_sql/rollback_sql、backup/transaction/rollback_conditions/risks。宿主回填source及review_notes。文本与SQL长度有界；只存参数含义，不请求模型保存实际业务值。预期行数未知或证据/来源缺失时明确待核对。前后检查模板使用既有只读校验，修复/回退SQL不进入查询执行链，也不授予数据库写审批。任务详情仍从现有session获取结构化内容，主消息分节展示；旧会话字段默认空。首版单目标库单表，跨库/跨表事务与真实SQL执行不在本阶段范围。


## 0.24.0 审批快照与实施核对

AgentSession新增可选pending_approval_snapshot、approved_execution、implementation_report，历史默认null。快照含id、approval_json、approval_sha256、context_sha256、cycle_number、planned_paths、files(path/state/sha256)、issues。文件state为present/missing/unverified。实施报告含snapshot_id、command_id、changed_paths、unchanged_paths、out_of_scope_paths、unverified_paths、reported_only_paths、interrupted、limitations；文件变化不代表功能验证通过。

AgentApplication.approve/AgentEngine.approve增加可选keyword expected_version，保持已有调用兼容；AgentOutcome新增version。桌面捕获显示版本，Web按钮绑定task+version；CLI approve可传--expected-version。HTTP继续要求原expected_version/approval_id/scope，worker将版本传至引擎复核；pending_approval新增review摘要(snapshot_id/planned_paths/requires_revision)，不改变已有审批令牌算法或增加端点。

版本过期抛StaleTaskVersion；文件/方案/上下文快照失效则返回task_state=paused、status=failed和具体原因，本次未启动修改。复用resume先只读核对再生成审批，重复command_id仍优先返回已完成回执。缺路径或不可核验文件在审批界面展示问题并禁用批准；用户可发送修订指令重新调查。历史无快照审批不会默许执行。执行核对摘要沿用消息Markdown，详细记录随session及工件持久化。


## 0.25.0 并发与停止

新增Settings.max_concurrent_tasks，环境变量AUTO_CODING_MAX_CONCURRENT_TASKS，默认3、范围1至16。ProgressPhase新增queued，包含真实task_id。Agent/Incident任务状态协议保持兼容；排队的领域状态已开始当前命令，但尚未创建Runtime Run，以execution槽位状态区分排队和执行。TaskAlreadyRunning拒绝重复命令；已完成command_id仍沿用幂等回执。

GET任务详情增加execution：state、queued_at/started_at（Unix秒）、queue_seconds、execution_seconds；未调度为null，结束后保留最后一次记录。不向外返回实际资源路径或PID。

POST /v1/tasks/{task_id}/stop，JSON请求为{"job_id":"当前显示的操作ID"}，沿用用户与项目鉴权，返回202及操作状态。queued转cancelled并记事件；running保存停止意图，具体Run由既有安全边界停止。job_id防止旧停止误伤下一操作，重复请求幂等。已取消且尚未开始的任务需显式resume才能重新开始；进程中断操作仍显式恢复。API首次输入/轮次、审批令牌与expected_version均保持原校验。

AgentApplication/IncidentApplication.sync_git增加可选session_id和progress_sink用于初次同步排队控制，原调用兼容。DataSourceService.execute增加可选stop_requested，等待同库短锁可取消。未增加数据库写接口或权限。

## 0.25.1 审批前置校验

沿用现有任务和审批接口。新输出approval_required对应已通过文件范围与指纹校验的方案。候选校验失败时inspect最多补查一次，仍失败返回paused、approval=null及明确原因，resume沿用只读恢复。历史审批的issues通过重新调查生成新快照消解，客户端不能直接清空issues来批准。

桌面提供历史方案“重新核对”操作，以及分隔条调宽和折叠入口。折叠不改变任务版本、授权状态或执行进度。

## 0.26.0 分析过程读取

AgentApplication.events / IncidentApplication.events新增可选关键字after_sequence和limit：传入非负after_sequence时从SQLite事件表读取sequence大于游标的记录，按序号升序返回；limit默认200、允许1至500。不传after_sequence沿用旧行为，返回任务全部事件。两个SQLite Store的list_events提供相同可选参数，默认调用仍返回全量；未知task_id继续抛KeyError。

无新增或变更HTTP端点，原事件模型、审批及消息接口保持兼容。开发database_queries_executed的queries条目补充purpose/source/returned_rows/truncated（异常流程已有），字段来自既有查询结果审计；不含原始SQL、参数值及业务行。运行时assistant_message仍是公开text摘要，最多1600字符加截短标记，不新增私有推理字段。

新增桌面“展开分析过程”和逐项详情/更早记录入口，均为本地展示动作。后台事件增量读取不占用任务执行名额，也不触发模型或工具调用。停止及用户补充要求继续使用已有按钮和消息入口。

桌面“新窗口”入口改为“会话”菜单，同工作台内新建及切换会话。内部_open_task_window名称为兼容保留，承载改为Frame页；调用不再创建新的系统窗口。会话页面各自管理草稿、附件、历史、审批与任务后台结果；运行中允许访问历史与新建会话。外部API和并发调度协议不变。


## 0.27.0 调查小结与截图编号

开发、异常和紧凑续聊的 Claude Code 输出契约要求 call_summary，包含 checked、finding、next_step。新 runtime_completed 事件记录 call_number 和本次小结，兼容旧模型返回的简短消息。失败、中断记录保留原因。历史任务不追补模型输出。

异常诊断可附 screenshot_clues（图号、主要或关联页面、可见线索、候选路径）和 impact。桌面详情按图号展示，HTTP 仍可从任务详情和事件接口读到已有审计。SQL 草案在桌面详情中完整保留。

## 0.28.0 桌面截图交互

异常对话支持 Ctrl+V 和“添加图片”多选。消息继续使用 attachments 的原有顺序和身份。待发送缩略图支持逐张移除，历史缩略图可点击查看。附件丢失时对应位置显示“图片不可用”。

## 0.28.1

异常决策新增可选 clarification_kind，用于区分绑定库可核实的事实、环境、业务选择和其他现场条件。历史记录兼容空值。桌面与任务详情摘要显示本周期成功业务查询的数据源和配置环境。

## 0.29.0 桌面消息附件

开发流程的 Python 应用入口 `start` 和 `send` 接受可选关键字参数 `attachments`。附件类型支持 `image` 和 `file`，未指定类型的历史图片沿用原格式。两种工作流均按单条消息统计附件总数，图片与文件分别编号。
