# tloom 设计文档

对应 `requirements.md`。目标：可实施的最小版本，先跑通"只改 worktree、不 push"的安全链路。架构按 v0.3：自建确定性编排核心；本机 WebView 客户端左侧列出草稿、运行和单步任务，右侧看该项内容，模板单独入口，语言等放进系统设置；飞书与客户端都可通知和确认；智能调用由编排进程在状态机之外发起、可替换、不落库。

- 版本：v0.3（讨论稿）
- 日期：2026-12-16
- 修订：2026-12-16（核实 grok CLI 参数并改写该节；worktree 移出主仓库；所有未核实项显式标注）；2026-12-17（增补落地缺口指引）；2026-12-17 v0.2（四层职责重划：编排核心自建，Hermes 只做入口和回推；智能调用由编排进程在状态机之外发起）；2026-12-21 v0.3（本机 WebView 客户端与流程模板；飞书和客户端都可通知与确认；允许修改尚未开始的步骤）；2026-12-27（任务上下文按尝试保存；运行上下文包、prompt 自动注入与 CLI 只读查询）
- 2026-12-21 补充决策：独立收发消息、三级流程模型、草稿与编辑互斥、工作树选择和双端确认。
- 2026-12-25 补充决策：任务上下文按尝试保存；SQLite 记索引和路径，文件记 prompt、日志、摘要和 diff；可从指定步骤 fork。
- 2026-12-25 补充决策：客户端改为左侧任务列表、右侧任务对话；对话含模板自动触发的消息和用户干预消息；自动消息由编排核心按模板固定字段写出并转发给下一步 Agent。
- 2026-12-25 补充决策：左侧一项是草稿、运行或单步任务；待确认时步骤停住并接收用户消息，自由文本不自动放行；`events` 与 `messages` 同时保留。
- 2026-12-25 补充决策：草稿右侧显示可编辑副本；运行中的用户消息作用在当前步骤。
- 2026-12-27 补充决策：D1 验收判定分层（`checks` 由核心执行并判定、无脚本走人工验收、LLM 评审只出意见）；D2 阶段 2 的确认闭环为执行前、执行后与拆段，执行中确认默认关闭，仅对实测通过拦截与幂等续跑的 CLI 开启。
- 落地补充：分阶段验证清单、决策项与状态机/契约草案见 `implementation-gaps.md`

## 1. 四层架构（v0.3）

