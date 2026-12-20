# 记忆引擎实现规格（`pa.memory`）

> **状态说明**：本文记录 `pa.memory` 当前已实现行为（含知识记忆库 `knowledge/*.md`、`person` 侧 `people/<profile_id>.md` 与多实例核心画像 `profiles/<profile_id>.md`）。旧 `user.md` 与 `profile.md` 仅保留读取回退兼容。

`pa.memory` 是完全宿主无关的长期记忆核心库，只依赖 `pa.core` 与 Python 标准库（可选延迟导入 `numpy` 加速大库向量点积）。

---

## 一、模块与文件职责

| 文件 | 核心符号 | 职责 |
| --- | --- | --- |
| [`markdown.py`](../../src/pa/memory/markdown.py) | `MemoryEntry`、`Block`、`SIDES`、`entry_side()`、`parse_document()`、`render()`、`validate_namespace()` | 定义 Markdown 条目格式、解析器、序列化、`side` 归属判定与段落切分 |
| [`index.py`](../../src/pa/memory/index.py) | `Source`、`tokens()`、`connect()`、`sync()`、`candidates()`、`vector_rows()` | SQLite `_state/index.sqlite` 派生索引、中英文分词、增量哈希同步、词面与向量查询 |
| [`store.py`](../../src/pa/memory/store.py) | `MemoryStore`、`RetrieveOptions`、`RetrieveResult`、`EmbeddingRoute` | 统一读写入口、混合检索与 RRF 融合、时间衰减、Token 装箱、直接改删与 `_changelog/` 双变更日志 |
| [`maintenance.py`](../../src/pa/memory/maintenance.py) | 快照、分页、按 ID 读取 | 为受控的全量盘点提供一致性校验 |
| [`curation_apply.py`](../../src/pa/memory/curation_apply.py) | 批量整理 | 按显式映射应用整理结果 |
| [`daily.py`](../../src/pa/memory/daily.py) | `append_daily()`、`search_daily()`、`prune_daily()` | 短期工作记忆按天纯文本日志（不进索引）、字面检索与过期清理 |

---

## 二、Markdown 单一事实源格式（`markdown.py`）

记忆正文全部存放在 `pa/memory/<namespace>/` 下，允许用户随时用任意编辑器手改：

- **分文件规则**：
  - **人物侧条目（`side="person"`）**：不衰减的条目写入 `people/<profile_id>.md`；`normal` 和 `fast` 按发生月份写入 `events/YYYY-MM.md`。
  - **AI 侧自我记忆（`side="self"`）**：统一追加到 `<namespace>/self/self.md`（检索时仍按条目的 `decay_policy` 参与时间衰减计分，但物理上集中存放于 `self/` 以便独立管理；`index.py` 会扫描 `self/*.md`，且当前仅开放主动写入与召回，不做旁路自动抽取）；
  - **世界知识记忆（`side="knowledge"`）**：统一追加到 `<namespace>/knowledge/knowledge.md`（`index.py` 扫描 `knowledge/*.md`，允许按主题手工拆文件），用于存放超出模型知识截止日期后的重要世界知识；缺省自动填 `type="fact"`、`decay_policy="none"`，显式传入非 `"none"` 的衰减策略直接拒绝，过时知识通过 `supersede` 替代；
  - **核心画像**：`profiles/<profile_id>.md` 不进检索索引，按对话活动选择，用 `memory_profile_get` / `memory_profile_set` 读写。
  - **短期记录**：`daily/YYYY-MM-DD.md` 不进入长期索引。
- **条目格式**：
  ```markdown
  ### [mem_20000101_a1b2c3] 展台标签格式
  - type: preference | decay: none | status: active | occurred_at: 2000-01-01 | created_at: 2000-01-01
  - entities: 展台, 标签
  - source: session:example

  展台标签使用图形配合编号，不单靠颜色区分。
  ```
- **合法枚举与约束**：
  - `id`：`mem_YYYYMMDD_<6位小写十六进制>`；
  - `type`：`fact` / `preference` / `event` / `relation` / `commitment`；
  - `decay_policy`：`none` / `normal` / `fast`；
  - `status`：`active` / `superseded`；
  - `namespace`：`^[a-z0-9][a-z0-9_-]{0,63}$` 且避开 Windows 保留设备名（`con`/`prn`/`aux`/`nul`/`com0-9`/`lpt0-9`）。
- **代码块保护**：`_headers()` 解析标题时会跟踪 Markdown 围栏（```` ``` ```` / `~~~`），防止正文代码块里意外出现 `### [mem_...]` 被误判为新条目。

---

## 三、SQLite 派生索引与增量同步（`index.py`）

索引文件位于 `pa/memory/_state/index.sqlite`（启用 `PRAGMA secure_delete = ON`），属于可随时通过 `store.rebuild_index()` 重建的派生数据，不是备份。

### 1. 分词策略（`tokens()`）
- **英文与数字**：正则 `[^\W_]+` 按词切分并折叠小写；
- **中文（CJK 统一表意文字）**：先切出连续汉字串，按高频单字结构虚词/代词切分后，长度 ≥ 2 时做 **2-gram 滑窗切分**并过滤 `_ZH_STOPWORDS` 停用词表（消除跨词虚词碎片），单字直接保留。这样无需外部分词库即可在 SQLite FTS5 中稳定支持中文词面检索。

