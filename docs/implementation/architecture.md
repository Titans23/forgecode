# ForgeCode 1.0.0 架构

本页说明当前实现；操作步骤见[使用指南](../install/terminal-quickstart.md)，概念、实例、源码追踪和同类产品对比见[架构 Wiki](../architecture-guide.html)。当前工作和最近验证在 [progress.json](progress.json)，历史记录从 Git 和冻结证据读取。

[高清架构总图](architecture-overview.svg)从一条 coding 指令开始，展开会话装配、模型和工具循环、权限与进程、Journal、插件交付及独立评测。图内 ForgeCore 链接指向公开主分支。联调版本以 `core-artifact.lock` 对应的本地 wheel 为准，架构 Wiki 中固定版本的代码片段保留原路径。

## 0. 定位与组合

ForgeCode 是轻量、可扩展的 Python Agent Harness。Coding Agent 与终端是默认应用；Personal、Robot 等领域通过插件组合相同内核，各领域适配另行验证。基础 SDK 提供模型/工具循环、权限、上下文、会话、取消和 Journal，不依赖工作区、Node、CLI、YAML 或具体模型 SDK。

`AgentDefinition` 选择能力，`SessionOptions` 选择运行参数和执行边界，`RunProfile` 选择入口及可选路由。普通 coding 默认宿主 `danger-full-access` + `never`；core 没有仓库上下文、任务管理、检查点、命令作业或工作区执行锁。

coding 的 `features` 可选择 tasks、repository、skills、hooks、mcp、checkpoints。注册表按 `tools` 选择工具，再导入对应实现和依赖，保持原有顺序。仅含支持后台命令的工具时创建 CommandJobs。strict 完成策略需要 tasks/repository；普通回合无强制全盘扫描、自动检查点、独立意图路由或完成门禁。

`finish_task` 的模型自填验收条件仅在调用方启用 `require_acceptance_reconciliation` 时注册和核对；普通模式不会因引用措辞不匹配而把 completed 改成 partial。已显式配置的完成检查、调用方要求和有限命令等待仍生效；模型声明 partial/failed 保持原状，完成声明也不代表官方判分通过。

普通 coding 使用固定的基础工具组合，Skills 根据实际目录显示，插件与 MCP 可继续注册工具。专用 Git、目录管理、Explore 和交付审查按组合选择；显式启用任务能力或恢复已有计划时提供计划工具。每个模型请求从同一份经过权限与模型能力过滤的工具定义生成操作指引。后台回执标明运行状态，长输出按字符游标分页。

旧应用 RPC 没有组合选择参数，适配器在同一运行时显式装配历史工具集合，保留 Explore 的子请求与计费投影。终端和 SDK 的普通会话使用新的默认集合。

普通 CLI/SDK 会话的 `verify` 只接收命令、工作目录、stdin、超时和单次授权参数，记录退出码、输出、耗时及执行时的工作区状态，不要求 JSON 报告、检查 ID 或需求绑定，也不分析检查程序是否足以证明任务完成。`AgentDefinition(completion="strict")` 或显式 TaskPolicy 才装配完整验收接口；两种模式复用同一命令执行与授权路径。既有低层 `VerifyTool` / `create_default_registry` 的默认接口为兼容调用方保持不变，可用 `strict=False` / `strict_verification=False` 选择简化接口。