```
① 入口/回推    本机 WebView 客户端 + 飞书连接器（直连或经 Hermes 转发）
       ↓ 客户端：左侧选任务，右侧看对话并发送干预消息；模板单独入口，设置在系统设置；改未开始步骤、确认
               飞书：原文 + 会话标识（不是 envelope）；编排进程调 ③ 拿提案，
               经 schema + 策略白名单校验后落库即 ready（与插入同一事务）；
               前置已有「不再完成」则直接 failed（dependency-failed）；
               出站：状态/确认请求，飞书与客户端都可收到并确认
② 编排核心    自建，SQLite + 单进程：状态机、依赖、领取、重试、超时、
               确认挂起、并发上限；任务真相在此；只有它写任务库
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
- 原「第②层只有 Hermes 具备所需能力」的断言**已撤回**：编排核心不再依赖 `hermes kanban` 的并发语义；智能调用由编排进程在状态机之外发起、可替换、不落库。
- 客户端是 Windows WebView 封装的 HTML 页面，经受限的本机接口直连 WSL 编排核心，不打开 SQLite，也不依赖 Hermes。客户端关闭时核心继续调度。

## 1a. 流程模板与运行

由编排核心分别持久化三个对象：

- `WorkflowTemplate`：`template_id`、版本、名称、默认 `worktree_mode` 和有序步骤定义。每步有稳定标识、名称、指令、Agent、输入输出、验收要求和确认点。
- `WorkflowRun`：`run_id`、名称、来源模板及版本、步骤配置副本、目标、仓库、工作树策略、`revision`、整体状态和创建/开始/结束时间。它是聚合对象，不参加领取。
- `StepTask`：开始后生成的可调度任务。`parent = run_id`，`depends_on` 表示执行依赖。步骤另存 `revision`、`first_claimed_at`、执行状态、租约、尝试记录和产物引用。独立单步任务可无 `parent`。

### 草稿、启动与进度

1. 选模板时复制指定版本到 `draft`。保存草稿只改这次运行，不生成可领取任务，不建工作树。模板后续改动不传播到实例。
2. 点击「开始运行」时，核心在同一事务检查草稿状态和版本，校验步骤、Agent、权限、依赖与产物引用，锁定工作树策略和仓库起始提交，创建全套步骤任务并将运行改为 `running`。失败整体回滚；重复启动同一 `run_id` 不再创建任务。
3. 首版有序模板按序串行：每步依赖前一步，首步无此依赖。步骤任务插入为 `ready`；前置已不再完成的，同一事务写成 `failed`。上一步确认及验收通过才 `completed`，否则不释放下游。工作树独立不表示允许跳步。
4. 运行详情在右侧对话里按顺序展示进度、当前步骤和 Agent、输入输出、日志及确认历史。当前步骤取第一个未完成的步骤；区分排队、执行、等待确认和失败。待确认时运行显示 `awaiting-approval`；全部步骤完成才显示 `completed`。终止时保留首个阻断步骤的 `failed`、`timeout` 或 `cancelled`，不被下游级联错误覆盖。客户端还可按尝试查看该次 prompt、日志、摘要、diff 和时间线。
5. 手动控制：`cancel_run` 取消运行中仍可取消的步骤；`cancel_task` 只接受 `ready` / `claimed` / `running` / `awaiting-approval`，取消时释放租约、把待处理确认作废、取消相关待发通知、关闭当前尝试、写入取消状态句并级联依赖。取消运行中的任务会通知调度器终止对应 adapter 进程组。任务终止后迟到的执行结果被忽略。`retry_task` 仅允许 `failed` / `timeout` / `cancelled` 且前置已完成的任务回到 `ready`，生成新的尝试并写入手动重试消息；因前置不再完成而被级联的 `dependency-failed` 不在自动重试范围内，但前置全部完成后可手动重试。调度器按任务登记进行中的派发：同一任务旧派发未结束时不会被再次领取或派发，重试会等旧进程退出后再开始。

### 客户端布局与任务对话

客户端主界面左右分栏。左侧列出草稿、运行和单步任务，运行中的项和其余项分开排列。点开草稿时，右侧显示这次运行的可编辑副本。启动之后，右侧显示这一项的对话；一次运行的对话按步骤顺序排列。当前步骤取第一个未完成的步骤。模板维护单独做成侧栏入口，图标按钮放在系统设置左边。新建运行和单步提交单独做成对话框，图标按钮放在左侧任务列表旁边。语言和主题放在系统设置对话框。设置对话框、语言和主题的改法参考本机另一套客户端：当前值旁边用编辑按钮展开选项。配色、多语言和浅色/深色/跟随系统，参考本机另一套客户端的侧栏加设置对话框做法。语言和主题只存在客户端本地，不写任务库。语言默认跟随系统，选项参考本机另一套客户端；当前界面文案在简体中文与 English 之间切换，作用于静态文本、动态生成的状态、按钮、消息类型、确认时机/动作、工作树模式与提示文案，并保留正在编辑的草稿表单内容；核心写入的对话正文与接口错误消息仍保持中文。

对话按聊天样式排列，消息分两种，详见 `requirements.md` 的 FR-1b：

- **模板自动触发**：编排核心在领取、派发、确认、重试、失败、fork 时写入状态句。派发给该步角色的指令由核心按该步模板字段拼接，内容包括步骤名、目标、Agent、验收、确认点、上游产物路径、共享上下文路径与摘要、输入提交和约束，写入该次尝试的 `prompt.md`。该步 Agent 的 summary、log、diff 作为角色回复记入对话。
- **用户干预**：用户在查看已启动的运行或单步任务时发送。一次运行里的消息作用在当前步骤。消息立刻入库并显示。当前步骤尚未领取时，消息追加进随后派发的 prompt，改配置仍走编辑锁。等待确认时步骤停住，对话接收用户消息；同意或拒绝仍提交明确决定，绑定同一个 `approval_id`。运行已全部完成或已终止时，消息只记入对话。fork 仍是单独动作。步骤正在跑 CLI 时，消息先记录，当前尝试结束后按 FR-1b 处理。草稿阶段改步骤走保存草稿。

自动转发由编排核心完成。上一步 Agent 留下产物；下一步收到什么、何时收到，由核心按模板和状态机决定。第一版不另设一个写消息再转发的中间 Agent。以后若加可选智能调用，它只提案下一段 prompt 文本，核心校验后再派发。

`events` 保留为机器时间线。`messages` 按左侧一项追加，给人看的对话读这份表。运行的消息带 `run_id` 和步骤 `task_id`；单步任务的 `run_id` 为空。需要读取对话、发送用户消息的本机接口。客户端只调用这些接口，不写 SQLite。CLI 聊天会话不进入这份对话。当前接口若只返回产物末尾一段文本，完整对话需要按尝试读出全文。

### 运行中修改

运行处于 `running` 或 `awaiting-approval` 时，只能调整尚未开始的后续步骤（包括 Agent、指令、顺序和确认点），不可改已启动部分或其输入依赖。保存与领取分别使用互斥的 SQLite 写事务：

- 保存时比较运行和被改步骤的 `revision`，并逐项检查 `status = ready AND first_claimed_at IS NULL`。重新校验完整流程、引用、Agent 和强制策略；同步更新运行副本与受影响的任务并递增版本。任何冲突整次拒绝，提示刷新。
- 首次领取时在领取事务写 `first_claimed_at`，以后不清空；派发只使用该事务返回的最新配置。领取先提交则保存失败，保存先提交则按新版本派发。失败重试、租约收回和确认恢复都不能重新开放编辑。

示例「软件开发」：需求分析 → 方案设计（执行后确认）→ 开发实现 → 代码检视 → 测试验收。等方案确认时可更换后续检视 Agent，不能修改正在确认的方案步骤。代码交接见第 6 节。

## 2. 本机调用链（Windows 路线）

用户已选 CLI 装 Windows、仓库放 `C:\code`，与最初建议的 WSL 方案不同。调用链变为：

```
Windows WebView 客户端 ↔ 本机接口 ↔ 编排核心（WSL）
飞书 ↔ tloom 飞书连接器（直连）或 Hermes（可选转发）↔ 编排核心（WSL）
编排核心 → adapter → cmd.exe/PowerShell → Windows CLI → 指定 worktree
```

同一飞书会话选用一条收发路径。直连时 tloom 自行接收消息和发送通知，不调用 Hermes；经 Hermes 时仅转发。入站保留平台消息 ID、会话、发送者及原文，校验来源和用户，按平台消息 ID 去重。确认事件携带 `approval_id`，与普通建任务消息分流。Hermes 作为 worker 的可用性单独判断。

客户端通过本机接口管理模板、保存草稿、启动运行、修改步骤、查询进度、读取任务对话、发送干预消息及提交决定。核心持久化状态变化、对话消息和待发通知，客户端重连后重新读取运行、对话和待确认项。通道发送失败可重投，不重复建任务或执行决定。

**SQLite 库位置**：编排核心的库文件放 **WSL 本机文件系统**（如 `~/.tloom/tasks.db`），不放 `/mnt/c`。`/mnt/c` 上的文件锁语义和延迟会把「一条 SQL 保证原子领取」重新变成未验证假设。只有 worktree 留在 `C:\code`。

### 三个代价与对策

| 代价 | 对策 |
|---|---|
| 路径双形态：envelope 存 Windows 路径，WSL 侧要 `/mnt/c/...`，CLI 只认反斜杠 | envelope 统一存 Windows 路径，转换逻辑全部收在 adapter 内，编排核心不感知 |
| git 属主与 filemode：WSL 挂载 `/mnt/c` 的仓库会误判权限变更 | 仓库设 `core.filemode=false`；`.gitattributes` 统一换行符，避免 worktree 间 diff 出现 CRLF 噪音 |
| node 只在 Windows PATH：codebuddy CLI 是 Node 脚本，WSL 下直接调不到 | adapter 用 `cmd.exe` 包一层；或后续把 CLI 改到 WSL（envelope 与编排核心层无需改动） |

独立步骤首次创建工作树示意（`INPUT_COMMIT` 为第 6 节确定的本地提交）：

```bash
WIN_REPO='C:\code\repo'
WSL_REPO='/mnt/c/code/repo'
WIN_WT='C:\code\.worktrees\repo\task-001'      # worktree 放主仓库外
WSL_WT='/mnt/c/code/.worktrees/repo/task-001'
git -C "$WSL_REPO" worktree add -b "task/$ID" "$WSL_WT" "$INPUT_COMMIT"
cmd.exe /c "cd /d $WIN_WT && grok -p --output-format json --no-auto-update ..."
# adapter 只返回 result（diff / 产物 / 退出码），由编排核心写任务表，adapter 不写 SQLite
```

WSL 侧 `git worktree add` 会在 worktree 的 `.git` 里写入 `/mnt/c/...` 绝对 `gitdir:`，Windows git 无法解析。核心在创建或复用 worktree 时把该指针改写为相对路径（`gitdir: ../../../...`），使 Windows git 与经 `cmd.exe` 调起的 CLI 能访问同一工作树。

worktree 必须建在主仓库之外，统一放 `C:\code\.worktrees\<repo>\` 下，按第 6 节的策略确定子目录。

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
worktree_mode: per_step  # per_step | per_run；独立单步使用 per_step
depends_on: []
inputs: []              # 上游产物引用；代码步骤派发前另解析 input_commit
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
checks:                 # 可脚本化的验收命令；由核心在 output_commit 上执行（D1）
  - "python3 -m unittest discover -s tests"
artifacts:
  diff: out/task-001.diff
  summary: out/task-001.md
  log: out/task-001.log
parent: null            # 模板运行中指向这次运行；单步任务可为 null
attempt: 1              # 本次派发序号；由核心在派发时写入
forked_from_task_id: null
forked_from_attempt: null
```

