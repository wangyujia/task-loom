# task-loom 需求文档

跨 AI 工具协调与编排系统。以 Hermes 为控制面，把 Cursor/Grok Build、Antigravity（反重力）、WorkBuddy/CodeBuddy 作为可插拔 worker 接入，统一任务入口、状态与产物。

- 版本：v0.1（讨论稿）
- 日期：2026-12-16
- 修订：2026-12-16（核实 grok CLI 命令与参数；修正 worktree 位置约定）
- 状态：需求已成型，实施细节待对齐

## 1. 背景与问题

现在同时使用四个 AI 工具，它们彼此独立：

| 工具 | 定位 | 当前形态 |
|---|---|---|
| Hermes (WSL) | 常驻自进化助手，多平台网关 | v0.21.6，CLI 可用，自带 kanban |
| Cursor / Grok Build | IDE 编码 agent | 仅 GUI，CLI 未安装 |
| Antigravity（反重力） | Google agentic IDE | 仅 GUI，CLI 未安装 |
| WorkBuddy / CodeBuddy | 本地助手与编码 agent | 仅 GUI，CLI 未安装 |

痛点：

- 每个工具一套登录态、一套额度、一个独立会话，人工切换成本高
- 任务状态只存在于各自会话里，对话中断即丢失，无法查询、重试、交接
- 多工具并发改同一仓库会互相覆盖，缺少隔离机制
- 危险动作（push、删文件、装依赖）缺少统一审批闸门
- 产物格式不统一，无法汇总结论

## 2. 核心结论（已达成）

**不另外写一个"AI 总调度器"。** 让 Hermes 充当控制面，另外三个工具当作 worker 接入：

- 统一任务清单：用 Hermes 自带的 `hermes kanban`，不自建队列
- 调用方式：每个工具一个轻量 adapter 脚本，调用其官方 headless CLI
- 代码隔离：用 git worktree，每个任务一个独立工作树；worktree 建在主仓库外，避免污染主仓库状态
- MCP / ACP 不用于编排（理由见「显式非目标」）

## 3. 本机事实（2026-12-16 实测）

| 项 | 实测结果 |
|---|---|
| Hermes | `/root/.local/bin/hermes`，v0.21.6+288.g5f045f8，Python 3.14.7 |
| `hermes kanban` | 子命令齐全：init/boards/create/swarm/list/show/assign/claim/dispatch/daemon/notify-subscribe/decompose 等 |
| WSL PATH 中的 CLI | `cursor-agent`、`agent`、`agy`、`codebuddy`、`node` 均不存在 |
| Windows PATH 中的 CLI | 上述 CLI 均不存在；`node` 存在（WorkBuddy 内置：`...\.workbuddy\binaries\node\versions\22.23.4-6\node.exe`） |
| GUI 安装 | `C:\Program Files\cursor\Cursor.exe`、`...\Programs\antigravity\Antigravity.exe`、`C:\Program Files\WorkBuddy` 均存在 |

结论：当前四个工具中只有 Hermes 可被程序调用，其余三个必须先装 CLI 才能纳入编排。

### 三处需要修正的说法

1. **"Windows 上没有 node" 不准确**：Windows 侧 PATH 里有 node，只是 WSL 侧没有。
2. **AGY 输出格式待确认**：未找到官方明确支持 `--output-format json` 的证据，adapter 内应自行做 JSON 封装，不可假设结构化输出。
3. **MCP / ACP 的定位**：它们可做调用接口或工具共享，但不承担任务队列、状态、依赖与原子领取，即不做编排。此前把 ACP 当作"适配层关键桥梁"是表述偏差，已修正。

## 4. 已决策事项

| 决策点 | 结论 |
|---|---|
| 使用范围 | 个人本机，非团队/多机共享，kanban 足够，不上独立调度服务 |
| CLI 与仓库位置 | CLI 装 Windows，仓库放 `C:\code`（用户选择，与最初建议的 WSL 方案不同） |
| 默认权限 | 允许外部工具自动改 worktree；push、删文件、装依赖一律审批 |
| 首个 adapter | 先讨论方案，暂不实施；实施时优先 grok（已有 Pro+ 订阅） |

## 5. 功能需求

