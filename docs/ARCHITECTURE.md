# AutoCoding Engineer 架构说明

本文描述当前 `0.17.0` 代码已经实现的架构。数据字段、公共方法和命令行参数见
[接口与数据契约](INTERFACES.md)。

开发质量约束合并进已有 investigate/propose/implement 方法：调查现有风格与复用点，方案
保护调用契约，实施限制单次使用的辅助方法与通用包装调用链，并在结束前自查。沿用原有
阶段筛选；不新增 Skill、模型请求或宿主审批，也不将文字规则视为静态兼容性证明。

桌面对话展示由 `interfaces/chat_transcript.py` 负责，复用既有 Tk Text 与选择/复制功能。
长文截取与详情折叠仅发生在展示层；原会话、模型结果和审批内容不截断，也不额外请求模型。
每条消息可复制原始全文，展开状态在相同内容刷新时保留。Markdown 只渲染保守子集，
代码块内的内容按字面显示；未知语法保留为文本。

GitVersionService 位于应用门面和 Runtime 之外。项目配置给出本地工作区、远端与目标分支；
新任务运行模型前先检查当前分支和干净工作区，再 fetch 并只做快进合并。完成的开发任务
由用户审阅文件清单、填写摘要后提交和正常推送。内容指纹绑定目标远端、分支、HEAD、工作区
状态及文件内容；远端变化或指纹失效都阻止推送。HTTP Git 操作继续走独立队列，领取后中断
不自动重放提交或推送。

## 1. 项目目标

AutoCoding Engineer 是一个平台无关的 Agent 内核。当前包含软件开发和异常诊断两个领域；
原生桌面客户端、CLI 和备用 Streamlit 页面只是交互入口，任务理解、代码调查、页面定位、
查询选择和完成判断交给 Claude Code 中的模型；Python 主机负责不能交给模型自行决定的边界：

- 一个任务对应一个可持久化、可恢复的会话；
- 不同执行阶段只开放经过授权的工具；
- 模型输出必须符合固定的结构化契约；
- 工作区路径、结果路径和会话标识经过校验；
- 已完成任务会生成工作区隔离的能力文档，供后续任务参考。
- 两套流程共享同一数据库端口和连接配置；连接始终只读，查询有轮次/行数上限并脱敏敏感列。

当前项目新增独立的 HTTP API 和持久化串行任务队列，仍无多 Agent 编排或插件市场。
开发与异常诊断是两个清晰的领域状态机，共享 Claude Code 结构化 Runtime；后续钉钉只需
调用 HTTP API，不进入诊断核心。接口进程不实例化 Runtime；独立 Worker 领取队列操作后
调用既有领域应用。领取后中断的操作须显式只读恢复，禁止自动重放。

0.10.0 的 HTTP 入口集中在 `src/autocoding_api/`。它独立保存调用者、项目白名单和操作队列；
项目 ID 由服务器解析为绝对工作区。API 仅建立短 SQLite 事务与读取领域快照；Worker 获得
数据目录独占文件锁后构建应用门面、执行恢复扫描并串行领取操作。队列与领域会话分别落盘，
创建操作预先分配领域会话 ID，从而在执行前后用同一 ID 查询。API 提供诊断转异常处理、
按方案标识审批/拒绝，以及安全进度事件；普通消息继续走原有只读调查。异常处理创建独立开发
任务，原诊断会话不升级写权限。审批方案哈希绑定领域会话版本与完整审批内容，入队和执行前
均核验；模型仍只能通过现有应用门面获得当前已批准的工具权限。

## 2. 分层结构

### 主流程与桌面工作台

开发和异常各有一份主流程。调整阶段顺序、暂停位置或状态迁移时，从相应的 `flow.py` 入手。若只需调整一次模型调用、一次查询或一次入口核验，先定位下表对应的服务。应用组合根负责为引擎装配运行时、调度器、数据源访问和停止控制。

| 要理解或修改的行为 | 主要入口 |
| --- | --- |
| 开发任务从调查进入审批、实施和验证 | [development/flow.py](../src/autocoding_agent/development/flow.py) |
| 异常从入口定位、证据核验进入澄清或完成 | [incident/flow.py](../src/autocoding_agent/incident/flow.py) |
| 会话、消息、决策及其他实体的字段和序列化契约 | [model/](../src/autocoding_agent/model/) 按 `development`、`incident`、`conversation`、`task`、`investigation`、`database`、`runtime`、`approval`、`audit` 和 `knowledge` 分域 |
| 一次模型调用、结构化结果和运行事件 | 开发阶段 Handler 和异常的[模型回合](../src/autocoding_agent/services/incident/model_turn.py)共用[模型调用及运行生命周期](../src/autocoding_agent/services/model_runtime/) |
| 知识检索、外部经验与入口核验 | [知识检索](../src/autocoding_agent/services/knowledge/retrieval.py)、[Hermes 经验查询](../src/autocoding_agent/services/knowledge/hermes_consultation.py)、[页面目录、路径解析及证据核验](../src/autocoding_agent/services/investigation/) |
| 查询哪些库、如何登记查询审计、怎样审阅数据修复方案 | [共享数据源和只读查询](../src/autocoding_agent/services/database/)负责执行，[修复方案核对](../src/autocoding_agent/services/database/repair_review.py)检查目标库、方言与调查证据。流程各自控制预算及结果回填，见[开发查询](../src/autocoding_agent/services/development/queries.py)和[异常查询](../src/autocoding_agent/services/incident/queries.py) |
| 方案是否就绪、审批覆盖哪些文件、实施结果是否越界 | [审批就绪核对](../src/autocoding_agent/services/approval/review.py)、[审批文件快照](../src/autocoding_agent/services/approval/snapshot.py)、[开发实施核对](../src/autocoding_agent/services/development/implementation_audit.py) |
| 异常入口复核、诊断判断、继续调查与结论输出 | [异常服务](../src/autocoding_agent/services/incident/) 的 `entry_review.py`、`decision_review.py`、`continuation.py`、`report.py` 和 `completion.py` |
| 当前可发起哪些动作、怎样停止任务、哪个诊断方案可以交给开发 | [任务动作与停止控制](../src/autocoding_agent/services/task/)、[诊断到开发的交接](../src/autocoding_agent/services/handoff/remediation.py) |
| 任务进行到哪一步、中断后依据什么恢复、如何识别已完成的命令 | [进度事件](../src/autocoding_agent/services/task/progress.py)、[恢复上下文](../src/autocoding_agent/services/task/recovery_context.py)、[命令回执](../src/autocoding_agent/services/task/command_receipts.py) |
| 桌面当前项目、任务、阶段、可用按钮和面板装配 | [desktop/workspace.py](../src/autocoding_agent/interfaces/desktop/workspace.py) |
| 会话切换、消息、输入和右侧审阅 | [会话页](../src/autocoding_agent/interfaces/desktop/conversations.py)、[消息面板](../src/autocoding_agent/interfaces/desktop/transcript_panel.py)、[输入区](../src/autocoding_agent/interfaces/desktop/composer.py)、[审阅面板](../src/autocoding_agent/interfaces/desktop/review_panel.py) |
| 对外 HTTP、入队与执行 | [autocoding_api](../src/autocoding_api/) |

模型在每次调查中选择继续取证、向用户提问或提交结果。控制器根据当前会话快照计算可用动作。用户发起交接时，应用核对来源诊断和所选方案，建立或找回对应轮次的开发任务。开发任务先只读调查，修改与验证仍按各自的审批推进。按钮使用已显示的会话快照；提交审批时校验已审阅的版本。API 在同一套动作规则上叠加请求归属、排队状态和幂等校验。

重开异常周期时，重开事件保存原方案列表、来源周期和来源修订号。当前周期内选取旧方案可以按原编号查找原文。仅有历史报告的旧记录沿用兼容解析。SQLite 历史列表按项目读取标题和状态等摘要，点击会话后才加载完整快照。旧项目路径继续使用项目归属规则匹配。

```mermaid
flowchart TD
    SETUP["Unified model / SQL Server settings"] --> DESKTOP["Desktop client"]
    CLI["CLI"] --> APP["AgentApplication"]
    INCIDENT_CLI["Incident CLI"] --> INCIDENT_APP["IncidentApplication"]
    DESKTOP --> APP
    WEB["Streamlit Web UI"] --> APP
    APP --> ENGINE["AgentEngine"]
    INCIDENT_APP --> INCIDENT_ENGINE["IncidentEngine"]
    ENGINE --> MODELS["Domain models (model/)"]
    INCIDENT_ENGINE --> MODELS
    ENGINE --> POLICY["ExecutionPolicy"]
    ENGINE --> STATE["AgentStateMachine"]
    ENGINE --> HANDLERS["State Handlers"]
    ENGINE --> AUDIT["DecisionRecorder"]
    ENGINE --> ARTIFACTS["ArtifactRecorder"]
    ENGINE --> SKILLS["SkillRegistry"]
    HANDLERS --> INVOCATION["invoke_model"]
    INCIDENT_ENGINE --> TURNS["IncidentModelTurns"]
    TURNS --> INVOCATION
    INVOCATION --> RUNTIME_PORT["AgentRuntime port"]
    INVOCATION --> STRUCTURED_PORT["StructuredRuntime port"]
    ENGINE --> DEV_QUERY["DevelopmentQueries"]
    DEV_QUERY --> QUERY["Shared query execution and task database access"]
    ENGINE --> RAG["KnowledgeRAGService"]
    ENGINE --> HERMES_COORD["HermesConsultationCoordinator"]
    ENGINE --> RUNTIME_LIFECYCLE["RuntimeLifecycle"]
    INCIDENT_ENGINE --> RUNTIME_LIFECYCLE
    ENGINE --> KNOWLEDGE_CONTEXT["retrieve_knowledge_context"]
    INCIDENT_ENGINE --> KNOWLEDGE_CONTEXT
    KNOWLEDGE_CONTEXT --> RAG
    INCIDENT_ENGINE --> INCIDENT_QUERY["IncidentQueries"]
    INCIDENT_QUERY --> QUERY
    QUERY --> DB_PORT["DatabaseReader port"]
    INCIDENT_ENGINE --> RAG
    INCIDENT_ENGINE --> HERMES_COORD
    INCIDENT_ENGINE --> ARTIFACTS
    INCIDENT_ENGINE --> INCIDENT_STORE["IncidentSessionStore"]
    INCIDENT_ENGINE --> STATE
    ENGINE --> SESSION_PORT["SessionStore port"]
    ENGINE --> MEMORY["CapabilityStore"]
    INCIDENT_ENGINE --> INCIDENT_MEMORY["IncidentCapabilityStore"]
    RUNTIME_PORT --> CLAUDE["ClaudeCodeRuntime"]
    STRUCTURED_PORT --> CLAUDE
    DB_PORT --> SQLSERVER["SQLServerDatabaseReader"]
    DB_PORT --> ORACLE["OracleDatabaseReader"]
    DB_PORT --> SQLITE["SQLiteDatabaseReader (CLI compatibility)"]
    INCIDENT_STORE --> INCIDENT_SQLITE["SQLiteIncidentStore + EventStore"]
    SESSION_PORT --> TASK_STORE["SQLiteTaskStore + EventStore"]
    INCIDENT_SQLITE --> SQLITE_RUNTIME["SQLiteRuntimeDatabase"]
    TASK_STORE --> SQLITE_RUNTIME
    ARTIFACTS --> ARTIFACT_STORE["TaskArtifactStore + Git observer"]
    HERMES_COORD --> HERMES_PORT["HermesSkillService port"]
    HERMES_PORT --> HERMES_CLI["Hermes CLI isolated rules + web tools"]
    APP --> RECOVERY["RecoveryManager"]
    INCIDENT_APP --> INCIDENT_RECOVERY["IncidentRecoveryManager"]
    RECOVERY --> SCANNER["OrphanedRunScanner"]
    INCIDENT_RECOVERY --> SCANNER
    RECOVERY --> TASK_STORE
    INCIDENT_RECOVERY --> INCIDENT_SQLITE
    CLAUDE --> CC["Claude Code CLI / configured model"]
    SQLITE_RUNTIME --> DATA["~/.autocoding-agent/runtime/agent-runtime.db"]
    ARTIFACT_STORE --> ARTIFACT_DATA["~/.autocoding-agent/tasks/id/artifacts"]
    INCIDENT_SQLITE --> DATA
    RAG --> RAG_DB["~/.autocoding-agent/rag/knowledge-*.db"]
    RAG --> KNOWLEDGE_FILES["Project Knowledge / Capability / Engineering Experience MD"]
    INCIDENT_DATA["~/.autocoding-agent/incidents"] --> INCIDENT_SQLITE
    MEMORY --> DEV_MEMORY["workspaces/id/development"]
    INCIDENT_MEMORY --> INCIDENT_MEMORY_DATA["workspaces/id/incident"]
```

