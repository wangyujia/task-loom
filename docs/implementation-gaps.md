# tloom 落地缺口与前置清单

对应 `requirements.md` 与 `design.md`。目标：把「从蓝图到可运行」之间的缺口显式化，并与 `design.md` 第 8 节的阶段表一一对应。

- 版本：v0.3（讨论稿）
- 日期：2026-12-17
- 修订：2026-12-21 v0.3（本机 WebView 与独立消息入口、模板草稿与运行、编辑互斥、可选工作树策略和三阶段确认）；2026-12-25（任务上下文按尝试保存、历史用数据库加文件、支持从指定步骤 fork）；2026-12-25（客户端左右分栏与任务对话；模板自动消息由核心按固定字段转发；用户可发送干预消息）；2026-12-25（左侧一项为草稿、运行或单步任务；待确认时停住并接收用户消息；fork 仍是单独动作）；2026-12-27（D1 验收判定分层、D2 阶段 2 确认闭环收敛为执行前/执行后/拆段）；2026-12-27（模拟 CLI 落地；D2 执行中续跑上下文与白名单开关已实现，真实 CLI 拦截待实测）；2026-12-27（手动取消/重试、客户端中英文切换、飞书连接器离线契约测试、保守 worktree 清理 `gc`、worktree 相对 `.git` 修复与阶段 0 冒烟脚本已落地）；2026-12-27（跨步骤共享上下文：运行上下文包、prompt 自动注入、Windows 只读查询命令/接口与包装脚本已落地）
- 状态：D1/D2 已定（2026-12-27），其余待逐项验证与决策
- 约定：凡未核实的事实、未拍板的决策，仍一律标注状态，不写成既定事实；冲突时以本轮 `requirements.md` / `design.md` 的新结论为准。

## 1. 现状判定

- **文档**：三份文档已同步至 v0.3。编排核心自建；本机 WebView 客户端约定为左侧列出草稿、运行和单步任务，草稿右侧可编辑，启动后右侧看对话，模板单独入口，语言等放进系统设置；飞书与客户端都可通知和确认；智能调用由编排进程在状态机之外发起、可替换、不落库。
- **代码**：编排核心、mock adapter、本机接口和左右分栏客户端已落地。任务对话、`messages` 表和用户干预发送已实现。新增模拟 CLI（`adapters/sim_cli.py`，`simulate_cli` 开关）用于无真实 CLI 时验证 adapter 通路；真实 grok / agy / codebuddy CLI 仍未安装。新增手动取消/重试（核心、本机接口与客户端按钮）、客户端中英文切换、飞书连接器离线契约测试、保守 worktree 清理命令 `tloom gc`（默认 dry-run），并修复 WSL 创建 worktree 的 `.git` 绝对路径指针以兼容 Windows git/CLI；阶段 0 冒烟脚本 `scripts/phase0_smoke.sh` 已就位。跨步骤共享上下文已落地：`tloom/context.py` 在 `<worktrees_root>/.context/<run_key>/` 生成 `brief.md`、`tasks/`、`reports/`、`artifacts/`，派发时把共享文件路径、上游产物 Windows 副本和内联摘要注入 prompt；只读查询由 `tloom context show|brief|search|inbox`、`GET /api/context` 与自动生成的 `tloom-ctx.cmd` 提供。
- **链路**：本机接口、模板运行、mock 交接、按次历史、步骤 fork、任务对话、手动取消/重试、客户端多语言与枚举标签、工作树清理与跨 WSL/Windows worktree、共享上下文包与只读查询均有自动化测试。飞书连接器仅用本地 fake 服务器做了离线契约测试；真实飞书收发与跨真实 Agent 交接仍未取证；共享上下文由真实 CLI 读取 `tloom-ctx.cmd` 与 Windows 副本的效果待安装 CLI 后实测。
- **结论**：讨论稿对应的第一版核心已经能跑；阶段 0 的真实 CLI 冒烟、V7～V14 的正式取证仍未完成。左右分栏、任务对话、手动控制、多语言和离线飞书链路已实现，待真实使用与真实通道取证。

实施前的缺口：

