# ForgeCode 1.0.0 Benchmark

公共基准通过 Harbor 0.18.0 的任务环境和独立 verifier 执行。日常 CLI/SDK 不需要 Docker；以下公共基准在 Linux/WSL + Docker 中运行。源码、任务、模型、插件和条件均应冻结，分数代表这些条件下的联合表现。

| 基准 | 状态 | 数据集 / 入口 |
|---|---|---|
| Terminal-Bench 2 | ready | `terminal-bench/terminal-bench-2` / `run_terminal` |
| SWE-bench Verified | ready | `swe-bench/swe-bench-verified` / `run_swebench` |
| Aider Polyglot | ready | `aider-polyglot` / `run_aider` |
| BFCL V4 | planned | 尚无外部状态适配器 |
| OSWorld | not applicable | 尚无 computer-use backend |

`forge eval list --json` 查看实际能力。旧 Aider 直接入口包含其两次尝试反馈协议，见 [Harbor 说明](harbor/README.md)；统一计划采用一次尝试、零任务自动重试、无外部反馈，不能混报。

## 按需安装与入口

| 使用场景 | 入口 | 安装与运行条件 |
|---|---|---|
| 查看目录、历史报告、对比、导出 | `python -m benchmark list/report/compare/export`，`python -m benchmark.harbor.summarize` | 基础 SDK 可读本地结果、导出 OpenAI 格式。ATIF 校验需要 `evaluation`。用 `forge eval` 需 CLI。均无需 Docker |
| 公开任务计划与执行 | `forge eval plan`、`run --plan`、`python -m benchmark.harbor.run_terminal`、`run_swebench`、历史 `run_aider` | 源码、锁定的 Core、`evaluation`。计划校验用 Harbor 任务类型，实际运行另需 Linux、Docker、指定模型及授权 |
| 旧 RunSpec 和调度器 | `python -m benchmark.adapters`、旧应用评测 RPC | 本地描述、导出使用基础包，任务下载与官方验证使用 `evaluation` |
| 工程夹具 | `python -m evals.runner --list` | 源码中的 `evals/cases`、`coding` 的 PyYAML。默认文件模式会在准备工作区前拒绝执行。仅对可信夹具显式选择宿主模式 |
| Native SWE、独立评分 | `python -m evals.native_swe_campaign`、`python -m evals.swe_lite_grader` | 冻结计划和任务缓存。独立评分只需任务 Python 与其 pytest，模型执行另装对应 provider |
| 比较实验 | `python -m benchmark.comparison.workflow` | 源码、开发依赖与 `benchmark/comparison` 单独锁定的 Node 依赖 |

普通终端不包含 Harbor。已安装 ForgeCode 的环境可按需读取旧报告。运行公共任务需要配套源码、模型依赖和官方评测环境。

## 环境与直接运行