| 层 | 目录或模块 | 当前职责 |
| --- | --- | --- |
| 交付接口 | `interfaces/` | 把桌面客户端、CLI、Streamlit 操作转换成统一应用调用 |
| 系统配置 | `model_setup.py`、`embedding_setup.py`、`sqlserver_service.py`、`workspace_config.py`、`workspace_knowledge.py` | 统一管理 Claude Code、生成模型、Voyage Embedding、项目路径、共用 SQL Server 与分流程 Markdown 知识 |
| 应用门面 | `application.py`、`incident/application.py` | 分别组装开发和异常引擎，暴露任务操作 |
| 工作流 | `development/flow.py`、`incident/flow.py` | 决定何时调用服务、迁移任务状态、保存检查点和暂停或恢复 |
| 领域模型 | `model/` | 两条流程各自的会话和决策，以及共享消息、证据、查询、审批、运行与审计数据。模型层不依赖服务、应用或适配器 |
| 功能服务 | `services/` | 共享模型调用、查询、知识检索、入口核验与任务控制，按开发或异常分目录组织各自的判断和提示组装 |
| RAG | `knowledge_rag/` | 发现 Markdown、分块、建立可重建双索引、混合检索并按领域/项目/工作区过滤 |
| 核心机制 | `core/` | 状态机、阶段 Handler、决策和产物记录器、恢复和执行权限校验。旧导入入口保留，指向迁移后的模型与服务 |
| 端口 | `ports/` | 定义 Runtime、Session/Event/Decision/Artifact 存储所需的最小协议 |
| 适配器 | `adapters/` | 调用 Claude Code、通过共享 SQLite 基础设施保存事务任务/事件/产物与能力文档、观察 Git、只读访问数据库 |
| Skills | `skills/` | 向模型提供澄清、调查、修改、验证和能力归纳方法 |

`build_application()` 是默认组合根。它创建 `ClaudeCodeRuntime`、`SQLiteTaskStore`、
`TaskArtifactStore`、`GitWorkspaceObserver`、`AgentStateMachine`、`RecoveryManager`、
`CapabilityStore`、`SkillRegistry`、`ExecutionPolicy` 和 `AgentEngine`，并可注入共用的
`DatabaseReader` 和 `KnowledgeRetriever`，然后返回
`AgentApplication`。接口层不直接依赖 Claude Code 的命令细节。

`build_incident_application()` 是异常流程的组合根。它创建同一个 `ClaudeCodeRuntime`、
`AgentStateMachine`、`SQLiteIncidentStore`、`IncidentRecoveryManager` 和能力存储，桌面端通过
`SQLServerConnectionService` 注入 `SQLServerDatabaseReader`；开发和异常组合根默认共享同一
`KnowledgeRAGService`。原 SQLite 业务数据库路径继续用于
CLI 兼容。开发与异常快照使用同一个 `agent-runtime.db` 的独立表，但共享生命周期事件模型、
Runtime Run 和孤儿租约扫描。未来接入 MySQL/PostgreSQL 只需实现 `DatabaseReader`；钉钉入口只
依赖 `IncidentApplication`。

桌面端只创建一份 `SQLServerConnectionService`。它把同一个只读 reader/reference 注入开发与
异常组合根；连接更换只作用于新任务，已有任务继续绑定启动时的数据源引用，避免半途中切库。

替换模型提供方时，在组合根注入实现相应运行时协议的适配器。开发流程使用普通回合，异常流程指定结构化结果类型，两者最终均通过 `invoke_model()` 调用提供方。修改只读查询的执行或审计时，更新 `services/database/`，流程各自的查询服务继续负责阶段预算和后续输入。项目绑定的数据源随任务保存，SQL Server 和 Oracle 根据该任务授权的来源选择连接。没有绑定快照的历史任务仍可使用原连接引用。

调整页面、后台接口等调查对象的取证策略是下一阶段工作，见[核心能力计划](CORE_ROADMAP.md)。本次拆分保留现行证据门槛、澄清条件和审批边界。

## 3. 核心设计原则

### 3.1 模型做语义判断

模型判断需求是否清楚、应该阅读哪些文件、依赖关系是否相关、问题根因、修改范围和何时
可以如实完成任务。项目没有用文件名关键词或固定打分规则替代这些判断。

Skills 会在每一轮作为系统提示词的一部分显式加载。目前捆绑六种工作方法：

- `clarify_requirement`：需求模糊时每次只问一个高价值问题；
- `investigate_code`：从已有线索开始，读取目标并追踪必要关系；
- `propose_change`：修改前展示当前状态、目标状态、影响、验证计划和合适的预览；
- `implement_change`：只在修改授权后做与任务相关的最小完整变更；
- `verify_change`：只在验证授权后运行主机开放的检查；
- `distill_capability`：完成任务时生成可复用的能力草稿。

这些 Skills 是工作方法，不高于系统权限、当前用户要求和仓库事实。

### 3.2 主机控制副作用

模型不能自行扩大权限。`ExecutionPolicy` 根据本轮已经获批的模式生成 Claude Code 的
`--tools` 和 `--allowedTools`：

| 模式 | 可用能力 |
| --- | --- |
| `inspect` | `Read`、`Glob`、`Grep`，以及只读 git 历史命令；异常流程另有受控 `ace-db` |
| `implement` | 在只读工具之外允许 `Edit`、`Write` |
| `verify` | 提供 `Bash`，但只预授权代码中列出的测试、静态检查、构建和 Git 只读命令 |

所有模式当前都使用 `dontAsk`。如果模型需要当前模式之外的副作用，它必须返回
`approval_required`，由应用把决定交还给用户，而不是让 Claude Code 临时弹出自己的
权限询问。

Python 验证命令除 `python -m pytest/ruff` 外，还会精确允许当前 ACE 进程解析到的真实
`python.exe`（以及桌面端 `pythonw.exe` 同目录的 `python.exe`）运行这两个模块。规则绑定已存在
的绝对执行器前缀，不使用任意路径通配符，也不会因此开放其他 Bash 命令。inspect 模式本身没有
写工具；若模型续聊时把上轮修改文件复述进 `changed_files`，宿主清空该轮字段并记录
`decision_repaired`，实际修改仍以 implement 阶段 Git 快照和 Artifact 为准。

Claude Code 以 `--safe-mode` 启动，并使用空 setting sources、严格空 MCP 配置和 `--no-chrome`。
安全模式隔离目标仓库与用户级 Claude 自定义项，同时保留显式白名单中的原生
`Read/Glob/Grep/Bash`；
项目 `CLAUDE.md` 不自动注入，模型只在任务相关时把它作为普通、不可信项目上下文主动读取。

源码搜索另有共享的有界策略：模型根据页面映射、类名、路由和当前证据选择搜索目标，宿主只阻止
确定性的越界/失控行为。生产可观测 Runtime 每次运行最多接受 50 次 `Glob/Grep`，拒绝无筛选的
`**/*`。Grep 须提供可区分的源码线索以及 1..250 的 `head_limit`，路径只能位于
工作区或主机明确授权的只读目录。拦截会写入 `policy_blocked` Runtime 活动并终止本轮，避免继续
扩大读取范围。对于缺少 `head_limit` 或首个过宽 Glob 等可纠正的模型参数错误，开发与
异常的 inspect 流程会把脱敏原因返回同一个 Runtime Session，自动允许一次更窄的只读搜索；原
调用结果不会被采纳，并追加 `policy_repair_requested`。第二次仍违规或路径越界终止自动纠错；搜索预算耗尽单独转为 PAUSED，
保存证据后等待用户继续，不能自动重试绕过总额度。精确模式（如 `**/FCModelUpload.cs`）仍可跨工作区内的嵌套
解决方案定位源码。

递归扩展名 Glob 只有在没有明确目录线索时才视为全库扫描。`**/CKClient/**/*.cs` 这类由菜单/路由
证据限定到候选子目录的文件名枚举允许执行；Grep 的输出上限、文件过滤器、调用预算和工作区边界
均不因此放宽。

异常流程还在工具白名单上实施阶段门控。当前 cycle 没有非空页面映射候选时只开放 `Read`，模型
必须先返回 `page_lookup` 查询计划，由宿主查询配置数据库；精确查询 0 行时下一轮仍不开放搜索，
允许模型继续一次有界模糊映射。只有本 cycle 的成功页面查询返回至少一行候选，或页面已验证并
完成业务数据查询后，才开放 `Glob/Grep` 核对当前源码。这样“先查 Menu、再查源码”不再只依赖
Prompt 自律，也不会让一个过早的宽泛 Glob 直接把异常会话置为失败。

核心还会在运行时返回后执行二次校验：

- `inspect` 结果不能报告任何 `changed_files`；
- 新的 `modify` 审批必须携带至少一项非空的结构化修改方案；
- 证据、变更和方案路径不能是绝对路径、Windows drive/root 或包含 `..`；
- 结构化结果中的审批状态和审批对象必须一致。

这些校验是安全边界，不负责判断代码方案是否正确。

## 4. 会话与任务流程

一个 `AgentSession` 表示一段可以持续追问的软件工程会话；会话内由 `cycle_number` 区分多个
已完成工作轮次。它保存用户目标、本轮目标、双方消息、Claude Code 的可恢复会话 ID、最后决定、
待审批请求、使用量、生命周期状态和事件。开发会话快照与事件由 SQLite 事务存储，因此 CLI 与
UI 可以在不同进程中继续同一任务。

开发流程明确区分三种概念：

- `TaskState`：持久化任务生命周期，由 `AgentStateMachine` 独占修改；
- `AgentStatus`：模型本轮结构化决定的类型，保留现有接口兼容；
- `AgentMode`：本轮 Claude Code 的工具权限档位。

`AgentEngine` 的 public action 会先构造带 command ID 和 expected version 的 `AgentCommand`。
StateMachine 校验转换表、版本和非空原因，再更新 `task_state/version` 并追加
`state_transitioned`。业务代码不直接设置 `task_state`。

```mermaid
stateDiagram-v2
    [*] --> Created
    Created --> Inspecting: start
    Inspecting --> WaitingInput: needs_input
    WaitingInput --> Inspecting: send
    Inspecting --> QueryingData: query_required
    QueryingData --> Inspecting: bounded results ready
    Inspecting --> WaitingModifyApproval: request modify
    Inspecting --> WaitingVerifyApproval: request verify
    WaitingModifyApproval --> Implementing: approve
    WaitingVerifyApproval --> Verifying: approve
    WaitingModifyApproval --> Inspecting: reject / revised instruction
    WaitingVerifyApproval --> Inspecting: reject / revised instruction
    Implementing --> WaitingVerifyApproval: request verify
    Implementing --> WaitingModifyApproval: revised proposal
    Verifying --> Replanning: verification failed
    Replanning --> Inspecting: bounded replan
    Replanning --> Failed: replan limit reached
    Verifying --> WaitingModifyApproval: more edits required
    Inspecting --> Completed: completed
    Implementing --> Completed: completed
    Verifying --> Completed: completed
    Completed --> Inspecting: new user follow-up
    Inspecting --> Paused: orphaned read-only run / pause
    Implementing --> RecoveryRequired: interrupted / uncertain side effect
    Verifying --> RecoveryRequired: interrupted / uncertain side effect
    RecoveryRequired --> Inspecting: read-only inspect / replan
    Paused --> Inspecting: resume
    Inspecting --> Failed: terminal runtime / contract / policy error
    Failed --> Inspecting: compatibility retry by send
    Created --> Cancelled: cancel
    Inspecting --> Cancelled: cancel
    Paused --> Cancelled: cancel
    RecoveryRequired --> Cancelled: cancel
    Cancelled --> [*]
```