开发版通过 `core-artifact.lock` 固定独立仓库 ForgeCore 的提交、版本和 wheel 摘要，uv 使用已核验的相对路径制品。
消费方对照构建清单、项目依赖和 uv 锁。应用 wheel 内只声明 Core 精确版本并附带受审锁。Python 基础 wheel 通过独立临时目录构建，排除旧 `forge/_sandbox`。npm 完整归档另带平台专用的 `forge-code-native` wheel，缓存身份绑定三个制品、平台、Python、工具和约束，每次命中前复核归档内的制品。Harbor 冻结和上传阶段仅复制锁指定的单份 Core，锁和制品均计入快照指纹。旧单包快照沿用原安装逻辑。
`forge_core` 定义消息、工具与流事件类型、观测上下文、严格 JSON、事件校验、用量计价和脱敏。旧模块显式重导出同一对象。
事件目录与其引用的 schema 由 Core 维护，`scripts/check_contracts.py` 从安装包投影到应用及 TypeScript 契约。
ForgeCore 负责 Journal v2 的读写、分支、追加锁、故障恢复和输入队列。共享组件还包括工具目录、授权规则、可信插件生命周期、模型流观察、上下文压缩、只读轨迹导出及唯一的回合循环。ForgeCode 负责宿主配置、编程任务、文件检查点、模型别名与凭据解析、权限审批、仓库证据、调试采集、RPC、数据库和网络发送。插件回调在宿主进程内执行，工具的验证资格由受信任的注册信息决定。模型、CLI、coding、MCP、观测、渠道、验收和 benchmark 依赖按 extra 安装。Docker 不参与日常 SDK/CLI 安装和运行。

## 1. 内核与调用链

| 模块 | 职责 |
|---|---|
| `forge/agents.py`、`api.py`、`runtime/factory.py` | 配置、会话 API 与唯一运行时装配 |
| `forge_core/runtime/agent_loop.py`、`runner.py` | Python 回合循环与模型、工具事件消费 |
| `forge_core/events/model.py`、`conversation.py` | 模型与会话事件的唯一定义，两个 `runtime/state.py` 保留兼容导出 |
| `forge_core/runtime/executor.py`、`tool_batch.py` | 参数、授权、Hook、派发与有序结算 |
| `forge/coding/agent.py`、`composition.py` | 编程会话、策略装配和宿主资源释放 |
| `forge/config.py`、`sessions/controls.py` | 宿主别名、凭据解析、切换、恢复与检查点 |
| `coding/completion.py`、`verification.py`、`delivery.py`、`check_contracts.py` | 编程完成条件、验收证据、交付判断与检查继承 |
| `coding/workspace.py`、`environment.py`、`intent_router.py` | 工作区变化、执行环境与可选意图分析 |
| `context`、`sessions` | 请求窗口、压缩、Journal、队列与恢复 |
| `tools`、`tasks`、`skills` | 可组合的 coding 能力 |
| `plugins.py`、`development.py`、`validation.py`、`delivery.py` | 可信扩展、自然语言开发、独立检查与交付 |
| `permissions`、`execution.py`、`sandbox` | 审批和可选执行提供方 |
| `workers.py`、`release/processes.py` | 文件/进程 worker 与真实进程所有权 |
| `cli.py`、`terminal.py`、`terminal_input.py` | 终端消费事件、输入与屏幕管理 |
| `benchmark`、`evals` | 官方基准与本地夹具的独立判分 |
| `application`、`engine` | 旧 RPC、SQLite 和历史读取兼容 |

独立 SDK 从 `forge_core.api` 打开，要求私有 `data_root` 和注入的模型工厂，默认 Agent 为 core。旧 `forge.api` 保留默认 coding、工作区检查和模型、沙箱、权限切换。两者共享 `HarnessSession` 的流、队列、取消和关闭，以及 `runtime.factory` 的新建、恢复、分支和工具选择。中性会话的逻辑作用域沿用 `data_root/agents/<name>`。前台子会话继承父回合已授权工具、插件配置与绝对期限，用量归入父回合，借用的客户端和执行后端仍由父会话关闭。

CLI/API 使用 `open_runtime → create_runtime → Conversation.stream → TurnRunner → ToolExecutor`。模型提供方由 Core 按需导入。ModelStartup 持有构造中的客户端；失败时关闭，成功后把资源交给 Conversation。旧 Engine 不参与普通 CLI/SDK/benchmark 运行；旧 worker 子命令委托 `forge.workers`。共享 ID、JSON 编码和外部操作期限也不依赖旧控制面。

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

