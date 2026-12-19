# 空工作区示范

请先复制到仓库之外，再填写个人信息。不要在模板里运行或保存真实数据，也不要用模板覆盖已有工作区。

- `pa/self.md`、`pa/interface/AGENTS.md` 和 `pa/situation/*.md` 是空文件，不预设身份、关系或个人偏好。
- `pa/guidance/` 提供交接、近况、记忆整理、唤醒与续轮的通用示例。它们不创建定时任务。输出格式与工具限制由框架协议规定。
- 记忆、画像、锚点与运行状态不预填。配置示例使用 UTC，按需改为当地 IANA 时区。
- `cli.py init` 只建最小目录和配置；要包含以上示例，请使用下面的复制步骤。若只想离线检查，停在 `attach` 之前。

用 PowerShell 7 把骨架复制到新目录（先替换占位符，`<WORKSPACE>` 应尚未存在）：

```powershell
$repo = '<PA_REPO>'
$ws = '<WORKSPACE>'
$py = Join-Path $env:LOCALAPPDATA 'PA-Memory-Python\3.12.16\python.exe'
New-Item -ItemType Directory -Path $ws -ErrorAction Stop | Out-Null
Copy-Item -LiteralPath (Join-Path $repo 'workspace-example/pa') -Destination $ws -Recurse -ErrorAction Stop
Copy-Item -LiteralPath (Join-Path $repo 'workspace-example/work') -Destination $ws -Recurse -ErrorAction Stop
Rename-Item -LiteralPath (Join-Path $ws 'pa/profile.json.example') -NewName 'profile.json' -ErrorAction Stop
& $py -E -s -B (Join-Path $repo 'cli.py') attach dsh $ws
```

挂载成功后重载 DSH Desktop 并打开 `<WORKSPACE>`。完整步骤见：
- [部署与运维手册](../docs/setup.md)
- [资产初始化指南](../docs/init-assets.md)
- [日常使用指南](../docs/usage.md)