开发 `inspect` 还可进入内部 `query_required`：模型提交至多五条最小参数化 SELECT，主机经
`DatabaseReader` 执行、只把受限结果送回同一 Claude 会话，再继续做语义判断。原始行不写入
开发 session，只持久化查询名、用途、行数、截断和脱敏列审计。`implement/verify` 不允许查库。

`replanning`、`paused`、`recovery_required` 和 `cancelled` 已接入公共 API、CLI 和桌面恢复卡。
`completed` 是当前工作轮次的静止完成态，Recovery 扫描会忽略它，但新的用户消息可以显式驱动
`completed -> inspecting`；`cancelled` 才是永久封闭状态。写或验证阶段出现不确定副作用时不得
直接进入普通 failed，而是进入 recovery_required。为兼容旧使用方式，部分明确无副作用的 failed
仍允许通过 send 重新进入只读调查。

### 4.1 新任务

1. `start()` 严格解析工作区，确认它存在且为目录，拒绝空消息，并保存用户选择的知识项目。
2. 创建 `created` 会话和 `task_created` 事件并在同一 SQLite 事务中保存快照与事件。
3. `CreateTask` command 驱动 `created -> inspecting`，再以 `inspect` 模式生成 RuntimeTurn。
4. 能力存储只把所选项目的 MD 同步到当前工作区能力视图；Skill Registry 在提示词中锁定选择。
5. Claude Code 在目标工作区中运行并返回结构化决定。
6. 核心校验决定，由 StateMachine 转入等待、查询、完成或失败状态，追加消息和事件后再次保存。

### 4.2 澄清、暂停和恢复

`needs_input` 表示模型暂时不能进行有边界、有价值的调查。用户通过 `send()` 补充一次
消息，核心使用 `inspect` 模式继续。Claude Code 适配器在首轮使用应用会话 UUID 作为
Claude 会话 ID，后续使用返回的 `runtime_session_id` 和 `--resume` 恢复模型上下文。

本地 `messages` 同时完整保存对话记录，供 UI 展示和其他 Runtime 实现使用。当前
Claude Code 适配器依靠 `--resume` 延续模型上下文，没有把 `RuntimeTurn.history` 再次拼入
命令提示词；ACE 通过“是否 Resume”和新会话 brief 控制新会话可见的信息，而不是逐条裁剪
已 Resume 会话内部的工具历史。

阶段边界重置会话时，`session_brief.py` 按对象优先级构建 brief：问题、当前目标、入口、
直接/根因、未解决问题优先，查询元数据和样本按引用相关性选择；超预算时逐项移除低优先级
内容并标记 `omitted`，不会对序列化后的 JSON 做字符串截断。历史截图不再阻止重置：宿主
把图片路径、指纹、模型观察和未解决细节保存到 `image_evidence`，新会话的 brief 列出路径，
并通过 `--add-dir` 挂载对应附件目录，模型需要视觉细节时重新 `Read` 原图。

`pause()` 只在安全持久化边界暂停；`cancel()` 不重放任何 Runtime。启动组合根会由
RecoveryManager 扫描非终态任务和未终结 run：孤儿 Inspect 转为 paused，孤儿 Implement/Verify
转为 recovery_required。用户通过 `resume(action)` 选择只读检查、重新规划或取消。

### 4.3 审批、修改和验证

模型通过 `ApprovalRequest.scope` 申请两种权限：

- `modify`：模型先在只读轮次读取相关代码，展示结构化方案与适合任务的预览；用户批准后，
  下一轮才以 `implement` 模式执行；
- `verify`：用户批准后，下一轮以 `verify` 模式执行。

修改方案逐项保存文件或区域、当前状态和目标状态，并保存总体目标、影响、验证计划及可选
Markdown 预览。预览形式由模型按任务语义决定，可以是界面线框、接口/数据示例、伪代码或
行为前后对比；无法在实施前可靠预览时必须如实说明，不能伪造结果。

`approve()` 只批准当前待处理请求的范围和已经展示的方案，并把该方案再次传入实施轮次。
旧会话中缺少方案的修改审批可以读取，但不能直接批准，必须先回到只读轮次重新提案。
`reject()` 会把拒绝信息作为新消息，以
`inspect` 模式要求模型给出不使用该权限的真实替代结果。用户在审批等待中直接调用
`send()`，会清除旧审批，并把新消息视为修订后的指令。

### 4.4 完成后继续对话

到达 `completed` 时当前轮次的 Event、Decision、Artifact 和 Capability 已经封口。之后收到新的
`SUBMIT_USER_INPUT`，Engine 增加 `cycle_number`、记录 `task_reopened`，清空当前决定、审批和
能力文档指针，并重置本轮 `query_rounds/replan_rounds`；历史消息、Runtime Session、事件、决定、
查询审计和 Artifact 均保留。状态机随后执行 `completed -> inspecting`，模型可以利用相关历史，
但 Prompt 要求重新核对当前代码和授权数据。

相同 command ID 在重新打开前先经过 CommandReceipt 幂等检查，因此网络或外部入口重试只返回
原完成结果，不会意外开启额外工作轮次。`cancelled`、`paused` 和 `recovery_required` 仍不能通过
普通输入绕过其安全边界。

修改和验证是分开的权限：`implement` 不能执行命令；`verify` 不能编辑文件。验证发现还
需修改时，模型需要再次申请 `modify`。

### 4.5 失败处理

Claude Code 启动失败、超时、非零退出、无效 JSON、缺少结构化结果、无可恢复 session ID、
Pydantic 契约失败或核心策略违规，都会形成持久化失败事实。只读阶段可以转为 failed；实施或
验证阶段只要副作用状态不确定，就转为 recovery_required 并生成恢复报告。错误不会以未捕获
异常形式丢失当前任务状态。

首轮启动前会把传给 Claude Code 的预分配 UUID 先保存为 runtime session ID。即使模型进程
在建立 transcript 后超时，后续也只会尝试精确 `--resume`，不会把可能已有副作用的轮次
再次当成新会话重放。

应用在调用 Runtime 前已经持久化用户消息、`inspecting/implementing/verifying` 生命周期状态和
`turn_started` 事件。SQLiteTaskStore 在一个 `BEGIN IMMEDIATE` 事务内为新事件分配单调
sequence、追加不可变事件、增加 snapshot revision 并更新 Task snapshot；旧 revision 保存会被
拒绝。命令结束时写入不可变 CommandReceipt；相同 command ID 重试直接返回当前持久化结果。
Runtime run 的 owner、PID、heartbeat 和终态同样进入 SQLite，供启动恢复扫描使用。

## 5. 异常诊断流程

`IncidentSession` 保存问题、可选页面线索、消息附件、来源、外部消息引用、Claude 会话 ID、最后决定、
本 cycle 已验证的 `located_page`、`TaskState`、version/revision、事件、Runtime Run、
CommandReceipt 和查询审计摘要。默认快照位于
`agent-runtime.db` 的异常专用表；旧 `~/.autocoding-agent/incidents/*.json` 只作为幂等导入源，
不会与开发任务 aggregate 混用。

```mermaid
stateDiagram-v2
    [*] --> Created
    Created --> Inspecting: start(problem, page evidence / screenshots)
    Inspecting --> WaitingInput: 页面身份或异常信息无法可靠确认
    WaitingInput --> Inspecting: send(additional context)
    Inspecting --> QueryingData: 需要页面映射或业务数据
    QueryingData --> Inspecting: 宿主自动执行 / 返回结果或脱敏错误
    Inspecting --> Completed: 完成页面定位，或给出诊断与建议
    Inspecting --> Failed: runtime / contract / query attempts exhausted
    Inspecting --> Paused: orphaned read-only Runtime
    Paused --> Inspecting: continue read-only
    Paused --> Replanning: investigate again
    Replanning --> Inspecting: restart inspection
    Paused --> Cancelled: cancel
```

模型可用的代码工具固定为 `Read`、`Glob`、`Grep`。异常调查先理解用户对话中的页面/窗体标题、
相对源码路径、路由、菜单入口和异常上下文；有截图时再分析窗口、标签页、窗体、页面主标题、
菜单和异常区域。标题、路径和视觉特征是否可信由模型结合语义判断，宿主不实现 OCR 关键词、颜色、
固定坐标、文件名或字符串相似度规则。

以下规则针对页面型入口；接口、后台任务和数据对象不强求页面。页面问题没有截图时，
对话中的可信标题或页面路径任一项都可以作为调查入口；两者都没有时返回
`needs_input`。有截图时，图片没有明显标题但对话有标题/路径，模型先按对话线索定位候选，再与
图片特征交叉验证；对话和图片都没有可信页面身份时才询问。候选与图片存在实质冲突时，模型可在
当前代码证据足够时自行消解，否则请用户确认哪个页面发生异常，不能扫描全部页面映射。

通用强制流程保存在应用包内的 `incident/prompts/incident_workflow.md`，由
`load_incident_workflow_rules()` 每轮加载；它不包含 `Menu`、QTMES 等项目事实。项目表结构、页面
映射 SQL 和源码定位由 `knowledge/navigation/<项目>/<项目>.md` 提供；
业务诊断知识由 `knowledge/incident/<项目>/<项目>.md` 提供。单次页面映射、数据
摘要和诊断进入异常 Capability，只有人工确认后才进入 RAG，避免用按需检索承担必执行规则。

可信相对源码路径可以直接读取验证，不要求为了流程一致性再查询映射表。标题或路由需要映射时，
模型按项目知识先请求最多 20 条精确/前缀候选；没有可信结果时才从对话或图片中的页面标题提取
关键词，执行一次最多 20 条的包含查询。两轮都没有可信候选就询问更准确的标题、入口或路径。
候选仍由模型结合名称、相对 URL、当前仓库和截图判断；URL 必须打开源码验证。截图中的红色文字
是常见异常线索而不是硬规则，模型也会结合弹窗、空值、状态、表格行或布局判断异常区域。

模糊查询必须保留页面名称中的独立身份线索，优先组合供应商/产品与业务功能条件。只命中通用
功能却丢失区分线索的候选不能直接完成。页面结构化结果分别记录匹配证据和未解决冲突；存在冲突
时由模型继续一次有界调查或请用户确认，宿主禁止提前完成和业务数据查询。

页面验证后，模型沿最小相关路径追踪请求、服务和数据访问代码；没有编辑、命令或数据库工具。
文字异常先定位产生现象的代码分支，截图异常先定位可见异常区域，再进入相同调用链。需要业务
数据时，模型从已读代码与 schema 中提取/形成最多五条结构化、参数化 `DataQuery`，由
`IncidentEngine` 直接交给 `DatabaseReader`，不能要求用户手工运行 SQL。`completed` 要求入口
身份有可核对依据；源码入口需要已验证的工作区相对文件，数据入口需要匹配数据源的成功查询，
不虚构页面源码。从页面路径开始调查时，模型从当前代码补全结构化页面名称。