约定：

- 调度层只读写 envelope，不解析各 CLI 输出格式
- 核心按模板字段拼接自包含 prompt，写入该次尝试的 `prompt.md`
- adapter 读取这份 prompt，翻译成对应 CLI 的参数，并补上当前工作树路径
- 产物统一落文件，作为迭代或 fork 时新任务的输入
- 每次尝试使用独立产物目录；`tasks.artifacts_json` 只指向最新一次
- 自然语言单步任务来自智能层提案；模板步骤由核心根据启动时的运行副本生成。两者都须通过核心校验，任务插入即 `ready`（无 `created` 中间态），草稿本身不写入任务表。
- 落库例外：`depends_on` 里已有「不再完成」的前置（判定见第 6 节）时，插入事务直接写成 `failed`（`dependency-failed`），否则仍落库即 `ready`。`depends_on` 成环，或指向不存在的任务 id，都直接拒绝插入——前者会让依赖永远无法完成，后者会让领取谓词永远为假、又没有前置可以触发级联。

## 5. adapter 规范

统一接口（形态不变）：

```
dispatch(envelope) -> result
```

固定三步：

1. **准备 worktree**：根据 `worktree_mode` 和已解析的 `input_commit` 创建或复用工作树，核对仓库、分支和输入版本；重试或恢复不得盲目重复创建、覆盖未交接改动
2. **读取 prompt**：使用核心已写入该尝试目录的 `prompt.md`。内容自包含，至少包含 `goal`、`acceptance`、AGENTS.md 关键约定、上次产物路径。不依赖跨会话上下文。adapter 可补上当前工作树路径，再交给 CLI
3. **运行 CLI 并回写**：把 diff、产物文件、退出码作为 `result` 返回，**由编排核心写入任务表**；adapter 不持有数据库、不写 SQLite、不自行等待审批、不自行判定验收、不自行执行 `checks`（`checks` 由核心在 `output_commit` 的干净检出上运行）。执行超时由编排核心强制终止

