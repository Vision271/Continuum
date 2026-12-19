# Continuum

Continuum 是一套个人 AI 运行框架。它用活动记录、会话交接和可检索的长期记忆，让 AI 能在新窗口里接着做事，也能在授权范围内安排独立活动。

当前宿主为 DeepSeek Harness（DSH）。Python 负责工作区数据和上下文装配，宿主插件负责模型、工具和会话。人格、画像与记忆保存在仓库外的个人工作区，换模型不必重写这些文件。

从[示例工作区](workspace-example/README.md)开始。示例不预设身份或关系；功能性引导词可以直接使用，也可以在自己的副本中调整。已有工作区无需用示例覆盖。

## 从哪里开始看

- **了解项目愿景**：[需求 §1「一个下午」](docs/requirements.md#1-一个下午)
- **部署与使用**：[部署手册](docs/setup.md) · [资产初始化](docs/init-assets.md) · [日常使用指南](docs/usage.md)（当前主用宿主为 DSH，见 [DSH 平台基线](docs/platform/dsh.md)）
- **开发计划与设计**：[开发计划](docs/plan.md) · [现行设计](docs/design.md)
- **工程文档与测试**：[文档索引](docs/README.md) · [开发约定](AGENTS.md)