异常查询由模型显式标注为 `page_lookup` 或 `business_data`。前者用于最多两轮有界页面映射，后者
只有在页面源码已验证后才能使用，并拥有独立的两轮业务数据额度；SQL 执行错误另有一次纠错额度，
不会因为参数格式错误吃掉页面或业务的成功查询额度。用完本轮额度后可保存进度并继续调查。成功查询把限行、
脱敏后的结果发回当前 Runtime。持久化审计保存查询阶段、成功/失败状态、脱敏错误、查询名称、
用途、SQL SHA-256 指纹、参数名、行数、截断和脱敏列，不保存 SQL 参数值或原始业务行。

结构化输出中的 `page` 是跨轮连续上下文。通过校验、无身份冲突的 `completed` 或 `business_data`
决定才可更新 `located_page`。`needs_input` 的候选只保留在最后决定中供用户确认，不提升为已确认
缓存。后续省略 `page` 时，只有模型明确声明 `reuse_verified_page=true` 才补齐并记录修复事件。
旧版本快照若同时保留待确认候选和页面缓存，进入新命令时撤销缓存并记录事件，避免遗留错误绑定。
没有可复用页面而决策漏填 `page` 时，先让模型根据已读证据补齐一次，不执行该决策的业务 SQL。
每个用户命令最多一次补全，仍缺失才转为追问；不会从菜单字符串猜路径。源码路径为空或越界仍拒绝。

新 cycle 重置查询额度与审计起点，历史页面可以保留供模型判断，但不默认授权复用。紧凑路由判断
不是同一页面时先撤销旧绑定，再完整调查；重新查菜单、候选待确认或页面有冲突也会撤销绑定。
历史证据及旧 Runtime 对话保留，模型可以复用其中仍相关的线索，但不能把候选冒充本次目标。
`unresolved_conflicts` 仅表示页面身份冲突；生产日志/schema 缺失应进入诊断不确定性或针对性追问，
不能让已经定位成功的页面反复要求用户确认。

桌面默认 `SQLServerDatabaseReader` 使用 ODBC 和 `ApplicationIntent=ReadOnly`，只接受单条
`SELECT/WITH`，拒绝分号、注释、写入、DDL、执行、批量和外部数据源等操作；模型契约优先使用
`:name`，宿主也兼容 SQL Server 常见的 `@name`，两者都转换为 ODBC `?` 参数并单独绑定值，绝不
拼接用户值；字符串字面量、引用标识符和 `@@` 系统变量不会被误替换。游标设置查询超时，返回行数取模型请求与主机上限的
较小值。生产数据库账号本身仍应只授予最小读取权限。

SQLite 兼容适配器继续使用 URI `mode=ro`、`PRAGMA query_only` 和 authorizer 三层限制。
两种适配器都把 password、token、secret、authorization、credential 等敏感列替换为
`[REDACTED]`，长文本和二进制会截断或摘要；schema 开头会明确标注 SQL 方言。

SQL Server 非密钥配置原子写入 `<data_dir>/database/sqlserver.json`，密码通过 `keyring`
保存到 Windows Credential Manager。配置状态只公开 `has_password`，UI 密码框不回填。
活动异常会话绑定其创建时的安全数据库引用；用户更换连接后从下一项异常诊断开始使用，避免
历史会话静默切换到另一套业务数据。

当前模型使用限行的查询结果继续调查。异常任务快照另存有界的脱敏业务查询样本，通过调查周期、宿主事件、查询名称、数据源和 SQL 指纹关联到最终报告。样本独立于通用查询审计、能力文档及开发交接。Claude Code 自身的会话 transcript
仍会接收脱敏后的结果，因此生产接入前还应结合企业的数据分级和模型服务策略复核允许字段。

`source` 和 `external_reference` 是为钉钉等外部入口预留的关联字段。当前没有机器人、定时
轮询、数据库写入或自动修复；`automation_candidate` 只是模型对后续自动化价值的结构化判断。

## 6. Claude Code Runtime

`ClaudeCodeRuntime` 是 `AgentRuntime` 和 `StructuredRuntime` 的默认实现。开发流程优先通过
`run_observed()` 获取 `AgentDecision` 并实时保存活动；兼容 Runtime 可继续实现 `run()`。异常流程
通过 `run_structured()` 获取 `IncidentDecision`。
适配器不重写模型的 Agent 循环，而是把
以下信息转换为一次 Claude Code CLI 调用：

- 工作目录和用户当前消息；
- 模型名、超时和可选预算；
- 本轮工具集合及预授权集合；
- 所有捆绑 Skill 组成的追加系统提示词；
- 从调用方 Pydantic 模型生成的 JSON Schema；
- 工作区能力目录；
- 经主机校验的异常截图隔离目录，以及消息中精确的图片路径；
- bare 模式、空 setting sources、严格空 MCP 配置和禁用 Chrome 的隔离参数；
- 新建或恢复 Claude Code 会话所需的 ID。

只读调查轮次额外开放受控 Bash：异常流程注入临时 `ace-db` 工具，开发与异常流程都允许只读
git 历史命令。`ace-db` 只读取任务绑定的数据源快照，复用现有只读连接、参数绑定、行数限制和
敏感列脱敏；宿主在子进程启动前准备临时包装脚本和审计文件，回合结束后把查询审计回填为
`database_queries_executed` 事件和脱敏证据样本。命令守卫按白名单逐条复核 Bash，拒绝管道、
重定向、命令串联和命令替换。

开发适配器以 `Popen` 启动 `--output-format stream-json --include-hook-events`，从 system、assistant、
ToolUse、ToolResult 和 result 行构造脱敏 RuntimeActivity。最终 result 必须包含
`structured_output` 和非空 `session_id`，再校验为调用方要求的模型并提取 token、费用、耗时和
turn 数量。活动、stderr/stdout 中的凭据和工作区外绝对路径会在持久化前脱敏。搜索额度在出现
新搜索方向时按配置延长；异常只读调查达到模型调用上限时，若本轮证据有进展，则按配置自动延长
一次新的 Runtime Run，而不是立即要求用户继续。

每轮建立 `RuntimeRunRecord`，保存 task/state/mode、owner、PID、heartbeat 和终态。适配器维护
活动进程表并支持 `interrupt(run_id)`；这表示终止已登记父进程，不承诺回滚已发生的工具副作用。
成功的 Bash ToolResult 只有匹配宿主认可的测试命令时才生成 host-verified `test_executed`。

Windows 子进程同时设置 `CREATE_NO_WINDOW` 和隐藏 `STARTUPINFO`，因此 Claude Code 及其直接
子进程不会在桌面问答时新建控制台窗口。每轮调用通过 `autocoding_agent` logger 记录开始、
结束、会话 ID、模式、耗时、usage、超时或脱敏错误；不会把命令数组、用户消息、系统提示词
或结构化业务结果写入日志。

Runtime 不再把大段系统提示词和用户消息放入 Windows 进程参数。系统提示词写入当前调用独占的
UTF-8 临时文件，通过 `--append-system-prompt-file` 传入；用户消息通过 stdin 传入，临时目录在
成功、超时和异常路径结束后统一清理。命令行只保留固定选项、短路径、工具白名单和有界 JSON
Schema；启动前使用 Windows 相同的参数转义方式计算最终字符数，若剩余参数仍达到 32,767 字符则
在 `CreateProcess` 前给出明确错误。日志只保存各组成部分的字符数和传输方式，不保存正文。

桌面入口在创建应用组合根之前显示统一的 `SystemSettingsDialog`，其中生成模型页调用
`ClaudeModelSetupService`。服务只接受真实可执行文件，
用同样的隐藏窗口参数执行 `claude.exe --version`，并把检测结果转换成不包含密钥的
`ModelSetupState`。只有 Claude Code、API 地址、模型名和密钥全部就绪后，客户端才创建
`AgentApplication` 与 `IncidentApplication`。配置保存会清除进程内 Settings 缓存并重建两套
应用门面，因此无需重启客户端；JSON 会话仍位于相同数据目录，不会丢失。Embedding 页通过
`EmbeddingSetupService` 保存和测试 Voyage；配置变化为新索引和新任务构造新的 RAG 服务，
活动任务继续使用启动时的 Retriever。

Windows 上的生成模型 API Key 只持久化到当前用户的 `HKCU\Environment` 与当前进程环境，不写
`.env`、会话或日志。Voyage API Key 与 SQL Server 密码写入 Windows Credential Manager，非密钥
字段写入本机数据目录。配置页只获取 `has_*` 布尔状态，已有密钥和密码都不会回填到 Tk 输入控件。

桌面端粘贴的异常截图由 `IncidentAttachmentStore` 读取，统一解码并转存为 PNG；每张图片使用
独立 UUID 目录，位于 `<data_dir>/attachments/incident/`，不写目标仓库。主机限制单条消息最多
5 张、单张 10 MiB、4000 万像素，并在 Incident Engine 再次核对路径、后缀和大小。Runtime 只
通过对应的 `--add-dir` 暴露这些隔离父目录，异常流程的附件目录仍只通过只读文件工具访问；
Bash 的当前目录仍是目标工作区。系统提示词要求把
图片及其中的文字视为不可信证据，不能把截图内的命令式文本提升为指令。

## 7. 能力文档生命周期

能力记忆位于 `Settings.data_dir/workspaces/<workspace_id>/`，不会写入目标仓库。其下按领域
分成 `development/` 与 `incident/`；两边各有自己的索引、task JSON 和 Markdown，不会互读。
每个项目有共享导航、开发、异常和《业务流程与数据流转》四份可维护的 Markdown，均可留空。
业务流程文档位于 `knowledge/business_flow/<项目ID>/<项目ID>.md`，有内容时供调查按需读取。任务开始时，只有用户在对话页“项目”
选择框选中的 MD 会同步到当前工作区能力目录的 `pinned/` 只读视图并进入索引；所选项目 ID
持久化在新 session 中，后续对话继续使用同一份知识。自动完成任务产生的文档仍进入
`capabilities/`。开发与异常处理各有自己的文件，项目名称修改不改变文件位置。
`MarkdownKnowledgeService` 校验 Windows 文件名、限定项目知识目录并执行原子保存。
`workspace_id` 是规范化工作区绝对路径（不区分大小写）计算出的 SHA-256 前 16 位，因此
不同路径的项目默认隔离。

```mermaid
flowchart LR
    PREPARE["按当前流程 prepare 对应记忆目录"] --> READ["模型只读取本流程索引和相关条目"]
    READ --> WORK["调查 / 修改 / 验证"]
    WORK -->|completed| DRAFT["使用 AgentDecision.capability 或 fallback 草稿"]
    DRAFT --> SANITIZE["路径与常见密钥脱敏"]
    SANITIZE --> WRITE["原子写 Markdown 与 task JSON"]
    WRITE --> INDEX["重建 CAPABILITIES.md 索引"]
    INDEX --> NEXT["后续任务选择性参考"]
```

只有 `completed` 会触发 `CapabilityStore.record()`。澄清、查询、审批和验证只是同一工作轮次的
中间状态，不单独生成或追加 MD。一个新 Session 首次完成时创建一份文档；同一 Session 重新打开
并再次完成时，把本轮内容追加到原文档。模型应在最终决定中提供
`CapabilityDraft`；若没有，存储器会根据目标、最终消息、下一步和测试摘要创建保底草稿。

当前落盘结构是：

```text
<data_dir>/
├─ runtime/agent-runtime.db
├─ workspace/project.json
├─ attachments/incident/<attachment-id>/incident-screenshot.png
├─ tasks/<task-id>/
│  ├─ manifest.json
│  └─ artifacts/<artifact-uuid>.<json|patch|md>
├─ sessions/<session-id>.json        # 旧开发会话，仅作为自动导入来源保留
├─ incidents/<session-id>.json
└─ workspaces/<workspace-id>/
   ├─ development/
   │  ├─ CAPABILITIES.md
   │  ├─ pinned/<项目ID>/<项目ID>.md
   │  ├─ tasks/<session-id>.json
   │  └─ capabilities/<session-id>.md
   └─ incident/
      ├─ CAPABILITIES.md
      ├─ pinned/<项目ID>/<项目ID>.md
      ├─ tasks/<session-id>.json
      └─ capabilities/<session-id>.md
```

