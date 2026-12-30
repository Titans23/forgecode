# Harbor 适配与历史记录

当前公共基准的安装、官方镜像、冻结计划、运行、取消、比较和导出统一见 [benchmark 指南](../README.md)。本页说明适配器职责及旧 Aider 协议，避免复制当前操作步骤。

- [适配器职责](#适配器职责)
- [Aider 兼容协议](#aider-兼容协议)
- [历史 Aider 评测](#历史-aider-评测)
- [T01 历史实验与冻结输入](#t01-历史实验与冻结输入)

## 适配器职责

适配器将冻结的包源码装入官方任务容器，建立独立 Git 基线，通过 `--message-file` 提交完整任务，执行同一 Forge 模型/工具循环，归档结果和候选补丁，再由 Harbor 的官方 verifier 判分。测试与参考答案不注入 Agent 上下文。

当前运行条件以[冻结计划](../README.md#冻结-agent插件与模型)为准。默认直接使用官方镜像，环境清理只作用于已确认归属的资源。

## Aider 兼容协议

`benchmark.harbor.run_aider` 保留 Aider 的独立旧入口：官方 verifier 失败后允许一次同会话反馈修复，并区分 pass@1 与 pass@2。`--no-feedback` 选择单次尝试变体；任务级基础设施重试与模型传输重试是不同条件。完整 225 题、重试、镜像构建及外部反馈均须显式确认运行范围。

统一 `forge eval plan` 的无外部反馈协议与此入口不同，不能混报。SWE-bench/Terminal-Bench 不加载 Aider feedback plugin。用于历史实验的源码和输入应按原版本恢复，不能将 1.0.0 的默认配置当作原条件。

## 历史 Aider 评测

下文保留历史发布报告的数值和限制。它们不证明当前版本通过，也不授权重新运行实验。

### Full 225-task run (2026-08-11/12)

The following sections preserve historical release-report values, not current
acceptance. Their provenance is the v0.1.1 report at Git commit
[`a9f290f`](https://github.com/Titans23/forgecode/blob/a9f290f3b00270ef787f6ed4a9b2ed87dc1722bb/EVALUATION_SUMMARY_20260813.md).
The referenced job/summary JSON and individual trials were not found in the
current checkout during the documentation audit. The release commit includes
post-run fixes; it does not identify the exact source bytes used by the run.
The old adapter staged source separately for each trial without the immutable
source manifest used by the current runner. Raw results, staged source and
request/attempt records are needed to independently revalidate these numbers.

Run directory: `benchmark/runs/harbor/full-225-luna-fixed/2026-08-11__22-30-48`.
The run used Harbor 0.18.0, Docker 29.7.2, the Aider Polyglot dataset at
commit `f30b14415dd733c83627204bad0af69a89ceb46f`, and model
`gpt-5.6-luna`. ForgeCode was evaluated with `--concurrency 2`, one retry,
`--force-build`, and the Aliyun Ubuntu mirror.

The job finished all 225 task records, but the configured provider became
unavailable during the long run. Harbor recorded 189 infrastructure errors:
100 `NetworkConnectionError`, 88 `ApiRateLimitError`, and one
`NonZeroAgentExitCodeError`. Therefore Harbor's raw aggregate mean (`0.1689`,
38 reward=1 and 77 reward=0 among 115 evaluator trials) is a service-constrained
number, not a reliable ForgeCode code-accuracy estimate. Among the 36 trials that completed without an exception, final reward
was 35/36 (pass@2 = 97.22%). The same subset had first-attempt pass@1 of
11/36 (30.56%) and 24 successful feedback repairs. By language, final reward
was C++ 4/5, Go 7/7, Java 10/10, JavaScript 8/8, Python 5/5, and Rust 1/1.
These are the most useful code-quality signals from this run, but they come
from a small, non-random survivor subset and must not be presented as the
full-suite accuracy.

The recorded rerun below used the adjusted setup/retry options. It is a
historical result, not a pending experiment; no additional paid run is scheduled.
Keep the all-task denominator as well as the separately labelled scored subset.

### Full 225-task run (2026-08-12/13, GPT-5.6 Luna)

Run directory: `benchmark/runs/harbor/full-225-luna-rerun/2026-08-12__11-53-03`.
The run used Harbor 0.18.0, Docker 29.7.2, dataset commit
`f30b14415dd733c83627204bad0af69a89ceb46f`, model `gpt-5.6-luna`,
`--concurrency 1`, `--max-retries 3`, `--force-build`, setup timeout multiplier
12, and eight installation retries. All 225 task records finished; one C++
trial (`polyglot_cpp_circular-buffer`) raised `RewardFileNotFoundError`, so 224
trials were code-scored.

Final verifier reward was 211/225 (raw Harbor mean `0.93778`), or 211/224 =
94.20% after excluding that infrastructure error. Strict first-attempt pass@1
was 97/224 = 43.30%; 114 tasks passed only after the permitted Aider feedback
repair. The low pass@1 is therefore not the final repaired-task accuracy.

By language, final reward / scored trials was C++ 24/25 (96.00%), Go 37/39
(94.87%), JavaScript 49/49 (100%), Java 39/47 (82.98%), Python 32/34
(94.12%), and Rust 30/30 (100%). Strict first-attempt rates were 32.00%,
35.90%, 69.39%, 19.15%, 23.53%, and 80.00%, respectively.

The 13 code-level final failures were Python forth and go-counting; Go
hexadecimal and robot-simulator; C++ crypto-square; and Java rational-numbers,
rest-api, sgf-parsing, forth, wordy, zebra-puzzle, ocr-numbers, and ledger.
The most actionable ForgeCode defects were incorrect task-scope anchoring for
`src/main/...` files, weak recovery after unavailable verification commands,
and incomplete handling of exact hidden-test APIs and multi-step concurrency
protocols.

The historical report records 42,090,702 input tokens and 885,602 output
tokens across 3,488 model calls and 3,840 tool calls. Provider cost was not
reported by the local proxy. After the run, scope canonicalization and
`pytest`/`python` verification fallback were added. The release report states
`448 passed` and a successful `uv lock --check` for those post-run fixes;
the exact tested worktree, command output and JUnit report are not available
here. That count is not current-source acceptance or model evaluation evidence.
The 211/225 result includes the allowed feedback repair (97/224 first-attempt
passes and 114 repairs) and must be labelled as a historical reported result,
not current accuracy or a measured improvement. Current CI and separately
sealed native task conditions are tracked in [the current progress](../../docs/implementation/progress.json).

The contemporaneous report attributes live model execution to a local provider
proxy. The configured model name and reported usage do not independently verify
upstream model identity or billing. Missing raw trial records also prevent
reconstructing the exact executed source or revalidating the historical `448 passed` statement.

## T01 历史实验与冻结输入

下表保留原实验的结果与分母；来源是 [880826c 进展快照](https://github.com/Titans23/forgecode/blob/880826c/docs/implementation/progress.json)，不能转作当前源码或当前模型的成绩。

| 原协议范围 | 结果 | 已记录请求数 |
|---|---|---|
| 原始真实仓库 12 槽实验 | 0/12 | 129 |
| 后续两个已见任务 | 0/2 | 34 |
| 再次同题验证 | 0/2 | 28 |

原始 216 请求授权不是当前可复用额度。原源码、预算、续跑限制、失败结果、缺失清理证据和未完成 OS 能力按原协议解释；删除当前 Harness 的累计预算不改变历史条件。

[历史协议](../../experiments/delivery-repair.json)仍校验以下两个输入。保持原始字节，不随文档或产品版本重新生成。

- [冻结任务集来源](../../docs/implementation/evidence/F20-20261006T223459Z-harbor-report.json)
- [原始授权记录](../../docs/implementation/evidence/human-authorization-20261007.json)

任务清单和测试映射用于复核历史。参考补丁与隐藏判分留在评测器侧。新验证报告写入忽略目录 `.local/implementation/evidence`。

旧实验的代码和一次性诊断工具可从 [Git 历史快照](https://github.com/Titans23/forgecode/tree/a7a08cc047cdb5e3eb715dc9ef38f540fab6df49)读取。当前用户流程使用公共 CLI/SDK；仓库保留的 RPC 演示、冻结计划核验和独立验收入口服务于兼容测试与明确选择的验证，不属于日常安装步骤。
