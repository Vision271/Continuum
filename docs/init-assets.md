# 初始化工作区资产

首次使用可以直接复制[示例工作区](../workspace-example/README.md)，按[部署手册](setup.md)配置并挂载。`cli.py init` 只创建最小目录和配置，不自动填入示例引导词。已有工作区请先核对已有文件，只选择需要的示例，不要整目录覆盖。

## 1. 不设定身份也可以开始

示例中的 `pa/self.md`、`pa/interface/AGENTS.md` 和 `pa/situation/{chat,autonomous,router,roam}.md` 留空。它们分别表示主体设定、环境使用偏好和各活动的固定情境。自由漫游的内容会叠加在自主活动情境上。不要把密钥或不应发送给模型的信息写进这些文件。

下列内容按需在自己的工作区维护，`<ns>` 由 `memory_namespace` 指定：

- `pa/self.md`：主体定位和行为边界。`self_get` / `self_set` 受控写入上限 2048 字节。它与可检索的 `pa/memory/<ns>/self/self.md` 不同。
- `pa/memory/<ns>/anchors.md`：跨活动常驻提示，装配预算 4096 字节。可以只放少量入口和需要长期留意的事实。
- `pa/memory/<ns>/profiles/default.md`：默认对话对象的核心画像。可使用 `memory_profile_get` / `memory_profile_set`，也可保持空白。涉及多位参与者时，分别使用 `profiles/<profile_id>.md`，按对话活动选择 `profile_ids`。
- `pa/situation/chat.md`：仅在对话活动使用的表达习惯。`pa/interface/AGENTS.md` 适合跨活动的环境约定，不能授予宿主权限。

## 2. 功能性提示词

[示例引导词](../workspace-example/pa/guidance/) 不依赖具体人物。可直接使用，也可以单独复制到个人工作区的 `pa/guidance/` 下。

| 文件 | 何时使用 |
| --- | --- |
| `wake.md` | 自主唤醒开始时 |
| `wake_tick.md` | 自主活动继续运行时 |
| `handoff.md` | 整理当前活动的交接内容时 |
| `brief.md` | 生成跨活动短摘要时 |
| `memory.md` | 收束或单独落盘记忆时 |

这些文件可选，只影响模型的内容取舍。工程协议独立规定工具范围与返回格式。复制引导词不会创建计划或启动自主活动。

## 3. 可选的初始化对话

可以在已挂载的工作区中使用这段指令：

> 请先只读检查已有设定与画像。问我是否要填写主体定位、对话习惯或常驻锚点。只根据已确认的信息起草，未说明的部分留空。列出拟改文件和内容，等我确认后再写入；保留已有锁定块，不改运行状态或调度。

通过 `/pa-status context` 查看实际装配情况。`pa/runtime/` 由框架维护，不用手工生成活动、交接或计划文件。更多细节见[资产规格](specs/persona.md)与[使用指南](usage.md)。