每个 worker 一个脚本：`adapters/grok.sh`、`adapters/agy.sh`、`adapters/codebuddy.sh`、`adapters/hermes.sh`。调用方是编排核心的常驻调度进程，不是 Hermes skill。

## 6. 并发与隔离

### 工作树选择与代码交接

软件开发模板默认 `per_step`。建任务时可在草稿里覆盖模板默认值，开始后本次运行的模式固定。每个工作树同一时刻只允许一个执行者，不同实例不共用目录或任务分支。

- `per_step`：每个代码步骤独占目录 `<task-id>` 和分支 `task/<task-id>`。首个代码步骤使用启动时固定的仓库提交，后续从上游交接的 `output_commit` 创建独立工作树，不能重新从移动的 `main` 起步。
- `per_run`：同一运行的串行代码步骤复用目录 `run-<run-id>` 和分支 `run/<run-id>`。交接时核对 HEAD 与上游提交一致、无未交接改动；拒绝并发占用。共享模式不跨运行复用。

代码步骤把需交接的改动保存在本地任务分支提交中，不自动 push。adapter 返回 `output_commit` 和产物清单，核心核对后记录；无代码改动的步骤透传输入提交。通过确认与验收后才向下游发布。缺少提交、版本不符或仍有未交接代码时停止交接并报告原因，不能悄悄回退到主分支。引用仍在使用的提交和产物不得清理。