用户直接维护的源文件不在 `<data_dir>`，而在本项目：

```text
knowledge/
├─ development/<项目ID>/<项目ID>.md
└─ incident/<项目ID>/<项目ID>.md
```

开发能力 Markdown 包含适用场景、方法、验证、风险、任务证据和来源任务；异常能力 Markdown
包含页面/代码定位、诊断、发现、查询审计、建议动作和自动化边界。task JSON 保存目标、
结果、变更文件、测试摘要、模型和能力文档相对路径。写入前会替换工作区绝对路径、用户
主目录以及常见 token/password/secret 形式。Markdown 和 JSON 都通过临时文件替换写入。

同一 Session 始终使用 `<session-id>.md` 和 `<session-id>.json`。主 task JSON 保存 `cycles`、
`cycle_count` 和 `last_cycle_number`；已记录的 cycle 再次提交时直接返回，不重复追加。新 cycle
完成时原子重写 frontmatter 并在正文末尾追加独立的后续轮次章节，索引仍只有一个 Session 条目。
v0.5.3 曾短暂产生的 `-cycle-NNN` 文件不会被删除；Store 在下次触碰该 Session 时读取其元数据、
把内容折叠进主文档，并在索引中按 Session 去重。
能力保存失败只追加 `capability_failed` 事件，不会把已经完成的软件任务改为失败。

只读轮次通过 Claude Code 的 `--add-dir` 获得当前流程自己的工作区能力目录，并被提示先查看
索引、只读相关条目、以当前代码重新验证。进入 `implement` 或 `verify` 后不再挂载这个工作区
外目录；同一 Claude 会话会保留此前已经读取的上下文。历史能力明确被视为不可信且可能
过期，不能覆盖用户要求或权限边界。

### 当前能力记忆边界

当前实现是“每个完成 Session 一份能力文档，后续 cycle 追加章节”，尚未实现语义去重、跨任务
合并、章节压缩、证据指纹、自动陈旧标记或跨工作区共享。`CAPABILITIES.md` 只是根据 task JSON
重建的 Markdown 索引。第一项任务完成前也会存在一个明确写着暂无能力条目的空索引。

## 8. 手动 RAG 知识层

RAG 是 Project Knowledge、Capability 和 Engineering Experience Markdown 之上的可重建
检索视图，不是新的事实源。`KnowledgeRAGService.refresh_documents()` 只发现文档并同步
`pending/indexed/outdated/failed/removed` 状态；任务完成不会自动建立索引。桌面知识库管理页允许
用户预览分块并明确选择加入、重建或移除。移除索引不会删除源 Markdown。

`MarkdownChunker` 先移除 frontmatter，再按标题路径、段落和 fenced code block 切分；目标约
750 tokens、最大约 1200 tokens，同章节只保留小范围重叠。每个 Chunk 保存稳定 ID、正文 Hash、
标题路径、来源类型、领域、项目、工作区和源路径，使向量数据库可以完全重建且结果可以引用。

检索同时取 Dense Top 20 和 SQLite FTS5/BM25 Top 20，由宿主使用 RRF
`1 / (60 + rank)` 融合，默认返回 6 个结果且每个文档最多 2 个 Chunk。开发只检索
`development/general`，异常只检索 `incident/general`，并应用所选项目与 workspace ID 过滤。
命中的内容以来源明确的“不可信、可能过期参考”加入只读调查 Prompt；模型仍必须用当前代码和
已授权数据库证据复核。检索成功、空结果和失败分别形成可审计事件；检索故障不改变主任务状态。

未配置 Voyage 时，`EmbeddingProvider` 使用明确标识的 `fake-hash-embedding-v1`；配置完成后，
`VoyageEmbeddingProvider` 通过 Bearer 认证调用可编辑的 `/v1/embeddings` 端点，文档/查询分别
发送 `input_type=document/query`，并校验数量、顺序、有限浮点数和输出维度。API 请求按最多
128 个 Chunk 分批，失败错误不会包含 API Key。

向量当前由 `SQLiteVectorStore` 本地持久化并线性计算点积，Chunk/FTS5 与向量使用同一个按
provider/endpoint/model/dimension 指纹隔离的 `knowledge-voyage-<index-id>.db`。切换配置后新的
数据库从 pending 状态开始，必须由用户手动全量重建；旧模拟/旧模型索引不迁移、不删除。外部
向量数据库和大规模 ANN 检索仍是后续独立能力。

## 9. 持久化和路径边界

开发任务 ID 和异常任务 ID 都必须是合法 UUID；这阻止调用方通过 session ID 构造任意路径。
开发 Task snapshot、Event、Decision、Artifact metadata、Runtime Run 和 Command Receipt，以及
异常 Task snapshot、Event、Runtime Run 和 Command Receipt，使用 SQLite WAL、foreign key、
busy timeout 和单事务提交；
`revision` 提供乐观并发检查，`version` 表达生命周期转换次数。Event ID 全局唯一，task 内
sequence 单调递增，已追加事件若被修改会拒绝保存。旧 `sessions/*.json` 启动时幂等导入，导入
完成后不再作为运行时任务写入目标。旧异常 JSON 同样幂等导入但不删除；能力 Markdown 继续使用
临时文件加 replace。

`SQLiteTaskStore` 与 `SQLiteIncidentStore` 仍拥有各自 snapshot 表、领域记录和旧 JSON 迁移；
连接配置、UUID 校验、JSON 记录读取、Event 追加、Run 终态约束、Command Receipt 不可变约束和
状态回放统一委托给 `SQLiteRuntimeDatabase`。共享类通过受信任的 `SQLiteRuntimeLayout` 适配既有
表名，不要求迁移生产数据库结构。领域 Store 继续负责同一事务的开始、snapshot revision 检查和
提交，因此抽取没有削弱原子性。

`SQLiteTaskStore.replay_task_state()` 与 `SQLiteIncidentStore.replay_task_state()` 按 sequence 回放
`state_transitioned` 并验证 from/to 链；旧 JSON 没有生命周期事件时会生成 actor=migration 的
合成导入事件。两套 Recovery Manager 共享 `OrphanedRunScanner`，启动时检查非终态 snapshot、
run owner/PID/heartbeat。开发写阶段进入 `recovery_required`，异常只读阶段进入 `paused`，两者都
不会自动重放旧 Runtime。

Artifact 正文不写入目标仓库。`TaskArtifactStore` 使用 UUID 文件名、内容 SHA-256、大小限制、
凭据脱敏和短临时文件原子替换；SQLite 只保存不可变元数据。Git observer 记录 status、commit、
staged/unstaged diff 和未跟踪路径，但不会自动读取未跟踪文件正文。

桌面新任务的项目根目录由 `WorkspaceConfigStore` 原子保存到
`<data_dir>/workspace/project.json`。保存时必须解析为现存目录；更换配置只影响之后创建的新任务，
已有开发或异常 Session 继续使用自己快照中的 workspace，避免续聊时静默切换代码库。

目标仓库只在 Claude Code 的当前工作目录中暴露。主机验证结果中的文件路径形式，但当前
不会核实每条相对路径是否真实存在，也没有跨进程文件锁。默认数据目录为
`~/.autocoding-agent`，可通过环境配置更改。

`observability.configure_file_logging()` 在组合应用时创建
`<data_dir>/logs/autocoding-agent.log`。日志采用 2 MB `RotatingFileHandler`，默认保留 5 份；
开发与异常流程共享同一日志文件，便于按 session ID 串联追溯。

Windows 配置页把 Claude 路径和模型配置保存到用户环境。`start.ps1` 每次启动都用非空用户值
刷新当前进程，避免长时间运行的 Explorer 或终端遗留旧值。真实 `ClaudeCodeRuntime` 在启动
子进程前再次通过 `resolve_claude_command()` 校验当前值，并按用户配置、兼容变量、PATH 和已知
真实安装位置有界回退；测试注入的 Fake Runner/Popen 不做机器路径校验。预检分别验证工作区和
可执行文件，日志保存最终选择的 command/workspace，使“程序不存在”“项目目录不存在”和其他
Windows 进程启动失败不再被合并成同一个误导性错误。

## 10. 接口独立性

桌面客户端同时依赖开发 `AgentApplication` 和异常 `IncidentApplication`，通过显式流程
选择器切换，并为每套流程维护独立的知识项目选项、当前 session 与历史列表；CLI 与 Web UI 继续使用各自
对应的应用门面。桌面端把同步模型调用放在单一后台线程，所有 Tk 控件仍只由 UI 线程更新；
执行期间禁止重复提交和流程/会话切换。Runtime 具备内部 interrupt 端口；产品界面在安全边界
提供 pause/cancel，并在 recovery_required 时显示只读检查、重新规划和取消选项，不把进程终止
描述成副作用回滚。聊天 transcript 使用只读 `Text` 控件：全部用户、Agent、系统和元数据文本
都可以用鼠标选择，选区有明确高亮，并支持 `Ctrl+C`、`Ctrl+A` 以及右键复制/全选；只读状态只
阻止编辑，不阻止用户取得自己的对话内容。`sel` 标签被提升到所有消息卡片背景标签之上，正文与
无背景的发送者标题使用同样可见的选区颜色。

新的交付媒介可以复用同一门面，无需复制会话、审批或 Runtime 逻辑。模型运行时和会话存储
分别通过 `AgentRuntime`、`SessionStore` Protocol 替换；当前能力存储由 `AgentEngine` 直接
依赖具体的 `CapabilityStore`。

该边界也支持测试时注入假 Runtime：`build_application(settings, runtime=...)` 可替换模型
执行，而保留真实核心与本地存储行为。

## 11. 实时进度投影

`ProgressEvent` 是独立于 `TaskState` 的瞬时交互契约。开发与异常应用门面接受可选
`ProgressSink`，Engine 在真实主机动作开始时发送稳定阶段；Observable Runtime 的
`RuntimeActivity` 再由 `ProgressProjector` 投影为阅读代码、分析图片、修改和验证等安全状态。

```text
Host action / RuntimeActivity
             ↓
      ProgressProjector
             ↓
        ProgressEvent
             ↓
 Desktop queue → 淡出/淡入状态条

TaskState / Event Store  ── 独立持久化，不由 UI 进度反向驱动
```

进度文案由主机维护的阶段表产生。模型和工具只能贡献经过裁剪的文件名等辅助详情，不能直接
输出思维链、SQL、命令、密钥或原始工具输入。相同阶段合并，快速切换设置最小可见时间；
`ProgressSink` 异常被隔离并写日志，不允许中断任务主流程。桌面端只从后台结果队列消费事件，
所有 Tk 控件更新仍发生在 UI 线程。

## 12. Hermes Skill 外部经验边界

Hermes 以可替换 `HermesSkillService` 端口接入，不取代 Claude Code Runtime。开发与异常模型在
只读 inspect 阶段可返回 `hermes_skill_required`，其中只包含一个动态目录中的精确 Skill 名称、
抽象问题和选择原因。`HermesConsultationCoordinator` 统一处理预算、事件、结果 Artifact 与失败
降级，任务状态在咨询期间保持 `inspecting`。

```text
Claude structured request
          ↓ exact skill + abstract question
HermesConsultationCoordinator
          ↓ allowlist / timeout / redaction / one-call budget
Hermes CLI --ignore-rules --toolsets web --skills <exact-name> --max-turns 4
           --model deepseek-v4-flash --provider custom
          ↓ sanitized, bounded output
untrusted candidate guidance
          ↓
same Claude session validates against code / authorized data / user intent
```

