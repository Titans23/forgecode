# ForgeCode 架构

[架构总图](../architecture-overview.svg)展示请求路径。[架构 Wiki](../architecture-guide.html)提供离线代码节选。实际操作见[使用指南](../install/terminal-quickstart.md)，当前工作与验证范围见 [progress.json](progress.json)。

## 0. 定位与组合

ForgeCode 是 Python 编程应用，使用独立发行的 Python 运行时 ForgeCore。这里的 `core` 和 `coding` 表示 Agent 组合。两者共用同一套模型与工具循环。

| 选择 | 决定什么 |
|---|---|
| `AgentDefinition` | 基础组合、工具、功能、插件、角色模型和完成策略 |
| `SessionOptions` | 工作区、私有数据目录、模型配置、访问范围和审批 |
| `RunProfile` | 入口场景和可选的意图路由 |

通用助手不创建仓库、任务、检查点、命令作业或工作区锁。编程组合按 `features` 和 `tools` 加载工具。普通回合不做强制全盘扫描，只有显式请求严格验收时才需要任务与仓库能力。专用 Git 工具、目录管理、Explore 和交付审查按组合选择。旧 RPC 保持历史工具集。

普通 `verify` 记录命令、退出码、输出、耗时和工作区状态。严格验收由 `completion="strict"` 或调用方的 `TaskPolicy` 装配。两者共用命令与授权路径。低层 `VerifyTool` 和 `create_default_registry` 保留原有接口，分别可用 `strict=False` 和 `strict_verification=False` 选择简化接口。