先按[安装指南](../docs/install/terminal-quickstart.md#准备-forgecore)准备对应提交的 Core wheel。在 Linux 或 WSL 源码目录中使用独立的虚拟环境，并按模型协议保留所需 extra。

```bash
export UV_PROJECT_ENVIRONMENT="$HOME/.local/share/forgecode/evaluation/.venv"
python3 -I -B -S scripts/materialize_core.py --verify
uv sync --locked --extra terminal --extra evaluation --python 3.12.13
docker version
uv run --no-sync harbor --version
```

直接运行时，模型配置复用用户 `~/.forge/.env`，项目 `.env`、进程环境和显式参数按优先级覆盖。支持已接入的模型协议，密钥使用隐藏输入或环境变量引用，不放在命令参数和 Git 中。容器访问宿主服务须使用可达地址；Docker Desktop 中宿主的 localhost 会映射为 `host.docker.internal`。

使用 `plan` 冻结后，执行只接受计划中的主模型、角色别名、协议、定价快照、任务顺序和官方 verifier。只从启动环境获取声明的凭据引用，评测会话不合并日常模型别名或读取任务工作区的 `.env`。缺模型或所选角色的凭据会中止。新计划禁用模型降级，同模型最多重试两次，单次请求按 120 秒限时，任务仍受官方期限约束。计量按请求尝试汇总，未知用量不补零。旧计划和 Aider 旧反馈记录按原协议读取。

必须显式选择重复 `--task`、`--n-tasks N` 或 `--all`。`--n-tasks` 取按任务 ID 排序的前 N 题，不是随机抽样。以下是 10 题、并发 10 的示例，实际模型和范围须经调用方授权：

```bash
run_dir="$HOME/.local/share/forgecode/evaluation/terminal10-$(date -u +%Y%m%dT%H%M%SZ)"
eval_args=(--n-tasks 10 --concurrency 10 --setup-concurrency 4 --max-retries 0 --output-dir "$run_dir")
uv run --no-sync python -m benchmark run terminal-bench-2 "${eval_args[@]}" --dry-run
# 核对配置、镜像和授权后执行同一参数集：
uv run --no-sync python -m benchmark run terminal-bench-2 "${eval_args[@]}"
```

显式任务示例：`uv run --no-sync python -m benchmark run swe-bench-verified --task '<官方精确任务ID>' --dry-run`。
复用同一批任务可加 `--taskset-dir <旧运行目录/tasks>`，重新校验数据集版本和任务摘要；输出目录必须是新目录。`--dry-run` 不调用模型、不下载任务，不能证明模型可连通或任务安装成功。

Harness 没有累计请求、工具、token 或回合总时长预算。官方任务期限、单次操作超时和取消独立保留。`--max-retries` 是任务级重试，模型传输重试另有策略。新运行默认 `--completion-policy normal`，官方 grader 决定成绩；显式 strict 才启用 Forge 完成门禁。旧冻结配置缺少该字段时保留原 strict 语义。

官方期限转为内核调用方截止时间。除既有清理预留外，supervisor 硬截止前最多再留 10 秒协作收尾（短任务最多占一半）：停止模型请求和有限命令，保存工具状态、用量与 `caller_deadline_exceeded` 终态，进程返回 124。显式会话服务保留既有交接规则；不响应取消的进程仍由 supervisor 强制回收。报告使用既有 deadline 分类并保留官方 reward，不将协作超时当成普通失败或成功，也不延长官方期限。

`--concurrency 20 --setup-concurrency 4` 最多接纳 20 道任务，其中同时创建环境、检查健康状态和安装 Agent 的任务最多 4 道。准备完成立即释放准备槽位，其他 Agent 可以继续运行；准备和判分也占用任务槽位，因此实际同时作答数可能少于 20。准备并发默认 4，并受总并发上限约束；两个值均保存到冻结配置。排队在官方阶段计时开始前进行，失败或取消会释放槽位。

Docker 查询完整读取有界输出，单次最多等待 60 秒。查询超时记录为 `DockerQueryError`，保留具体操作；只有官方环境启动期限实际到期，才记录 `EnvironmentStartTimeoutError`。查询失败不自动重试或重跑任务。高并发前应检查 Docker 地址池：每道任务通常需要一个独立网络，内存充足并不代表地址池容量足够。

清理只修正本题日志与产物的属主。`resources.jsonl` 记录清理耗时和异常。Compose 结束后，同一引擎上确认归本题所有的容器、卷和网络若仍有残留，会获得一次有时限的补救回收。只有重新核对无残留才记 clean。外部命名卷留给调用方管理。清理诊断与官方 reward 分别保存。

评测与 CLI/SDK 通过同一公共运行入口装配权限、工具和插件。官方剩余时间进入请求上下文，保留清理与日志导出时间；容器 CPU/内存配额用于提示实际可用资源。有限后台命令需完成或停止，显式会话服务可以移交 verifier，最终由任务容器销毁回收。

## Terminal-Bench 2.0：直接使用官方镜像

Docker 评测可在运行器用户的 `~/.forge/.env` 中单独设置 `FORGECODE_EVALUATION_PROXY=http://host.docker.internal:17897`（示例端口，需已有可达代理）。运行器把地址记入实验配置，只在公开联网的 Linux 阶段给命令传入 HTTP(S) 代理。回环、Docker 宿主地址和常用私网 IP 加入 `NO_PROXY`，已有的域名例外继续生效。离线及域名白名单阶段沿用 Harbor 原策略。清除此配置后，新评测恢复 Docker 默认出口。

默认直接使用每道任务 `task.toml` 声明的官方预构建镜像。Harbor 在容器可写层安装 ForgeCode，不提交派生镜像。普通 uv 缓存不等于预热镜像。

不使用 `--prepare-only`、`--prepared-images`、`--force-build`，不运行额外 docker build/commit，除非调用方明确选择该模式。缺少预构建镜像时保持未验证；安装/联网失败应诊断原原因，不能自动换到预热路径。

默认安装只对 APT 镜像同步/临时网络失败增加最多两次重试；权限、签名或配置错误直接失败。curl/uv 下载重试同样有上限，均受 Harbor 安装阶段期限约束；不改官方镜像或 verifier。

冻结 Agent 在任务容器中为 APT 设置连接超时。Ubuntu 官方 archive/security 源使用 HTTPS。缺少 git 或 curl 而必须刷新索引时，支持 APT mirror 方法的镜像会获得一个备用 Ubuntu 镜像站，文件获取失败即切换镜像。其他镜像保留单文件两次重试。已有工具的镜像保留原主机与路径，便于继续使用已有索引。缺少系统 CA 的镜像仅为 APT 注入驱动使用的公共 CA 包，仓库签名和软件包摘要仍由 APT 验证。

冻结 Forge Agent 在 Linux x86_64 和 arm64 上从 `--cache-dir` 复用固定版本的静态 `uv`。每题先复制到容器私有目录，再按驱动内固定的 SHA-256 校验。首次使用或缓存损坏时，从官方 release 下载并原子写入缓存。命中后，安装 `uv` 本身无需联网；后续 Python、项目依赖及官方判分器仍按各自配置安装。

直接使用官方镜像时，若所选判分脚本引用官方 uv 0.9.5 安装器，驱动会为判分进程提供只读的下载工具目录。它只缓存该版本的原始脚本和已固定摘要的 Linux x86_64/arm64 发布包，私有副本校验通过后才交付。其他 curl 参数、URL 和下载照常交给容器的 curl。Python 与 pytest 依赖仍使用 uv 自身的缓存和解析规则。原始脚本、退出状态及 reward 由官方判分器负责。

安装命令失败时，在该次尝试的 `agent/setup/install-error-*.json` 保存脱敏命令、退出码、耗时、stdout/stderr 和异常原因链；不依赖终端中的截短摘要。每段输出最多保留 1 Mi 字符，超限保留头尾并标记 `truncated`。超时或取消而没有返回输出时，`output_available=false`、退出码为空，不冒充完整日志。日志写入失败不会替换原安装异常，也不触发重试。

```bash
docker context show
docker info --format '{{.Name}} | {{.ServerVersion}}'
docker image inspect '<task.toml 中的完整镜像名:标签>'
```

Docker Desktop 下应确认 Windows 和 WSL 使用同一引擎，并核对实际任务镜像 ID。系统配置变更需要授权。

若已准备 Harbor 的冻结 catalog 和本地任务包，可单独预取其中声明的官方镜像：

```sh
uv run --no-sync python scripts/prefetch_dataset_images.py --catalog ./catalog.json --output .local/implementation/image-prefetch --concurrency 3
```

catalog 须包含 `name`、`version` 和 `task_ids`；任务包应已存在于 `~/.cache/harbor/tasks/packages/<org>/<name>/<ref摘要>/task.toml`。该工具核对已有镜像，仅对缺失镜像执行 `docker pull`，不构建派生镜像、不启动模型或评测。它是显式运维入口，不属于 Forge 日常安装。

## 冻结 Agent、插件与模型

`forge eval plan config.json --output <新目录>` 不调用模型；未提供已冻结 taskset 时会下载官方任务元数据。配置路径相对 config.json：

```json
{
  "benchmark": "terminal-bench-2",
  "tasks": ["<exact-official-task-id>"],
  "dataset_ref": "latest",
  "source_directory": ".",
  "model": {"provider": "openai_chat", "model": "your-model", "api_key_env": "EVAL_MODEL_KEY"}
}
```

可选 `agent` 指向 AgentDefinition JSON，`models` 配置角色别名，`taskset_directory` 复用冻结输入，`pricing` 提供价格快照。完成策略来自 Agent 的 `completion`，默认 normal。计划保存依赖、源码/插件摘要、官方任务内容、凭据引用和协议；不能运行时静默覆盖。

```sh
forge eval plan ./config.json --output ./frozen-plan
forge eval run --plan ./frozen-plan
```

核对任务、镜像、凭据引用和费用授权后，使用 `forge eval run --plan ./frozen-plan --execute --output ./run` 启动实际评测。

包含 Python 插件时另加 `--trust-plugins`。当前计划入口固定并发 1、一次尝试、零任务级自动重试；需要自选并发时使用前面的数据集入口，其运行同样会冻结条件。旧 RunSpec/RPC 调度仍保留历史准入约束，不作为当前 CLI 入口。

## 状态、判分与导出

```sh
forge eval status ./run
forge eval cancel ./run
forge eval drain ./run
forge eval report ./run
forge eval export ./run --format atif
forge eval export ./run --format openai
forge eval compare ./baseline ./candidate --change model
```

`--change` 可为 model、plugin、harness。比较列出任务、模型、源码、依赖、完成策略和环境差异；缺少镜像/资源证据时不称为受控比较。一次比较不提供统计显著性或因果优势结论。

结果保留所有尝试、未启动题、未判分题和基础设施错误。缺少终态/用量时完整总量为 unknown，已知小计另列；价格表只能产生估算费用。Ctrl+C 与 cancel 通知所属控制器清理进程组及有所有权凭据的容器，不自动重跑付费任务。

`drain` 停止接收排队中的新题，让已经接收的题目完成准备、作答、判分和清理；已接收但仍在等待准备槽位的题目也会继续。存在未派发题时控制器最终显示 `paused`，保留真实子进程退出码和未派发列表，不生成虚假的题目结果、不自动恢复。旧版运行不支持此命令。`cancel` 仍立即取消整轮：先显示 `cancelling`，在同一引擎与空基线确认所有权后先停止本轮活动容器，再回收卷和网络；整个清理阶段保持心跳。

内部未完成/失败结果返回非零退出码，官方 reward 仍独立保存。Agent 明确提交 partial 的非零退出不等于 Harness 崩溃：已有判分时按官方结果归类，无判分时保留未完成；报告仍展示 partial 和原始异常。外层评测进程的非零退出仍记为 runner_crash，不被 Agent 声明覆盖。真实执行故障不会被 partial 声明隐藏。`forgecode-phase-failures.jsonl` 保留 Harbor 后续错误。官方判分到期时记录 `phase=verifier` 和 `VerifierTimeoutError`。Agent 超时与判分故障可以同时出现，汇总分别展示执行与判分状态。

工具执行或清理不确定时，运行时保存 `tool_execution_indeterminate` 失败终态和原工具诊断，评测入口仍能导出结果文件；它属于执行故障，不冒充用户取消或完成声明。

报告优先读取进程监督器的超时和取消回执，早期运行使用 `forgecode-status.json`。进程硬超时统一标记为 `agent_deadline`，已记录的调用方截止原因单独保留。Agent 非零退出后仍可获得官方判分；缺少终态和明确故障证据时，退出原因记为未知。

`grader_health` 独立显示测试执行证据（executed）、明确 bootstrap 失败（failed）、未知（unknown）或未启动（not_run）。有效的非空 CTRF 报告优先于已恢复的安装错误文本；缺少可选报告不自动判失败。原始 reward 始终保留，包括测试未启动但脚本写入的零分。`grader_health_counts` 与 `cleanup_failure_count` 分别汇总，清理错误不覆盖有效判分。

Journal 是完整私有事实源；ATIF v1.7 和 OpenAI messages JSONL 是离线脱敏导出，失败、取消和部分响应也会保留。输出目录不可覆盖，原记录保持不变，公共基准输出标记 evaluation-only。产品不提供训练/蒸馏导出。

补丁在 Agent 官方计时结束后、判分开始前归档。采集独立限时 30 秒，另留最多 10 秒清理和传输余量，超时回收所属 Git 进程。归档上限 100 MiB；超过即停止读取并记录 `omitted_size_limit`，`patch_bytes_exact=false` 表示大小仅为下界。超时记录 `timed_out`，Git/传输错误记录 `failed`，均写入 `forgecode-patch-capture.json`，不覆盖作答结果或阻止官方判分。缺失归档不能冒充空补丁，工作区不能仅凭缺失或超限补丁重建。原始实验记录、独立判分和源码来源应一并保留。

## 确定性 pi 对照

该实验的依赖锁和 [Pi MIT 许可](comparison/LICENSE.pi)保存在 `benchmark/comparison/`。普通安装与常规 CI 不安装该 SDK。在 GitHub Actions 中手动运行 [Pi comparison](../.github/workflows/pi-comparison.yml)，或在已准备好 ForgeCode 开发环境的仓库根目录运行下列命令。手动工作流需要锁定的 ForgeCore 制品已经发布。

```sh
cd benchmark/comparison
npm ci --ignore-scripts
cd ../..
uv run --no-sync python -m benchmark.comparison.workflow --output .local/comparison/new-run
```

对照固定 pi SDK 1.5.0，使用公开接口与相同报销规则、输入和独立预期，覆盖正常、错误植入、修复、模型配置变化和目录迁移。它验证工作流可运行，不证明模型质量、人工效率或 token 成本优势。SDK 安装检查另验证第二个干净 Python 环境。

## 历史结果

以下数字保持原模型、源码、协议和分母，不是 ForgeCode 1.0.0 的验收成绩。更早 Aider 结果及缺失原始证据的说明见 [Harbor 历史记录](harbor/README.md#历史-aider-评测)。

### Terminal-Bench 2.0 评测结果（2026-11-02）

**64/89 题通过（71.9%），25 题未通过，0 题未判分。** 按每道唯一题目最近一次正式判分汇总，包含原答案补判和重新作答。以下时间均为北京时间（UTC+8）。

| 评测时间（2026 年） | 范围 | ForgeCode 版本 | 官方判分结果 |
| --- | --- | --- | --- |
| 10-29 15:16 至 10-30 12:22 | 三批覆盖 89 题，并发依次为 4、6、4，含中断后的重跑及安装失败题补跑 | [`7fcf3c6`](https://github.com/Titans23/forgecode/commit/7fcf3c62e2fcae3ced4a096cf47fd26a96c865c4) | 去重后 59 通过、23 未通过、7 未判分 |
| 11-02 14:40 至 14:54 | 恢复 `torch-pipeline-parallelism` 原答案，单独运行 verifier，模型调用 0 次 | 原答案由 `7fcf3c6` 生成 | 1 通过 |
| 11-02 14:54 至 15:28 | 其余 6 道未判分题重新作答，并发 4 | [`4fd07b7`](https://github.com/Titans23/forgecode/commit/4fd07b77f54a3f681fab04230ecef465068e02d6)（含大补丁归档与 Debian 安装修复） | 4 通过、2 未通过 |

重新作答后通过的 4 题为 `hf-model-inference`、`qemu-startup`、`rstan-to-pystan` 和 `train-fasttext`。`pytorch-model-recovery` 和 `qemu-alpine-ssh` 均出现模型请求异常，官方 verifier 对两份产物均判为 0 分。

从 10-29 这轮重新开始评测起，按每题**首次启动**计（含中断和未判分），通过 51/89（57.3%）。全程任务日志记录了 1,699 次已结束的模型请求，其中 17 次 `http_200` 异常、2 次取消。已记录输入 23,539,351 tokens、输出 429,032 tokens，缓存读取字段为 5,469,312 tokens。19 次请求缺少最终用量，统计不含启动前的服务探测。

评测使用 `gpt-6.1-sol`（本地 Anthropic 兼容端点）、256K 上下文、64K 输出上限、Harbor `0.18.0` 和各题官方镜像。冻结数据集为 `terminal-bench/terminal-bench-2`，版本为 `sha256:c6fc2e2382c1dbae99b2d5ecd2f4f4a60c3c01e0d84642d69b4afd92e99d078b`。每次尝试最多 120 次模型调用、240 次工具调用、1800 秒，受官方时限约束。任务级自动重试为 0，同一预算内最多 2 次交付修复。

评测清单中的源码快照 SHA-256 分别为 `65c73de9cad98316f95978ed64b7485033b68174f9d05ffb15c7fc41df0709d6`（10 月三批）和 `513effda64f1189f1cde76a36569a35ced4363dd58faf12e67ccb3d79681749b`（11 月重新作答）。
