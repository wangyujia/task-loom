# task-loom 设计文档

对应 `requirements.md`。目标：可实施的最小版本，先跑通"只改 worktree、不 push"的安全链路。架构按 v0.2 方向：自建确定性编排核心，Hermes 只做入口和回推；智能调用由编排进程在状态机之外发起、可替换、不落库。

- 版本：v0.2（讨论稿）
- 日期：2026-12-16
- 修订：2026-12-16（核实 grok CLI 参数并改写该节；worktree 移出主仓库；所有未核实项显式标注）；2026-12-17（增补落地缺口指引）；2026-12-17 v0.2（四层职责重划：编排核心自建，Hermes 只做入口和回推；智能调用由编排进程在状态机之外发起）
- 落地补充：阶段 0 验证清单、待决策项与状态机/契约草案见 `implementation-gaps.md`

## 1. 四层架构（v0.2）

```
① 入口/回推    Hermes：飞书收消息、推状态与审批请求；不持有任务真相
       ↓ 入站：原文 + 会话标识（不是 envelope）；编排进程调 ③ 拿提案，
               经 schema + 策略白名单校验后落库即 ready（与插入同一事务）；
               前置已有「不再完成」则直接 failed（dependency-failed）；
               出站：状态/审批请求
② 编排核心    自建，SQLite + 单进程：状态机、依赖、领取、重试、超时、
               审批挂起、并发上限；任务真相在此，不在 Hermes
       │   ③ 智能调用（②在状态机之外按需调用，可替换、无副作用、不落库）：
       │      原文→envelope 提案、可选路由建议、脚本覆盖不了的验收意见
       ↓ 派发 envelope（此时提案已落库；领取时再按并发上限取出派发）
④ 执行        adapter + CLI：grok / agy / codebuddy / Hermes（worker 之一），
               只改 worktree，只返回 result，不写 SQLite
```

三次不同的调用，不可混同：

- **入站智能调用**：编排进程收到原文后调用智能层拿提案；文本进、结构化结果出，不得放开工具，不允许在 worktree 执行。
- **Hermes 平时的带工具对话**：与本项目编排无关，不复用其上下文或权限。
- **Hermes 作为 worker 被 adapter 调起**：这是第④层的一次普通执行，允许在 worktree 里执行。

第②层是自建的**确定性状态机**，不是 agent；智能调用只是提案来源。即使不放开工具，提案仍可能写出 `push: allowed` 或名单外 worker；落库前由编排进程改回：危险动作保持需审批，worker 必须在 grok / agy / codebuddy / hermes 之内，超时有上下限。领取、租约、依赖、重试、超时等状态转移不调用模型。

- 第④层是被调度的执行器；adapter 形状不变：`dispatch(envelope) -> result`。**adapter 只返回 `result`、不持有数据库，只有编排核心写 SQLite**。调用方是第②层的常驻调度进程，不是 Hermes skill。
- 调度层只认 task envelope，不感知各 CLI 的参数差异。
- 原「第②层只有 Hermes 具备所需能力」的断言**已撤回**：Hermes 只做入口和回推，编排核心不再依赖 `hermes kanban` 的并发语义；智能调用由编排进程在状态机之外发起、可替换、不落库。

## 2. 本机调用链（Windows 路线）

用户已选 CLI 装 Windows、仓库放 `C:\code`，与最初建议的 WSL 方案不同。调用链变为：

```
飞书 → Hermes(WSL，网关) → 编排核心(WSL) → adapter(WSL) → cmd.exe/PowerShell → Windows CLI → C:\code\repo（worktree）
```

**SQLite 库位置**：编排核心的库文件放 **WSL 本机文件系统**（如 `~/.task-loom/tasks.db`），不放 `/mnt/c`。`/mnt/c` 上的文件锁语义和延迟会把「一条 SQL 保证原子领取」重新变成未验证假设。只有 worktree 留在 `C:\code`。

### 三个代价与对策