例如开发交付提交 `C1`，只读检视从 `C1` 创建自己的工作树，测试也使用 `C1`；若中间步骤经授权修改并交付 `C2`，测试使用 `C2`。文档、diff、摘要和日志按运行、步骤、尝试分别保存，不依赖共享目录或跨工具会话。

### 上下文、历史与 fork

任务上下文是一次尝试的快照：输入（目标、仓库、`input_commit`、上游产物、验收和约束）、执行（工作树、Agent、尝试序号、prompt）、输出（`output_commit`、summary、log、diff、确认结果）。CLI 聊天会话不进入这份快照。

由于 CLI 是一次性无状态调用、不能直接查 SQLite，跨步骤共享上下文分三层提供（`tloom/context.py`）：

- **自动注入**：派发前核心生成上下文并写入 prompt，包括运行简报、当前任务说明、步骤报告目录和上游产物副本的 Windows 路径，以及内联的运行上下文摘要（各步骤状态与摘要、近期确认决定与备注、用户干预消息、当前步骤上次错误）。上游产物以复制件交付，CLI 在 Windows 侧可直接读取，不再只给 `/root/...` 路径。
- **共享运行目录**：`<worktrees_root>/.context/<run_id 或 single-<task_id>>/`，结构为 `brief.md`、`tasks/<task_id>.md`、`reports/<task_id>.md`、`artifacts/<task_id>/attempt-<n>/`。目录在工作树之外，不污染 git 状态；启动运行、派发、用户消息与状态变化时刷新。`.context` 没有 `.git`，`gc` 不会把它当工作树扫描。
- **只读查询控制面**：`python3 -m tloom context show|brief|search|inbox` 与 `GET /api/context`，自动生成 Windows 包装 `<worktrees_root>/tloom-ctx.cmd` 转发到 WSL。查询以 SQLite 只读模式打开，不写任务库、不触发动作；`search` 必须指定运行、任务或显式 `--all`，默认只覆盖当前运行，跨历史需显式放开，并限制条数与摘要长度。

prompt 会给出上述共享文件和查询命令的用法；核心不向 worker 暴露数据库写权限。

`tasks` 只表示当前状态：最新 `attempt`、当前状态、当前产物路径、当前提交。历史另存：

- `attempts`：一次派发一行，含 `task_id`、`attempt`、开始和结束时间、结束状态、错误、`input_commit`、`output_commit`、产物目录、prompt 路径。
- `events`：只追加的时间线。领取、派发、失败、重试、确认、fork 各记一条。
- `approvals`：已有确认记录，历史页直接读取。
- `messages`：按左侧一项追加的对话。一次运行用 `run_id` 归并各步消息；单步任务用自身 `task_id`。模板自动触发的状态句、派发指令、角色回复，以及用户干预消息，都记在这里。`events` 仍保留给恢复和核对。