1. **地基未验证**——阶段 0 尚未开始，CLI 与跨 WSL/Windows 路径建立在「应该支持」之上。
2. **编排核心已落地，正式取证未完成**——v0.2 已决定自建状态机，不再依赖 `hermes kanban` 的并发语义。核心、mock adapter 和本机接口已能跑，V4、V5 仍待按清单取证。
3. **闭环决策已补齐**——D1 验收判定与 D2 确认恢复已于 2026-12-27 拍板（见第 3 节）：阶段 2 按「脚本验收为主、人工验收兜底」「执行前、执行后与拆段为主，执行中确认默认关闭」落地。D4（worktree 保留期限）仍属阶段 3。都不挡阶段 0。

## 2. 验证清单（按阶段取证）

| 编号 | 验证项 | 方法 | 通过标准 | 阶段 | 状态 | 证据 |
|---|---|---|---|---|---|---|
| V1 | grok CLI 安装与 headless 冒烟 | 安装后 `grok --version` + 临时目录跑一条 `grok -p`；用 `--allow` / `--deny` 试拦一条受限命令，中断后在同一工作树重跑一次 | 版本可查；单条 prompt 非 `Cancelled`；确认 `--no-auto-update`、`--output-format json` 可用；记录 `--always-approve` / `--permission-mode` 实际行为；记录权限规则是否真拦住受限命令、拒绝后工作树是否干净、重跑是否幂等、是否支持会话恢复（`--resume`/session id） | 0 | 未开始 | 模拟 CLI 已覆盖 adapter 参数、JSON 输出、错误分类与 during 续跑通路；阶段 0 冒烟脚本已就位（缺失 CLI 时跳过；缺失或关键检查失败时返回退出码 1，辅助探测不计入）；真实 CLI 冒烟待做 |
| V2 | agy CLI 安装与输出格式 | `agy --help` + 一条 `-p` 冒烟；试一条受限动作，观察是直接执行、报错退出还是返回待确认信号 | 确认是否存在 `--output-format`；若无，明确 adapter 自行封装 JSON 的方式；记录拦截能力、拒绝后工作树是否干净、重跑是否幂等、是否支持会话恢复 | 0 | 未开始 | 模拟 CLI 已覆盖 `-p` 通路与 plain 输出；阶段 0 冒烟脚本已就位（缺失 CLI 时跳过；缺失或关键检查失败时返回退出码 1，辅助探测不计入）；真实 CLI 冒烟待做 |
| V3 | codebuddy CLI 安装与 `-y` 行为 | `codebuddy --help` + `-p "echo ok" -y`；在 `-y` 下试一条受限动作，中断后在同一工作树重跑一次 | 确认 `-y` 免交互范围；确认 Windows PATH 的 node 能驱动 CLI，或确定用 `cmd.exe` 包装；记录 `-y` 下权限规则是否有效、拒绝后工作树是否干净、重跑是否幂等、是否支持会话恢复 | 0 | 未开始 | 模拟 CLI 已覆盖 `-y` / `--disallowedTools` 参数与 JSON 输出；阶段 0 冒烟脚本已就位（缺失 CLI 时跳过；缺失或关键检查失败时返回退出码 1，辅助探测不计入）；真实 CLI 冒烟待做 |
| V6 | 跨 WSL / Windows 调用链 | `C:\code` 建测试仓库，从 WSL 建 worktree 到 `C:\code\.worktrees\`，经 `cmd.exe` 调一个 CLI | `git status` 无 filemode 噪音；diff 无 CRLF 噪音；路径转换正确 | 0 | 部分验证，待取证 | `tests/test_worktree.py` 覆盖 WSL 创建/复用 worktree 的 `.git` 相对路径及 `git status`、`rev-parse`、`git worktree remove`；`scripts/phase0_smoke.sh` V6 段已实跑，经 `cmd.exe` 调真实 Windows git 能读到 worktree 顶层路径；脚本退出时默认清理 V6 临时仓库与 worktree（`--keep` 保留）；真实 CLI（grok/agy/codebuddy）跨端调用待安装后补证 |
| V4 | 自建编排核心的领取、租约回收与并发上限 | WSL 本机 SQLite + `flock`：起第二个调度进程抢锁；并发触发领取；模拟进程在 `claimed` / `running` 中崩溃后由重启的调度进程回收；把持有有效租约的任务填到 `max_concurrent` 后再取新任务 | 第二进程被锁挡住并退出；同一任务只被领取一次；到期租约的任务回到 `ready` 而非 `timeout`（超限则 `failed`）；占满 `max_concurrent`（默认 `3`）后同一条领取事务不再取出新任务，`awaiting-approval` 不占名额 | 1 | 已实现，待取证 | 自动化测试覆盖领取一次、租约回收、超限失败、并发上限和第二进程抢锁 |
| V5 | 自建编排核心的依赖与重试与级联 | 建有依赖的任务；分别模拟前置可重试、前置变为「不再完成」、插入时前置已「不再完成」、`depends_on` 成环、以及 `depends_on` 指向不存在的 id | 前置尚可重试（`failed` / `timeout` 按 `retry_policy` 有余量、同事务回 `ready` 且次数减一）时，依赖保持 `ready` 且不被派发；前置变为「不再完成」时，同一事务内所有 `ready` 的直接/间接依赖变为 `failed`（`dependency-failed`）；插入时前置已「不再完成」则新任务直接 `failed`；成环或指向不存在 id 的插入被拒绝 | 1 | 已实现，待取证 | 自动化测试覆盖依赖等待、级联、插入规则，以及失败与超时分态 |
| V7 | 独立收发与三阶段确认 | 停用 Hermes，分别从客户端和直连飞书收发消息；模拟启动前授权、执行中请求 push、执行后复核方案；再验证可选转发与消息重投 | 两端可独立使用；同一消息不重复建任务。未批准不启动、不执行受限动作、不放行下游；两端可见同一请求，任一端可决定；批准方案不授权 push | 2 | 离线测试已覆盖，待真实飞书取证 | `tests/test_feishu.py` 用本地 fake 服务器覆盖通知发送、token 缓存、入站校验与去重、审批解析、双端首个决定、失败重试与终态标记；客户端与离线飞书链路已覆盖。真实飞书收发与三阶段确认待做 |
| V8 | 模板与运行可见性 | 在现有客户端创建「软件开发」模板；选模板、改本次 Agent、启动，在方案确认处暂停，再继续至验收 | 客户端直接访问核心，按运行显示各步状态、进度、当前 Agent、待确认原因、产物和日志；关闭重开后进度一致，后续按实际配置执行 | 2 | 已实现，待取证 | 客户端与模板运行测试已覆盖主路径。左右分栏后的同等可见性由 V14 验收 |
| V9 | 草稿与实例隔离 | 同一模板创建两份草稿，修改模板及其中一份草稿，重启核心；并发启动同一草稿，再试无效依赖 | 副本互不影响；保存草稿不入队、不建工作树。一次启动只生成一套步骤；校验失败全部回滚，草稿仍可编辑 | 2 | 已实现，待取证 | 自动化测试覆盖草稿隔离和同一次运行只启动一次 |
| V10 | 修改与领取互斥 | 并发修改和领取后续步骤，分别令保存、领取先提交；重放旧版本，尝试改确认中、重试或租约回收后的步骤 | 保存先提交则只派发新版；领取先提交或版本过期则整次修改被拒绝。首次领取时间不可清空，回到 `ready` 仍不可改；非法依赖和放宽权限被拒绝 | 2 | 已实现，待取证 | 自动化测试覆盖领取后编辑锁，以及已启动步骤不可改验收 |
| V11 | 跨 Agent 代码交接 | 默认 `per_step` 下由开发 Agent 本地提交改动，检视与测试分别核对提交及文件；另用 `per_run` 重跑，并测试提交缺失、跨实例和并发占用 | 默认目录和分支各异，检视及测试看到指定提交，不从 `main` 重建、不依赖 push；缺失版本阻断交接。共用模式仅本次运行串行复用，产物按步骤分开 | 2 | mock 交接已实现，待真实 Agent 取证 | 自动化测试覆盖软件开发交接、`per_run` 复用工作树，以及缺少提交时拒绝 |
| V12 | 双端决定与重启 | 对同一 `approval_id` 在两端并发同意和拒绝，重放旧回复、换内容版本、模拟过期；分别在等待及决定后重启 | 仅首次有效决定生效，记录来源和时间；重复、过期、错人、错项不放行。拒绝取消并级联；等待不占租约，恢复不重复执行已批准动作，不重跑已复核的步骤 | 2 | 客户端与飞书离线测试已覆盖，待真实双端取证 | 自动化测试覆盖首次决定生效、内容版本和过期重发；`tests/test_feishu.py` 离线覆盖飞书端与客户端双端首个决定生效、重放去重、迟到拒绝、已取消确认不能再批准，以及失败后允许重试；真实飞书双端仍待取证 |
| V13 | 按次历史与步骤 fork | 让同一步骤失败后重试；在客户端查看两次尝试的日志和 diff；再从已有 `output_commit` 的步骤 fork 出新任务 | 两次尝试的 prompt、日志、摘要和 diff 都还在；当前任务只指向最新一次。fork 出的新任务使用源尝试的提交和产物，源目录与源工作树不变。源步骤没有可交接提交时 fork 被拒绝 | 2 | 已实现，待取证 | 自动化测试覆盖重试保留旧尝试、完成后 fork、无提交拒绝 |
| V14 | 任务对话与两类消息 | 先打开一份草稿，确认右侧是可编辑副本；再启动「软件开发」运行，在左侧选中该运行，右侧查看自动消息；待确认时步骤停住并接收用户消息；运行中发送的消息落到当前步骤；再对已完成步骤单独 fork | 左侧一项是草稿、运行或单步任务。草稿右侧可编辑，启动后才进入对话。右侧按时间线出现核心按模板写出的状态句、派发指令和该步 Agent 回复。用户消息立刻出现在对话里，并作用在当前步骤。待确认时步骤停住，自由文本不自动放行。已完成步骤上的消息只记录，fork 仍走单独动作。运行中的消息先记录，当前尝试结束后按 FR-1b 处理 | 2 | 已实现，待取证 | `tests/test_messages.py` 覆盖 messages 表旧库幂等迁移、与 events 同事务写入、固定文案状态句与派发指令模板字段、summary/log/diff 角色回复、草稿拒发、ready/running/awaiting-approval/终态各分支、run 当前步骤绑定、fork 消息及 `/api/messages` 增量读取；客户端左右分栏与对话时间线已接通，待真实交互取证 |

> V4/V5 口径说明：原版测的是 `hermes kanban` 的 `claim` 与依赖/重试；v0.2 改为测**自建编排核心**的对应能力，且依赖核心先写出来。这是方向调整，不是原验证失败后的修正。
>
> 补充自动化证据（不新增 V 编号）：`tests/test_control.py` 覆盖手动取消/重试（取消 ready 任务并级联、取消等待确认时作废 pending 确认与通知、取消 running 后忽略迟到结果、终态拒绝取消、`cancel_run`、失败后重试生成新尝试、拒绝非法重试、HTTP 接口、进行中派发阻止重复领取、取消通知与旧派发未结束时重试不并发、取消终止真实模拟 adapter 进程）；`tests/test_feishu.py` 覆盖飞书连接器离线契约；`tests/test_client_i18n.py` 覆盖中英文键一致、客户端引用的枚举键、静态资源服务与静态文件路径越界/兄弟前缀拒绝；`tests/test_gc.py` 覆盖清理计划保护规则、数据库完成时间与深层文件 mtime、dry-run/apply、删除前事务复查状态与 fork、锁占用、非 0 退出码、dirty 与越界拒绝；`tests/test_worktree.py` 覆盖 worktree 相对 `.git` 指针；`tests/test_context.py` 覆盖上下文包文件、prompt 自动注入与上游产物副本（含尝试号）、单步任务按 `--task` 作用域查询、终态失败/拒绝确认/备注/完成后消息的即时刷新、只读 CLI 查询与范围限制、`inbox` 按任务隔离与缺失范围报错、`/api/context` 接口与参数校验、越界 id/parent 拒绝、用户消息到达后的简报刷新。

**通过门槛（与 `design.md` 第 8 节阶段表一一对应）**：

- 阶段 0：V1、V2、V3、V6 通过并留下证据即可进入阶段 1；不依赖后续验证项。
- 阶段 1：编排核心与 mock 安全链路已能跑，再取证 V4、V5。真实 grok adapter 待 CLI 安装后接通。
- 阶段 2：按 D1/D2 已定口径（第 3 节）随各组件接通取证 V7～V14。V8～V10、V13、V14 可在飞书离线时验证；V11 需要可用的跨 Agent 执行链。
- 任一项不通过，先回头改实现或设计，不写后续阶段的代码。

## 3. 决策项（D1/D2 已于 2026-12-27 拍板；D4 对应阶段 3）

### D1 验收判定（已定，2026-12-27）

- **问题**：acceptance 目前是自然语言，如何判定「完成」？
- **结论**：分层判定——A 脚本为主，C 人工兜底，B 只出意见。
  - **A 脚本化断言**：每步用 `checks` 写命令，由编排核心在步骤的 `output_commit` 临时干净检出上执行，退出码全 0 才算通过；证据（命令、是否通过、输出尾部）写入 `acceptance_evidence`。不采信 Agent 自报，也不以 CLI 退出码 0 放行。`checks` 未通过、超时或无法检出提交记 `check-failed`，走 `retry_policy`，与 `timeout` 分开。
  - **C 人工审**：无 `checks` 的一步走执行后人工验收（`after` / `acceptance`），附 diff、summary。
  - **B LLM 评审**：只作为评审意见写进对话或产物供人参考，不能自行把步骤置为 `completed`；不把验收整段交给 LLM，阶段 3 再议是否增强。
- **约束**：每个步骤至少一条可判定验收项（`checks` 或人工验收项），模板、草稿与启动校验拦截两者皆空的步骤；`checks` 属模板步骤字段，未领取前可改，首次领取后锁定（同 D3）。
- **已实现**：envelope 与核心已有 `checks` / `acceptance_evidence`；`_normalize_steps` 在模板保存、草稿保存/启动及未领取步骤编辑时拦截两者皆空（空白项不算）；`checks` 由核心在 `output_commit` 的临时干净检出上执行，adapter 不再自跑检查，核心会重跑并覆盖 adapter 返回的证据；单条检查超时由配置 `check_timeout_seconds` 控制（默认 60 秒），超时、检出失败或目录缺失均按未通过处理。
- **证据**：`tests/test_acceptance.py` 覆盖空验收拦截（模板/草稿/已启动编辑）、`output_commit` 干净检出、检出失败、超时配置与端到端、忽略 adapter 伪造证据。

### D2 确认恢复（已定，2026-12-27）

- **已定（确认记录与双端）**：执行前、执行后均可等待确认。编排核心持久化 `awaiting-approval` 和唯一 `approval_id`，飞书和客户端共享同一决定；不得用模板配置绕过强制确认。详见 `design.md` 第 7 节。
- **结论（阶段 2 承诺范围）**：阶段 2 的确认闭环只承诺「执行前确认 + 拆段 + 执行后确认」。执行中确认（`during`）默认关闭，仅对经阶段 0 实测证明满足三条的 CLI 逐个开启：能在受限动作前停止并返回具体请求；停后能证明受限动作未发生；获批后能在同一工作树以新尝试安全续跑且不重放整步。
- **拆段优先**：push、删文件、装依赖、扩权限等受限动作，在模板里拆成不含受限动作的普通步骤 + 受限动作步骤（或步骤边界用 `confirm_before`），确认发生在段与段之间，不要求 CLI 运行中途暂停。
- **续跑口径**：CLI 聊天会话不进快照，恢复靠「同一工作树 + 新尝试」。执行中获批后重新领取，派发指令须附 `approval_id`、已批准动作及内容版本、上次已完成进度，并要求幂等（已执行的动作不再执行）。
- **不靠免确认参数**：`--always-approve` / `-y` / `--permission-mode` 只是运行方式，不是授权；安全边界靠工作树隔离、默认 `push: forbidden`、受限动作拆段或由核心/人执行。无法可靠拦截时禁止自动执行，不靠提示词约束。
- **已实现（2026-12-27）**：`during_enabled_workers` 白名单（默认空）控制哪些 worker 可进入执行中确认，未列入的 worker 返回 `awaiting-approval` 时按 `permission-denied` 失败；`push` 约束为 `forbidden` 时拒绝执行中申请；获批续跑为新尝试，prompt 附 `approval_id`、内容版本、已批准动作、上次进度与幂等要求；`push` 续跑始终拒绝；adapter 可解析 CLI JSON 输出中的 `approval_request` / `progress` 并归类 `auth-failed` / `permission-denied` / `agent-error`。模拟 CLI（`adapters/sim_cli.py`）的 `sim:during:<动作>` 能走通等待→获批→续跑，见 `tests/test_cli_sim.py`。
- **仍待**：真实 CLI 尚无任何实现 `approval_request` 与中途拦截，V1～V3 的真实实测未开始；在实测结论出来前 `during_enabled_workers` 保持默认空。逐 CLI 的拦截、幂等、会话恢复实测见 V1～V3。

### D3 流程模型与编辑边界（已定）

- `WorkflowTemplate` 保存模板版本；`WorkflowRun` 保存独立副本，`draft` 不生成任务。启动事务才生成 `StepTask`，`parent` 指向运行；独立单步任务可为 `null`。
- 运行中只可修改 `ready` 且 `first_claimed_at IS NULL` 的后续步骤。核心在保存事务复核运行与步骤 `revision`、依赖和权限，与领取互斥。V8～V10 验证。

### D4 worktree 生命周期

- **候选**：A 验收通过即清理；B 保留 N 天；C 永久保留供复审。
- **已定边界**：软件开发默认 `per_step`、可选 `per_run`，启动后锁定。不得提前清理共用工作树或仍被下游引用的提交和产物。保留期限从整次运行结束、交接完成后计算，diff / summary / log 按尝试单独留存。仍被历史尝试或 fork 引用的产物不得清理。
- **影响**：磁盘占用与复审能力。
- **当前工具（不替代 D4 决策）**：`python3 -m tloom gc [--days N] [--apply]`，默认只输出计划（dry-run）；只处理 `worktrees_root/<repo>/<leaf>` 下已结束任务对应的 clean 工作树，保护活跃、fork 源、孤立目录和近期工作树；年龄取任务 `updated_at` / 运行 `ended_at` 与工作树内全部文件最新 mtime 的较晚者。`--apply` 先独占调度锁再重新生成计划，并在每项删除前于事务内复查任务仍为终态、未被 fork 引用且仍超期；dirty 工作树与越出 `worktrees_root` 的路径会被拒绝，随后执行 `git worktree prune`；任一项失败时命令返回非 0。自动清理尚未开启。

## 4. 设计细化草案（供评审，未定稿）

### 4.1 步骤任务状态机

下列状态只用于已启动的步骤及独立单步任务。`draft` 属于运行实例，不能被领取。实例进度和终态按 `design.md` 第 1a 节聚合。

```
插入 → ready（前置已不再完成则直接 failed / dependency-failed）
ready → claimed → running → completed（验收与必要确认均通过）
claimed → awaiting-approval（执行前）
running → awaiting-approval（执行中默认关闭，或执行后；D2）
awaiting-approval → ready（执行前/中获批，重新领取，不清除首次领取时间）
awaiting-approval → completed（执行后获批且验收通过，不重跑 Agent）
awaiting-approval → cancelled（拒绝）
ready / claimed / running / awaiting-approval → cancelled（手动取消）
claimed / running → ready（租约到期回收；回收超限 → failed）
running → ready（失败或超时且 retry_policy 允许，扣一次重试，不级联）
running → failed（执行失败且不可再试）或 timeout（超时且不可再试）
ready → failed（前置不再完成，同事务级联 dependency-failed）
failed / timeout / cancelled → ready（手动重试；前置全部已完成，含前置恢复后手动重试 dependency-failed）
```

| 状态 | 含义 | 触发方 |
|---|---|---|
| `ready` | 排队等候，依赖全部完成才可领取；重试、租约回收或执行前/中获批后也可回到此状态，不能据此推断从未开始 | 编排核心 |
| `claimed` | 持锁原子领取并写入租约，首次领取同时写 `first_claimed_at` | 编排核心 |
| `running` | adapter 执行中，带租约 | 适配层 |
| `awaiting-approval` | 方案、权限、push、删文件、装依赖或模板确认点等待确认（D2）；飞书或客户端确认；**不带租约，不因到期被重新派发** | 编排核心 |
| `completed` | acceptance 判定通过（D1）且所有必要确认已通过 | 编排核心 |
| `failed` | **执行失败**且 `retry_policy` 留空或余量已尽才写成此态（「不再完成」）并同事务级联；余量还在则同事务回 `ready`、次数减一、不进此态。另含租约收回次数超限、以及前置「不再完成」引发的级联（`dependency-failed`，不参与自动重试）；这两种不参与 retry 回退 | adapter 回报 / 编排核心（级联与回退同事务） |
| `timeout` | **CLI 运行超过 `timeout_minutes`** 且 `retry_policy` 留空或余量已尽写成此态（「不再完成」、同事务级联，前置保持 `timeout` 不改成 `failed`）；与租约回收是两条独立路径。余量还在则同事务回 `ready`、次数减一、不留此态 | 编排核心 |
| `cancelled` | 用户手动取消或审批拒绝；取消时释放租约、作废待处理确认与相关通知并级联依赖 | 编排核心根据有效决定或手动取消写入 |

手动取消只接受 `ready` / `claimed` / `running` / `awaiting-approval`；`cancel_run` 取消运行中所有可取消步骤；已终止或草稿拒绝取消。取消运行中的任务会通知调度器终止对应 adapter 进程组；调度器按任务登记进行中的派发，旧派发未结束时不会再次领取或派发同一任务；重试回到 `ready` 后若旧进程仍在退出会等待其结束再开始。手动重试只接受 `failed` / `timeout` / `cancelled`，且要求前置已完成；`dependency-failed` 不自动重试，但前置全部完成后可手动重试。重试回到 `ready`、清除错误并生成新尝试。终态后迟到的执行结果被忽略，调度器回写异常使用派发时的尝试号。覆盖见 `tests/test_control.py`。

租约回收由**重新启动的调度进程**执行，崩溃的进程自己不会回收；收回次数有上限，超限进 `failed`，避免必崩任务永远 `running → ready`。执行失败与超时是两条独立路径，终态分成两个：执行失败且 `retry_policy` 留空或余量已尽写 `failed`；CLI 超过 `timeout_minutes` 且留空或余量已尽写 `timeout`（前置保持 `timeout`，不改成 `failed`）；两者都是「不再完成」，在同一事务级联依赖。余量还在时，无论失败还是超时，都同事务回到 `ready`、由编排核心把次数减一，不级联，也不把这次尝试留在 `failed` / `timeout`。不参与这次回退的两类：`dependency-failed` 不自动重试（前置全部完成后可手动重试）；租约收回超限进的 `failed` 只看租约收回次数、不看 `retry_policy` 的余量（这是两个独立的计数，前者与此处的重试次数无关）。

### 4.2 adapter result 契约

统一 `dispatch(envelope) -> result`，result 建议形态：

```
result:
  status: success | failed | timeout | awaiting-approval
  exit_code: int | null
  artifacts: { diff, summary, log }
  output_commit: string | null  # 代码交接的本地提交；无改动时透传输入版本
  approval_request: null        # 需中途确认时返回具体动作、内容版本与恢复位置（D2：仅对实测通过拦截与幂等续跑的 CLI 启用）
  acceptance_evidence: []        # 供 D1 判定
  error: { type, message } | null
