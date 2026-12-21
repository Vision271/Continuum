# Continuum 日常使用指南

本页只写**日常会用到的操作、命令与规则**。
- 首次部署与排错：[部署手册](setup.md)
- 首次创建 / 修改人设与画像资产：[资产初始化指南](init-assets.md)

---

## 1. 对话与换窗交接

- **首次启动与恢复**：主会话等 PA 系统前缀装配完成后才处理输入。若提示装配失败或超时（3 秒），请检查 Sidecar 与工作区配置后重试；不会以默认人格继续推理。
- **无感换窗**：直接开新会话发第一条消息即可。宿主会自动复用前驱会话执行原会话收束（写入值得记住的长期记忆、生成本活动的 `situation` 交接与跨活动一句话 `brief`、更新会话标题），并把交接内容注入新会话。
- **手动命令**：
  - `/pa-status`：查看活动、Sidecar 响应、记忆开关、本地索引可读性、自动召回、前缀缓存、交接和启用计划。只查询已运行的服务，不启动服务、不消费交接、不调用模型；索引可读不代表外部向量服务可用。
  - `/pa-status context`：查看本会话最近实际返回的系统前缀、动态装配及各事件引导，含字符数、缺失、回退和省略情况。“历史已有”表示资料未变，本次不重发。刚切换活动时，等下一次实际装配后再查。插件重载后可能暂无记录。
  - `/pa-handoff`：立即对当前会话做收束（写记忆 + 写交接 + 改标题），留给下次启动接续。
  - `/pa-flush`：只落盘记忆并更新会话标题，**不**生成交接。
- **接力失败重试**：如果新会话首轮出现 `<pa_context_status>` 提示 `retryable=true`，且缺口确实影响当前对话，可以直接让模型调用 `handoff_retry` 重做这一次接力（有明确终态与次数上限，不会循环重试）。

---

## 2. Activity 与多对话线

对话与后台事务统一称为 **Activity**（`chat` / `autonomous` / `router`）。

- **斜杠命令 `/pa-activity`**：
  - `/pa-activity` 或 `/pa-activity list`：查看所有活动及是否有待消费交接（`has_situation`）
  - `/pa-activity enter <id> [class=chat] [profile=default,alice] [title=标题]`：进入该活动（不存在则自动创建并绑定当前窗口，刷新系统提示而不重复注入 `chat.md` / 画像）
  - `/pa-activity roam`：进入自由漫游模式（尚未立项，可以随便探索或什么都不做）
  - `/pa-activity promote <标题> :: <进度>`：把当前漫游回溯式立项为新的 `autonomous` 活动
- **模型可直接调用的工具**：
  - `activity_list` / `activity_create` / `activity_update`（可改标题、状态、`chat` 的 `profile_ids`）
  - `activity_promote_roam`：在自由漫游中途决定继续做下去时回溯立项
- **跨活动轻量近况**：每次交接的 `brief` 会更新 `pa/runtime/recent_activity.json`（每个 `activity_id` 只占 1 个槽位，上限 8 条），同时注入 `<pa_life kind="recent">`，让后台自主活动也能看到前台对话近况，反之亦然。

---

## 3. 自主活动与定时调度

模型可以通过以下工具安排一次性或周期性唤醒（宿主需保持运行）：

- `pa_schedule_create`：
  - `kind: "once"`：`when` 填 ISO-8601 时间或相对偏移（如 `+30m`、`+2h`、`+1d`）
  - `kind: "recurring"`：5 段 cron（`when`）与正整数 `interval_minutes` 二选一。同时指定会报错，不创建任务。一次性或 cron 调度请省略 `interval_minutes`，或传 `null`。
  - `target_activity_id`：留空为**开放唤醒**（新建干净 `router` 会话自主选择去向）；指定则为**定向唤醒**（直接进入该活动）
  - `note`：简短唤醒备注；`max_rounds`：可选最大续轮数（`1`～`20`，默认 `5`）；`max_duration_minutes`：可选单次唤醒最长时长（`1`～`120` 分钟，默认 `15`，仅在每轮结束时检查）；`force_new_session`：可选，设为 `true` 时强制开新会话（用于验证 handoff 恢复而非复用旧会话）；`reasoning_effort`：可选推理强度（`low` / `medium` / `high` / `xhigh` / `max`），省略或传 `null` 时沿用默认模型选择，并在同一唤醒链的 `router` → 活动/`roam` 或 `rollover` 交接中继承
- `pa_schedule_update`：按 `schedule_id` 更新已有计划（已完成/已过期计划不可改），未传入的字段保持不变，传入 `null` 可清空可选字段（如 `target_activity_id`、`max_rounds`、`max_duration_minutes`、`reasoning_effort`）
- `pa_schedule_list` / `pa_schedule_get` / `pa_schedule_pause` / `pa_schedule_resume` / `pa_schedule_cancel`
  - `pa_schedule_list` 默认只返回有效调度（`active` / `paused`），支持 `status`、`activity_id`、`schedule_id`、`include_inactive` 过滤；`pa_schedule_cancel` 将计划软标记为 `cancelled` 并保留历史。
  - 暂停后恢复对周期任务会从当前时间重算下一次执行时间，**不会补发风暴**。