### FR-1 统一入口
在飞书 DM 里用一句话提需求，Hermes 接收并转成任务。飞书是已验证可用的入口，不另建 Web UI。

### FR-2 持久化任务清单
用 `hermes kanban` 保存任务：repo、目标、验收标准、worker、约束、超时、状态、依赖、产物路径。要求：

- 状态存 SQLite，对话中断后仍可继续
- 支持原子领取，避免多 worker 抢同一任务
- 支持任务依赖、查询、重试
- 支持 notify-subscribe 把状态变化回推飞书

### FR-3 Worker 路由与 adapter
Hermes 按任务类型、额度和并发上限选 worker，adapter 调用对应 CLI：

| Worker | 适用场景 | CLI |
|---|---|---|
| grok (Grok Build) | 大仓库重构、需 IDE 语义的改动、代码评审 | `grok -p --output-format json --no-auto-update`（详见设计文档；`--no-auto-update` 脚本场景必加） |
| agy (反重力) | 多 agent 并行探索、Gemini/Claude 大上下文、前端浏览器验证 | `agy -p`（输出格式以 `--help` 为准） |
| codebuddy | 中文与腾讯生态、Windows 侧文件、第二模型交叉审查 | `codebuddy -p -y` |
| Hermes 自身 | 飞书、邮件、定时、调研等跨系统任务 | profile / `hermes chat -q` |

adapter 只做三件事：

1. 建 git worktree
2. 拼自包含 prompt（任务 + AGENTS.md + 上次产物路径）
3. 运行 CLI，把 diff、产物和退出码写回 kanban

### FR-4 任务信封（task envelope）
统一字段：`id / goal / repo+base_ref / worker / model / constraints（禁 push、超时、预算）/ acceptance / artifacts / parent`。各工具差异封装在 adapter 内部，调度层只认这个信封。

### FR-5 审批与验收
- 改代码类任务默认只把改动留在 worktree 或分支，不 push
- 危险动作（push、删文件、装依赖）先发飞书，用户确认后执行
- 任务完成以验收标准为准，不以 CLI 返回 0 为准

## 6. 非功能需求

### NFR-1 合规边界（反重力）

允许：ACP 包装第三方界面、作为子 agent 被调用、无头 CLI、MCP/skills/hooks。
禁止：抽取 OAuth token 到第三方软件、改运行时当裸模型代理、拼车/转售订阅。
违反仅停反重力权限，不牵连 Google 主账号，但申诉可能耗时较长。

### NFR-2 并发隔离
同一仓库禁止两个工具同时运行，必须用 git worktree（或独立 clone）隔离。

### NFR-3 资源与额度
同时运行 2–3 个工具为宜，再多排队。WSL 访问 `/mnt/c` 慢且 git 属主易出问题，但仓库位置已定在 `C:\code`，需通过 `core.filemode=false` 与 `.gitattributes` 规避（见设计文档）。

### NFR-4 不做的事
IDE 里实时交互、桌面视觉类操作无法全自动化，不纳入调度，保留人工在 GUI 处理。

## 7. 显式非目标

- **不自建调度器**：Hermes kanban 已覆盖编排所需能力
- **不用 MCP 做编排**：MCP 是 agent 到工具/数据源的垂直层，可让四家共享工具，但不记录任务队列与状态
- **不用 ACP 做编排**：ACP 是编辑器与 agent 之间的协议（Hermes 有 ACP server，可在 IDE 里用），不是 agent 之间的队列协议
- **不用 n8n / Dify 做编排**：能定时调 CLI，但工作区隔离、审批、状态仍需自建，不如直接用 kanban
- **不追求跨工具续会话**：三家 session/resume 语义不同，任务设计为一次性、自包含 prompt + 文件产物；需迭代时新建任务并带上旧产物

## 8. 开放问题（待讨论）

1. task envelope 的 `parent` 字段是否用于子任务拆分与回溯
2. 验收标准如何写成机器可判断（不能只看退出码）
3. "push 前回飞书等确认"的交互如何实现，等待态如何挂起
4. worktree 生命周期：完成即清理，还是保留供复审
5. 首个 adapter 落地时，CLI 安装与登录态验证的具体命令清单