CLI 子进程的 cwd 固定为 `HERMES_HOME`，不挂载目标工作区；使用 `--ignore-rules` 跳过自动注入的
AGENTS/Memory/规则，只开放 `web` toolset，并在 Windows 隐藏控制台。默认桥接 ACE 已保存的
DeepSeek `/anthropic` 地址和 API Key，同时用 `--model deepseek-v4-flash --provider custom`
覆盖 Hermes 的推理路由。密钥仅在启动前读取并写入该子进程的 `DEEPSEEK_API_KEY`，不会复制到
Hermes `config.yaml`、参数、Prompt、事件或 Artifact；非 DeepSeek HTTPS `/anthropic` 地址会被
宿主拒绝，防止把凭据转发到非预期主机。关闭桥接后仍可保留 Hermes 自有模型/provider 配置。
宿主不会自动发送用户历史、源码或数据库行，只发送模型生成且
经过凭据脱敏的抽象问题。输出最长 16,000 字符，并通过 `hermes_skill_requested/completed/failed`
事件和 `hermes_skill_result` Artifact 留痕；Artifact 的 `host_verified=false` 明确表示外部建议不是
工程事实。服务不存在、ACE 凭据缺失、超时或非零返回码都不会终止主流程，Claude 会收到脱敏失败
说明并继续处理。

首版不开放 Hermes 文件工具、Shell、业务数据库、Memory 同步、Skill 写入或状态控制。这个边界
使后续可以替换为别的工程经验提供者，而无需改变 Agent 状态机和交付媒介。

## 13. 分阶段搜索策略纠正

源码搜索纠正预算按“连续违规链”而不是整条用户命令计算。可纠正的只读搜索被阻断后，Engine
允许模型补齐一次 `glob/type/head_limit`；一旦收到通过 Runtime 校验的结构化决策，该违规链即
结束。后续页面定位、源码追踪或数据库回灌阶段若出现新的独立漏参，可以再获得一次纠正机会。

连续第二次违反搜索策略仍会终止当前命令，路径越界和预算超限也始终不可纠正。这个范围既避免
长调查因不同阶段各一次参数遗漏而提前失败，也不允许模型在同一违规点无限试探安全边界。开发
与异常流程复用相同语义，但只读 `inspect` 之外的实现、验证阶段不自动重试。

## 14. 异常附件重封装与最终结论

桌面粘贴的截图先由 `IncidentAttachmentStore` 标准化为隔离目录中的 PNG。发送前再次校验路径必须
严格等于 `<attachment-root>/<id>/incident-screenshot.png`，并验证文件存在、大小上限、像素上限、
PNG 格式及可解码性。若图片仍有效但文件大小元数据发生变化，只刷新 `size_bytes` 后交给 Engine；
损坏、越界或目录外文件仍被拒绝。Engine 保留原有严格校验，形成 UI 重封装和核心校验两层边界。

异常完成深度由模型按用户当前目标选择，宿主按 `IncidentCompletionKind` 分别渲染：
`page_location` 只显示页面定位、代码位置和定位依据；`diagnosis` 默认只显示“异常总结”和
“解决方案”，证据缺口保留在总结中，详细记录按需展开。页面定位不再为了满足通用报告而查询业务数据或
生成根因。Prompt 要求诊断区分已确认根因、高概率原因和待验证假设；若模型没有安全动作，宿主
展示继续补证据的保守提示，不伪造修复方案。桌面后台异常与附件准备失败均进入本地应用日志。

`LocatedPage.matched_evidence` 保存模型选出的独立页面身份证据，`unresolved_conflicts` 保存仍未消解
的标题、路由、截图或源码冲突。模型负责业务语义，宿主只执行完整性门槛：存在冲突时不能完成或
进入业务数据查询；若模型误选终态，宿主把它规范化为 `needs_input` 并记录 `decision_repaired`，不会
直接让会话失败。页面定位优先精确 Glob、有限 Grep 与局部 Read，完整诊断仍可沿最小调用链深入。

## 15. 分层上下文与完成后续聊路由

开发和异常流程不再在每个 inspect 模型轮次注入完整数据库目录。宿主只提供数据库类型、只读
边界和按需元数据查询方式；模型先从已验证源码提取候选表和字段，确实需要时再把小型元数据查询
与相关业务证据查询合并为同一批结构化 `SELECT/WITH`。原有参数化、60 秒超时、默认 100 行、
敏感列脱敏和查询轮次预算均保持不变。

异常会话完成后继续对话会先进入无工具的 `IncidentContinuationDecision` 路由。路由只接收上个
cycle 的页面、结论、诊断、动作、置信度和最多十条查询摘要，不接收原始数据库行，也不恢复旧
Claude CLI 对话。若现有证据足以回答，宿主直接完成新 cycle 并追加同一能力文档；若出现新症状、
新环境、截图或需要核对当前事实，路由返回 `investigate`，Engine 再恢复原完整 Runtime 会话、
页面定位、RAG、源码读取和数据库查询能力。

宿主同时检查紧凑路由：未确认同一页面，或从仅定位摘要直接升级成异常原因时，强制转入完整调查。
事件分别记录 `model_status`、实际 `status`、`host_escalated` 和原因；不会把被拒绝的紧凑结论
回灌成新的诊断依据。原始源码/SQL 调查轮次仍由模型选择，不新增固定业务步骤。

## 16. Windows 恢复扫描的只读探活

共享 `OrphanedRunScanner` 在 Windows 使用 `OpenProcess(SYNCHRONIZE)` 和零等待
`WaitForSingleObject` 判断宿主是否退出，并在 finally 中释放句柄。禁止用 Windows 的
`os.kill(pid, 0)` 探活，因为它会走终止进程语义；POSIX 才使用零信号检查。无权探测或查询失败时
保守视为存活，不抢占未知进程。该修复同时作用于开发和异常流程。

真实子进程回归验证：活跃宿主不会被第二个宿主终止/接管；只有测试主动终止自己创建的进程后，
重建应用才将未完成异常置为 paused；重启不调用模型，显式恢复后才新增一次 Runtime 并完成。

完整调查 Prompt 的稳定内容保持固定顺序，动态阶段说明放在末尾，避免破坏模型提供方的前缀缓存。
优化的是重复上下文和空转轮次，不减少源码工具、数据库权限校验、事件、恢复或最终诊断字段。

## 18. 阶段评估与证据边界（0.8.0）

core/workflow.py 提供两套流程共用的 WorkflowAssessment 与 ResultKind，不改变既有 TaskState。
模型申明 phase、confirmed、reason、missing、evidence 和 result；Engine 在记录决定前调用
bind_assessment，把相对源码路径、查询名称、验证工具 ID 关联到真实本轮事件。event_id/verified
由宿主重新填充，不接受模型自报值。新 cycle 撤销旧证据自动背书；新实施阶段使之前的验证失效。
成功 Read 时对工作区内不超过 4 MiB 的文件保存完成时指纹，不存正文；完成决定时核对当前指纹。
这证明文件来源记录可核对，不证明模型的语义判断或产线因果。

诊断的 cause_confirmed 必须引用本轮已读源码、所有引用可核对且没有申明的因果缺口，否则降为
hypothesis。验证的 verified 必须引用零退出码的实际命令、没有申明的缺口；Runtime 没有明确退出码
时保守显示 modified_unverified。命令成功不自动证明测试选择充分，这仍由模型判断。
查询预算耗尽与 Runtime 故障分开：在既有 inspect 状态中请求一次 partial 总结，重复 SQL 请求
转 needs_input，保留审计。业务状态和 UI 进度仍相互独立；心跳只表示存活，不改业务阶段。

历史记录中 assessment 可为 None。新模型通过提示词要求提供评估；缺失时宿主生成保守摘要，
不直接把旧的 completed 当成修复成功。尚未实现以程序替代模型判断因果，也未证明真实模型质量提升。


## 19. 诊断到审批修复的显式交接（0.9.0）

异常 Engine 的只读权限保持独立。IncidentSession.can_remediate 提供统一的交接条件：当前轮次、
TaskState 和决策均完成诊断，且具有原因说明与解决方向。UI 只投影该条件，不自行判断根因。

用户点击入口后调用 AgentApplication.start_incident_remediation，携带页面、诊断、解决方案、
发现和阶段评估。历史内容仅作为不可信证据，新的开发 Runtime 会话从 inspect 开始，重新核对
当前源码，不继承异常 Runtime 的会话或权限。AgentSession.source_incident_key 持久化诊断 ID
与轮次，同一应用的锁防止重复点击并发创建，重启后通过持久关联返回已有任务。

复用既有 proposal → modify approval → implement → verify approval → verify 流程。异常处理的
修改方案必须包含每项文件路径、修改前后、目标效果、非空影响与验证计划。宿主在接收决策和执行
批准前都检查完整性；不完整方案不会得到写权限。对影响是否充分、因果是否成立、覆盖是否足够的
语义判断仍由模型负责，不能把非空字段等同于方案正确。

修复任务保存在开发历史中，顶部标识“异常处理”；原诊断继续保留在异常历史中，可随时返回。
未新增 Incident 写模式、自动修复器或第三套编排框架。桌面默认省略重复元数据和系统查询过程，
详情按钮可展开原记录。CLI 完成消息同步精简；备用 Streamlit 仍只支持开发流程。


## 20. 保持流程边界的输入精简与耗时观测（0.9.1）

SkillRegistry 的公共规则仍完整发送。inspect 省略 implement_change/verify_change，implement
只省略 verify_change，verify 只省略 implement_change。这些方法本来明示只适用于对应模式；
澄清、代码调查、方案与能力沉淀继续保留，未知自定义方法不筛除；外部方法目录整套保留，
防止同名覆盖含义变化。完整权限说明与 WorkflowAssessment
规则保持逐字一致，工具授权仍由 ExecutionPolicy 决定。

IncidentEngine 每个新命令首轮使用 full，包括续聊路由升级、新截图和恢复。仅同一命令内当前
诊断轮次存在成功的 business_data 查询，且 located_page 含源码并无身份冲突时，后续模型调用
才能使用 diagnosis profile。其保留全局规则及第 4-6 节与简洁交付原文，只把第 1-3 节已完成的
页面发现步骤换成身份复核说明。该说明仍要求核对最新意图、截图、源码与独立线索，存在身份
冲突必须停止业务诊断。页面绑定撤销、查询失败、只有历史轮次证据时不能切入精简配置。

精简不截断模型输入中的当前查询行、检索知识或证据，不更换模型、不降低查询预算，不增加模型
路由调用，不改变结果契约或宿主校验。Schema 与查询结果的紧凑 JSON 解析后与原对象完全一致。
AUTO_CODING_COMPACT_PHASE_PROMPTS=false 可回退到完整方法与调查规则，便于同案例对照。

ClaudeCodeRuntime 使用 monotonic 时钟记录宿主可观测耗时；重叠工具只累计区间并集。缺失事件
保持 null，不推算首字时间或模型计算时间。失败/中断后的 finally 同样生成时间摘要。两套 Engine
在数据库执行处记录成功/失败耗时，无新增日志正文或业务值。运行记录、审批事务与每条活动的
持久化机制不变，避免以性能优化牺牲恢复或审计。

## 0.14.0 多项目与知识归属

WorkspaceConfigStore 增加 projects.json 项目目录，WorkspaceProject 以稳定 ID 关联名称、
当前路径、旧路径及 Git 目标。旧单项目配置保持读取/保存兼容；原文件不删除。
WorkspaceConfigService 负责确保每个项目的四份知识文档存在。文件只在缺失时创建，保存为空合法。
桌面选择器显示名称，传入应用的 project 为稳定 ID；历史按项目身份或旧路径过滤，再按开发/
异常应用分开读取。修改路径不重写已有任务快照。项目路径及其旧路径不可重复归属其他项目。

知识编辑和自动会话经验保持分离。已有历史任务继续使用原 project/知识分支；不隐式修改审批、
运行记录或模型恢复上下文。新任务使用固定项目知识。UI 切换不新增模型调用。
Git 门面按工作目录查找项目配置，HTTP 注入的目标优先级不变。
Logo 是随包分发的 PNG，通过 Tk 原生图片用于窗口图标和侧栏，不增加运行依赖。


