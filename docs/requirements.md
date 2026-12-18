# task-loom 需求文档

跨 AI 工具协调与编排系统。自建确定性编排核心（SQLite + 单进程状态机），Hermes 只做飞书入口和状态/审批回推；把 Cursor/Grok Build、Antigravity（反重力）、WorkBuddy/CodeBuddy 作为可插拔 worker 接入，统一任务入口、状态与产物。

- 版本：v0.2（讨论稿）
- 日期：2026-12-16
- 修订：2026-12-16（核实 grok CLI 命令与参数；修正 worktree 位置约定）；2026-12-17（增补落地缺口指引）；2026-12-17 v0.2（方向调整：编排核心由 `hermes kanban` 改为自建确定性状态机，Hermes 只做入口和回推；智能调用由编排进程在状态机之外发起）
- 状态：需求已成型，实施细节待对齐
- 落地补充：验证清单、待决策项与细化草案见 `implementation-gaps.md`（三份文档已同步至 v0.2 方向调整）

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

**不另外写一个"AI 总调度器"。** 这条仍然成立，并与本轮方向调整区分开：自建的是**确定性状态机编排核心**，不是另一个会自由决策的总 agent。v0.2 的四层职责：

| 层 | 谁来做 | 职责 |
|---|---|---|
| 入口/回推 | Hermes | 飞书收消息、推状态与审批请求；不持有任务真相 |
| 编排核心 | 自建，SQLite + 单进程 | 状态机、依赖、领取、重试、超时、审批挂起、并发上限 |
| 智能调用 | 可替换 | 原文→envelope 提案；可选的路由建议；脚本覆盖不了的验收意见；无副作用、不落库 |
| 执行 | adapter + CLI | grok / agy / codebuddy / Hermes，只改 worktree |

要点：

- 编排核心自建：单一调度进程负责领取与派发，SQLite 存状态且库文件放 WSL 本机文件系统（不放 `/mnt/c`）；靠租约回收崩溃时卡在 `claimed` / `running` 的任务（由重启后的调度进程收回 `ready`，收回次数超限进 `failed`）。不再依赖 `hermes kanban` 的并发语义。
- 这是 v0.2 的**主动方向调整**，不是"kanban 已被证伪"——kanban 的并发语义始终未实测，且已不在方案内，换方案属决策变更。
- 调用点唯一：Hermes 入站只透传「原文 + 会话标识」（不是 envelope）；编排进程在状态机之外调用智能层拿提案，经 schema 与策略白名单校验后才落库。领取、租约、依赖、重试、超时等状态转移不调用模型。
- 智能层输出只是提案，即使不放开工具也可能写出 `push: allowed` 或名单外 worker；落库前由编排进程改回：危险动作保持需审批，worker 必须在 grok / agy / codebuddy / hermes 之内，超时有上下限。
- 这次调用与 Hermes 平时带工具的对话、以及 Hermes 作为 worker 被 adapter 调起，是三次不同的调用；只有最后一次允许在 worktree 里执行。
- 调用方式：每个工具一个轻量 adapter 脚本，调用其官方 headless CLI；adapter 无状态，只返回 `result`。
- 代码隔离：用 git worktree，每个任务一个独立工作树；worktree 建在主仓库外（仍放 `C:\code`），避免污染主仓库状态。
- MCP / ACP 不用于编排（理由见「显式非目标」）。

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
| 使用范围 | 个人本机，非团队/多机共享；编排核心自建（SQLite + 单进程），不上多机调度服务 |
| 编排核心 | 自建确定性状态机（SQLite + 单进程 + 租约），任务真相在自建任务表，不用 `hermes kanban` |
| CLI 与仓库位置 | CLI 装 Windows，仓库放 `C:\code`（用户选择，与最初建议的 WSL 方案不同） |
| 默认权限 | 允许外部工具自动改 worktree；push、删文件、装依赖一律审批 |
| 首个 adapter | 先讨论方案，暂不实施；实施时优先 grok（已有 Pro+ 订阅） |

## 5. 功能需求

### FR-1 统一入口

在飞书 DM 里用一句话提需求。Hermes 只做网关：入站透传「原文 + 会话标识」，出站把状态与审批请求推回飞书，不生成 envelope、不持有任务真相。编排进程收到原文后在状态机之外调用无副作用的智能层，拿到 envelope 提案，经 schema 与策略白名单校验后落库即为 `ready`（与插入同一事务，无独立的 `created` 持久状态）；`depends_on` 里已有「不再完成」的前置时，插入事务直接写 `failed`（`dependency-failed`）。飞书是已验证可用的入口，不另建 Web UI。Hermes 与编排核心之间须有一条明确契约（见设计文档）。

