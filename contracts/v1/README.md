# ForgeCode 共享契约 v1

本目录维护应用侧 JSON Schema 2020-12，覆盖旧 Engine RPC、执行策略、RunSpec、配置、审批、能力和归档。共享事件的维护源在 ForgeCore 的 `contracts/events-v1.json`。生成器从已安装的锁定 Core 读取事件定义，再与本目录的协议合并。产品和协议各自独立版本化。

普通 CLI/SDK 不依赖旧 RPC 控制面；ForgeCore 提供 `forge_core.protocol`，应用 worker 通过 `forge.protocol` 校验应用契约。`methods.json` 描述权限、幂等、提交点、超时和测试引用。私有 Bridge 已退役，兼容方法表为空。更新后需使用同一契约摘要的客户端。登记为 `contract_only` 的条目不表示已有可调用 handler。

按[开发指南](../../docs/install/terminal-quickstart.md#开发与验证)准备环境。修改应用契约时先运行 `uv run --no-sync python scripts/check_contracts.py` 生成文件。仅核验时在仓库根目录运行下列命令。

```sh
uv run --no-sync python scripts/check_contracts.py --check
npm run contracts:check
```

唯一提交的合并 JSON 位于 `forge/application/_generated_contracts.json`。生成器也输出 `packages/contracts/src/generated` 下的类型与声明。不要直接编辑这些文件。`npm run build --workspace @forgecode/contracts` 会先编译类型，再核对清单摘要并将 JSON 写入 `dist/generated`。已安装的 Python wheel 和 TypeScript 包各自携带校验数据，无需访问另一个源码目录。Python 使用锁定的 jsonschema，TypeScript 使用 AJV，双方执行同一组结构样本。样本不是模型表现或 benchmark 成绩。

JSON 解码拒绝重复键、非有限数、超出 JS 安全范围的整数、孤立 surrogate、超大帧和过深嵌套。`forge.canonical.v1` 以 Unicode 标量键序、紧凑 UTF-8 JSON 和原数组顺序计算摘要；非整数配置采用规范十进制字符串。

资源归属、文件身份、审批、快照解析和清理由实际受信服务校验；`origin` 字段本身不授予权限。旧预算字段仅为历史归档读取保留，不为当前 Harness 配置累计限制。新接口应先明确调用者与边界，再更新 schema、实现和对应行为测试。