- `pa_run_list` / `pa_run_get`：
  - `pa_run_list` 按时间倒序返回最近 `10` 条执行摘要（支持 `activity_id`、`schedule_id`、`status`、`limit` 1～50、`offset` 分页）；完整 `note`、`brief`、`error` 通过 `pa_run_get(run_id)` 按需读取。
  - 运行记录持久化于 `pa/runtime/runs.jsonl`（与 `schedules.json` 分离），磁盘最多保留最近 `5000` 条（优先保留 `queued` / `running`）。
  - 同一 Activity 同时只运行一个活跃唤醒：到达时若正忙，`once` 调度写入 `queued` Run 排队等待，`recurring` 调度按 `schedule_id` 原地合并（最多保留一条待执行），待前一次 handoff 收束完释放锁后自动派发；不同 Activity 可并行。
- `wake_yield`：
  - `target: "end"`：明确结束本次自主唤醒；活动未彻底结束（`status !== "ended"`）时自动结算交接并写 `brief`，已标为 `ended` 时跳过 handoff、仅按需记录 `brief`
  - `target: "activity"`（配合 `activity_id` 与可选 `note`）：在临时 `router` 会话中决策后退出，把思考与打算（最多 2000 字）交给目标活动——原会话空闲且上下文 `<200K` 时直接复用并附带时间间隔与期间其他活动近况，否则开新会话并注入 handoff
  - `target: "router"`：先结算当前活动并写交接/`brief`，再**新建干净的临时 `router` 会话**继续路由（带跳数上限）

### 自主唤醒默认护栏
- 唤醒消息使用独立来源 `pa-wake`（**不**伪装真人输入，不误授维护工具权限）。
- 默认单次最多 `5` 轮、最长 `15` 分钟、连续 `2` 轮无工具调用自动熔断、真人发话立即终止续轮、`router` 接力最多 `3` 跳。
- 所有活动退出出口（`wake_yield(end/router)`、预算耗尽、空轮熔断、上下文超限）统一经过同一收束状态机；已标为 `ended` 的活动不写 handoff。
- 调度启动失败（如临时建会话异常）不静默吞掉任务：按 `1m → 5m → 15m` 最多重试 3 次，耗尽后 `once` 标为 `failed` 并保留 `last_error`。
- 上下文超过 `PA_WAKE_ROLLOVER_TOKENS`（默认 `200000`）时自动在原会话结算交接，并拉起新会话绑定同一活动继续（`router` 和未立项 `roam` 通过 `inlineHandoff` 接力）。

### 快速试跑建议
重载 DSH Desktop 后，可以直接对模型说：
> “帮我建一个 `+1m` 的一次性开放唤醒，备注‘测试一下自主唤醒，看看活动列表，没什么要做的就直接结束’。”

---

## 4. 工作区目录习惯

- `pa/`：Continuum 自身资产、记忆与运行状态，不要把活动产出塞进去。
- `work/<activity_id>/`：各活动产生的文档、笔记与中间产物。
- `work/roam/`：未立项漫游时的临时产出。
- `notes/`：通用笔记。

---

## 5. 可调提示词资产

以下工具只可修改白名单资产，不能修改工程协议。可选文件留空时不注入相应片段。工具写入自我、固定情境和偏好时等待受影响的前缀刷新；手工修改后可重新进入活动或新开会话。画像、锚点和活动近况等资料在每步推理前检查，仅发送变化的模块，不替换系统提示词。旧会话首次切换到新格式时可能发生一次系统前缀替换。

- `prompt_asset_list`：列出所有白名单 key、路径、是否存在与字节数。
- `prompt_asset_get`：读取指定 key（不存在返回空字符串）。
- `prompt_asset_set`：写入指定 key（保留 `PA:LOCKED` 块，传入空字符串可清空）。

支持的文件范围：
- `pa/self.md`（key：`self`）
- `pa/situation/{chat,autonomous,router,roam}.md`（`roam` 叠加于 `autonomous`）
- `pa/guidance/{wake,wake_tick,handoff,brief,memory}.md`（`brief` 随 `wake` 与 `handoff` 注入）
- `pa/interface/AGENTS.md`（`<pa_interface kind="preferences">`，工程协议仍由 `<pa_interface kind="protocol">` 提供）

---

## 6. 常用记忆维护

- 普通对话中模型会自动按 `side` 维护三类记忆：`person`（`people/<profile_id>.md`）、`self`（`self/self.md`）、`knowledge`（`knowledge/knowledge.md`，恒不衰减）。
- 全量盘点与整理工具（`memory_snapshot` / `memory_list` / `memory_get`）仅在真人主导的前台主会话（或其活跃 Goal 续轮）中开放。
  - `memory_list` 首次调用省略 `cursor`（也接受 `null` 或空字符串）；后续原样传回 `next_cursor`，直到它为空。DSH 中所有 PA 工具的可选参数都可以用 `null` 表示省略。
- 涉及大批量记忆修改前，先让模型调用 `memory_snapshot` 留一份快照。