[制品锁](../../core-artifact.lock)固定 ForgeCore 的仓库、提交、版本、文件名和摘要。[ForgeCore 0.1.4](https://github.com/Titans23/forgecore/releases/tag/v0.1.4) 使用版本化清单，消费端核对包内路径摘要、事件契约版本和每个 RECORD 条目。旧锁沿用精确清单。Python 应用 wheel 精确依赖 Core，npm 包内含两份 wheel。缓存绑定制品、启动工具、平台、Python 与依赖约束。Harbor 快照纳入锁及配套制品。旧版本按[回退步骤](../install/terminal-quickstart.md#回退安装组合)恢复，保留原 Journal 和数据库。

`finish_task` 中由模型提出的验收条件仅在调用方启用 `require_acceptance_reconciliation` 时注册和核对。普通模式不会因引用措辞不匹配而把 completed 改成 partial。已显式配置的完成检查、调用方要求和有限命令等待仍生效。模型声明 partial/failed 保持原状，完成声明也不代表官方判分通过。

## 1. 内核与调用链

下表中的 `forge_core/` 位于配套 ForgeCore 仓库的 `python/src/`。应用路径从本仓库的 `forge/` 起算，`benchmark/` 和 `evals/` 位于仓库根目录。固定版本以制品锁为准。

| 模块 | 职责 |
|---|---|
| `forge/agents.py`、`api.py`、`runtime/factory.py` | 配置、会话 API 与应用装配，委托 Core 创建会话 |
| `forge_core/runtime/agent_loop.py`、`runner.py` | Python 回合循环与模型、工具事件消费 |
| `forge_core/events/model.py`、`conversation.py` | 模型与会话事件的唯一定义，两个 `runtime/state.py` 保留兼容导出 |
| `forge_core/runtime/executor.py`、`tool_batch.py` | 参数、授权、Hook、派发与有序结算 |
| `forge/coding/agent.py`、`composition.py` | `HostedConversation` 接入中立控制，编程组合另装配工作区、任务、工具和完成策略 |
| `forge/config.py`、`sessions/controls.py` | 宿主别名、凭据、权限、会话服务重绑与检查点。历史转换与模型切换由 `forge_core/runtime/factory.py` 负责 |
| `coding/completion.py`、`verification.py`、`delivery.py`、`check_contracts.py` | 编程完成条件、验收证据、交付判断与检查继承 |
| `coding/workspace.py`、`coding/environment.py`、`coding/intent_router.py` | 工作区变化、执行环境与可选意图分析 |
| `forge_core/context/`、`forge_core/sessions/` | 请求窗口、压缩、Journal v2、追加锁、队列与故障恢复 |
| `tools`、`tasks`、`skills` | 可组合的 coding 能力 |
| `plugins.py`、`development.py`、`validation.py`、`delivery.py` | 可信扩展、自然语言开发、独立检查与交付 |
| `permissions/`、`execution.py`、`tools/file_backend.py` | 路径策略、审批和执行提供方 |
| `workers.py`、`tools/file_worker.py`、`release/process_owner.py` | 文件助手、受管命令、进程树所有权及清理回执 |
| `cli.py`、`terminal.py`、`terminal_input.py` | 终端消费事件、输入与屏幕管理 |
| `benchmark`、`evals` | 官方基准与本地夹具的独立判分 |
| `application`、`engine` | 旧 RPC、SQLite 和历史读取兼容 |

独立 SDK 通过 `forge_core.api.HarnessSession.open` 使用私有 `data_root`，传入 `provider_config`、`model_plan` 与 `profiles` 的组合或显式客户端工厂。默认 Agent 是 `core`。ForgeCode 的 `forge.api` 默认使用 `coding`，负责工作区、模型选择、凭据解析与审批。两者共用会话的流、队列、取消、关闭及分支恢复机制。

调用路径为 `open_runtime → create_runtime → Conversation.stream → TurnRunner → ToolExecutor`。装配失败时由 `ModelStartup` 关闭所持客户端，成功后交由 Conversation 管理。前台子会话继承有效授权和期限，用量归入父回合，借用的客户端和后端由原所有者关闭。

聊天与编程入口共用 `forge_core.runtime` 中的 `Conversation.stream`、`TurnRunner._loop`、工具执行器及批调度。普通策略不访问仓库。ForgeCode 通过 `CodingPolicy` 管理工作区锁、任务上下文、验证证据与验收，通过 `CodingEffects` 管理路径、文件租约、检查点、临时后端和命令作业。Hook 修改参数后按最终调用重新校验、审批和判断并发资格。写租约在结果结算后释放。

模型循环先提交用户消息和请求快照，再消费流。文本、思考和工具参数立即转发。工具请求必须收到有效的响应终止事件后才能执行，仅有用量或参数片段不构成成功终止。ToolExecutor 统一执行 prepare/dispatch/finish，不能通过其他路径绕过授权、版本检查、Journal 和清理。

注册表按工具实现识别验证、交付审查和提交行为。同名业务插件不会自动触发这些协议，可信插件按来源分派。后台执行需要当前会话实际持有输出与取消工具，缺少任一控制时只提供前台参数。工具名仍用于模型协议、权限规则、日志和执行后端的固定接口。

批次使用有界滚动池，默认最多 10 个执行体。权限、前置 Hook 和结算按模型顺序进行，显式声明安全的工具体可并行。未声明、分类异常、无效参数和单次提权独占；读写组之间有屏障。普通工具错误继续反馈，拒绝、取消和不确定副作用停止补充并收齐已启动调用。模型看到的结果仍按调用顺序排列。

文件修改在同一后端持有目标租约，规范路径、别名/已有文件身份和缺失父目录参与协调。多文件补丁一次预留全部目标，直到写入、观察与结算结束才释放。独立文件可并行，同文件或别名串行；该机制不覆盖任意 shell 程序的内部写入，也不是跨进程文件事务。

后台命令复用原工具校验、后端和单次审批。启动结果只表示受理；CommandJobs 保存所属回合、输出游标和终态，超出并发上限时排队。`job_output` 区分等待新输出与等待完成，单次最多 3600 秒并受调用方截止时间约束；旧输出不会让完成等待立即返回。`job_kill` 只能取消当前会话作业。有限命令阻止验证及完成；显式 `lifetime=session` 服务允许验证，并在完成回答后继续由会话持有。两种完成入口采用相同规则，活跃作业仍阻止权限/历史切换。退出清理所属资源，跨进程恢复不重放命令。

后台命令的 stdout 和 stderr 共用 65,536 字符的滚动队列。本地队列在预览写满后继续接收增量。文件 Worker 仍按限额传输，命令确认结束后，父进程按流比较已收字节和总字节，只为已截断且未传完的流从最终预览追加一次尾部快照，每流最多 2,048 个字符。快照有独立游标，可能与早期输出重叠或有缺口。`job_output` 和 `job_finished` 使用相同的截断标志。

命令完成包括其受管子进程结束，shell 退出或子进程重定向输出不会提前结束作业。Windows Job 和 Linux subreaper 负责超时、取消后的子树回收。使用 `run_in_background` 即可交还控制权，无需再拼接 `nohup` 或 `&`。外层监督负责 helper 退出后的最终清理。

会话服务支持 Windows/Linux full-access 提供方。普通前台和后台命令默认限时 120 秒。会话服务省略 `timeout_seconds` 或传入 `null` 时持续运行，显式正数从命令启动时计时。调用方设定的执行策略时限同样适用。Linux 评测服务使用文件输出和进程身份回执，supervisor 只移交自身接管且身份匹配的服务子树。移交后原有的显式时限继续计时。官方 Agent 到期可保留这些服务供 verifier 使用，用户取消评测则清理。环境销毁负责最终回收。

主动停止一个作业与取消整个回合分别处理。执行提供方返回本次操作的清理证据；确认进程已停止的 `job_kill` 允许回合继续，并提醒可能留下部分文件。清理未知仍为 indeterminate；停止进程不代表回滚文件，写操作中断也不凭进程退出推断写入完整。

取消发生在 helper 收尾期间时，调用方继续等待同一个有界清理任务，重复取消不丢弃回执；回传实际 worker 退出码、清理结果及脱敏 stderr 诊断。工具副作用不确定时，停止批次并取消本轮其他作业，保存 `failed / tool_execution_indeterminate` 终态；用户取消仍传播取消异常，二者不混同。

调用方可提供单调时钟截止时间；内核展示剩余时间，到期取消准备、模型请求或前台工具，并回收本轮有限后台命令。复用现有取消与清理路径，保存工具事实、用量和 `caller_deadline_exceeded` 终态，不追加模型请求，也不把单次操作超时或用户取消改名。显式会话服务继续由会话持有，退出时按已有规则清理或交接。超时作用域不跨越公开事件的 yield，因此不会取消调用方自己的渲染/消费代码；下次推进事件前仍检查绝对截止时间。评测从官方期限扣除既有清理预留后，还在 supervisor 强制截止前留最多 10 秒用于协作收尾（短任务最多占一半）；硬截止仍回收不响应取消的进程，不延长官方期限。CLI 默认不设截止时间，没有新增累计预算。coding 上下文读取 CPU affinity 与 cgroup v1/v2 的 CPU/内存上限，未知值保持未知；POSIX 字符串命令明确使用 `/bin/sh`。

### 旧入口与可选组件

兼容模块保留原类型身份。新业务代码直接导入 Core 公开接口。仅 `forge/runtime/runner.py` 继续转发历史调用方使用的 `_place_request_context` 和 `_CallerDeadlineExceeded`，随旧入口退役一并移除。宿主的 `CodingPolicy` 根据实际工具实现决定结果预览，插件使用同名工具不会触发内置命令处理。

ForgeCode 在同一份 Python wheel 内隔离历史查询和在线 RPC。基础 SDK 保留旧导入路径、共享契约和 15 个数据库迁移。安装 `[cli]` 或 `[terminal]` 可使用 `forge history` 和 `forge engine`。验包时逐项核对 `application`、`engine` 和迁移文件的内容。ForgeCore 独立交付。

| 入口与调用方 | 保留范围与替代边界 |
|---|---|
| `forge history` → `application/legacy_import.py` | list 和 inspect 只读已有 SQLite，不加载 Engine 或 RPC 契约。prepare 扫描源并创建备份。独立导入先核对确认摘要和备份，再加载 Store 执行事务，不接管中断的工作项 |
| `forge engine`、`python -m forge.engine`、`scripts/harness_rpc_demo.py` | 保留旧客户端握手、审批、事件游标、恢复与数据库迁移。新应用使用 SDK，SDK 尚不能替代旧 RPC 历史查询 |
| `engine/lifecycle.py` | 保留兼容导入。阶段资源保留、判分期限和进程所有权有独立测试，外部调用方迁移情况未知 |
| `runtime/agent_loop.py`、`runtime/model_registry.py`、旧编程模块 | 公开兼容导入。内部使用 `coding`、`config`、`sessions/controls.py`、`runtime/factory.py`。旧类型和可补丁模块仍需同一对象 |
| `forge.validation`、文件与进程工具 | `_check_worker.py` 按路径启动，`forge.workers` 按角色启动，旧 Engine 子命令委托同一入口 |
| Harbor 适配器、`scripts/prepare_native_swe.py` | deadline 插件通过字符串注册，监督器以 `-m` 启动。Native SWE 准备脚本是独立的缓存构建入口，保留历史复现能力 |
| 通用渠道接口、MCP、插件示例 | 通过 SDK 注入渠道适配器。MCP 只读取显式配置，不按渠道凭据自动创建工具服务。 |
| 契约生成 | [共享契约](../../contracts/v1/README.md)维护 JSON Schema 与生成入口。TypeScript 从校验后的合并文件生成发布资源 |

基础 SDK 不安装 MCP 或消息平台 SDK。终端组合保留通用 MCP，配置和客户端按需加载。历史平台配置不参与普通启动，宿主不改写用户的本地配置。

共享消息、工具类型、标识、文件锁、存储路径、审批上下文及观测事件在实现中直接引用 `forge_core`。旧导出仍服务公开调用者和类型检查。模型工厂保留宿主配置与异常翻译，`agent_loop` 保留旧辅助函数，`verification` 等兼容别名按需指向同一编程模块。六个废弃循环选项只发出警告，不恢复旧行为。拆除这些外部入口需要单独的兼容版本评审。

## 2. 数据、扩展与边界

### 模型与上下文

| 责任 | 所在模块 |
|---|---|
| 主会话、探索、压缩和子 Agent 的模型策略 | `forge/coding/model_strategy.py` 把角色、模型选择、能力和禁用项转换为 `ModelPlan`。可选的 `SessionOptions.model_strategy` 返回完整计划，每个候选都须匹配已授权配置，并显式指定回退原因。显式工厂优先 |
| 模型基础设施 | `forge_core/models/` 提供 只读 `PROVIDERS` 目录、`ProviderConfig`、`ProviderRegistry` 和 `ModelGateway`。按需创建客户端。通用地址禁止凭据、查询串和片段 |
| 事件与投影 | `forge_core/events/model.py` 定义模型事件，`conversation.py` 定义会话事件。编程端产生工作区、审批与验证事实。CLI、渠道和 JSON 消费公开投影 |
| 模型协议 | Core 适配 Anthropic、Chat Completions、Responses、DeepSeek 和 Gemini。Chat 流解析由 OpenAI 与 DeepSeek 共用。私有续传只在有效终态后保存，跨模型切换采用可移植投影 |

Core 按请求记录同一逻辑调用下的各次传输和返回模型。可按作用域配置并发及速率限制，普通配置不新增限制。传输默认最多两次重试，底层提供方 SDK 的内部重试关闭。连接、超时、限流和服务端错误仅在尚未发布语义输出时自动重试；产生正文、思考或工具调用后不自动重放。有效 Retry-After 优先，超过 60 秒停止自动重试；否则使用可取消的抖动退避。显式协议修复/输出续写的次数独立限制，不恢复已取消副作用。

请求失败记录脱敏且有长度上限的 HTTP 状态、提供方请求 ID、错误类型/代码/参数/摘要，不转存请求正文或认证头。普通 coding 的检查上下文保留执行结果与时效事实，不因时效变化自动要求重跑；显式严格验收仍检查当前证据。

ContextManager 负责请求窗口、内容归档和压缩。共享循环给出权限、实际可用工具与调用方截止时间。`core` 使用通用助手提示词或调用方指定的提示词。`forge/context/coding.py` 仅在 coding 会话中装配执行环境、仓库规则、技能、任务与工作状态、验证证据和验收说明。按访问路径加载的 AGENTS.md/FORGE.md 等新规则需进入下一次模型请求，之后才能重试相应写入。

用户输入保留原文，任务管理器只补充历史中需要恢复的目标和任务状态。回合内，相同状态段留在原来的消息位置，变化的段只保留最新值。裁剪或压缩历史后按当前状态重新定位。这些运行说明只进入模型请求，Journal 仍记录实际请求快照。

默认窗口 262,144、输出上限 65,536 tokens；总预留 49,152，近期原文约 20,000。实际输出额度按剩余窗口与估算余量缩小。大工具结果超过 8,192 字符时保留头 4,096 和尾 1,024，完整原文留在受限 artifact 和 Journal。图片与工具配对保持完整。估算不冒充提供方精确计费。

Harness 没有累计模型次数、工具次数、token 或回合总时长预算。TurnState/ObservedModelClient 只记录实际用量；单次命令默认 120 秒且可显式延长，网络超时、取消、模型容量与评测器期限独立保留。

### Journal、恢复与导出

首回合前已提交的排队输入也可自动恢复。`SessionStore.read_records` 和 `read_payload` 供历史诊断与投影使用。`sessions.trajectory.request_accounting` 按实际请求统计，区分全角色观测与旧根会话记录，未知用量保持未知。

Journal 是默认执行事实源，CLI/SDK 不再自动写第二份 trajectory。模型输入快照可按摘要重建；正文/思考/参数增量实时显示、分批落盘，终态、重试、取消及消费者关闭排空缓冲。授权和工具执行事实保持同步持久化。突然硬退出可能丢失最后尚未落盘的诊断分片，不能据其缺失推断工具未执行。

完整工具结果在上下文裁剪前记录，大载荷使用带摘要的外部 payload。会话、回合、请求、调用和后台作业保留各自身份。未知用量保持未知；已取消、失败或不确定的执行不会被“恢复”改写为成功。

Journal 先保存大结果文件，再追加引用它的日志。写入确认后才更新序号、父记录和回合状态。追加前失败保留原进度，排除故障后可以继续。追加开始后若无法确认结果，原写入器会以 `SessionWriteUncertainError` 拒绝继续写入和提交。调用方应重新打开会话核对记录，不能自动重放工具。POSIX 上还同步新建目录项，Windows 未提供同等的目录同步保证。

工具异常保留脱敏的类型、原因链和执行阶段，原因链最多 4 层、每条文字最多 1024 字符；空消息仍有异常类型。回合中断分别记录工具执行、调用方取消、上游取消或消费者关闭；工具引起的中断关联调用 ID、错误码和执行状态。并行批次将触发中断的工具异常作为主因，保留同批其他工具的取消事实。不确定副作用仍停止批次并要求检查，不自动重放。Journal 与两种轨迹导出保留这些诊断。

helper 的错误响应保留相同原因链，宿主调用还记录 worker 退出码和清理结果；管道模式保留最多 4096 字节的脱敏 stderr 摘要，文件输出的服务不建立额外 stderr 管道。后端和 `job_output` 转发原始错误明细、命令超时及输出不完整标记，不把通用错误码当成已定位的根因。

`forge.sessions.store.SessionStore` 通过 `forge_core.sessions.store` 读写原目录和 v2 记录。打开时从同一条有效链恢复消息、写入头和工具 ID。追加时在进程锁内核对父记录和序号，拒绝过期写入者。steering 只在请求边界消费，follow_up 等待下一轮，取消后未消费输入保留。

ForgeCode 注入应用版本、原目录策略和 `forge.coding.codec.CodingCodec`，负责 ActiveTask、历史范围补全和文件证据过滤。工作区与会话数据目录仍需分离。纯 Core 显式接收 scope 和 data_root，遇到未识别的任务时保留原始载荷并拒绝续写或分支。旧格式中性日志只读，显式 fork 才能继续。文件检查点恢复仍检查权限与文件版本，不重放历史工具。

ATIF v1.7 与 OpenAI messages JSONL 均为离线脱敏投影，包含失败、取消、部分响应和未知结果。ATIF 将实际收到的思考分片写入 `reasoning_content`，请求未结束时也保留已收到的内容；各步骤保留 `turn_id`，所有回合终态以 system 步骤保存原状态、原因和统计，包括 `caller_deadline_exceeded`。这些字段不推断未收到的思考，也不把请求取消误当作回合结束原因。原 Journal 不修改。新建/恢复事件记录产品版本；ATIF 区分记录版本、mixed/unknown 与当前导出器版本。旧 TrajectoryRecorder 可显式使用。蒸馏、SFT/DPO、tokenizer 和训练执行已移除。

后台作业的启动、跨回合保留、取消及移交也进入导出。OpenAI 元数据按 `origin_turn_id` 关联原始调用，ATIF 保留生命周期事件；有活跃作业时记录未闭合，已移交服务单独列出，不能把移交误记为进程退出。

### 插件、工具与交付

PluginHost 只加载明确受信任的 Python 插件，按依赖顺序启动，失败撤销，逆序关闭资源。PluginContext 支持工具、服务、模型/执行提供方、Hooks、子任务和完成检查。ToolContract 不要求根路径；文件修改元数据是具体工具的可选能力。插件工具仍走 Executor，可信插件以宿主权限运行。

Hooks 保留匹配规则、JSON 协议和有界输出，外部进程由 LocalProcessOwner 管理。MCP 管理自己的连接与进程；取消、输出超限和清理失败不能返回虚假的 allow。Skills 逐步加载资源，YAML 依赖仅属于 coding extra。消息渠道作为可选受管服务接入同一会话。

自然语言开发复用严格 coding 回合。固定验收由控制器持有；候选代码、配置、自测和独立业务检查分别判断，不能通过修改验收预期自证成功。完成后不自动启用。回执绑定两个包的源码。v2 交付包携带 SDK 时必须同时携带锁定的 Core wheel，源码模式要求预装匹配版本。v1 归档仍可读。导入不安装、不执行、不信任旧回执，新环境需重新 check。

### 权限与宿主执行

权限预设同时描述执行模式和审批。普通 coding 默认宿主执行；受限文件模式使用路径策略，缺少进程能力时拒绝。切换只在空闲时准备新资源，确认旧资源清理并持久化一条组合事件后发布状态。受管子任务继承父权限，不能换更宽的提供方。

`tools/file_backend.py` 将宿主操作与只允许文件的会话分开。`read-only` 禁止写入，`workspace-write` 使用显式可写根或默认的工作区及平台临时目录。`permissions/paths.py` 校验实际文件身份与链接，文件助手在每次请求时复核策略摘要和工作区。

进程、Git 和 `verify` 在受限文件模式下返回 `SANDBOX_UNAVAILABLE`。恢复旧会话时读取既有 `sandbox_mode`，保留审批和外部协议字段。旧策略未声明宿主权限时，助手也会拒绝启动进程。文件策略和进程清理都不提供操作系统隔离。

普通宿主命令由 `release/process_owner.py` 管理。私有执行桥及其命令目录已移除，兼容契约中的桥方法表为空。旧 Engine 仅在显式 `local-trusted` 下运行宿主工具，要求系统隔离的执行仍被拒绝。

文件实际目标按模式检查，链接/Junction 不触发全工作区启动拒绝。单次扩大权限需明确理由和 allow_once，快照、执行与观察共用临时后端；完成后关闭，不改变会话模式。既有 deny、显式任务范围、环境凭据过滤与工具自带策略继续生效。清理未知返回 indeterminate 并保留现场，不主动重放。

宿主命令保留任务原有的 PATH、HOME 与临时目录，通过现有凭据/加载器过滤后传递。辅助进程用绝对解释器路径启动，不把 Harness 的 Python 环境插到任务 PATH 前面。npm 启动器用进程内的 `FORGE_TASK_PATH` 交接原始搜索路径；共享子进程过滤恢复任务路径优先级、把管理工具目录留作后备，并移除交接变量。

宿主有限命令在进程所有权就绪后开始等待响应，显式策略限时仍约束整个操作。Linux 的启动通知和清理回执走独立管道。Worker 在最后一次唤醒后仍用 `waitpid` 回收子进程，确认没有子进程才发送 `clean`。命令退出码、超时和输出完整性分别记录。回执缺失、损坏或无法确认回收时报告 `unknown`，内外两层任一清理未知的已派发操作按 `INDETERMINATE` 处理。响应超时且已确认回收时保留 `helper_response_timeout`。日志区分提交、等待响应和等待 Worker 退出，命令只派发一次。

## 3. 评测与验证

[评测指南](../../benchmark/README.md)维护依赖、任务选择、官方镜像、并发、限时和错误排查。这里说明评测入口与运行时的边界。

| 阶段 | 实现及约束 |
|---|---|
| 冻结 | `benchmark/harbor/platform.py` 固定任务、源码、模型、角色、凭据引用、插件和策略。计划、上传和再次校验共用文件清单，只接受锁定的 Core |
| 装配 | 任务容器经 `open_runtime` 装配 `full-access/never`。evaluation Profile 不读取个人模型表、任务目录凭据、未冻结权限规则、目录 Hooks 或 MCP |
| 执行 | 默认直接使用官方镜像，一次尝试，零任务级自动重试。环境准备与任务并发分别控制。排队不消耗官方阶段时限，外部截止时间传到运行时 |
| 判分 | 官方 grader 独立评分。候选补丁在 Agent 计时结束后采集，失败单独记录。测试执行证据、官方 reward、运行错误与清理状态分别保留 |
| 追踪 | 缺失用量保持未知，所有尝试和未判分项保留。未确认资源归属或仍可能有进程存活时，不删除工作区 |
| 本地夹具 | `evals.runner` 在 Git 工作区准备、依赖安装和模型创建前检查进程能力。通过后由独立 verifier 执行公开与隐藏测试及差异检查 |

新运行的完成策略默认为 `normal`，旧冻结配置按原协议解释，缺失字段时保留原有 `strict` 语义。旧 RunSpec 的累计预算字段只供归档读取。Aider 反馈实验、历史授权和测试分母见[历史记录](../../benchmark/harbor/README.md)。

### 验证边界

架构检查阻止通用内核依赖 CLI、旧控制面或提前加载的领域组件。完整回归核对提交、平台、分片、锁、源码指纹、清单及 JUnit。缺项、重复、跳过和混用尝试均阻止验收。合成 Git 基线只复用不可变内容，每项测试独占索引、工作区和评分状态。

安装演练单独核验 SDK、插件跨环境交付及两份 wheel 的内容。脚本测试不证明真实模型效果、公开评测成绩或系统隔离能力。CI 触发范围、运行命令和耗时分析见[开发与验证](../install/terminal-quickstart.md#开发与验证)。

## 4. 核心调用链与证明边界

```mermaid
flowchart LR
    A[CLI / SDK / 渠道] --> B[会话装配]
    B --> C[模型与工具循环]
    C --> D[工具校验与权限]
    D --> E[所选执行提供方]
    C --> J[Journal]
    D --> J
    J --> X[恢复 / 诊断导出]
    P[可信插件] --> B
    V[独立验收 / 官方 grader] --> R[验证结果]
    C --> R
```

执行事实来自 Journal，模型摘要不改变它；调用方验收来自独立检查，不能由最终文案替代。随包分发的许可见[第三方声明](../../THIRD_PARTY_NOTICES.md)。独立的 [Pi 对比实验](../../benchmark/README.md#确定性-pi-对照)使用自己的依赖锁和许可，通过手动工作流运行。工程实现和历史贡献以实际 Git 提交为依据。
