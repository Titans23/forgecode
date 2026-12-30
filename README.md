# ForgeCode

ForgeCode 是用 Python 构建和运行 Agent 的工具。它提供编程助手、终端、仓库工具、审批、插件交付和评测。模型调用、事件、会话日志和回合调度由独立的 [ForgeCore](https://github.com/Titans23/forgecore) 提供。

| 想做什么 | 从这里开始 |
|---|---|
| 在项目里使用编程助手 | [安装与升级](docs/install/terminal-quickstart.md#安装与升级) · [模型配置](docs/install/terminal-quickstart.md#模型配置) |
| 只使用 Python SDK | [选择安装选项](docs/install/terminal-quickstart.md#安装与升级) · [最小对话示例](#python-api-与-agent-组合) |
| 交付经过独立检查的插件或 Agent | [插件开发与交付](docs/install/terminal-quickstart.md#插件开发与交付) |
| 阅读源码、运行评测或参与维护 | [文档导航](docs/README.md) |

## 安装

本页适用于分离 ForgeCore 后的开发版。当前应用版本号为 `1.0.0`，历史标签 `v1.0.0` 使用较早的安装方式。请按源码提交和[制品锁](core-artifact.lock)选择配套版本。

在仓库根目录中使用 Python 3.12+ 和 uv。首次安装运行 `python -I -B scripts/materialize_core.py --ensure`，从 [ForgeCore v0.1.4 预发布](https://github.com/Titans23/forgecore/releases/tag/v0.1.4) 下载并校验配套 wheel 和清单。[使用指南](docs/install/terminal-quickstart.md#准备-forgecore)也提供离线安装说明。实际终端不需要 Docker 或 Node.js。

```sh
python -I -B -S scripts/materialize_core.py --verify
uv sync --locked --no-dev --extra terminal
uv run --no-sync forge --version
uv run --no-sync forge config setup
```

## 使用

在目标项目目录运行 `uv run --project /path/to/forgecode --no-sync forge`，将路径换为实际源码目录。已全局安装时，直接运行 `forge`。普通编程会话默认使用当前用户的宿主权限，审批为 `never`。只需查看文件时，可以从仓库根目录启动只读会话。

```sh
uv run --no-sync forge --access read-only
```

文件模式不提供系统隔离。命令、Git 和验证默认被拒绝，扩大权限需要单独授权。恢复时沿用已保存的权限。详见[权限与执行](docs/install/terminal-quickstart.md#权限与执行)。

## Python API 与 Agent 组合

以下示例使用不带工作区的通用助手。先安装对应的模型 extra，并按[模型配置](docs/install/terminal-quickstart.md#模型配置)设置凭据。**运行示例会调用模型，可能产生费用。**

```python
import asyncio
from forge.api import AgentDefinition, HarnessSession, SessionOptions
from forge.config import ForgeConfig

async def main():
    options = SessionOptions(
        agent=AgentDefinition.core("assistant"),
        config=ForgeConfig.from_env(),
    )
    async with await HarnessSession.open(options) as session:
        result = await session.run("你好")
        print(result.text)
        print(session.journal.path)

asyncio.run(main())
```

要使用文件工具，请改用 [coding 组合](docs/install/terminal-quickstart.md#sdk-与能力组合)。要在本地观察完整回合而不调用模型，可运行[脚本演示](docs/install/terminal-quickstart.md#5-分钟-harness-演示)。

## 文档与验证

- [架构与源码](docs/implementation/architecture.md)说明 ForgeCode 和 ForgeCore 的职责。
- [评测指南](benchmark/README.md)涵盖任务选择、官方镜像、独立判分和轨迹导出。
- [开发与验证](docs/install/terminal-quickstart.md#开发与验证)说明本地快检、测试范围和安装包验证。

ForgeCode 自有代码采用 [MIT](LICENSE)。随包分发的许可和来源见[第三方声明](THIRD_PARTY_NOTICES.md)。
