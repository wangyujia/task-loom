# task-loom 设计文档

对应 `requirements.md`。目标：可实施的最小版本，先跑通"只改 worktree、不 push"的安全链路。

- 版本：v0.1（讨论稿）
- 日期：2026-12-16
- 修订：2026-12-16（核实 grok CLI 参数并改写该节；worktree 移出主仓库；所有未核实项显式标注）

## 1. 四层架构

```
① 入口层        飞书 DM / 浏览器 / CLI / 定时
       ↓
② 编排中枢      Hermes（kanban + cron + 子 Agent 委派 + gateway 回推）
       ↓
③ 适配层        adapter 脚本 + 官方 headless CLI（ACP/MCP 可选，不用于编排）
       ↓
④ 执行引擎      grok / agy / codebuddy / Hermes profile
```

- 第②层只有 Hermes 具备所需能力：多平台网关、cron、具名 Agent、子 Agent 委派、6 种终端后端
- 第④层是被调度的执行器，不持有任务状态
- 调度层只认 task envelope，不感知各 CLI 的参数差异

## 2. 本机调用链（Windows 路线）

用户已选 CLI 装 Windows、仓库放 `C:\code`，与最初建议的 WSL 方案不同。调用链变为：

```
飞书 → Hermes(WSL) → adapter(WSL) → cmd.exe/PowerShell → Windows CLI → C:\code\repo
```

### 三个代价与对策

| 代价 | 对策 |
|---|---|
| 路径双形态：envelope 存 Windows 路径，WSL 侧要 `/mnt/c/...`，CLI 只认反斜杠 | envelope 统一存 Windows 路径，转换逻辑全部收在 adapter 内，调度层不感知 |
| git 属主与 filemode：WSL 挂载 `/mnt/c` 的仓库会误判权限变更 | 仓库设 `core.filemode=false`；`.gitattributes` 统一换行符，避免 worktree 间 diff 出现 CRLF 噪音 |
| node 只在 Windows PATH：codebuddy CLI 是 Node 脚本，WSL 下直接调不到 | adapter 用 `cmd.exe` 包一层；或后续把 CLI 改到 WSL（envelope 与 kanban 层无需改动） |

示意（仅说明形态，尚未实现）：

```bash
WIN_REPO='C:\code\repo'
WSL_REPO='/mnt/c/code/repo'
WIN_WT='C:\code\.worktrees\repo\task-001'      # worktree 放主仓库外
WSL_WT='/mnt/c/code/.worktrees/repo/task-001'
git -C "$WSL_REPO" worktree add -b "task/$ID" "$WSL_WT" "$BASE_REF"
cmd.exe /c "cd /d $WIN_WT && grok -p --output-format json --no-auto-update ..."
# 收 diff、产物、退出码写回 kanban
```

worktree 必须建在主仓库之外：`repo/.worktrees/` 会让主仓库 `git status` 常驻未跟踪目录，且多任务并发时易互相看到半成品。统一放 `C:\code\.worktrees\<repo>\<task-id>`。

## 3. CLI 命令细节（已核实，注意出处）

### grok（Grok Build，原 Cursor）

Cursor 于 2026-11-30 更名 Grok Build，CLI 命令发生变化。以下按「已核实 / 待确认」分开标注（2026-12-16 核对官方文档与公告）。

**已核实：**

- 命令名：`grok`。判定新版用 `grok --version`，或 `agent --version` 看输出是否以 grok 开头
- `agent` 是官方保留的兼容入口——公告明确「调用 agent 的命令行与 API 自动化保持原样可用」，不是必须弃用的 legacy 命令
- 认证：`grok login`，或设 `XAI_KEY` 对应环境变量 `XAI_API_KEY`（headless 文档的两种前提）
- headless 最小形态：`grok -p "任务" --output-format json`
  - `-p` / `--single` 单条 prompt；`--output-format` 支持 `plain | json | streaming-json`（部分版本另有 `streaming-messages-json`）
  - 脚本/CI 加 `--no-auto-update` 跳过后台更新检查；也可在 `~/.grok/config.toml` 的 `[cli]` 下设 `auto_update = false`
  - `--cwd` 指定工作目录；`--max-turns` 限制 agent 轮次；`--sandbox` 限制文件/网络访问
  - `grok agent stdio` 是 ACP server（JSON-RPC over stdin/stdout），不是一次性命令，adapters 里别混用
- 权限：`--allow` / `--deny`（glob 规则，可重复）做细粒度约束。headless 无交互确认时，多个参考实现指出 `--always-approve` 才能稳定放行编辑与 shell，仅用 `--permission-mode acceptEdits` 可能返回 `stopReason: Cancelled` 且不落盘；本项目的审批闸门在设计层，adapter 内权限参数以实测为准
- 迁移命令：`cursor-agent update --channel grok`（旧 Cursor CLI → Grok）；旧 Grok CLI 走 `grok update --channel unified`。设置、MCP server、hooks、会话保留
- legacy 订阅：官方公告写明 Pro / Pro+ / Teams 旧套餐按原价与功能继续运行，转 X 订阅是**可选**且永久性的，不必为了用新 CLI 而迁移

**待确认（动手前用 `--help` 或一次 headless 冒烟测试验证）：**

