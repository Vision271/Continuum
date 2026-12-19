# 人格与提示词资产（`pa.persona`）

[assets.py](../../src/pa/persona/assets.py) 负责路径白名单、读取预算、锁定块和受控写入。它不调用模型，也不决定具体身份或对话风格。装配时机由 [pa.context](context.md) 决定。

## 白名单

`PROMPT_ASSETS` 的 key 对应工作区 `pa/` 下的 Markdown 文件。`prompt_asset_list`、`prompt_asset_get`、`prompt_asset_set` 不接受任意文件路径。

| key | 用途 |
| --- | --- |
| `self` | 主体自我设定；也可用 `self_get` / `self_set`。与可检索的 `memory/<ns>/self/self.md` 不同。 |
| `situation/chat`、`situation/autonomous`、`situation/router` | 不同活动的固定情境。 |
| `situation/roam` | 自由漫游时叠加于自主活动情境。 |
| `guidance/wake`、`guidance/wake_tick` | 唤醒开始与后续轮次。 |
| `guidance/handoff`、`guidance/brief`、`guidance/memory` | 活动交接、跨活动短摘要和记忆整理。 |
| `interface/AGENTS` | 工作区偏好，不替代框架的工程协议。 |

## 读写约束

- 静态文件读取上限 `32 KiB`；受控写入 `self` 上限 `2048` 字节。按 UTF-8 字节而非字符数计算。可选资产缺失或留空时不提供该段内容。
- `<!-- PA:LOCKED:START -->` 与 `<!-- PA:LOCKED:END -->` 包围的部分在受控更新中必须保留。标记必须完整成对；锁定检查针对写入接口，不代替文件系统权限或备份。
- 白名单写入经路径检查、草稿校验和原子替换。工具修改会触发后续刷新；手动编辑外部文件后可新开会话重新装配。通过 `/pa-status context` 核对实际注入的段落。

初始化流程见[资产指南](../init-assets.md)。工程协议、个人偏好和仓库开发约定是三种不同文件，不应互相覆盖。