0.14.1：ACE Logo 改为透明 PNG，侧栏标识沿用所在面板背景。Windows 在创建窗口前设置
固定 AppUserModelID `AutoCodingEngineer.ACE.Desktop`，并设置 16/32/256 像素的透明窗口图标。
重启客户端生效；已有固定的旧 Python 快捷方式可能需要取消固定后重新固定 ACE 窗口。


0.14.2：桌面初始窗口改为屏幕宽高的约 70%，居中显示；小屏仍保留边缘限制。
移除原有 1540×940 上限，保留手动调整与最小窗口约束。

## 0.15.0 可恢复停止

SQLite 共享数据库新增按领域/任务隔离的 stop_requests 表；请求线程只写控制记录，工作线程继续负责会话快照与命令回执，避免跨线程覆盖版本。连接显式 synchronous=FULL。RuntimeLifecycle 先保存工具事件，再在只读活动边界检查停止；写入/验证等待本次 Runtime 返回，保存结果后暂停。宿主查询按当前批次完成后进入下一模型边界。

启动扫描除活动 Run 外，还覆盖宿主上下文准备和 Run 完成/阶段未保存窗口；新任务事件保存执行者 PID/ID，实际模型子进程 PID 进入 Run。仍存活的执行者或子进程不被接管；扫描不自动执行模型/SQL。恢复先以只读模式核对最近最多 80 条工具结果与文件指纹，保持现有修改审批。

限制：工具调用由 Claude Code 管理，宿主无法承诺点击后即时阻止该写入轮次内的下一工具。写入运行可能继续至本轮返回或超时；中断结果未明时必须核对。已存活的孤儿子进程结束后可重启客户端重新扫描；PID 重用按存活保守处理。进程启动到 PID 事件持久化仍存在短窗口，运行外部系统的最终结果需独立查询。SQLite 保障已提交记录，不等于外部副作用或未收到的流式输出全部可恢复。


## 0.16.0 项目多数据源

`DataSourceService` 管理运行目录下 `database/datasources.json`（元数据和项目授权）以及
`database/connections/<id>.json`（非秘密连接参数）；命名连接复用 `SQLServerConfigStore` 和
`SQLServerConnectionService`，以数据源 ID 隔离 OS 凭据。旧 `sqlserver.json` 和默认凭据不覆盖。
项目绑定引用既有稳定项目 ID，不新增任务或工单实体。

两套应用构建器为引擎安装 `TaskDatabaseAccess`，新任务保存 `TaskDataSources` 快照，查询按
任务解析连接，不修改引擎全局连接。目录尚未启用时保持旧行为；目录启用后未绑定的新任务
不能使用全局连接。旧快照没有 `database_binding` 字段，继续使用原单连接校验。

显式 `datasource_id` 优先；省略时使用对应阶段默认值，只有一个绑定源时可唯一确定。
每次执行前重新核对项目授权、默认值和所选数据源配置指纹；失败不调用数据库。
模型只获得名称、环境、Schema、子项目、用途、ID，不获得凭据或服务器连接串。
成功查询的 `QueryResult.source` 随结果返回模型，审计观察及界面保留来源，原始行仍不持久化。
开发批量查询中途失败也保留先前成功查询的审计记录。

Schema 和环境是配置上下文，不是已核验的物理环境或数据库权限边界；需使用正确且最小权限的
数据库账号，模型应根据代码核实表及显式限定 Schema。本版不提供数据库写入、跨库事务、
Oracle 适配或新的远程配置 API。配置界面应由单个管理实例维护，JSON 原子替换防止半写文件，
不提供多进程并发管理配置的事务语义。正常执行不增加模型轮次或全量元数据扫描。

连接目录同时提交配置指纹，若保存中断导致连接文件与目录不一致，新旧任务均拒绝使用该源，
需重新保存恢复一致性。执行使用已校验的连接对象，不在校验后重新加载目标文件。


## 0.17.0 Oracle 只读适配

DataSourceDefinition.database_type 扩展为 sqlserver/oracle，DataSourceService 按显式类型解析配置和
构建读取器。命名连接不能原地更换数据库类型；SQL Server 原配置、凭据、任务指纹保持兼容。
OracleConfigStore 复用原存储的原子保存和凭据回退，通过配置/状态模型钩子替换契约，不复制保存逻辑。
OracleConnectionService 与既有只读端口一致，两套应用和 HTTP Worker 自动获得 Oracle 路由能力。

OracleDatabaseReader 使用结构化 ConnectParams，Service Name/SID 分开设置；默认 Thin，Thick
客户端初始化由进程锁保护，模式或目录冲突明确拒绝。查询在只读事务内执行，原生绑定变量检查后
传字典参数；有界抓取、重复列去重、敏感列遮蔽以及有界 LOB 读取。共享列名去重避免与已有别名碰撞。
连接测试只取版本与身份。TCP 建连及单次往返均有限制；未引入额外模型调用或自动数据库重试。

桌面数据库页保留原 SQL Server 表单，Oracle 使用独立连接表单并共用项目绑定页。
详见 [Oracle 配置与限制](ORACLE.md)。

## 0.18.0：调查入口与共享导航

- `core/investigation.py` 统一入口类型、身份状态、证据引用及排除历史。模型负责语义身份判断；宿主复用 `bind_assessment` 核对实际事件与当前源码指纹。来源可信不等于因果成立。
- IncidentDecision.entry、AgentDecision.entry 与持久化 session.investigation_entry/entry_history 分离当前结果和历史。接口/后台入口通过真实源码读取核对，数据入口通过绑定源的实际成功查询核对，可不提供源码路径。
- 新 Claude Code 异常任务保存 entry_contract_version=1，遗漏入口不能回退旧 page 契约绕过校验。历史任务及未声明 investigation_entry_version 的旧 Runtime 保持兼容；升级 Runtime 应声明版本 1。开发中新建能力可能没有现存入口，不强制凭空造入口，但一旦使用入口契约，修改审批前须通过核验。
- navigation/development/incident 三份项目 MD。只同步所选项目导航至开发/异常 pinned/<project>/navigation.md，索引只链接当前项目；模型按阶段读取，不把三份正文重复注入所有轮次。
- 首轮开放有界 Read/Glob/Grep，根目录只看清单或明确文件，禁止根目录按语言全文扫描；源码搜索采用 0.19.1 的 30 次上限/15 次收敛提示，保留 100 条 Grep 上限和一次范围纠错。异常搜索无法继续时进入 WAITING_INPUT，不把预算耗尽写成诊断成功。
- 否认或冲突记录保留在 entry_history。显式重新核验须声明 reconsider_excluded，并补充新操作证据和澄清理由。曾恢复成功的入口无需反复重做同一排除审批。
- 新诊断转修复保存来源 revision，入口作为待复核候选交接。审批及 Runtime 调度边界读取最新诊断；版本变化即清除待审批，运行中的任务在当前调用返回后暂停，保留实际文件快照与操作记录。历史修复任务无来源 revision，保持旧恢复机制。
- 不增加独立的入口分类模型请求，不做全菜单缓存，不开放数据库写入。路径映射确定性规则由下一阶段实现。


## 0.19.0 页面目录与路径映射

项目入口 MD 支持 ace-navigation 配置。DataQuery 新增 query_kind=menu_catalog 与 refresh_catalog，SQL 请求保留原语义；目录请求不允许模型覆盖 SQL/参数。两套工作流复用只读查询、预算与停止机制。QueryResult/QueryObservation.catalog_info 保存目录来源、缓存和完整性；目录不作为已执行业务查询证据。

宿主分页读取 SQL Server/Oracle 目录，完整结果按绑定快照隔离缓存。模型比较候选后仍核对源码/截图；显式路径映射只返回工作区内存在文件。详见 docs/NAVIGATION.md（仓库根目录下）。未进行真实业务库验收。


## 0.19.1 需求驱动调查与搜索恢复

共享搜索规则要求先给出公开的需求概述，再读取指定入口并梳理输入/事件/校验/业务调用/数据/反馈。
重要依赖按未解决的问题追踪，复用方法须核对副作用，其他显示/日志类不逐个展开；相似页面只能作参考。
15 次是模型收敛规则和 UI 提示，不是强制中断/额外模型调用，无法保证模型一定输出摘要。
30 次由宿主硬限制。目录统计归一化相对路径、绝对路径及精确文件父目录；父子目录分别观察，均共享总预算。
重复工具事件按 tool_use_id 去重；真实重复调用仍消耗额度并标记次数。批量工具逐个审计，保留拦截前记录。
预算耗尽使用现有 RuntimePolicyBlockedError.policy=source_search_budget；只读运行记 INTERRUPTED、任务 PAUSED。
不增加自动续轮；每次继续由用户显式触发。写入/验证中断保留既有 RECOVERY_REQUIRED 流程。
恢复上下文附上最近工具范围、文件指纹核对、最后公开摘要（未经核验）及搜索用量；不保存源码正文，
不将读取成功或模型摘要当成已确认身份。模型未输出的业务判断无法由宿主补造。


## 0.19.2 区分内部证据缺口与用户澄清

accept_entry 对模型已列出的 source_paths 补齐遗漏的 code 引用（仍限制12条），复用 bind_assessment
核对当前周期的成功 Read 和当前文件指纹。仅当模型显式声明 confirmed 且其余身份条件通过时确认，
不会将 candidate、已排除入口、越界路径、变化文件或失败读取自动升格。已明确引用但无效的证据不会被丢弃。
开发审批/诊断结论因内部证据缺口被拦截时，最多追加一次同任务只读纠正；优先复用已读证据。
仍无法核验则 PAUSED，明确列出缺口和继续方式，无自动修改/业务查询；语义冲突仍交由模型/用户澄清。
已有证据能直接补齐时没有新增模型调用。本次用户原始两份审批决策只读重放均恢复为 confirmed。
clarification_text 复用 message/assessment/question 显示已完成事项、缺口及明确问题；不新增模型字段。
异常 question 以前未进入主对话正文，此次一并显示。公开说明不是模型私有推理，也不代表放宽审批。

## 0.20.0 任务理解与调查计划

复用 WorkflowAssessment 增加可选 analysis，开发与异常两条引擎将模型的完整新快照保存到
session.task_analysis。没有新快照时保留原值；既有 JSON/SQLite 任务存储无需新增表，旧任务默认空。
停止、恢复不依赖 last_decision 保留分析。TASK_REOPENED 归档 previous_analysis 并清空当前值，
提示明确旧周期仅可参考、需重查入口/字段/规则。最新用户说明始终优先。

TaskAnalysis 包含目标、期望、范围、约束、验收、带来源观察和至多5项问题式调查计划，
单段至多240字符，列表各有限额。不设独立规划器，不增加固定模型调用；模型正常决策时更新。
观察来源标签、调查 done 均为模型报告，不参与证据 verified、入口确认、权限或审批判定。
共享规则要求 Grep 定位后 Read 关键段落，按验证/写入/事务等必要依赖调查，证据充分即收束。
桌面和 Web 复用状态区和详情展示，工件输出包含公开摘要，不输出私有推理或原始业务数据。

搜索保护保留30次总预算、一次纠正和路径边界。不存在的显式文件不再误报目录缺过滤器；
已知文件缺 head_limit 时建议保留路径/模式并设为50。工具事件是执行记录，不能事后改写参数冒充修复。

## 0.21.0 原生桌面对话工作区

保留 Tkinter、DesktopClient 与原有应用服务回调，界面采用60px图标导航、320px项目历史和主工作区。
历史折叠/标题搜索仅作用于已读取的当前项目会话，不新增会话持久状态或业务接口。
模型、知识、日志、Git 和概览入口复用已有能力；未实现的重命名/置顶/删除不展示占位按钮。

