# Continuum 开发与架构文档索引

先读[需求 §1「一个下午」](requirements.md#1-一个下午)，接手看[开发计划](plan.md)，架构设计看[现行设计](design.md)。本页索引代码现状规格、宿主文档与测试命令。

## 规划与设计
- **[需求愿景](requirements.md)**：个人 AI 连续生活的目标场景（「一个下午」）与边界。
- **[开发计划](plan.md)**：当前基线、优先级及验收边界。
- **[现行设计](design.md)**：四层架构（`self`/`life`/`situation`/`interface`）、Activity 一等公民与同会话注入机制、原会话收束与知识记忆库设计。
- **[工单入口](tickets/README.md)**：当前开放工单与派单规范。

## 使用者文档
- **[部署与运维手册](setup.md)**：独立 Python 环境、新建并挂载工作区、可选本地向量服务（`llama-server`）、解绑搬迁与排错。
- **[资产初始化指南](init-assets.md)**：首次初始化 `pa/self.md`、`anchors.md`、`profiles/*.md` 与 `pa/situation/chat.md`，含可直接发给模型的引导指令。
- **[日常使用指南](usage.md)**：无感换窗与 `/pa-handoff`、`/pa-flush`、`handoff_retry`、Activity 与 `roam`、自主调度 `schedule_*` / `wake_yield`、护栏与目录规范。

## 代码现状与运维
- **[代码架构总览](architecture.md)**：当前仓库包结构、严格 DAG 依赖约束、`pa.core` 契约层与工作区目录布局。

## 领域模块实现规格（`src/pa/`）
> 以下规格记录**当前代码已实现的行为**。

- **[记忆引擎（`pa.memory`）](specs/memory.md)**：Markdown 单源格式（`person`/`self`/`knowledge` 与 `people/<profile_id>.md`、`profiles/<profile_id>.md`）、SQLite `_state/` 索引、混合检索与熔断、直接改删与 `_changelog/` 双变更日志。
- **[上下文管理（`pa.context`）](specs/context.md)**：四层装配（`self`/`life`/`situation`/`interface`）、Activity 注册表与两级 `situation`（详版交接 + 跨活动 `recent_activity.json`）、`ScheduleStore` 与按轮召回。
- **[人格资产校验（`pa.persona`）](specs/persona.md)**：提示词白名单、读取与写入预算、锁定块保护。

## 宿主平台与适配（Harness 解耦）
- **[DSH 平台能力基线](platform/dsh.md)**：当前主用宿主（Desktop `0.3.0.0` / `@deepseek-ai/dsh-desktop-runtime` `0.3.0-rc.1`）实测能力与接入边界。

## 全量回归测试

Python 领域与单测：

```powershell
& "$env:LOCALAPPDATA\PA-Memory-Python\3.12.16\python.exe" -E -s -B -m unittest discover -s tests -t . -v
```

Node 与 DSH 路由测试（Node 24；完整覆盖需要 Desktop shell 和配套 Python，不安装 bundle）：

```powershell
node --test tests/harnesses/*.test.mjs
```

真实 DSH 核心测试（Desktop shell，pwsh 7；`DSH_NODE_EXECUTABLE` 和 `DSH_INSTALL_DIR` 来自安装环境）。每次在 `tests/.work/` 下创建独立子目录，退出时清理；确需保留诊断时加 `-KeepArtifacts`（输出至 `tests/.artifacts/`）。见[项目规范](../AGENTS.md)。

```powershell
./tests/harnesses/dsh-host.ps1 -ProbeInSessionHandoff
# 验证前台与 Goal 续轮的记忆工具边界
./tests/harnesses/dsh-host.ps1 -ProbeMemory
```