每次尝试的文件目录：

```text
~/.tloom/artifacts/<run_id>/<task_id>/attempt-<n>/
  prompt.md
  log.txt
  summary.md
  diff.patch
  meta.json
```

单步任务的 `<run_id>` 用 `single`。`meta.json` 记录提交号、退出码、Agent 和工作树路径。

写入顺序：

1. 派发前，核心插入 `attempts` 行，状态为进行中，并写 `prompt.md`。
2. adapter 只往这一次的 `attempt-<n>` 目录写文件，返回这些路径。
3. 核心确认文件存在后，在同一事务更新 `attempts`、`tasks` 当前指针，并追加 `events` 和对应的 `messages`。
4. 旧尝试的目录和数据库行都保留。

文件写完而数据库尚未提交时，重启后按目录补记，或标成未完成尝试。完成记录必须指向已经存在的文件。

fork 规则：

1. 复制源步骤当时的目标、仓库、Agent 和约束，允许改目标和 Agent。
2. 新任务的 `input_commit` 取源尝试的 `output_commit`，`inputs` 指向源尝试的产物路径。
3. 新任务记录 `forked_from_task_id` 和 `forked_from_attempt`。
4. 新工作树、新任务分支；源目录保持只读。
5. 源步骤没有可交接提交时拒绝 fork。

客户端只调用本机接口。左侧列表读草稿、运行和单步任务的当前状态。点开草稿时，右侧读这次运行的可编辑副本。点开已启动的一项后，右侧对话读这一项的 `messages`，并按 `task_id + attempt` 读对应产物文件。

### 领取与恢复

- **进程锁**：编排进程用 WSL 本机文件系统上的 `flock`（与库文件一样不放 `/mnt/c`），第二个进程拿不到锁就退出，不参与领取。
- **领取与派发由单一持锁的调度进程完成**，不是多 worker 抢任务。SQLite 单写者模型刚好够用；领取用单条事务 `UPDATE ... WHERE status='ready' AND <依赖全部完成> AND <持租约占用数 < max_concurrent> ... RETURNING`，依赖谓词与并发上限都在**同一条事务**里判定，不在"先查后取"之间留出窗口。展开：
  - 依赖谓词：`depends_on` 列出的前置任务全部为 `completed` 才可取出（V5）；未完成的前置会阻塞派发，不靠定时重试绕过。
  - 「不再完成」的判定：称一个任务不再完成，当且仅当它是 `cancelled`；或 `failed` / `timeout` 且 `retry_policy` 不允许回到 `ready`。`retry_policy` 留空即无余量，一旦进 `failed` / `timeout` 不再回 `ready`；租约收回次数超限进的 `failed` 属不可重试。
  - 同事务级联：前置刚被写成「不再完成」的那次写入里，沿 `depends_on` 反向闭包，把所有状态为 `ready` 的直接/间接依赖任务改为 `failed`，错误类型记 `dependency-failed`（不参与自动重试）；前置自身状态不动。多个前置时，有一个「不再完成」即级联，不必等其他前置。已级联的任务不自动复活——前置后来被人工改回 `ready` 并完成，依赖任务仍保持 `failed`，但此时可由用户手动重试（`retry_task` 要求所有前置已 `completed`）。级联只改 `ready` 的任务：前置尚未 `completed` 时，依赖任务只应处于 `ready` 或已被级联为 `failed`，不会进入 `claimed` / `running`（不变式）。
  - 并发上限：已持有有效租约的 `claimed` / `running` 数小于配置值 `max_concurrent`（默认 `3`；「同时运行 2～3 个工具」是 NFR-3 的运行建议，不是配置默认值）。`max_concurrent` 作为配置参数，不把字面量写进 `WHERE`；`awaiting-approval` 不占这个名额。
