# Continuum 代码架构

[设计](design.md)按信息用途区分上下文的四层。这里的层次则指代码依赖：宿主适配可以使用领域包，领域包不依赖具体宿主。

## 包与依赖方向

| 层 | 入口 | 职责与依赖 |
| --- | --- | --- |
| 0 | [pa.core](../src/pa/core/) | 标准库共享契约、路径、配置、原子文件操作和 HTTP 客户端。 |
| 1 | [pa.persona](../src/pa/persona/) | 可编辑资产白名单、字节预算与锁定块校验；依赖 core。 |
| 1 | [pa.memory](../src/pa/memory/) | Markdown 读写、索引、检索、快照与整理；依赖 core。 |
| 2 | [pa.context](../src/pa/context/) | 组合资产、记忆与活动状态，管理交接、召回和计划；依赖 0–1 层。 |
| 3 | [pa.harnesses](../src/pa/harnesses/) | CLI 维护操作、MCP 工具与 DSH 适配，调用下层领域逻辑。 |

[cli.py](../cli.py) 是仓库命令入口。DSH 预设由 JavaScript 桥接宿主会话与工具，Python Sidecar 处理工作区请求。宿主注册、推理与授权不下沉到记忆存储中。

## 共享契约

- [paths.py](../src/pa/core/paths.py)：用 `WorkspaceLayout` 统一路径；`contained()` 校验词法与解析后的路径归属，拒绝越界和链接重定向。
- [profile.py](../src/pa/core/profile.py) 与 [JSON Schema](../src/pa/core/schemas/profile.schema.json)：从 `pa/profile.json` 加载配置，拒绝重复键和未知字段。路径校验与资产正文读取分离，旧版 `style`、`agency`、`character` 仅用于兼容。
- [protocols.py](../src/pa/core/protocols.py)：定义领域代码与外部实现间的接口；[providers.py](../src/pa/core/providers.py) 封装 HTTP 调用。端点仅允许 HTTPS 或回环 HTTP，凭据通过环境变量名引用。远端向量化或重排会向服务方发送相应文本，选择服务前须确认数据边界。

## 工作区布局

工作区和仓库分开。下面是常用位置，不代表新工作区需要创建所有文件。

```text
<WORKSPACE>/
├── pa/
│   ├── profile.json               # 实例配置
│   ├── self.md                    # 自我设定；非检索记忆
│   ├── situation/                 # 活动情境
│   ├── guidance/                  # 事件引导
│   ├── interface/                 # 工作区偏好与资料目录
│   ├── memory/
│   │   ├── <namespace>/
│   │   │   ├── anchors.md         # 常驻锚点
│   │   │   ├── profiles/          # 对话画像
│   │   │   ├── situations/        # 对方动态近况
│   │   │   ├── people/            # 分人物记忆
│   │   │   ├── self/              # 可检索的自我记忆
│   │   │   ├── knowledge/         # 知识条目
│   │   │   ├── events/            # 事件记录
│   │   │   └── daily/             # 短期工作记录
│   │   ├── _state/                # 索引等内部状态
│   │   └── _changelog/            # 变更日志
│   └── runtime/                   # 宿主归属、活动、交接、计划和运行日志
└── work/                          # 各活动的文档和产物
```

可重建的检索索引不等于全部运行状态。迁移时保护活动、交接和计划；不要整目录清理 `runtime/`。DSH 插件链接由宿主 profile 管理，详见[部署手册](setup.md)。

[记忆规格](specs/memory.md) · [上下文规格](specs/context.md) · [资产规格](specs/persona.md) · [宿主基线](platform/dsh.md)