ForgeCode 在同一份 Python wheel 内隔离历史查询和在线 RPC。基础 SDK 保留旧导入路径、共享契约和 15 个数据库迁移。安装 `[cli]` 或 `[terminal]` 可使用 `forge history` 和 `forge engine`。验包时逐项核对 `application`、`engine` 和迁移文件的内容。ForgeCore 和平台原生资源仍各自交付。

| 入口与调用方 | 保留范围与替代边界 |
|---|---|
| `forge history` → `application/legacy_import.py` | list 和 inspect 只读已有 SQLite，不加载 Engine 或 RPC 契约。prepare 扫描源并创建备份。独立导入先核对确认摘要和备份，再加载 Store 执行事务，不接管中断的工作项 |
| `forge engine`、`python -m forge.engine`、`scripts/harness_rpc_demo.py` | 保留旧客户端握手、审批、事件游标、恢复与数据库迁移。新应用使用 SDK，SDK 尚不能替代旧 RPC 历史查询 |
| `engine/lifecycle.py` | 保留兼容导入。阶段资源保留、判分期限和进程所有权有独立测试，外部调用方迁移情况未知 |
| `runtime/agent_loop.py`、`model_registry.py`、旧编程模块 | 公开兼容导入。内部使用 `coding`、`config`、`sessions/controls.py`、`runtime/factory.py`。旧类型和可补丁模块仍需同一对象 |
| `forge.validation`、文件与进程工具 | `_check_worker.py` 按路径启动，`forge.workers` 按角色启动，旧 Engine 子命令委托同一入口 |
| Harbor 适配器、`scripts/prepare_native_swe.py` | deadline 插件通过字符串注册，监督器以 `-m` 启动。Native SWE 准备脚本是独立的缓存构建入口，保留历史复现能力 |
| Channels、Office、MCP、插件示例 | 可选。CLI 按需导入。渠道入口为 `integrations`、`feishu` 和 `gateway`，Office 通过 `office-mcp` 子进程启动。插件示例供开发、交付复验及比较实验使用 |
| 契约生成、旧训练与蒸馏代码 | 退役。仓库不再保存第二份 TypeScript schema JSON，由构建从已校验的合并文件生成独立产物。wheel 排除旧训练、蒸馏和内嵌原生资产 |

本地拆包试验中，移出 21 个模块仍需保留旧入口。基础 wheel 缩小约 63 KiB，依赖数不变，装回 RPC 后两个 wheel 合计增加约 10 KiB，还需协调版本和卸载顺序。因此保留单包。回退时使用上一套已核验的应用和匹配的 Core 制品，保留数据库与 Journal，遇到不兼容的数据库版本时停止。

基础 SDK 不安装 MCP 或消息渠道 SDK。终端组合保留 MCP 以兼容启用服务的项目，配置和客户端按所选能力装配。Office 复用 MCP。终端另选 `channels` 时，当前跨平台锁增加 7 个包名。渠道凭据、实际连接和桌面扩展不参与普通启动。

共享消息、工具类型、标识、文件锁、存储路径、审批上下文及观测事件在实现中直接引用 `forge_core`。旧导出仍服务公开调用者和类型检查。模型工厂保留宿主配置与异常翻译，`agent_loop` 保留旧辅助函数，`verification` 等七个别名按需指向同一编程模块。六个废弃循环选项只发出警告，不恢复旧行为。拆除这些外部入口需要单独的兼容版本评审。

## 2. 数据、扩展与边界

### 模型与上下文

`forge/coding/model_strategy.py` 负责把角色、会话选择、能力要求和禁用项转换为 `ModelPlan`。默认只有一个候选。显式配置备用候选时，宿主还需提供允许切换的错误类型，并用 `gateway_for_plan` 按引用绑定已授权的模型和凭据。主任务、探索、压缩及前台子 Agent 复用同一模型接口。意图识别由入口独立启用。