- `--permission-mode dontAsk` 的确切行为（早期草稿用过此值，未在官方文档中找到明确定义，暂不作为审批方案依据）
- 安装脚本 URL：早期草稿写 `https://x.ai/cli/unified/install.sh`，未核实，以官方 CLI 安装文档为准
- 从 Grok 回退到 Cursor 渠道的具体命令（早期草稿的 `grok update --channel cursor` 无出处，已删除）

**订阅提醒：** 用户是 legacy Pro+，官方已确认套餐继续有效，装新 CLI 不会导致订阅失效。第一步仍要验证登录态（`grok --version` + 一条 `-p` 冒烟命令），记录「可用 / 不可用 + 证据」。

### agy（反重力）

- 官方无头 CLI：`agy -p`，另有 `agy acp`（ACP server）
- 12-01 条款更新后，作为子 agent/工具被调用、无头 CLI、ACP 包装、MCP 均明确允许
- 红线：不得抽 OAuth token、不得改运行时当裸模型代理、不得拼车转售
- 输出格式以 `agy --help` 为准，adapter 内自行做 JSON 封装

### codebuddy（WorkBuddy / CodeBuddy）

- 命令：`codebuddy` 或 `cbc`；`codebuddy -p "任务" -y` 为非交互最小形态
- `-y`（即 `--dangerously-skip-permissions`）为非交互必需，否则文件读写/命令/网络请求会被拦
- 官方补充：仅 `-y` 时 HIGH/CRITICAL 危险命令仍可能追问；完全免提示需 `CODEBUDDY_IS_SANDBOX=1`（高风险，仅进程环境）
- 支持 `--output-format json|stream-json`、`--allowedTools` / `--disallowedTools` 做细粒度约束

## 4. task envelope

```yaml
id: task-001
goal: "为模块 X 增加分页参数并补测试"
repo: "C:\\code\\repo"
base_ref: main
worker: grok            # grok | agy | codebuddy | hermes
model: auto
constraints:
  allow_worktree_edit: true
  push: forbidden       # forbidden | approval-required
  timeout_minutes: 20
  budget_usd: null
acceptance:
  - "新增 page/page_size 参数，默认 page=1"
  - "单测覆盖空结果与越界"
artifacts:
  diff: out/task-001.diff
  summary: out/task-001.md
  log: out/task-001.log
parent: null            # 待定：是否用于子任务拆分与回溯
```

约定：

- 调度层只读写 envelope，不解析各 CLI 输出格式
- adapter 负责把 envelope 翻译成对应 CLI 的参数与 prompt
- 产物统一落文件，作为迭代时新任务的输入

## 5. adapter 规范

统一接口（形态示意）：

```
dispatch(envelope) -> result
```

固定三步：

1. **建 worktree**：从 `repo@base_ref` 建独立工作树，分支命名 `task/<id>`，目录放主仓库外的 `C:\code\.worktrees\<repo>\<id>`
2. **拼 prompt**：自包含，至少包含 `goal`、`acceptance`、AGENTS.md 关键约定、上次产物路径。不依赖跨会话上下文
3. **运行 CLI 并回写**：把 diff、产物文件、退出码写回 kanban；超时强制终止

每个 worker 一个脚本：`adapters/grok.sh`、`adapters/agy.sh`、`adapters/codebuddy.sh`、`adapters/hermes.sh`。

## 6. 并发与隔离

- git worktree 是硬约束，不是优化项：同一仓库两个工具并发必然互相干扰
- 每个任务独占一个 worktree 和一个分支；worktree 统一放主仓库外的 `C:\code\.worktrees\<repo>\<id>`，不放在 `repo/.worktrees/`
- 并发上限 2–3，超出排队
- 任务完成后 worktree 是保留供复审还是清理，待定（开放问题 4）

## 7. 权限与审批

| 动作 | 默认 |
|---|---|
| 改 worktree 内文件 | 允许 |
| commit 到任务分支 | 允许 |
| push | 需飞书审批 |
| 删文件 | 需飞书审批 |
| 装依赖 | 需飞书审批 |

审批交互：Hermes 的 notify-subscribe 可把状态回推飞书；"等用户说可以"的挂起机制待设计（开放问题 3）。

验收判断依据 acceptance 列表，不以 CLI 退出码 0 为准。

## 8. 分阶段实施计划

### 阶段 0：验证（尚未开始）

- 装 `grok`、`agy`、`codebuddy` 的 Windows 版 CLI
- 各跑一条 headless 快速命令，记录登录态："可用 / 不可用 + 证据"
- 核对 `agy --help` 的真实输出格式参数

### 阶段 1：最小安全链路（尚未开始）

- 写 `ai-dispatch` skill（Hermes 侧）
- 写 1 个 adapter（优先 grok）
- 写 task envelope 模板
- 只做"改 worktree、不 push"的安全版本

### 阶段 2：多 worker 与审批（尚未开始）

- 补齐 agy / codebuddy adapter
- 接入 push 审批与验收判定
- 接入 notify-subscribe 回飞书

### 阶段 3：稳定性（尚未开始）

- 重试、超时、预算控制
- worktree 生命周期管理
- 产物汇总与复审流程

## 9. 待对齐问题

1. task envelope 的 `parent` 字段是否用于子任务拆分与回溯
2. 验收标准如何写成机器可判断（不能只看退出码）
3. "push 前回飞书等确认"的交互与挂起机制
4. worktree 完成后保留还是清理
5. 阶段 0 的 CLI 安装与登录验证清单

以上问题确认后再进入阶段 0。当前状态：**仅完成需求与设计文档，未安装任何 CLI，未编写任何 adapter**。