```

错误分类（便于重试与统计）：`cli-unavailable` / `auth-failed` / `permission-denied` / `timeout` / `worktree-conflict` / `agent-error` / `check-failed` / `dependency-failed`（级联所致，不自动重试；前置全部完成后可手动重试）。

adapter 只返回 result，**回写任务表由编排核心完成**；adapter 不持有数据库、不持有任务状态、不等待审批、不判定验收。

### 4.3 信封与运行时字段

| 字段 | 用途 | 实施阶段 |
|---|---|---|
| `depends_on` | 依赖任务 id 列表 | 阶段 1 字段即存在；无依赖的任务留空，由领取谓词跳过，V5 验证谓词本身 |
| `checks` | 验收检查命令，由核心在 `output_commit` 干净检出上执行（D1） | 已实现：空验收校验、干净检出执行、`check_timeout_seconds` 超时配置 |
| `retry_policy` | 次数、退避、可重试错误类型 | 可留空；留空即无重试余量，进 `failed` / `timeout` 不回 `ready` |
| `lease_recovery_count` | 任务表运行时字段（**非 envelope**）：租约收回次数，超限进 `failed` | 随编排核心实现，V4 取证 |
| `first_claimed_at` / `revision` | 首次领取标记、版本冲突检查；核心维护，禁止客户端覆盖 | 阶段 1 记录，阶段 2 用 V10 验证 |
| `worktree_mode` / `input_commit` / `inputs` | 由运行配置与上游结果确定工作树策略、固定提交和产物引用 | 阶段 2，V11 |
| `approval_id` | 核心生成，绑定任务、步骤版本、时机、具体动作及内容版本；两端共用 | 阶段 2，V7、V12 |
| `attempt` | 本次派发序号；每次尝试对应独立产物目录和 `attempts` 行 | 阶段 2，V13 |
| `forked_from_task_id` / `forked_from_attempt` | fork 出的新任务记录来源；源尝试目录保持只读 | 阶段 2，V13 |

并发上限另以配置值 `max_concurrent`（默认 `3`；「2～3」是 NFR-3 的运行建议）表示，不写死在领取谓词里；`lease_recovery_count` 与它一样属于任务表/编排核心，不属于 envelope。

对话另存在 `messages` 表，按左侧一项追加：运行用 `run_id` 归并各步，单步任务用自身 `task_id`。它记录模板自动消息、角色回复和用户干预消息，阶段 2 用 V14 取证。`events` 继续保留给恢复和核对。

### 4.4 验收与审批的接口约定

- **验收**：adapter 不执行验收检查也不产出 `acceptance_evidence`，只返回退出码、产物与 `output_commit`；`checks` 由编排核心在 `output_commit` 的临时干净检出上执行，判定逻辑在核心，保持 adapter 无状态。脚本覆盖不了的自然语言验收走人工确认，LLM 评审只出意见。
- **确认**：到达确认点后步骤停住，对话等待用户输入。只有核心能原子处理仍为 `pending` 的有效请求。首次有效决定生效；用户自由文本只作说明，不自动放行。过期、内容变化和重复回复不放行新动作。等待期间不持有租约，重启后按确认记录恢复（V7、V12）。
- **客户端**：只调用编排核心接口，不写 SQLite，不依赖 Hermes。可保存草稿和修改从未被领取的后续步骤（V8～V10）。左右分栏后，右侧读取任务对话，底部发送用户干预消息（V14）。
- **智能调用无副作用**：文本进、结构化结果出，不得放开工具，避免控制面泄漏到建任务环节；提案落库前由编排进程按 schema 与策略白名单校验。

## 5. 与既有文档的对齐

- 三份文档已同步至 v0.3，编排核心、客户端与确认通道以 `requirements.md` / `design.md` 的新结论为准。
- 第 2 节的 V1～V14 与 `design.md` 第 8 节阶段表一一对应；第 3 节记录决策与开放问题；第 4 节为细化草案。
- 未变的原结论继续有效：MCP/ACP 不做编排、不上 n8n/Dify、不追求跨工具续会话、git worktree 隔离、危险动作须确认、不另写会自由决策的 AI 总调度器。
- 2026-12-25 补充：任务上下文、按次历史和步骤 fork 以 `requirements.md` 的 FR-2a 与 `design.md` 第 6 节为准。历史保存用 SQLite 索引加按尝试分开的文件。V13 取证。
- 2026-12-25 补充：客户端布局、任务对话和两类消息以 `requirements.md` 的 FR-1b 与 `design.md`「客户端布局与任务对话」为准。自动消息由编排核心按模板固定字段写出并转发。V14 取证。

## 6. 下一步

1. 阶段 0：按 V1/V2/V3/V6 取证（含 D2 的逐 CLI 拦截、幂等、会话恢复实测）。
2. 阶段 1：编排核心与 mock 安全链路已能跑，取证 V4/V5。真实 grok adapter 待 CLI 安装后接通。
3. 阶段 2：按 D1/D2 已定口径（第 3 节）实现独立入口、客户端、流程模型、双端确认、跨 Agent 交接、按次历史和步骤 fork，补齐其余 adapter，并补齐 D2 剩余的真实 CLI 执行中拦截（`approval_request`）与阶段 0 实测，取证 V7～V13。客户端左右分栏、任务对话和两类消息按 FR-1b 实现，取证 V14。阶段 2 的完整取证范围是 V7～V14。
4. 把结果填入「证据」列。
5. 当前状态：编排核心、mock adapter、本机接口和左右分栏客户端已落地，任务对话和两类消息已实现（V14 自动化测试覆盖，待真实使用取证）。手动取消/重试、客户端中英文切换、飞书连接器离线契约测试、保守 `gc` 清理与 worktree 相对 `.git` 修复均已落地并有测试。真实 grok / agy / codebuddy CLI 仍未安装；模拟 CLI 已覆盖 adapter 通路与执行中续跑，但不替代 V1～V3 真实冒烟；阶段 0 冒烟脚本可在安装并登录 CLI 后直接运行。跨步骤共享上下文（上下文包、prompt 自动注入、只读查询命令/接口与 `tloom-ctx.cmd`）已落地并有自动化测试，真实 CLI 从 Windows 侧读取共享目录与调用包装脚本待实测；`.context` 与包装脚本目前不自动清理。