### FR-2 持久化任务清单

编排核心用自建 SQLite 任务表保存任务（envelope 全字段 + 状态 + 租约）：repo、目标、验收标准、worker、约束、超时、状态、依赖、产物路径。库文件放 WSL 本机文件系统，不放 `/mnt/c`。要求：

- 状态存 SQLite，进程重启后仍可继续；崩溃时靠租约把卡在 `claimed` / `running` 的任务收回 `ready`（由重启后的调度进程执行，收回次数超限进 `failed`）
- 单一调度进程原子领取并派发，不是多 worker 抢任务
- 支持任务依赖、查询、重试、超时强制终止；前置不再完成时，依赖任务在同一事务内进入 `failed`（`dependency-failed`），而不是停在 `ready` 空等
- 通过明确的出站契约把状态与审批请求交给 Hermes 推回飞书

### FR-3 Worker 路由与 adapter

worker 在提案校验落库时写入任务字段（智能层可给路由建议，由编排核心按任务类型、额度最终确定），不是独立状态；领取时按并发上限派发。adapter 调用对应 CLI：

| Worker | 适用场景 | CLI |
|---|---|---|
| grok (Grok Build) | 大仓库重构、需 IDE 语义的改动、代码评审 | `grok -p --output-format json --no-auto-update`（详见设计文档；`--no-auto-update` 脚本场景必加） |
| agy (反重力) | 多 agent 并行探索、Gemini/Claude 大上下文、前端浏览器验证 | `agy -p`（输出格式以 `--help` 为准） |
| codebuddy | 中文与腾讯生态、Windows 侧文件、第二模型交叉审查 | `codebuddy -p -y` |
| Hermes 自身 | 飞书/邮件/定时/调研等跨系统任务（作为 worker 之一，不是控制面） | profile / `hermes chat -q` |

adapter 只做三件事：

1. 建 git worktree
2. 拼自包含 prompt（任务 + AGENTS.md + 上次产物路径）
3. 运行 CLI，把 diff、产物和退出码作为 `result` 返回（adapter 不持有数据库、不写 SQLite）；由编排核心写回任务表。调用方是常驻调度进程，不是 Hermes skill

### FR-4 任务信封（task envelope）

统一字段：`id / goal / repo+base_ref / worker / model / constraints（禁 push、超时、预算）/ acceptance / artifacts / parent`。各工具差异封装在 adapter 内部，调度层只认这个信封。

### FR-5 审批与验收

- 改代码类任务默认只把改动留在 worktree 或分支，不 push
- 危险动作（push、删文件、装依赖）先发飞书，用户确认后执行；不变式是回复须对上任务 id 与具体动作才放行，不匹配不放行。挂起还是拆段见 D2 建议
- 任务完成以验收标准为准，不以 CLI 返回 0 为准；能脚本化的检查留在状态机判定，自然语言评审才进智能层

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

- **不写"会自由决策的 AI 总调度器"**：自建的是确定性状态机编排核心（见第 2 节），不是另一个 agent；此条与第 2 节同源，保留。
- **不用 MCP 做编排**：MCP 是 agent 到工具/数据源的垂直层，可让四家共享工具，但不记录任务队列与状态。
- **不用 ACP 做编排**：ACP 是编辑器与 agent 之间的协议（Hermes 有 ACP server，可在 IDE 里用），不是 agent 之间的队列协议。
- **不用 n8n / Dify 做编排**：能定时调 CLI，但工作区隔离、审批、状态仍需自建，不如自建编排核心。
- **不追求跨工具续会话**：三家 session/resume 语义不同，任务设计为一次性、自包含 prompt + 文件产物；需迭代时新建任务并带上旧产物。

## 8. 开放问题（待讨论）

1. task envelope 的 `parent` 字段是否用于子任务拆分与回溯
2. 验收标准如何写成机器可判断（不能只看退出码）
3. "push 前回飞书等确认"的交互如何实现，等待态如何挂起
4. worktree 生命周期：完成即清理，还是保留供复审
5. 首个 adapter 落地时，CLI 安装与登录态验证的具体命令清单
