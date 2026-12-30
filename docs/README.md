# ForgeCode 文档导航

[项目首页](../README.md)提供最短安装路径和对话示例。以下按任务列出详细说明的维护位置。

## 使用与扩展

| 任务 | 文档 |
|---|---|
| 首次安装、升级、回退、配置模型 | [使用指南](install/terminal-quickstart.md) |
| 恢复会话、调整权限、处理后台命令 | [终端与会话](install/terminal-quickstart.md#终端与会话) · [权限与执行](install/terminal-quickstart.md#权限与执行) |
| 组合 Agent、开发插件、跨环境验收 | [SDK 与能力组合](install/terminal-quickstart.md#sdk-与能力组合) · [插件开发与交付](install/terminal-quickstart.md#插件开发与交付) |
| 独立使用 ForgeCore、接入模型或消费事件 | [ForgeCore 仓库](https://github.com/Titans23/forgecore)的 README 与 `docs/migration.md`。使用与[当前锁](../core-artifact.lock)匹配的提交 |

## 理解架构

| 阅读目的 | 文档 |
|---|---|
| 了解项目定位和应用示例 | [为什么还要做 ForgeCode？](why-forgecode.html) |
| 浏览模块及其调用关系 | [架构总图](implementation/architecture-overview.svg) |
| 逐步跟随一次请求查看代码节选 | [离线架构 Wiki](architecture-guide.html) |
| 核对当前实现、数据边界和兼容约束 | [架构说明](implementation/architecture.md) · [共享契约](../contracts/v1/README.md) |

## 评测与维护

| 任务 | 文档 |
|---|---|
| 公共评测、判分、导出轨迹 | [评测指南](../benchmark/README.md) |
| 核对历史成绩和原始输入 | [Terminal-Bench 历史结果](../benchmark/README.md#历史结果) · [Aider 与 T01 归档](../benchmark/harbor/README.md) |
| 运行检查、构建和交付演练 | [开发与验证](install/terminal-quickstart.md#开发与验证) · [协作约定](../AGENTS.md) |
| 查找任务、验证范围和剩余工作 | [任务与进展](implementation/progress.json) · [历史实验与冻结输入](../benchmark/harbor/README.md#t01-历史实验与冻结输入) |
| 核对分发许可 | [第三方声明](../THIRD_PARTY_NOTICES.md) · [独立对比实验](../benchmark/README.md#确定性-pi-对照) |