- **租约（lease）只加在 `claimed` / `running`**：领取时写 `leased_until`。编排进程崩溃后，由**重新启动的调度进程**扫描并把到期任务收回 `ready`——崩溃的进程自己不会回收；收回次数要有上限，超限进 `failed`，避免必崩任务永远 `running → ready`。`awaiting-approval` 不带租约，不因到期被重新派发。
- **执行超时与租约回收是两条独立路径**：CLI 运行超过 `timeout_minutes` 写 `timeout`；先看 `retry_policy`——有余量则同事务回 `ready`、次数减一、不级联，也不把这次尝试留在 `timeout`；留空或余量已尽则保持 `timeout`（属「不再完成」，同事务级联依赖，前置保持 `timeout` 不改成 `failed`）。不要把超时与租约回收合并成一个状态，也不要把余量已尽的超时写成 `failed`——那是执行失败的终态。
- SQLite 库文件放 WSL 本机文件系统，不放 `/mnt/c`（见第 2 节）
- 工作树保留期限待定（D4）；共用工作树不能在中间步骤完成时清理。现阶段不自动清理；`python3 -m tloom gc` 提供保守清理：默认 dry-run，`--apply` 才删除。工作树年龄取数据库完成时间（任务 `updated_at` / 运行 `ended_at`）与工作树内全部文件最新 mtime 的较晚者；保护活跃、fork 源、孤立和近期工作树。`--apply` 先独占调度锁，再重新生成计划，并在每项删除前于事务内复查任务仍为终态、未被 fork 引用且仍早于期限；拒绝 dirty 工作树与越出 `worktrees_root` 的路径，任一项失败时命令返回非 0。

## 7. 权限与审批

| 动作 | 默认 |
|---|---|
| 改 worktree 内文件 | 允许 |
| commit 到本次任务或运行分支 | 允许 |
| push | 需确认（飞书或客户端） |
| 删文件 | 需确认（飞书或客户端） |
| 装依赖 | 需确认（飞书或客户端） |
| 方案 | 模板步骤要求时，需确认（飞书或客户端） |
| 权限 | 需确认（飞书或客户端） |

模板可以增加确认点，不得移除强制审批。`forbidden` 动作直接禁止；只有策略允许申请的动作才能发起确认。CLI 的免交互参数不代表授权，不能可靠地在动作前拦截时，禁止自动执行该动作。

- **执行前**：领取后、启动 Agent 前检查入口确认点。通过后重新排队领取，使用已批准的配置。
- **执行后**：保留方案、检视结果或测试报告，等待复核。通过后继续验收，满足全部条件才 `completed`，不重跑 Agent。
- **执行中（默认关闭，按 CLI 实测开启）**：仅当某个 CLI 经阶段 0 实测证明「能在受限动作前停止并返回具体请求」「停后能证明受限动作未发生」「获批后可在同一工作树以新尝试安全续跑且不重放整步」时，才对该 CLI 启用 `during`。允许的 worker 由配置 `during_enabled_workers`（默认空）显式列出，未列入的 worker 返回等待时核心按 `permission-denied` 拒绝；`push` 约束为 `forbidden` 时不接受执行中申请，获批续跑对 `push` 仍拒绝。其余情况把 push、删文件、装依赖、扩权限等受限动作拆成独立步骤，在步骤边界用执行前确认；不能拆的转人工。阶段 2 的确认闭环只承诺执行前、执行后与拆段。

到达确认点后步骤停住，对话等待用户输入。核心在同一事务内将步骤置为 `awaiting-approval`、释放租约并创建 `pending` 确认记录。用户消息作为说明保存，同意或拒绝仍走确认决定。记录包含唯一 `approval_id`、`run_id`（独立任务可空）、步骤任务 ID、步骤版本、时机、具体确认项、内容版本及摘要（例如 push 的远端、分支与提交）。两端收到同一请求；等待不占并发名额，重启后仍可处理。

