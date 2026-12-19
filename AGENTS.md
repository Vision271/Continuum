# Continuum 开发约定

这里是仓库开发约定，不是 `src/pa/harnesses/templates/rules/AGENTS.md`（工程运行协议模板 `<pa_interface kind="protocol">`）或工作区 `pa/interface/AGENTS.md`（个性化偏好 `<pa_interface kind="preferences">`）。

## 先看哪里

- 开工先读 `docs/requirements.md` §1「一个下午」和 `docs/plan.md` 首屏，再按需读现行设计 `docs/design.md`；文档索引见 `docs/README.md`。
- 优先级只改 `docs/plan.md`，设计结论原位更新 `docs/design.md`，已实现行为进 `docs/specs/`，面向人类与部署的说明进 `docs/setup.md` / `docs/init-assets.md` / `docs/usage.md`。工单收口后把仍有用的结论写回对应文档，删除已完成工单与过时排期。历史查 Git，不另建归档副本。
- 宿主当前能力基线见 `docs/platform/dsh.md`。
- 先读相关实现和测试，保留工作树中已有改动。设计讨论不等于授权开启日用任务、发消息、挂载插件或迁移真实资产。
- 领域逻辑留在 `src/pa/` 对应包；宿主调用和执行权限归 `harnesses/`。单测随领域组织，跨语言集成测试放 `tests/harnesses/` 或 `tests/`。
- 可调提示词资产（`self`、`situation/*`、`guidance/*`、`interface/AGENTS`）统一走 `pa.persona.assets.PROMPT_ASSETS` 白名单与热加载，不与工程协议混写。

## 测试和产物

| 位置 | 用途 | 生命周期 |
| --- | --- | --- |
| `tests/fixtures/` | 可提交、脱敏、只读的输入 | 不在测试中改写 |
| `tests/.work/<唯一运行目录>/` | 自动生成的 PA 工作区、模拟宿主 profile、测试库 | 每次独立创建，正常退出清理，仅处理本次创建的目录 |
| `tests/.artifacts/<运行标识>/` | 显式留存的诊断材料 | 不入库、不覆盖旧结果；不得混入日用数据 |
| `workspace-example/` | 可复制的空工作区示例 | 不是测试输出目录 |

不用仓库根、仓库 `tmp/`、系统临时目录或真实用户工作区承载测试工作区。系统库自身的临时文件和被测产品本身的运行时行为不在此限。测试默认不调用付费模型、不连接日用 profile，不用重装插件替代隔离验证。

仓库只收录通用工程协议、虚构示例和可复现测试。不要提交个人工作区、真实会话摘录、私有提示词、设备路径、凭证或运行日志。示例应从零编写，不用替换人名的方式复用私人经历。

## 验收

从仓库根执行 `docs/README.md` 中相关测试。报告测试范围、失败或未覆盖项；区分模拟传输、真实宿主、真实推理、实际部署。新增入口同步维护文档，项目规范不记录当日进度。
