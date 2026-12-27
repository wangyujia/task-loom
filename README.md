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
- 客户端已改为左右分栏：左侧按草稿、进行中运行、已结束运行和单步任务分组；草稿右侧显示可编辑副本，启动后右侧显示按步骤/尝试排列的任务对话。模板维护、新建运行、单步提交、语言和主题放在「系统设置」对话框（语言与主题只存客户端本地，不写任务库）。对话含核心按模板固定字段写出的状态句、派发指令和角色回复，以及底部发送的用户干预消息。
- `messages` 表与 `events` 在状态变化同一事务写入，由 `/api/messages` 的 GET/POST 供客户端读写，客户端不直接写 SQLite。用户消息按当前步骤状态处理：未领取与运行中先记录并在随后派发时并入 prompt；等待确认与终态只记入对话；草稿阶段不允许发送。自由文本不自动当成同意或拒绝，放行仍走带 `approval_id` 的明确决定。轮询刷新不会覆盖正在输入的内容。
- 待确认卡片内嵌在对话中，各次尝试的 prompt、日志、摘要、diff 与失败原因可展开查看；fork 是针对已完成且有可交接提交步骤的独立按钮。
- 非代码步骤在目标仓库目录执行，prompt 包含仓库路径。
- 验收判定（D1）：有 `checks` 时由核心在 `output_commit` 的临时干净检出上执行判定，未通过、超时或无法检出记 `check-failed` 走重试，单条超时由 `check_timeout_seconds` 配置（默认 60 秒）；无脚本检查时走人工验收确认；模板、草稿与启动校验拦截 `acceptance` 与 `checks` 都为空的步骤；LLM 评审只出意见、不决定状态。
- 确认恢复（D2）：阶段 2 承诺执行前、执行后与拆段；执行中确认默认关闭，仅对实测通过拦截与幂等续跑的 CLI 开启。CLI 免确认参数不替代审批；无法可靠拦截时禁止自动 push / 删文件 / 装依赖，不重放整步。
- 执行中确认：仅当 worker 在 `during_enabled_workers`（默认空）白名单内且 `approval_request` 通过约束校验时才进入等待；`push` 约束为 `forbidden` 时直接拒绝申请。获批后重新领取为新尝试，派发指令附 `approval_id`、内容版本、已批准动作、上次进度与幂等要求；`push` 续跑始终拒绝。
- 模拟 CLI：配置 `simulate_cli: true`（或环境变量 `TLOOM_SIMULATE_CLI=1`）时，`grok` / `agy` / `codebuddy` / `hermes` 调用改走 `adapters/sim_cli.py`，用于没有真实 CLI 时验证 adapter 通路与客户端流程。任务目标里的 `sim:edit`、`sim:noop`、`sim:check-flags`、`sim:fail`、`sim:auth`、`sim:denied`、`sim:during:<动作>`、`sim:sleep:<秒>` 触发对应场景。模拟结果只证明 adapter 通路，不作为 V1/V2/V3 真实冒烟证据。
- 工作树第一版保留不清理。这是 D4 拍板前的落地默认。
- `grok` / `agy` / `codebuddy` 未安装或未登录时，对应任务失败并记录 `cli-unavailable` 或认证错误。测试使用 `mock` adapter。

## 测试

```bash
cd /mnt/c/code/task-loom
python3 -m unittest discover -s tests -v
```
