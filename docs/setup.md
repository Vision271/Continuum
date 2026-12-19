# Continuum 部署与运维手册

本手册仅面向**工程部署（独立 Python、新建并挂载工作区、可选本地向量服务、解绑搬迁与排错）**。部署完成后：
- 首次创建/共创资产请看[资产初始化指南](init-assets.md)
- 日常对话、活动与定时调度请看[日常使用指南](usage.md)

当前主用宿主为 **DSH Desktop**（能力基线见 [docs/platform/dsh.md](platform/dsh.md)）。以下命令均使用 PowerShell 7（`pwsh`）；执行前将 `<PA_REPO>` 替换为本仓库路径，`<WORKSPACE>` 替换为仓库外的独立工作区路径（工作区须以单目录在宿主中打开）。

---

## 1. 基础环境准备

```powershell
$py = Join-Path $env:LOCALAPPDATA 'PA-Memory-Python\3.12.16\python.exe'
$repo = '<PA_REPO>'
$ws = '<WORKSPACE>'
$cli = Join-Path $repo 'cli.py'

# 首次安装依赖（声明于 pyproject.toml，含 mcp>=1.30,<2）
& $py -E -s -B -m pip install $repo
& $py -E -s -B $cli --help
```

- 运行与测试均直接使用独立 Python 3.12.16，并固定带 `-E -s -B`（忽略环境变量、禁用用户站点目录、禁写字节码）。不要使用 `.venv`。

---

## 2. 新建并挂载工作区

### 2.1 复制空工作区骨架并配置 `pa/profile.json`

按 [workspace-example/README.md](../workspace-example/README.md) 复制骨架到 `<WORKSPACE>`，将 `pa/profile.json.example` 改名为 `pa/profile.json`。推荐的最小可用配置：

```json
{
  "memory_enabled": true,
  "memory_namespace": "main",
  "recall_enabled": true,
  "handoff": {
    "auto": true,
    "rename": true
  },
  "timezone": "UTC"
}
```

配置说明（完整字段约束见 [profile.schema.json](../src/pa/core/schemas/profile.schema.json)）：
- `memory_enabled` / `memory_namespace`：开启长期记忆与 `namespace`（`^[a-z0-9][a-z0-9_-]{0,63}$`，避开 Windows 保留设备名）。
- `recall_enabled`：每步按需自动召回相关长期记忆与知识（上限 4 条 / 800 Token）。
- `handoff`（可选）：`auto`（默认 `true`，新会话开启时若无手动接力槽则触发原会话无感收束）、`rename`（默认 `true`，收束时顺带更新会话标题）。
- `recall`（可选）：`min_score`、`min_cosine`、`rerank_top_n`。
- `timezone`（可选）：IANA 时区名（用于 `<pa_time>` 与 cron 调度计算）。
- 资产文件默认位于约定路径（`pa/self.md`、`pa/situation/chat.md`、`pa/memory/<ns>/anchors.md`、`pa/memory/<ns>/profiles/<profile_id>.md`），无需在 `profile.json` 中重复配置。旧版 `style` / `agency` / `character` 字段仅作迁移兼容保留，新工作区无需填写。
- **纯离线词面模式**：省略 `embedding` 与 `rerank` 即可。

### 2.2 挂载到 DSH

```powershell
& $py -E -s -B $cli attach dsh $ws
```

成功后会在 `pa/runtime/host.json` 写入宿主归属标记，并将 `@local/pa-dsh-bundle` 链接进 DSH profile。随后重载 / 重启 DSH Desktop 并打开 `<WORKSPACE>`。

可用以下命令核查工作区健康状态：

```powershell
& $py -E -s -B $cli doctor $ws
```

---

## 3. 可选：本地向量检索（`llama-server`）

在 `llama-server` 与 `bge-small-zh-v1.5-f16.gguf` 所在目录启动纯离线回环服务：

```powershell
llama-server --model bge-small-zh-v1.5-f16.gguf --alias bge-small-zh-v1.5 --embedding --pooling cls --host 127.0.0.1 --port 18080 --n-gpu-layers 0 --threads 4 --threads-batch 4 --parallel 1 --ctx-size 512 --batch-size 512 --ubatch-size 512 --poll 0 --poll-batch 0 --offline --no-ui --cors-origins localhost --log-verbosity 2
```

在 `pa/profile.json` 中加入 `embedding`：

```json
{
  "embedding": {
    "base_url": "http://127.0.0.1:18080/v1",
    "model": "bge-small-zh-v1.5",
    "api_key_env": null
  }
}
```

- 向量服务不可用时会自动回落本地 FTS5 词面检索，不会阻塞对话。
- 配置远端向量服务或重排时，查询和相关文本可能会发送给服务商。不要在可提交的配置中写入密钥。

---

## 4. 解绑与搬迁

```powershell
# 解绑工作区（仅移除宿主归属标记，完整保留 pa/ 与 work/）
& $py -E -s -B $cli detach dsh $ws
```

- **搬迁工作区或移动仓库**：先用旧路径 `detach`，迁移目录后在新路径重新 `attach`。
- 个人工作区不要随框架提交。配置、提示词、画像、活动产物、记忆和日志可能含私人信息，应独立备份并限制访问。

---

## 5. 排错速查

| 现象 / 报错 | 排查项 |
| --- | --- |
| `attach` 拒绝执行 | 确认 `pa/profile.json` 合法、DSH profile 存在；若工作区曾挂载旧插件需清理残留或加 `--takeover`。 |
| `self.md` / `chat.md` 修改未生效 | 需新建会话重载；检查文件是否为 UTF-8 且不超过大小上限（`self.md` 受控写入 ≤ 2048 字节，`anchors.md` ≤ 4096 字节，静态资产硬上限 32 KiB）。 |
| 没有自动召回 | 确认 `memory_enabled` 与 `recall_enabled` 均为 `true`、命名空间有条目；寒暄与最近 8 条已注入记忆会自动跳过。 |
| 向量检索退化 | 检查 `127.0.0.1:18080` 向量服务状态与 `embedding` 配置；不可用时会自动回落本地 FTS5 词面检索。 |
| 自主唤醒未触发 | 确认 DSH Desktop 处于运行态且该工作区有活跃会话挂载；查看 `pa/runtime/worker.log` 中 `[dsh] wake ...` 记录。 |
| 工具改动未生效 | 重载或重启 DSH Desktop 使 `@local/pa-dsh-bundle` 重新加载。 |
