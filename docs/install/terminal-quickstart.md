# ForgeCode 1.0.0 使用指南

按需阅读：[安装](#安装与升级) · [模型配置](#模型配置) · [终端会话](#终端与会话) · [权限与执行](#权限与执行) · [SDK](#sdk-与能力组合) · [插件与交付](#插件开发与交付) · [评测与轨迹](#评测与轨迹) · [开发验证](#开发与验证)。源码讲解和历史资料从[文档导航](../README.md)进入。

## 安装与升级

先确认安装来源。同为 `1.0.0` 的应用可能使用不同的 Core 和交付方式。升级前保留原始安装包、提交号和锁文件，退出正在运行的终端与 Engine。

| 使用场景 | 准备条件 | 操作 |
|---|---|---|
| 当前源码的 Python 终端或 SDK | Python 3.12+、uv、匹配的 Core 制品 | [准备 ForgeCore](#准备-forgecore)后选择 extra |
| 已构建的本机 npm 包 | Git、Node.js 22.13+，Windows x64 或 Linux x64 | `npm install -g ./titans23-forgecode-1.0.0.tgz` |
| 从当前源码构建全局终端 | Git、Node.js 22.13+ 和可核验的 Core | 在仓库根目录运行 `npm run setup` |
| 复现历史标签 | 对应提交的文档、依赖和原始制品 | 使用该版本的安装说明。历史 `v1.0.0` 使用拆分前的布局 |

`setup` 准备 uv 和 Python，构建本机安装包并全局安装 `forge`。它会检查本地缓存，缺少 Core 时尝试从锁定的 Release 下载。**未发布的本地组合须先准备匹配的 wheel。** 构建日志位于 `dist/package-build.log`。使用安装包后执行 `forge --version` 和 `forge config`。日常运行无需 Docker 或 WSL。源码标签与 npm、PyPI 的发布状态分别管理。

### 准备 ForgeCore

以下命令在 ForgeCode 仓库根目录执行。当前开发版锁定 [ForgeCore v0.1.4 预发布](https://github.com/Titans23/forgecore/releases/tag/v0.1.4)。以当前提交的 [core-artifact.lock](../../core-artifact.lock) 为准，同时核对来源提交、版本、文件名和 SHA-256。

- 已有匹配的 `.core-dist/` 缓存时直接执行下方的 `--verify`。
- 离线安装时，运行 `python -I -B -S scripts/materialize_core.py --wheel /path/to/forge_core-0.1.4-py3-none-any.whl`。仅使用可信构建提供的原始 wheel。
- 首次联网安装时，运行 `python -I -B -S scripts/materialize_core.py --ensure`。下载需要同一 Release 的清单和 wheel。已有文件校验失败时先核对来源，不用待验证文件反向生成锁。

```sh
python -I -B -S scripts/materialize_core.py --verify
uv sync --locked --no-dev --extra terminal
uv run --no-sync forge --version
```

`forge config setup` 可选择 Anthropic、OpenAI Responses、OpenAI Chat、DeepSeek 或 Gemini。端点中不能包含用户名、密码、查询串或片段。旧地址如带 `?key=…`，请改用提供方支持的独立 API key 字段，确认网关地址后再连接。

下文用 `forge` 代表已安装的终端。使用仓库虚拟环境时，仓库内加 `uv run --no-sync` 前缀，其他项目目录用 `uv run --project /path/to/forgecode --no-sync forge`。只安装基础 SDK 时去掉 `--extra terminal`，跳过终端命令。

### 选择安装选项

| Extra | 用途 |
|---|---|
| `anthropic` / `openai` / `gemini` | 选择传输协议。Chat Completions、Responses 和 DeepSeek 共用 `openai` |
| `cli` / `coding` | 终端界面 / Skills 所需的 YAML |
| `mcp` | 显式配置的 MCP 服务 |
| `validation` / `observability` | 插件验收 / 可选观测导出 |
| `evaluation` | Harbor 公共基准适配 |
| `terminal` | 默认编程终端组合，Gemini 需另加 `--extra gemini` |

每次同步列出需要保留的全部选项。例如宿主编程 SDK 可使用 `uv sync --locked --no-dev --extra coding --extra openai`。基础 SDK 无需 Node、YAML、CLI 或模型 SDK。

要从 wheel 安装独立的宿主 CLI，先运行 `uv build --wheel`，再执行 `uv tool install --with .core-dist/forge_core-0.1.4-py3-none-any.whl 'dist/forge_code-1.0.0-py3-none-any.whl[terminal]'`。维护者生成 npm 包和核对制品的方法见[开发与验证](#开发与验证)。

## 回退安装组合

1. 升级前保留对应提交、原始安装包、摘要和依赖锁。先退出运行中的终端和 Engine。同名应用 wheel 可能来自不同构建，按摘要确认身份。
2. npm 安装可重新执行 `npm install -g ./原平台安装包.tgz`。源码安装切回原提交后，按上面的步骤核验该版本的 Core，再按原选项同步。
3. 交付的 Agent 使用原归档导入到新目录。在导入目录执行 `uv venv --python 3.12` 和 `uv pip install -r requirements.lock`，再运行 `uv pip check`。保留锁中引用的两份原始 wheel。先审查插件源码，确认信任后重新执行下文的 `agent check`。
4. 用原入口检查 `forge --version` 和 `forge config`。切换软件时保留会话、Journal 和数据库。数据库版本不兼容时停止，恢复能读取该版本的软件。历史查询使用 `forge history list --data-dir <数据目录>`，无需重新导入或重放工具。

## 模型配置

```sh
forge config setup
forge config setup --from-env .env
forge config set model your-model-id
forge config set base-url https://your-provider-endpoint
forge config set api-key
forge config path
forge config
```

用户模型配置为 `~/.forge/.env`，Windows 对应 `%USERPROFILE%\.forge\.env`。优先级：进程环境 > 项目 `.env` > 用户配置。`--from-env` 只导入模型字段，保留源文件与其他设置；密钥使用隐藏输入，不能通过命令参数传入。`forge config` 不调用模型、不回显密钥。已有 `ANTHROPIC_API_KEY`、`MODEL_ID` 等字段仍兼容。

支持 `anthropic`、`openai_responses`、`openai_chat`、`deepseek`、`gemini`。模型别名放在 `~/.forge/settings.json`，或 `FORGE_DATA_DIR/settings.json`：

```json
{
  "models": {
    "fast": {"provider": "openai_chat", "model": "your-model-id", "api_key_env": "COMPANY_MODEL_KEY", "base_url": "https://gateway.example/v1", "input_modalities": ["text"]}
  },
  "agents": {"assistant": {"base": "core", "role_models": {"main": "fast", "summary": "fast", "worker": "fast"}}}
}
```

角色选择按需生效。`main` 决定新会话的初始模型，`summary` 用于压缩，`explore` 用于显式加载的探索工具，`worker` 和显式注册的 `review` 等角色用于前台子 Agent。未指定子角色时沿用当前会话配置。配置角色不会自动启动审查、探索或额外的模型请求。

`forge config models` 或 `/models` 列出别名；空闲时 `/model fast` 切换，SDK 对应 `await session.set_model('fast')`。切换不调用模型，原 Journal 保留，提供方私有续传状态不跨模型复用。含图像历史要求目标声明图像能力。Chat 网关可配置 `chat_token_field: "max_tokens"`，默认是 `max_completion_tokens`。

默认上下文/输出容量为 262,144/65,536 tokens，可用 `MODEL_CONTEXT_WINDOW`、`MODEL_MAX_TOKENS` 覆盖，实际服务必须支持。压缩按窗口预留与近期历史工作，实际输出额度随可用窗口缩小；这些是单请求容量，不是累计用量预算。

## 终端与会话

在目标项目目录运行 `forge`。默认 coding Agent；`forge --agent core` 启动通用助手，`forge --agent <已配置名称>` 选择组合。

普通 coding 直接提供目录浏览、文件搜索和读写、精确替换、补丁、命令、后台作业、验证、长输出分页与结构化交付。模型支持图片时可查看图片，有可用 Skill 时显示 Skill 工具。Git 操作可通过命令执行。需要专用 Git、目录管理、计划或 Explore 工具的组合可以用 `agents.<名称>.tools` 指定完整白名单；严格验收会话继续提供验收工具。

| 操作 | 行为 |
|---|---|
| `Ctrl+O`、`/details` | 展开思考与工具详情；完成后可滚动、搜索 |
| `Ctrl+C`、`Ctrl+D` | 取消当前回合 / 退出；空闲时 Ctrl+C 也可退出 |
| `/resume` | 最近会话优先，标记当前会话 |
| `/history`、`/history all` | 最近 10 轮 / 全部可用历史 |
| `/rename NAME`、`/branch NAME` | 命名 / 分支 |
| `/clear` | 保留旧会话，新会话在首条消息后保存 |
| `/context`、`/compact` | 查看上下文 / 显式压缩 |
| `/permission` | 选择文件权限与审批组合 |
| `/jobs` | 查看、读取或停止本会话后台命令 |

启动参数 `--continue` 恢复当前项目最近会话，`--resume SESSION_ID` 指定会话，`--fork-session` 创建分支。恢复沿用保存的权限；未确认完成的工具不会重放。

运行时可输入调整意见，在下次模型请求前应用；`/follow 任务` 排队到下一轮。`/cancel` 停止当前回合，`/pending`、`/next`、`/discard 输入ID` 管理待办。审批期间输入独占，已有草稿会保留。

状态行区分等待模型、思考、回答、工具参数生成、排队和执行，并显示用时与接收量。“参数生成 / 未执行”不代表文件已经写入。思考只展示模型接口实际提供的可读内容；历史中丢失的思考不能补造。窗口快速缩放、流式预览和最终输出共享屏幕所有权，完成后只保留一次最终回复。

`@path` 可附加文本或图像。输入限制为文本 256 KiB、最多 8 张图、单图 512 KiB、总附件 4 MiB；实际图像支持取决于适配器和模型能力。

## 权限与执行

| 预设 | 执行模式 / 审批 | 作用 |
|---|---|---|
| `danger-full-access`（默认） | full-access / never | 当前用户宿主权限 |
| `workspace-write` | workspace-write / ask | 限定写范围，扩大权限逐次确认 |
| `read-only` | read-only / ask | 默认不修改文件 |

```sh
forge --access workspace-write --write-root ./src --write-root ./tests
forge --access read-only
forge --access danger-full-access --approval supervised
```

普通 coding 不运行独立意图路由、强制全盘扫描、自动检查点或完成验收。已有文件编辑须先读取并保持版本一致；这是防止覆盖并发修改的检查。任务显式限制、拒绝规则和插件自身策略继续有效。

内置 `workspace-write` 文件策略默认允许写入工作区和平台临时目录（包括存在的 `/tmp`）。只允许写入项目时显式传入 `--access workspace-write --write-root .`，也可重复指定子目录。SDK 对应 `SessionOptions(root, write_roots=(root,))`。显式列表替代默认可写根，已有拒绝规则继续生效。

`read-only` 和 `workspace-write` 由文件助手按实际路径检查访问范围，不提供系统级隔离。命令、Git 和 `verify` 需要进程能力。旧会话恢复时保留原权限，无法执行的请求在启动前返回 `SANDBOX_UNAVAILABLE` 和 `command_started=false`。不会因为旧提供方不可用而切换到宿主。

旧版 `--sandbox` 保留为权限选择别名。通用 MCP 只加载显式配置的服务器，项目环境变量不会自动注册服务。

有审批通道时，工具可为同一操作提供 `sandbox_permissions` 与 `justification` 申请单次扩大权限。仅本次有效，不保存“记住规则”，不改变会话默认值。拒绝、无审批通道或清理不确定时不会自动重试宿主执行。

空闲时使用 `/permission <预设>` 或 `await session.set_permissions(name)`；恢复继承保存值，分支继承，清空回到启动默认值。`/sandbox`、`/approval` 和 `full-access` 别名保留兼容。运行中的后台作业会阻止权限和历史切换。

有限命令默认超时 120 秒，放到后台也一样。预计安装或构建会超出默认时长时，按需显式设置 `timeout_seconds`，例如 600 秒，并遵守调用方剩余期限。通过 `run_in_background` 启动后台任务，直接传入程序。`job_output` 按游标读取，`job_kill` 取消。命令完成会等待所属子进程退出，即使输出已重定向。取消或退出会清理会话拥有的进程。Harness 无累计请求、工具、token 或回合时长限制。

普通会话使用 `verify` 执行检查，直接读取退出码、输出与耗时；检查程序可以输出普通文本或多行 JSON，无需填写检查 ID、继承关系或需求绑定。只有显式严格完成模式才提供完整验收参数。检查命令成功不代表整个任务已经完成。

长命令使用 `job_output(wait_for="completion", wait_seconds=300)` 等待完成；`wait_for="output", after=next_cursor` 等待新输出。单次等待最多 3600 秒，等待超时不会停止命令。调用方显式设置的 `caller_deadline` 到期时，会取消当前请求、前台工具和本轮有限后台命令，保存截止原因及清理事实；显式会话服务仍按会话生命周期管理。评测会提示剩余时间和容器 CPU/内存限制，并预留短暂收尾时间；CLI 默认没有回合截止时间。POSIX 字符串命令由 `/bin/sh` 执行，需要 Bash 语法时显式调用 `bash`。

需要持续运行的开发服务器可使用 `run_in_background=true, lifetime="session"`。让服务以前台模式在后台作业里运行，启动后访问实际端口或健康检查地址确认就绪。省略 `timeout_seconds` 或设为 `null` 时，服务默认持续运行。需要定时停止时，显式传入正数秒值，调用方的执行时限仍然生效。回答结束后服务继续运行，可在 `/jobs` 中停止，退出会话时清理。运行服务期间不能切换权限或历史。该能力目前用于 Windows/Linux 的 full-access 会话。

## SDK 与能力组合

最小 SDK 示例见 [README](../../README.md#python-api-与-agent-组合)。`HarnessSession` 提供 `open/stream/run/cancel/close`、队列输入、模型切换和插件服务，流事件与最终 `TurnResult` 独立于终端。

`AgentDefinition.core()` 不创建仓库、任务、检查点和命令作业。SDK、CLI 和 JSON 中的 `base="core"` 统一使用通用助手提示词，显式设置的 `system_prompt` 优先。会话按名称区分，直接构造 `AgentDefinition` 时请为专用助手指定名称。

coding 的 `features` 可选 `tasks`、`repository`（规则与记忆）、`skills`、`hooks`、`mcp`、`checkpoints`；空数组全部关闭。`tools` 选择具体工具，`max_parallel_tools` 默认为 10，可设 1。只允许显式声明安全的调用重叠，同文件编辑通过目标身份锁协调。

`completion="strict"` 需要 tasks/repository 能力；普通 `completed` 仅表示回合完成，不是独立验收通过。插件可用 `register_completion_check` 追加完成条件。受信任的执行提供方可通过 SDK 注册。受管子 Agent 不得扩大父权限。

## 插件开发与交付

插件使用 `activate(ctx, config)` 和 `forge-plugin.json`；`files` 明确交付源码、测试和元数据。`ctx.register_tool` 注册 JSON Schema 工具；`ToolContract` 不要求工作区路径。还可注册服务、模型/执行提供方、Hooks、完成检查和受管子任务。

### 创建与验收

把下面的独立用例保存为 `acceptance.json`，放在候选插件目录之外。它与 `forge plugin init` 生成的问候工具匹配。

```json
{"cases":[{"id":"greeting","tool":"greet","arguments":{"name":"Ada"},"expect":{"content":"Hello, Ada!"}}]}
```

```sh
forge plugin init ./hello --name hello
forge plugin check ./hello --cases ./acceptance.json --trust
```

`--trust` 允许插件执行宿主 Python 代码。请在检查或启用前审阅源码。检查和导入都不会自动启用插件。

### 启用与停用

验收通过后，使用 `forge plugin enable ./hello --trust` 启用，再运行 `forge plugin list` 核对。将插件 ID 加入用户 `settings.json` 中的 Agent 组合，保留已有设置。

```json
{"agents":{"notes":{"base":"core","plugins":["hello"]}}}
```

用 `forge --agent notes` 启动新会话。不再需要时运行 `forge plugin disable hello`，已打开的会话不受影响。

### 自然语言开发

复用前面的固定验收用例，先生成开发计划和候选骨架。

```sh
forge plugin develop "开发一个问候工具" --directory ./greeter --cases ./acceptance.json
```

信任请求、目标目录和拟执行的代码，并允许模型调用和宿主命令后，才在同一条命令末尾加 `--execute --allow-host`。单独传入 `--execute` 会在写入候选目录和调用模型前被拒绝。开发完成后仍需自行决定是否启用插件。

### 交付 Agent

交付 Agent 时，`--sdk-wheel` 指向与验收源码匹配的 ForgeCode wheel。将锁定的 Core wheel 放在它旁边，
或在源码环境使用已核验的 `.core-dist/`。导出清单记录两份源码摘要和两份制品摘要。

```sh
uv build --wheel
forge agent check ./agent.json --cases ./acceptance.json --trust --output ./validation.json
forge agent export ./agent.json ./delivery.zip --cases ./acceptance.json --receipt ./validation.json --sdk-wheel dist/forge_code-1.0.0-py3-none-any.whl
forge agent import ./delivery.zip ./imported
```

在导入目录按[回退安装组合](#回退安装组合)准备独立环境，配置环境变量引用并重新执行 `agent check`。第三方依赖仍需从可信索引或本地缓存取得。
旧 v1 归档可读取，原回执不会自动生效。通过 Python API 仅导出源码时需要预装匹配的两个包。
示例包括 [笔记](../../examples/agents/notes)、[报销](../../examples/agents/expenses)、[子任务](../../examples/agents/coordinator)和[内部 HTTP](../../examples/agents/internal_http)。

## 评测与轨迹

| 目标 | 入口 |
|---|---|
| 查看已接入的基准 | `forge eval list --json` |
| 选择任务和配置、冻结计划 | [评测指南](../../benchmark/README.md#冻结-agent插件与模型) |
| 查询、停止、比较、导出 | [状态、判分与导出](../../benchmark/README.md#状态判分与导出) |
| 运行本地 YAML 夹具或离线对比 | [依赖和入口](../../benchmark/README.md#按需安装与入口) |

真实模型和公共评测需要单独授权。公共基准直接使用官方镜像。`evals.runner` 默认以受限模式预检，不能启动进程时会在准备工作区前停止。

SDK 可通过 `journal_to_openai(path)` 或 `journal_to_atif(path)` 生成只读脱敏投影。ATIF 校验需要 `evaluation`。导出保留失败、取消、未完成请求和未知用量。回合终态与单次请求终态分别记录。原始 Journal 属于私有数据，公开基准的轨迹仅用于评测。

包含编程任务的历史通过 ForgeCode 恢复。独立 Core 可检查未知任务载荷，不能直接续写。写入结果不确定时，停止当前写入器，重新打开并核对，避免重放工具。旧版只读会话通过显式分支继续。

## 开发与验证

先按[准备 ForgeCore](#准备-forgecore)核验当前提交需要的制品。以下命令在仓库根目录执行。

```sh
python -I -B -S scripts/materialize_core.py --verify
uv sync --locked --all-extras --group dev
npm ci --ignore-scripts
npm run build --workspace @forgecode/contracts
uv run --no-sync python scripts/impl.py audit
```

维护者在已准备开发依赖和本机 npm 缓存后，可运行以下离线交付演练。提供与受审锁一致的 Core 构建清单和只含第三方 wheel 的目录，包含本平台的终端依赖及构建工具。脚本为每次演练新建仓外目录，将输出位置打印到终端。它不会发布 npm 包，也不会启动评测任务。

```sh
uv lock --check
uv run --no-sync python scripts/check_core_release.py --manifest /path/to/manifest.json --deps /path/to/third-party-wheels
```

消费方 CI 必须能取得锁定的发布附件，不能用相邻源码目录代替。手动生成 npm 包使用 `uv run --no-sync python scripts/package_cli.py --output-dir dist`，在 `npm-package-report.json` 中核对归档、应用和 Core 的摘要。

### 选择本地检查

用 `uv run --no-sync python scripts/impl.py status` 查看当前优先事项、可执行和等待依赖的任务。[任务与进展](../implementation/progress.json)记录任务范围、章节、依赖和对应的测试套件。`verify --task F00` 运行仓库审计套件。`current_task` 表示维护重点，`implemented` 只记录实现状态。

| 场景 | 命令 |
|---|---|
| 检查配置、锁、类型、事件、权限、会话恢复和一次工具回合 | `uv run --no-sync python scripts/impl.py quick` |
| 并行检查本地评测、SWE 合成任务与插件业务验收 | `uv run --no-sync python scripts/impl.py focused` |
| 查看首轮检查及指定路径需要追加的用例 | `uv run --no-sync python scripts/impl.py focused --plan forge/development.py` |
| 预览按变更路径选择的用例，不运行测试 | `uv run --no-sync python scripts/impl.py related --plan forge/runtime/providers.py` |
| 按一个或多个变更路径运行关联回归 | `uv run --no-sync python scripts/impl.py related forge/runtime/providers.py` |

`related` 对未知路径、共享执行内核以及权限、持久化等跨模块变更扩大到完整 Python 回归。可先用 `--plan` 预览范围。不带路径的 `focused` 只运行三组首轮检查，每组有独立的临时目录。指定路径后还会合并 `related` 的范围并去重。评测逻辑变更会追加修复、判分、泄漏和清理用例，插件开发或交付变更会跑完整插件定制测试。共享或未知路径仍扩大到完整回归。三个本地入口都保留测试 ID 清单和 JUnit，不签发 CI 凭证。本地清单记录实际收集的测试。安装交付和真实外部评测仍单独验收。

### 验收证据

[验收映射](../../scripts/acceptance_audit.py)维护五组测试和所需平台。运行 `uv run --no-sync python scripts/acceptance_audit.py --output .local/implementation/acceptance.json` 可核对已登记的证明。目录须已存在。缺少证明时返回 `blocked`，不会启动真实平台检查。

平台证据按需在本地的 `.local/implementation/platform-proofs.json` 中登记，结构为验收项 ID → 平台名 → 证据 ID 列表。只引用实际产生的 `.local/implementation/evidence/<ID>.json`。不填写通过状态。普通开发报告不具有原生平台验收资格。任务记录中的 `evidence_ids` 仅用于显式任务检查，未登记时不宣称任务已验收。

`gate --name implementation` 核对任务实现与证据。`gate --name release` 还要求平台证明、依赖安全和签名。`gate --name ci` 与分片汇总核验当前运行的报告，禁止用本地任务状态或历史结果替代。

### GitHub Actions 检查范围

打开 `Portable contracts and integration` 的 `plan` 查看变更路径和选用理由，用 `result` 确认本次验证范围。

| 范围 | 触发与检查 |
|---|---|
| `docs-ci` | 仅修改已登记的使用文档。检查本地链接和任务清单 |
| `fast-ci` | 单个已登记模块及直接测试。Windows 与 Ubuntu 24.04 执行 Quick、相关回归和静态检查 |
| `full-ci` | 共享模块、权限、模型、持久化、制品锁、CI、删除、未知范围或跨模块改动。三个平台执行完整回归，另验 SDK 交付及依赖 |

阶段结束时如该提交没有完整结果，在 `main` 手动运行上述工作流并核对 SHA。每周一 UTC 03:17 也会完整回归。勾选 `observe_fast` 可额外测量 CLI 定向检查，不会缩小验收范围。分组失败时查看对应的 `portable-平台-编号` 附件。重跑请选择全部作业，避免混用不同尝试的证据。

按同一平台整理 JUnit 耗时可用 `python scripts/test_partition.py --run unit.xml portable.xml`，多次运行可重复传入 `--run`。每组传入该次全部分片，分片时间之和代表测试工作量。保留各分片旁的 `inventory.json`，避免混用平台。没有清单的独立 XML 只能单独汇总。参考同平台多轮模块耗时中位数调整 `scripts/test_partition.py` 中的权重，按整模块分配。汇总端依据测试实际运行的平台重建分片。端到端延迟从工作流开始和结束时间计算。

`Verify terminal distribution` 和 `package-manual.yml` 在受保护的主分支手动验证交付，不会发布制品。独立的 [Pi 对比](../../benchmark/README.md#确定性-pi-对照)只接受手动触发。

`scripts/impl.py verify` 在 `.local/implementation` 保留 JUnit、日志和证据索引。普通测试成功且源码未变化时，只清理本轮创建的临时工作区。失败、跳过或中断时保留现场。安装演练和历史目录单独管理。历史测试数量不能证明当前版本通过。

常用维护入口如下；一次性复现和性能测量脚本放在忽略的 `.local/implementation`，有长期用途后再纳入仓库。

| 工作 | 维护入口 |
|---|---|
| 检查当前仓库和任务依赖 | `scripts/impl.py audit`、`scripts/quality.py` |
| 同步并核对公共 schema | `scripts/check_contracts.py` |
| 检查内核依赖边界 | `scripts/check_architecture.py` |
| 验证最小 SDK、插件和第二环境交付 | `scripts/check_sdk_install.py` |
| 运行与 CI 一致的检查 | `scripts/ci_checks.py`、`scripts/ci_run.py` |

### 旧会话导入与查询

旧会话使用 `forge history prepare PROJECT SOURCE --data-dir DATA` 生成预览和备份。核对后执行 `forge history import PROJECT SOURCE --data-dir DATA --confirm-sha256 HASH`。目标目录应在源 Journal 目录外。导入会核验预览摘要与已有备份，同一来源重试复用已导入记录。备份丢失或不一致时请保留现场，不要用新的 Journal 覆盖旧证据。

`forge history list --data-dir DATA` 和 `forge history inspect LEGACY_ID --data-dir DATA` 只查询已有映射，不启动 Engine、不执行数据库迁移。使用自定义 `--profile-id` 时，四个命令须选同一身份。

`tests/implementation` 的 RPC 演示及冻结实验检查用于兼容性回归；独立安装探针需要本机打包环境。保留这些入口不代表日常使用必须执行它们。旧实验范围、结果和原始输入见 [Harbor 历史记录](../../benchmark/harbor/README.md#t01-历史实验与冻结输入)。

```sh
uv run --no-sync python scripts/ci_checks.py --suite quality --output .local/implementation/quality.json
uv run --no-sync python scripts/ci_checks.py --suite contracts --output .local/implementation/contracts.json
uv run --no-sync python scripts/check_sdk_install.py --output .local/implementation/new-sdk-check
```

### 5 分钟 Harness 演示

`uv run --no-sync python examples/harness_demo.py --output <新目录> --allow-host` 在新建的临时项目内执行固定宿主命令，演示修复、证据失效与 Journal 重建。只在允许本机执行时运行。演示不调用付费模型。历史实验及冻结输入见 [T01 历史记录](../../benchmark/harbor/README.md#t01-历史实验与冻结输入)。