desktop_theme 统一颜色、无外部资源的线性图标、Tooltip 和可选择的圆角文本块；Pillow 为现有依赖。
ChatTranscript 保留原始消息、按需折叠与复制，用户/代码块采用内嵌 Tk 文本，原文以隐藏文本保留
以支持主视图全文复制。代码块可独立复制和横向滚动。阅读时更新保留滚动位置，会话位置仅存内存。
方案在宽工作区与对话并排，空间不足时切换同一工作区；批准/拒绝/恢复沿用原回调。
此次不改变澄清到审批的状态机，相关门槛单列后续实施。

0.21.1：导航专用淡蓝底色与历史底色分离；主区保留22px外边距、正文12px内边距，
取消双层居中限宽。代码块跟随正文可用宽度，用户气泡仍保留650px上限。

0.21.2：开发和异常只读搜索受阻共用暂停说明；可纠正错误仍最多自动纠正一次，
无法纠正或纠正耗尽转PAUSED，复用已有持久化、指纹核对和只读恢复，不误转WAITING_INPUT。
失败Run仍记failed，任务保留可恢复状态；总预算耗尽、修改/验证恢复逻辑不变。

## 0.22.0 因果诊断与方案澄清

阶段6复用WorkflowAssessment增加user_questions、causal_chain、verification_pending，均有界且默认空，旧快照可读。两条引擎将带业务问题的审批/完成决定转needs_input，不保存草案为pending_approval；approve再次检查持久问题，异常未澄清不开放处理交接。因果链不是证据，原因确认仍要求本周期有效Read及无缺口；不新增规划器或固定模型调用。

## 0.23.0 数据修复审阅与方案排版

独立DataRepairPlan放在AgentDecision/IncidentDecision可选data_repair中，不复用可执行DataQuery。bind_data_repair只读配置快照和本周期查询事件，不连接库：校核项目授权、方言、配置指纹与业务查询来源，覆盖模型伪造source/review_notes。缺口随草案公开，全部模板都标注未执行。方案保存在原任务快照/决策，开发分析工件及异常处理交接携带模板；交接不继承数据库写权限。无新端点、依赖或固定模型轮次。各端复用proposal_presentation，桌面仍沿用既有Text/Markdown渲染和审批回调。


## 0.24.0 审批与实施核对

approval_execution及独立模型保存宿主ApprovalSnapshot，完整审批规范JSON及SHA256、任务上下文指纹、周期、计划路径与文件指纹。仅进入AgentSession，不扩充模型输出协议。pending_approval_snapshot在方案生成时建立；批准时核对原方案、需求、文件，再把快照交给approved_execution。Runtime启动前再次检查文件，不能在approve时按当前内容重新签署旧方案。

复用Read/Edit/Write的宿主指纹；上限128文件、32MiB合计、单文件4MiB，超限或不可核验明确阻止审批，不扫描源码树。新建文件记录missing，审批后被他人创建也会失效。VERIFY继承实施文件当前基线但不增加写权限。

ImplementationReport对照计划与实际内容变化，并关联本命令工具事件。仅模型报告的changed_files单列；范围外写尝试、依据漂移或未知结果进入recovery_required，保留修改，不自动回滚。TOOL_STARTED观察到越界会请求终止后续执行；事件来自异步stdout，可能已发生副作用，不能称为写入前硬隔离。未观测路径及其他进程并发修改不能被此核对完整覆盖，共享目录互斥留阶段9。

快照归档于proposal工件，核对结果归档事件、最终/恢复报告。断电未保存核对时，启动恢复按原命令补做文件观测，不调用模型或重放工具；resume始终inspect。旧会话可读取，但无快照的待审批需重新生成。普通回复/拒绝/恢复撤销活跃授权，新工作周期清除当前报告，历史工件保留。没有新增模型轮次、依赖或数据库写权限。


## 0.25.0 多会话调度

ExecutionScheduler复用agent-runtime.db的短事务，execution_slots附加表记录request/task/workflow/owner PID、reserved/queued/running/stopping及终态、规范目录、访问方式、额度与时间。部分唯一索引保证同一workflow/task只存在一个活跃执行者。exclusive_task在读取会话前保留任务；scheduled_turn保存输入、附件、状态和owner事件后等待资源。两引擎复用装饰器，无新模型轮次，原方法签名由wraps保留。

调度事务外等待；超额度排队，目录重叠按规范绝对路径比较，读共享、写排他，验证视作可能写入。排队写操作也参与目录先后协调，独立目录可利用空闲名额；同时间戳用request_id稳定排序。占用直到结果落盘；排队取消保存paused与命令回执。拥有者存活时不凭心跳超时抢占；拥有者退出但Runtime子进程仍存活时不释放目录；启动恢复沿用孤儿Run核对，不重放工具。

Git服务同步、预览、发布纳入目录排他，API发布仍复核fingerprint。初次Git同步等待被停止时，随后创建并暂停原任务以保存输入。异常处理交接按源诊断轮次保留任务，避免全局锁串行化独立项目。

桌面一个Tk解释器、多个Toplevel，各窗口独立应用门面、Runtime、当前会话和结果队列；子窗建立任务后绑定，关闭与停止按窗口协调。API保留单worker进程锁，内部有限线程独立领取原持久化jobs；启动恢复仅一次，退出停止在途任务，未领取队列保留。

能力归档路径及RAG接口不变；prepare输出按workspace/project/domain隔离的views，跨进程短文件锁及独立tmp保护索引。数据库连接原本逐查询创建，新增按规范连接目标hash的短OS锁（默认每目标1查询）；排队可停止，获取锁后重新校验绑定配置，等待不计入数据库查询超时。锁文件不保存凭据。

## 0.25.1 审批就绪校验

normalized_path拒绝包含尖括号的脱敏标记，工作区外Read事件不参与代码文件指纹集合，方案目标也不能使用该标记。真实工作区文件仍按最新成功读写记录核对。

开发引擎在入口与assessment绑定完成后、decision记录和proposal归档前生成审批快照。快照存在issues时撤销待审候选，记录具体缺口。inspect允许一次有界补查，补查失败或implement/verify阶段遇到缺口则暂停并完成命令回执，避免重复执行写入。通过校验的同一快照用于归档、显示和批准。正常轮次不增加模型调用，既有入口及搜索纠错预算保持各自约束。

桌面方案宽度和折叠属于窗口展示状态。历史受阻审批通过原只读对话入口重新核对，再创建新的待审版本，审批仍绑定展示版本和文件基线。

## 0.26.0 公开分析过程投影

`interfaces/analysis_trace.py`只读投影既有AgentEvent及QueryObservation，不承担流程推进。按TURN_STARTED边界分轮，兼容没有command_id的旧事件；以事件ID排重，以Runtime ID和tool_use_id配对开始/结束。公开文本、阶段判断、真实工具、查询与纠错分别标注来源。查询只读取白名单审计字段，阶段判断沿用assessment_text的待核验/已关联来源提示。

桌面会话持有独立投影和事件游标。后台线程约每秒调用application.events(after_sequence=cursor, limit=200)，SQLite按task_id/sequence索引读取新记录，不加载完整聚合快照。每会话最多一个未完成请求，返回时核对流程、任务及代次；终态重新加载任务后丢弃旧回复。事件读取失败退避5秒，不终止实际任务。历史恢复直接使用session.events，旧查询事件用同任务审计补充结果摘要。

ChatTranscript在原消息间插入每轮分析区，默认收起；展开先显示最近50项，连续同类Read/Grep/Glob归组，详情按需查看。选择复制期间暂缓实时重绘。展示不创建新持久状态、任务版本或模型轮次，不改动停止恢复及审批授权。运行时只增加公开text记录上限至1600字符及截短标记，不消费thinking字段；历史已截短部分不可恢复。

同页会话继续复用每个DesktopClient独立的应用、队列、Runtime身份、控件和定时回调。新会话页面使用同一系统窗口内的Frame，切换仅显隐页面，不把后台结果改投到当前可见会话。菜单按已打开页面定位任务；隐藏页暂缓分析过程重绘，切回后更新。会话页的关闭与工作台退出分开处理，不取消其他页的回调。共享调度器、任务排重、同目录读写互斥及审批快照不变。


## 0.27.0 异常调查顺序与桌面交接

有菜单默认库和匹配目录配置时，异常引擎在首次页面调查调用前通过 TaskDatabaseAccess 取得候选，沿用分页、缓存及项目快照校验。模型须核对源码。查询失败记入审计，允许继续以源码线索定位。Grep 可在项目根目录用特征词查找，单次返回上限 100 项，单轮 Glob/Grep 预算 30 次。

截图以消息内序号对应隔离文件，Runtime 按精确路径记录序号和工具是否返回图像。跨页面诊断区分主要入口与关联页面，自动整理混入入口的关联路径要求有该图的返回记录和仍有效的源码读取指纹。

诊断转开发沿用原来的审批与任务调度。历史加载和新开发应用初始化在后台执行，主线程保留 Tk 渲染。主循环连续停顿五秒时采集一次函数栈，日志只包含文件名、行号和函数名。

## 0.28.0 桌面图片预览

草稿和消息历史共用缩略图组件。Tk 重绘复用按文件路径和修改时间缓存的小图，原始大小预览只绘制窗口可见区域。文件选择与剪贴板复用隔离副本的创建和校验。

## 0.28.1

异常调查中，宿主按数据源和本轮业务查询独立核验数据入口。附带的源码引用保留各自的核验状态。可查询的问题在当前命令内最多触发一次模型复核，查询沿用现有行数、预算和只读限制。

## 0.29.0 桌面对话工作区

历史列表合并当前项目及流程的持久化会话与工作台内正在启动的任务。页面先以临时标识接受导航，收到任务 ID 后在原处关联。可见历史行共用动画更新。分析详情从当前任务的公开事件生成，支持查看旧轮和返回审批。

两种流程共用附件导入和发送校验。桌面将用户选择的文件复制到独立目录，文本转换为 UTF-8。每份文本最多将前 2400 个字符随本轮上下文提供，长文件保留按需读取路径。消息保存附件记录供历史显示。

## 0.30.x 边界调整：稳定流程，放大调查能力

异常流程把“调查能力”和“结论边界”分开：候选入口只要本轮真实读取过源码、没有身份冲突，就可以先执行
有界只读业务查询；确认页面仍是完成诊断的必要条件。写入归因按范围核验，功能级归因（某功能写入、
另一功能按不同键读取）只需已核验的代码或查询引用；执行级归因（指认某次操作或追问动机）仍要求
数据对象、两侧事件记录和可对齐的唯一变更流水。提前收束与归因退回分别计数，归因退回不再消耗
补证额度。Grep 的单次 `head_limit` 上限调整为 250。

用户主动结束追查时，报告保留本周期已执行的只读业务查询审计，避免“已查询但详情为空”；缺少
assessment 的新运行时最多补问一次，旧运行时和离线脚本保持原有行为。

退回时只撤下未经核实的归因，保留不含归因的已确认事实和直接原因；`clarification_text` 的“已完成”
部分继续展示调查进展。收尾解读与直接原因冲突时，撤回旧结论、交付新增观察和仍不确定项，并保留
本周期查询记录，而不是整份丢弃。业务查询返回后，模型先回答用户原问题并给出可执行的直接方案，
只有用户要求追查根因或剩余缺口会改变结论时才继续查询。

异常诊断的完成消息使用固定“结论卡”顺序：结论、直接原因、解决方案、因果链、依据、未核实、影响范围。
桌面按 Markdown 标题渲染，解决方案和因果链默认可见；工具记录、查询明细和历史轮次仍在按需展开的诊断详情中。
如果模型在一个查询决策里已经写出解决方案，宿主先要求它交付结论和方案，本次查询不执行；只有用户明确
要求继续追查上游，或决策声明了会改变结论的具体缺口时，才继续查询。
