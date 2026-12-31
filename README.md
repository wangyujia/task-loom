# tloom

本机确定性编排核心。第一版按 `docs/` 的 v0.3 讨论稿实现，后续再修正。

## 启动

在 WSL 中：

```bash
cd /mnt/c/code/task-loom
python3 -m tloom serve
```

在 Windows 中双击 `C:\code\task-loom\build\client\windows\tloom.exe` 打开客户端。也可以运行：

```powershell
powershell -File C:\code\task-loom\client\launch.ps1
```

客户端是 WebView2 窗口程序。核心未启动时，它会在 WSL 中拉起核心。窗口只打开 `http://127.0.0.1:7420/`。关掉窗口不会停止编排核心。

若还没有这个 exe，先构建：

```powershell
cd C:\code\task-loom\client\host
$env:CGO_ENABLED = "0"
New-Item -ItemType Directory -Force -Path C:\code\task-loom\build\client\windows | Out-Null
go build -ldflags "-H windowsgui" -o C:\code\task-loom\build\client\windows\tloom.exe .
```

客户端地址：`http://127.0.0.1:7420/`。核心默认只监听本机回环地址。

库文件和进程锁在 WSL 的 `~/.tloom/`，不放 `/mnt/c`。若仍有旧目录 `~/.task-loom/`，核心启动时会迁到 `~/.tloom/`。

## 第一版约定