| 代价 | 对策 |
|---|---|
| 路径双形态：envelope 存 Windows 路径，WSL 侧要 `/mnt/c/...`，CLI 只认反斜杠 | envelope 统一存 Windows 路径，转换逻辑全部收在 adapter 内，编排核心不感知 |
| git 属主与 filemode：WSL 挂载 `/mnt/c` 的仓库会误判权限变更 | 仓库设 `core.filemode=false`；`.gitattributes` 统一换行符，避免 worktree 间 diff 出现 CRLF 噪音 |
| node 只在 Windows PATH：codebuddy CLI 是 Node 脚本，WSL 下直接调不到 | adapter 用 `cmd.exe` 包一层；或后续把 CLI 改到 WSL（envelope 与编排核心层无需改动） |

示意（仅说明形态，尚未实现）：

```bash
WIN_REPO='C:\code\repo'
WSL_REPO='/mnt/c/code/repo'
WIN_WT='C:\code\.worktrees\repo\task-001'      # worktree 放主仓库外
WSL_WT='/mnt/c/code/.worktrees/repo/task-001'
DB='~/.task-loom/tasks.db'                     # 编排核心库放 WSL 本机，不放 /mnt/c
git -C "$WSL_REPO" worktree add -b "task/$ID" "$WSL_WT" "$BASE_REF"
cmd.exe /c "cd /d $WIN_WT && grok -p --output-format json --no-auto-update ..."
# adapter 只返回 result（diff / 产物 / 退出码），由编排核心写任务表，adapter 不写 SQLite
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
- envelope 由智能层产出提案、编排进程校验后写入任务表，落库即 `ready`（与插入同一事务，无 `created` 中间态）；编排核心全权持有其状态
- 落库例外：`depends_on` 里已有「不再完成」的前置（判定见第 6 节）时，插入事务直接写成 `failed`（`dependency-failed`），否则仍落库即 `ready`。`depends_on` 成环，或指向不存在的任务 id，都直接拒绝插入——前者会让依赖永远无法完成，后者会让领取谓词永远为假、又没有前置可以触发级联。

## 5. adapter 规范

统一接口（形态不变）：

```
dispatch(envelope) -> result
```

固定三步：

1. **建 worktree**：从 `repo@base_ref` 建独立工作树，分支命名 `task/<id>`，目录放主仓库外的 `C:\code\.worktrees\<repo>\<id>`
2. **拼 prompt**：自包含，至少包含 `goal`、`acceptance`、AGENTS.md 关键约定、上次产物路径。不依赖跨会话上下文
3. **运行 CLI 并回写**：把 diff、产物文件、退出码作为 `result` 返回，**由编排核心写入任务表**；adapter 不持有数据库、不写 SQLite、不自行等待审批、不自行判定验收。执行超时由编排核心强制终止

每个 worker 一个脚本：`adapters/grok.sh`、`adapters/agy.sh`、`adapters/codebuddy.sh`、`adapters/hermes.sh`。调用方是编排核心的常驻调度进程，不是 Hermes skill。

## 6. 并发与隔离

- git worktree 是硬约束，不是优化项：同一仓库两个工具并发必然互相干扰
- 每个任务独占一个 worktree 和一个分支；worktree 统一放主仓库外的 `C:\code\.worktrees\<repo>\<id>`，不放在 `repo/.worktrees/`
- **进程锁**：编排进程用 WSL 本机文件系统上的 `flock`（与库文件一样不放 `/mnt/c`），第二个进程拿不到锁就退出，不参与领取。
- **领取与派发由单一持锁的调度进程完成**，不是多 worker 抢任务。SQLite 单写者模型刚好够用；领取用单条事务 `UPDATE ... WHERE status='ready' AND <依赖全部完成> AND <持租约占用数 < max_concurrent> ... RETURNING`，依赖谓词与并发上限都在**同一条事务**里判定，不在"先查后取"之间留出窗口。展开：
  - 依赖谓词：`depends_on` 列出的前置任务全部为 `completed` 才可取出（V5）；未完成的前置会阻塞派发，不靠定时重试绕过。
  - 「不再完成」的判定：称一个任务不再完成，当且仅当它是 `cancelled`；或 `failed` / `timeout` 且 `retry_policy` 不允许回到 `ready`。`retry_policy` 留空即无余量，一旦进 `failed` / `timeout` 不再回 `ready`；租约收回次数超限进的 `failed` 属不可重试。
  - 同事务级联：前置刚被写成「不再完成」的那次写入里，沿 `depends_on` 反向闭包，把所有状态为 `ready` 的直接/间接依赖任务改为 `failed`，错误类型记 `dependency-failed`（永不重试）；前置自身状态不动。多个前置时，有一个「不再完成」即级联，不必等其他前置。已级联的任务不自动复活——前置后来被人工改回 `ready` 并完成，依赖任务仍保持 `failed`。级联只改 `ready` 的任务：前置尚未 `completed` 时，依赖任务只应处于 `ready` 或已被级联为 `failed`，不会进入 `claimed` / `running`（不变式）。
  - 并发上限：已持有有效租约的 `claimed` / `running` 数小于配置值 `max_concurrent`（默认 `3`；「同时运行 2～3 个工具」是 NFR-3 的运行建议，不是配置默认值）。`max_concurrent` 作为配置参数，不把字面量写进 `WHERE`；`awaiting-approval` 不占这个名额。
- **租约（lease）只加在 `claimed` / `running`**：领取时写 `leased_until`。编排进程崩溃后，由**重新启动的调度进程**扫描并把到期任务收回 `ready`——崩溃的进程自己不会回收；收回次数要有上限，超限进 `failed`，避免必崩任务永远 `running → ready`。`awaiting-approval` 不带租约，不因到期被重新派发。
- **执行超时与租约回收是两条独立路径**：CLI 运行超过 `timeout_minutes` 写 `timeout`；先看 `retry_policy`——有余量则同事务回 `ready`、次数减一、不级联，也不把这次尝试留在 `timeout`；留空或余量已尽则保持 `timeout`（属「不再完成」，同事务级联依赖，前置保持 `timeout` 不改成 `failed`）。不要把超时与租约回收合并成一个状态，也不要把余量已尽的超时写成 `failed`——那是执行失败的终态。
- SQLite 库文件放 WSL 本机文件系统，不放 `/mnt/c`（见第 2 节）
- 任务完成后 worktree 是保留供复审还是清理，待定（开放问题 4）

## 7. 权限与审批

| 动作 | 默认 |
|---|---|
| 改 worktree 内文件 | 允许 |
| commit 到任务分支 | 允许 |
| push | 需飞书审批 |
| 删文件 | 需飞书审批 |
| 装依赖 | 需飞书审批 |

审批不变式（已定）：用户回复须**对上任务 id 与具体动作**（push / 删文件 / 装依赖）才放行；不匹配的回复不得放行任何危险动作。往返契约测试见 `implementation-gaps.md` V7。

具体等待机制（状态机挂起或拆成两段任务）仍是 D2 的建议，开放问题 3 继续开放；它决定的是阶段 2 的自动闭环，不挡阶段 0。出站请求必须带：任务 id、具体动作、可辨认的改动摘要；状态变化经出站契约由 Hermes 推回飞书。

验收判断依据 acceptance 列表，不以 CLI 退出码 0 为准；能脚本化的检查由编排核心在状态机内判定，脚本覆盖不了的自然语言评审才进智能调用（见 `implementation-gaps.md` D1）。

## 8. 分阶段实施计划

| 阶段 | 内容 |
|---|---|
| 阶段 0 | 只做 V1、V2、V3、V6（CLI 安装冒烟与跨 WSL/Windows 路径验证） |
| 阶段 1 | 写编排核心（含租约回收、执行超时、依赖、重试入口、进程锁）和 grok adapter；用本地夹具提交原文，跑通落库和安全链路，然后做 V4、V5 |
| 阶段 2 | 夹具换成飞书入站/出站，接入审批与验收，然后做 V7；补齐其余 adapter |
| 阶段 3 | 预算、worktree 生命周期、产物复审 |

说明：V4/V5 依赖编排核心存在，V7 依赖飞书链路接通，三者都不是"写代码前的门槛"。重试入口和执行超时已在阶段 1 落地，阶段 3 不再重复列它们。

## 9. 待对齐问题

1. task envelope 的 `parent` 字段是否用于子任务拆分与回溯
2. 验收标准如何写成机器可判断（不能只看退出码）
3. "push 前回飞书等确认"的交互与挂起机制
4. worktree 完成后保留还是清理
5. 阶段 0 的 CLI 安装与登录验证清单

阶段 0 只验证 CLI 和路径，不依赖 D1/D2；D1、D2 挡住的是阶段 2 的自动闭环。当前状态：**仅完成需求、设计与落地清单文档，未安装任何 CLI，未编写任何 adapter，未编写编排核心**。