### 2. 增量同步（`sync()`）
- `sources()` 覆盖 `people/*.md`、`self/*.md`、`knowledge/*.md`、`events/YYYY-MM.md` 和兼容的 `user.md`。每个文件计算内容哈希；画像、锚点和 `daily/` 不参与索引。
- 每次检索或写入前，`sync()` 比对 `files` 表中记录的哈希：
  - 仅重新解析哈希变化或新增的 `.md` 文件；
  - 自动清理已删除文件对应的条目与分块；
  - 长正文按段落（默认阈值 600 字符）切块存入 `chunks` 与 FTS5 虚表，并将分块内容哈希与模型空间 `(base_url, model, revision)` 绑定存入 `vectors` 表，避免未改动分块重复算向量。

---

## 四、混合检索、熔断、衰减与装箱（`store.py`）

`MemoryStore.retrieve(RetrieveOptions(...))` 的完整执行流水线：

1. **统一资格过滤（`eligibility()`）**：词面与向量两路强制共享同一 SQL `WHERE` 过滤条件（`namespace`、`status` 默认排除 `superseded`、`side` 默认 `"all"` 可选限定 `person`/`self`/`knowledge`、`occurred_at` 起止日期闭区间），杜绝过滤条件不一致导致已替代或跨期记忆泄漏。
2. **双路粗排与闸门**（推荐以本地 Embedding 语义检索为主路径，FTS5 负责精确专名补漏与无向量服务时的离线保底）：
   - **词面通道**：基于 FTS5 BM25 检索，结合 SQLite 文档频次计算平滑 IDF 加权覆盖率（库内缺失词按已出现词中位权重计入并封顶，长查询附加绝对匹配权重下限）并过滤低于 `min_score` 门槛的弱命中，最多保留 15 条。
   - **向量通道（推荐）**：通过 `EmbeddingRoute` 封装每个 `Embedder`，查询与缺失分块在**不持有 SQLite 写锁**的前提下并行/限时请求向量端点（`DeadlineRunner` 控制 `embedding_deadline`）。长 query（`> 120` 字符）按句/换行切段与全文同批嵌入并取 max cosine，过滤低于 `min_cosine`（默认 `0.58`）的命中，最多保留 15 条。
     - **熔断器**：某一路 Embedder 连续失败 3 次后，在该 `MemoryStore` 实例内冷却 5 分钟，自动切换备用路或回落纯 FTS5。
     - **向量计算**：存储为归一化 Float32 BLOB；大库延迟加载 `numpy` 做矩阵点积，无 `numpy` 或小库走纯标准库循环。
3. **加权 RRF 融合与可选重排**：
   - 向量正常可用时采用向量高权重 RRF（`k = 60`、`w_vec = 1.0`、`w_bm25 = 0.35`），未过 `min_cosine` 且无专名/高覆盖率支撑的 BM25 单路噪音直接拦截；无向量或熔断时自动回落纯 BM25；
   - 按 `max(opts.top_k, rerank_top_n)`（`rerank_top_n` 默认 `8`）截取粗排候选；若配置 `reranker`，限时调用（默认 `rerank_deadline = 0.8s`），用重排归一化分替代粗排分并再次过 `min_score` 闸门；超时或失败静默回落 RRF 排序。
4. **保守乘法时间衰减（`_recency()`）**：
   - 只在粗排/重排之后乘以时间衰减与状态系数（`superseded` 降权），RRF 仅负责排序融合；
   - `decay_policy == "none"`：系数恒为 `1.0`；
   - `normal` / `fast`：按距今天数平滑衰减，但保留下限权重，防止低相关的新流水账轻易压过高度相关的核心记忆；历史 `superseded` 条目在显式包含时额外降权。
5. **Token 预算装箱（`_estimated_tokens()`）**：
   - 启发式估算：`ASCII 字符 / 3 + 非 ASCII 字符 * 2`；
   - 按最终得分降序装入，遇到单条超预算时跳过继续尝试后续较短条目，直至达到 `top_k` 或 `max_tokens`。

---

## 五、直接改删、原子写入与双变更日志（`store.py`）

1. **直接写入与改删**：
   - `add(..., channel="agent")`：追加新条目并落盘索引；
   - `update(target_id, replacement_content, *, namespace=None, reason="", action="update", channel="agent")`：按 `target_id` 直接更新正文（`update`）或标记为已替代（`supersede`），无需先传快照哈希；
   - `delete(target_id, *, namespace=None, reason="", channel="agent")`：按 `target_id` 删除条目；
   - 所有变更先用 `_stage_file()` 校验新文本可完整解析并同步索引，再用 `_atomic_write()`（临时文件 `fsync` + 写前原字节复核 + `os.replace`）原子落盘。
2. **分源滚动变更日志（`pa/memory/_changelog/`）**：
   - 不再保存整份原文件备份，改为按操作来源分别记录到两份 Markdown 变更日志：
     - **`_changelog/agent.md`**：模型主动操作（MCP `memory_add` / `memory_update` / `memory_delete` 及直接调用）；
     - **`_changelog/auto.md`**：`channel="auto"` 操作。
   - 每份日志滚动保留最近 **50 条**变更（记录时间、动作、`entry_id`、命名空间、标题、可选原因及 `before`/`after` 正文），便于随时回溯与恢复。

---

## 六、盘点与快照

批量修改前先创建 `memory_snapshot`。`memory_list` 首次调用省略 `cursor`，后续使用返回的 `next_cursor`；需要完整内容时调用 `memory_get`。语料变更后不要沿用先前的分页游标，应从第一页重新开始。快照和变更日志可能含有正文，须像原始记忆一样保护。

DSH 中原会话收束与维护权限见[上下文规格](context.md)和[宿主基线](../platform/dsh.md)。