`forge_core.events` 与旧导入共享类型。模型适配器产生文本、推理、工具参数、用量与响应终止事件。TurnRunner 按顺序结算工具，完整回合只发布一次 `TurnCompleted`。工作区和验证事实来自编程端。Core 将各次尝试、失败和取消写入 Journal，连续分片可以合并。CLI、渠道和 JSON 只消费公开事件，旧 RPC 保留独立的快照、游标和确认机制。只读回放不重新调用模型或执行工具。

`forge_core.models` 提供 ModelClient、ProviderRegistry 和进程内 ModelGateway。每个宿主只使用本次授权的提供方和凭据。Core 的基础安装不含模型 SDK。旧模型入口转发到相同适配器。Anthropic、Chat Completions、Responses 和 Gemini 适配器输出相同事件；Chat 流解析在 Core 的 `models/providers/chat_stream.py`，输入转换与 OpenAI 轨迹导出共用实现。

Anthropic 原始事件按顺序拼接 thinking、signature、text 和 tool_use。完整且通过校验的提供方状态随 Journal 保存，只向同模型/提供方续传；模型切换使用可移植消息投影。中断、截断或协议错误不发布可续传状态，历史丢失的数据不补造。

普通会话和插件提供方通过 Core 的 `models/api.py` 建立 `ModelGateway`，先按授权和能力筛选，再通过注册表构造传输。应用显式注入的工厂优先。模型事件定义在 `events/model.py`，会话事件定义在 `events/conversation.py`，旧路径重导出相同类型。

Core 按请求记录同一逻辑调用下的各次传输和返回模型。可按作用域配置并发及速率限制，普通配置不新增限制。传输默认最多两次重试，SDK 内部重试关闭。连接、超时、限流和服务端错误仅在尚未发布语义输出时自动重试；正文、思考或工具调用后不透明重放。有效 Retry-After 优先，超过 60 秒停止自动重试；否则使用可取消的抖动退避。显式协议修复/输出续写的次数独立限制，不恢复已取消副作用。

请求失败记录脱敏且有长度上限的 HTTP 状态、提供方请求 ID、错误类型/代码/参数/摘要，不转存请求正文或认证头。普通 coding 的检查上下文保留执行结果与时效事实，不因时效变化自动要求重跑；显式严格验收仍检查当前证据。

ContextManager 负责请求窗口、内容归档和压缩。共享循环给出权限、实际可用工具与调用方截止时间。`core` 使用通用助手提示词或调用方指定的提示词。`forge/context/coding.py` 仅在 coding 会话中装配执行环境、仓库规则、技能、任务与工作状态、验证证据和验收说明。按访问路径加载的 AGENTS.md/FORGE.md 等新规则需进入下一次模型请求，之后才能重试相应写入。

用户输入保留原文，任务管理器只补充历史中需要恢复的目标和任务状态。回合内，相同状态段留在原来的消息位置，变化的段只保留最新值。裁剪或压缩历史后按当前状态重新定位。这些运行说明只进入模型请求，Journal 仍记录实际请求快照。

默认窗口 262,144、输出上限 65,536 tokens；总预留 49,152，近期原文约 20,000。实际输出额度按剩余窗口与估算余量缩小。大工具结果超过 8,192 字符时保留头 4,096 和尾 1,024，完整原文留在受限 artifact 和 Journal。图片与工具配对保持完整。估算不冒充提供方精确计费。

Harness 没有累计模型次数、工具次数、token 或回合总时长预算。TurnState/ObservedModelClient 只记录实际用量；单次命令默认 120 秒且可显式延长，网络超时、取消、模型容量与评测器期限独立保留。六个旧循环参数仅兼容接收并警告，不生成状态或校验值。

### Journal、恢复与导出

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