- 编排核心是单进程 SQLite 状态机，adapter 只返回 result。
- 模板、草稿、启动、未领取步骤编辑、双端确认已接通。
- 启动时校验目标、仓库、起始提交和工作树策略；工作树策略只能是 `per_step` 或 `per_run`。
- 软件开发模板默认 `per_step`，可改为 `per_run`。
- 客户端可查看单步任务，以及各步失败原因、日志、摘要和 diff。
- 客户端已改为左右分栏：左侧按草稿、进行中运行、已结束运行和单步任务分组；草稿右侧显示可编辑副本，启动后右侧显示按步骤/尝试排列的任务对话。模板维护单独入口，图标在系统设置左边；新建运行和单步提交单独对话框，图标在左侧任务列表旁边；语言和主题放在「系统设置」对话框（语言与主题只存客户端本地，不写任务库）。对话含核心按模板固定字段写出的状态句、派发指令和角色回复，以及底部发送的用户干预消息。
- `messages` 表与 `events` 在状态变化同一事务写入，由 `/api/messages` 的 GET/POST 供客户端读写，客户端不直接写 SQLite。用户消息按当前步骤状态处理：未领取与运行中先记录并在随后派发时并入 prompt；等待确认与终态只记入对话；草稿阶段不允许发送。自由文本不自动当成同意或拒绝，放行仍走带 `approval_id` 的明确决定。轮询刷新不会覆盖正在输入的内容。
- 待确认卡片内嵌在对话中，各次尝试的 prompt、日志、摘要、diff 与失败原因可展开查看；fork 是针对已完成且有可交接提交步骤的独立按钮。
- 非代码步骤在目标仓库目录执行，prompt 包含仓库路径。
- 验收判定（D1）：有 `checks` 时由核心在 `output_commit` 的临时干净检出上执行判定，未通过、超时或无法检出记 `check-failed` 走重试，单条超时由 `check_timeout_seconds` 配置（默认 60 秒）；无脚本检查时走人工验收确认；模板、草稿与启动校验拦截 `acceptance` 与 `checks` 都为空的步骤；LLM 评审只出意见、不决定状态。
- 确认恢复（D2）：阶段 2 承诺执行前、执行后与拆段；执行中确认默认关闭，仅对实测通过拦截与幂等续跑的 CLI 开启。CLI 免确认参数不替代审批；无法可靠拦截时禁止自动 push / 删文件 / 装依赖，不重放整步。
- 执行中确认：仅当 worker 在 `during_enabled_workers`（默认空）白名单内且 `approval_request` 通过约束校验时才进入等待；`push` 约束为 `forbidden` 时直接拒绝申请。获批后重新领取为新尝试，派发指令附 `approval_id`、内容版本、已批准动作、上次进度与幂等要求；`push` 续跑始终拒绝。
- 模拟 CLI：配置 `simulate_cli: true`（或环境变量 `TLOOM_SIMULATE_CLI=1`）时，`grok` / `agy` / `codebuddy` / `hermes` 调用改走 `adapters/sim_cli.py`，用于没有真实 CLI 时验证 adapter 通路与客户端流程。任务目标里的 `sim:edit`、`sim:noop`、`sim:check-flags`、`sim:fail`、`sim:auth`、`sim:denied`、`sim:during:<动作>`、`sim:sleep:<秒>` 触发对应场景。模拟结果只证明 adapter 通路，不作为 V1/V2/V3 真实冒烟证据。
- 共享上下文（三层，`tloom/context.py`）：① 派发前核心自动生成上下文包并注入 prompt，包含运行简报路径、当前任务说明、步骤报告目录、Windows 可读的上游产物副本路径，以及运行上下文摘要（步骤进展与摘要、近期确认及备注、用户干预消息、当前步骤上次错误）；② 共享运行目录在 `C:\code\.worktrees\.context\<run_id 或 single-<task_id>>\`（`brief.md`、`tasks/`、`reports/`、`artifacts/`），放在工作树之外不污染 git，启动运行、消息写入和状态变化时自动刷新；③ 只读查询：`python3 -m tloom context show|brief|search|inbox`、`GET /api/context?run_id=|task_id=|q=|inbox=1`，以及自动生成的 Windows 包装 `C:\code\.worktrees\tloom-ctx.cmd`。查询以只读方式打开 SQLite，不写任务库、不触发动作；`search` 必须指定 `--run` / `--task` 或 `--all`，默认只查当前运行，跨历史需显式 `--all`，结果有长度与条数限制。prompt 会直接给出这些文件和查询命令（模板运行步骤用 `--run <run_id>`，单步任务用 `--task <task_id>`；`--run single-<task_id>` 也兼容），worker 无需直接访问 SQLite。上下文包在事务提交后同步刷新，写入采用临时文件替换，失败只降级不影响任务状态。
- 手动取消与重试：`POST /api/runs/{id}/cancel` 取消运行中尚未结束的步骤；`POST /api/tasks/{id}/cancel` 取消 `ready` / `claimed` / `running` / `awaiting-approval` 的任务，取消时释放租约、作废待处理确认与相关通知并级联依赖；`POST /api/tasks/{id}/retry` 仅允许 `failed` / `timeout` / `cancelled` 且前置已完成的任务回到 `ready`；依赖级联的 `dependency-failed` 不自动重试，前置全部完成后可手动重试。客户端在运行和步骤上提供对应按钮（仅在前置已完成时显示重试），取消前确认。
- 客户端语言默认跟随系统，选项参考 NAS PC Client；界面文案目前在简体中文 / English 之间切换，静态文本、动态状态、消息类型、确认时机/动作、工作树模式与尝试产物标题都走 `client/i18n.js`，选择只存客户端本地，不写任务库；核心写入的对话正文与接口错误消息仍为中文。切换语言不会覆盖正在编辑的草稿内容。「跟随系统」主题会响应系统配色变化；确认、取消、重试、fork、消息发送、运行/模板/单步提交等写入操作在请求期间会禁用操作按钮，避免重复提交。
- 飞书连接器支持离线契约测试（`tests/test_feishu.py`）：本地 fake 服务器覆盖 token 缓存、通知发送、审批解析、双端首个决定、重试与入站去重；真实飞书收发仍待取证。
- 工作树双端可读：在 WSL 中创建或复用 worktree 时，会把 worktree 侧 `.git` 里的 `gitdir:` 改为相对路径，避免 Windows git / CLI 无法解析 `/mnt/c/...` 绝对路径。
- 工作树默认仍保留不清理（D4 拍板前的落地默认）。提供保守清理命令 `python3 -m tloom gc`（可加 `--days N`，默认 7 天）：默认 dry-run 只输出计划；工作树年龄按任务/运行完成时间与工作树内全部文件最新 mtime 的较晚者计算，保护活跃、fork 源、孤立和近期工作树。加 `--apply` 才会删除：先独占调度锁，重新生成计划，并在删除每项前复查任务仍为终态、未被 fork 引用且仍超期；dirty 工作树与越出 `worktrees_root` 的路径会被拒绝，任一项失败时返回非 0 退出码。
- `grok` / `agy` / `codebuddy` 未安装或未登录时，对应任务失败并记录 `cli-unavailable` 或认证错误。测试使用 `mock` adapter。
- 阶段 0 冒烟：在 WSL 中运行 `bash scripts/phase0_smoke.sh`，自动检查 V1/V2/V3 CLI 并执行 V6 跨 WSL/Windows worktree 检查；日志写入 `phase0-evidence/`（已忽略，不入库）。缺少 CLI 或关键检查命令失败时返回退出码 1，并在摘要中分别统计跳过数与失败数；`node --version` 与 V6 的 CLI `--version` 属辅助探测，仅记录不计入失败。V6 在 `C:\code` 与 `C:\code\.worktrees` 下创建的临时仓库和 worktree 默认在脚本退出时自动删除；加 `--keep` 可保留供人工检查。

## 测试

```bash
cd /mnt/c/code/task-loom
python3 -m unittest discover -s tests -v
```
