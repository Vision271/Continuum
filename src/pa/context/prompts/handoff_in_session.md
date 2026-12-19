当前会话即将收束。请在本轮内按以下协议完成操作：

1. **工具范围（按需）**：
   - 仅允许调用以下工具：`memory_search`、`memory_add`、`memory_update`、`memory_delete`、`memory_profile_get`、`memory_profile_set`、`memory_daily_search`、`self_get`、`self_set`、`activity_update`。
   - **禁止调用上述范围以外的任何工具**。
   - 若写入记忆：一条记录一个原子主题；`title` 写对象与核心结论；`entities` 填短名词/别名/标签；`content` 写事实、边界条件、日期与来源。

2. **输出字段**：
   - `title`：会话标题（简短、可检索）。
   - `brief`：跨活动近况摘要（≤ 200 字，写入当前 Activity 的唯一近况槽位）。
   - `summary`：写入当前 Activity 交接槽（`part="handoff"`）的正文（硬上限 4000 字）。

完成后只返回以下 JSON 对象，不要附加多余文本：
{"title":"会话标题","brief":"跨活动近况","summary":"交接正文"}