PluginHost 只加载明确受信任的 Python 插件，按依赖顺序启动，失败撤销，逆序关闭资源。PluginContext 支持工具、服务、模型/执行提供方、Hooks、子任务和完成检查。ToolContract 不要求根路径；文件修改元数据是具体工具的可选能力。插件工具仍走 Executor，可信宿主 Python 不属于原生沙盒覆盖范围。

Hooks 保留匹配规则、JSON 协议和有界输出，外部进程由 LocalProcessOwner 管理。MCP 管理自己的连接与进程；取消、输出超限和清理失败不能返回虚假的 allow。Skills 逐步加载资源，YAML 依赖仅属于 coding extra。消息渠道作为可选受管服务接入同一会话。

自然语言开发复用严格 coding 回合。固定验收由控制器持有；候选代码、配置、自测和独立业务检查分别判断，不能通过修改验收预期自证成功。完成后不自动启用。回执绑定两个包的源码。v2 交付包携带 SDK 时必须同时携带锁定的 Core wheel，源码模式要求预装匹配版本。v1 归档仍可读。导入不安装、不执行、不信任旧回执，新环境需重新 check。

### 权限与可选沙盒

权限预设同时描述执行模式和审批。普通 coding 默认宿主执行；受限模式使用所选提供方，失败不回退。切换只在空闲时准备新资源，确认旧资源清理并持久化一条组合事件后发布状态。受管子任务继承父权限，不能换更宽的提供方。

内置提供方复用 DSH sandbox-local/subprocess-local 0.2.1-alpha.1。文件 helper 做可信路径策略，命令/Git/verify 按需启动原生 runner；不在 CLI 启动时遍历所有目录或修改 ACL。Windows 原生 workspace-write 仍需要 WRITE_OWNER 和 DSH 的 ACL/完整性标签授权；Linux runner 由 DSH 选择。完整读取、网络和硬资源隔离仍未完成，strict 强隔离准入保持拒绝。

宿主进程和受限文件操作共享 Python 文件客户端。内置受限提供方仅在进程工具、Git 或显式预检时加载原生启动器。安装版从同一环境的 `forge_code_native/` 读取资源，按应用固定的版本、协议和清单摘要校验，不搜索工作区。源码开发版使用编译后的本地桥。更新原生版本时须分别核验两个平台的清单并更新 `forge/sandbox/assets.py` 的摘要。

桥清单 v2 限定 x64 宿主、依赖锁和逐文件摘要。构建只选当前平台的原生文件，保留动态加载入口、协议、许可、声明及源映射。`node-pty` 的 PDB 独立存入构建输出的 `private/`，按二进制摘要和调试标识查找，不进入 npm 包。

文件实际目标按模式检查，链接/Junction 不触发全工作区启动拒绝。单次扩大权限需明确理由和 allow_once，快照、执行与观察共用临时后端；完成后关闭，不改变会话模式。既有 deny、显式任务范围、环境凭据过滤与工具自带策略继续生效。清理未知返回 indeterminate 并保留现场，不主动重放。

宿主命令保留任务原有的 PATH、HOME 与临时目录，通过现有凭据/加载器过滤后传递。辅助进程用绝对解释器路径启动，不把 Harness 的 Python 环境插到任务 PATH 前面。npm 启动器用进程内的 `FORGE_TASK_PATH` 交接原始搜索路径；共享子进程过滤恢复任务路径优先级、把管理工具目录留作后备，并移除交接变量。受限提供方仍使用自己的执行环境。

宿主有限命令在进程所有权就绪后开始等待响应，显式策略限时仍约束整个操作。Linux 的启动通知和清理回执走独立管道。Worker 在最后一次唤醒后仍用 `waitpid` 回收子进程，确认没有子进程才发送 `clean`。命令退出码、超时和输出完整性分别记录。回执缺失、损坏或无法确认回收时报告 `unknown`，内外两层任一清理未知的已派发操作按 `INDETERMINATE` 处理。响应超时且已确认回收时保留 `helper_response_timeout`。日志区分提交、等待响应和等待 Worker 退出，命令只派发一次。