核心校验决策者、请求绑定和有效期，仅允许把仍为 `pending` 的记录原子改为 `approved` 或 `rejected`，同事务记录来源、时间和后续状态。第一次有效决定生效，重复或冲突回复只返回已有结果，两端同步更新。过期或内容变化使旧请求失效，需要重新申请；拒绝则步骤 `cancelled`，按第 6 节级联。批准仅限该次确认项，不能替代其他确认；执行结果不明时先核对，不因通知重投或重启重复执行。执行中获批后重新领取为新尝试，派发指令须附 `approval_id`、已批准动作与内容版本及上次已完成进度，并要求幂等；CLI 聊天会话不进快照，不能靠会话恢复。

验收判定（D1）：每个步骤至少有一条可判定验收项（脚本 `checks` 或人工验收项），模板、草稿与启动校验拦截两者皆空的步骤。有 `checks` 时由编排核心在 `output_commit` 的临时干净检出上执行，退出码全 0 才 `completed`，证据写入 `acceptance_evidence`；不采信 Agent 自报，也不以 CLI 退出码 0 放行。单条检查超时由配置 `check_timeout_seconds` 控制（默认 60 秒）。`checks` 未通过、超时或无法检出提交均记 `check-failed`，走 `retry_policy`，与 `timeout` 分开。无 `checks` 时走执行后人工验收（`after` / `acceptance`），附 diff 与 summary。LLM 评审只输出评审意见供人参考，不能自行把步骤置为 `completed`；不把验收整段交给 LLM。

## 8. 分阶段实施计划

| 阶段 | 内容 |
|---|---|
| 阶段 0 | 只做 V1、V2、V3、V6（CLI 安装冒烟与跨 WSL/Windows 路径验证） |
| 阶段 1 | 编排核心（含租约回收、执行超时、依赖、重试入口、进程锁）和 mock adapter 已落地；真实 grok adapter 待 CLI 安装后接通。随后取证 V4、V5 |
| 阶段 2 | 实现三级模型、模板与草稿、WebView、本机接口、独立飞书收发及可选转发、执行前/执行后确认、拆段与验收（D1/D2）；补齐跨 Agent 交接所需 adapter 和两种工作树策略，以及按次历史和步骤 fork，取证 V7～V13。客户端左右分栏、任务对话、两类消息和系统设置按 FR-1b 另做，取证 V14。阶段 2 的完整取证范围是 V7～V14 |
| 阶段 3 | 预算、worktree 生命周期、产物复审 |

说明：V4/V5 在阶段 1 核心实现后验证。V7～V14 按各自所需组件在阶段 2 验证；客户端、草稿、编辑、历史、fork 和任务对话测试不依赖 Hermes 或飞书在线。

## 9. 待对齐问题

已定（2026-12-27，详见 `implementation-gaps.md` 第 3 节）：

1. 验收判定（D1）：脚本 `checks` 由核心判定；无脚本走人工验收；LLM 评审只出意见、不决定状态。
2. 确认恢复（D2）：阶段 2 只承诺执行前、执行后与拆段；执行中确认默认关闭，仅对实测通过拦截与幂等续跑的 CLI 开启。

仍待定：

3. worktree 完成后保留还是清理（D4）
4. 阶段 0 的 CLI 安装与登录验证清单

`parent` 已定为模板运行中步骤指向这次运行。阶段 0 只验证 CLI 和路径，不依赖 D1/D2。D1、D2 已定（2026-12-27，见 `implementation-gaps.md` 第 3 节），阶段 2 按该口径落地自动闭环。当前状态：编排核心、mock adapter、本机接口和左右分栏客户端已落地；任务对话和两类消息已实现（V14 自动化测试覆盖，待真实使用取证）；手动取消/重试、客户端中英文切换、飞书连接器离线契约测试、保守 `gc` 清理与 worktree 相对 `.git` 修复已落地并有自动化测试；跨步骤共享上下文（上下文包、prompt 自动注入、只读 `tloom context` / `/api/context` / `tloom-ctx.cmd`）已落地并有测试；阶段 0 冒烟脚本 `scripts/phase0_smoke.sh` 已就位。真实 grok / agy / codebuddy CLI 仍未安装；adapter 的 CLI 参数、输出解析、错误分类与执行中续跑通路已用模拟 CLI（`adapters/sim_cli.py`，仅测试替身）覆盖。