## 3. 评测与验证

基础 wheel 保留评测 Python 模块。目录查询、历史报告和 OpenAI 轨迹导出不加载 Harbor。官方任务校验、计划与 ATIF 格式校验才需要相应依赖，见[评测入口](../../benchmark/README.md#按需安装与入口)。本地 YAML 夹具单独使用 PyYAML。

新计划记录模型路由、请求重试、计量、官方评分和期限策略。评测会话只使用显式模型、角色和凭据引用，不合并个人模型表，不读取任务目录的模型配置。缺少指定配置会在调用前失败。冻结、再次复制和上传使用同一份文件清单。分包快照只接受一份锁定 Core，启动前重新核对内容和文件集合。旧单包快照保留原始字节，历史辅助脚本单独绑定。

公共基准通过 `benchmark.harbor.platform` 冻结任务、源码、模型、插件、完成策略和条件，再走同一 Harbor runner。默认官方预构建镜像、一次尝试、零任务级自动重试、独立官方 grader。缺少镜像/资源保持未验证，不自动构建预热镜像。旧 Aider 反馈修复入口单独兼容，不能与无外部反馈协议混报。

Harbor 任务并发与环境准备并发分别冻结；准备默认最多 4 道，涵盖建容器、健康检查和 Agent 安装。复用现有 job 插件在准备前排队，排队不消耗官方阶段期限，准备结束或取消立即释放槽位。Agent 与判分仍受 Harbor 总任务并发约束。Docker 查询按完整输出和 60 秒操作期限执行；查询错误独立于官方阶段超时，避免把短查询失败误报为环境运行了 600 秒。

`eval drain` 通过宿主控制文件停止新题派发。现有插件在 Harbor 任务并发槽位内、Trial 创建前检查请求；已接收的题目继续完成各阶段，拒绝派发的题目保持未启动。控制器以 `paused` 和未派发列表记录结果，保留实际子进程退出码，不自动重跑。整轮取消仍走 `cancel`：先记录 `cancelling` 并维持清理心跳，核对同一 Docker 引擎和空基线后先停止全部本轮活动容器，再逐项删除有所有权记录的卷和网络。旧版控制器不支持 drain，不对其补造能力。

安装命令共用一个日志入口，执行仍使用环境原有的 exec 和 Harbor 错误分类。失败时在已有 setup 日志目录保存脱敏输出、退出码及原因链；每段输出上限 1 Mi 字符，超限保留头尾并明确标记。没有返回结果的取消或超时只记录已知异常，不补造输出或退出码；写日志失败不覆盖原异常。

环境清理只修正本题日志与产物挂载的属主。属主修正最多占清理期限的三分之一（上限 15 秒）。Compose 停止宽限为 5 秒，准备与关闭共用一个 60 秒期限。删除结束后，若同一 Docker 引擎上的空基线项目仍有资源，按清单回收该项目的容器、项目卷或已关联的匿名卷，以及网络。补救最多 60 秒，外部命名卷由调用方管理。回执保留 Compose 和补救阶段的异常，以最终资源查询确认 clean。

补丁在 Agent 官方计时结束后、grader 开始前采集，独立限时 30 秒，另留最多 10 秒清理和传输余量。复用进程 supervisor 回收 Git 子树；超过 100 MiB 即停止读取，不继续耗时统计完整大小。采集超时/失败只写入 `forgecode-patch-capture.json`，不覆盖 Agent 退出状态、不阻止官方判分；缺失归档不能当成空补丁或完整可重建工作区。

容器中的评测入口也经 `open_runtime` 装配 full-access/never 执行策略和文件提供方，不使用未配置的旧权限路径。evaluation Profile 不加载机器上未冻结的权限规则、目录 Hooks 或 MCP；显式冻结的插件仍由同一 PluginHost 加载和关闭，模型配置在装配前后均与冻结输入核对。

新运行默认 normal，严格完成检查必须显式选择；旧冻结配置缺少字段时保留原 strict 语义。RunSpec 旧预算字段只供归档读取，新计划拒绝它们；有预算的历史实验应使用其原源码，不能在当前版本忽略预算后冒充同条件复测。

`evals.runner` 使用 HarnessSession 和共享模型配置。它的 Agent 与独立 verifier 默认 workspace-write，运行前显式预检原生进程边界；这不同于普通 CLI 的默认宿主执行。setup、公开/隐藏测试和 diff check 属于独立判分，受各自命令期限约束。最终成功以独立结果为准，Agent 的完成声明不等于测试通过。

结果保留全部尝试、基础设施错误、未判分项、真实时间和已知用量小计；缺少用量不填零。明确声明的 partial 和对应非零退出不自动归为 Harness 故障：已有独立判分时按判分归类，无判分时保持未完成，原始退出码和 partial 原因仍保留。真实工具异常、超时、取消、安装或判分错误优先，不被完成声明覆盖。旧 normalized 契约以 failed 表示 partial，并在 termination_reason 保留精确原因；报告保留原始 partial 状态。清理仅针对拥有记录的资源，未知清理不删除可能仍有活进程的工作区。公开测试轨迹标记 evaluation-only，历史成绩不能归为 1.0.0 成绩。

判分健康状态与官方 reward 独立：存在有效且测试数大于零的 CTRF 报告时，标记已执行，避免已恢复的安装错误文本覆盖测试结果；否则复用既有明确 bootstrap 错误诊断。没有可选测试报告本身只表示证据未知，不推断环境失败。报告同时展示健康状态及清理失败计数；判分后的清理异常保留为独立事实，不覆盖已产生的分数或 partial 声明。

开发验证按变更范围执行，稳定后运行相关回归一次；CI 覆盖 Windows、Ubuntu 22.04/24.04、最小 SDK/第二环境插件交付与依赖检查。架构检查阻止内核依赖 CLI/旧控制面及提前加载可选领域模块；公共消息、工具、模型事件、Agent 配置和运行时绑定进入类型检查。

确定性实现验证、原生平台验收、安装包验证和真实模型实验分开报告。完整 OS 隔离、macOS 原生接入、真实领域适配和新模型评测不因发布版本号而获得通过结论。

完整回归在核对提交、锁、平台和分片覆盖后，按平台汇总 JUnit 用例耗时最高的五个模块。累计用例耗时与并行分片的实际运行时间分开统计。SDK 验包核对 Core 锁、应用内容和体积，原生清单随 Bridge 构建核验。组合回退使用[原始制品与依赖锁](../install/terminal-quickstart.md#回退安装组合)，保留用户数据。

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

执行事实来自 Journal，模型摘要不改变它；调用方验收来自独立检查，不能由最终文案替代。DSH/pi 的复用边界与许可见 [THIRD_PARTY_NOTICES](../../THIRD_PARTY_NOTICES.md)。工程实现和历史贡献以实际 Git 提交为依据。

开发期快检和本地定向回归不签发 CI 凭证。远程入口用提交差异选择文档检查、单一已知范围的定向测试或完整回归。手动、定时和高风险变更执行完整回归。定向结果不能替代完整验收。

完整回归在 Windows、Ubuntu 22.04 和 24.04 独立收集测试，按模块历史开销分配工作。每个平台的第一组同时执行契约与质量检查。汇总时重新计算分配，按运行、重试次数、提交、平台、源码指纹和依赖锁核对原始报告、清单和 JUnit。遗漏、重复、篡改、跳过或混用结果会阻止验收。合成 Git 基线仅复用不可变文件内容，每个案例独占索引、工作区和评分状态。
