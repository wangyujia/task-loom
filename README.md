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
- 讨论稿已约定下一版客户端为左侧列出草稿、运行和单步任务。草稿右侧显示可编辑副本；启动后右侧显示该项对话。模板和语言等放进系统设置。对话含模板自动触发的消息和用户干预消息。运行中的用户消息作用在当前步骤。自动消息由编排核心按模板固定字段写出并转发给下一步 Agent。待确认时步骤停住，等待用户输入；自由文本不自动当成同意或拒绝。这些界面和消息接口尚未实现。
- 非代码步骤在目标仓库目录执行，prompt 包含仓库路径。
- 无脚本检查时，第一版走人工验收确认。这是 D1 拍板前的落地默认，不是最终验收方案。
- CLI 无法可靠中途拦截时，第一版禁止自动 push / 删文件 / 装依赖，不重放整步。这是 D2 的落地退路。
- 工作树第一版保留不清理。这是 D4 拍板前的落地默认。
- `grok` / `agy` / `codebuddy` 未安装或未登录时，对应任务失败并记录 `cli-unavailable` 或认证错误。测试使用 `mock` adapter。

## 测试

```bash
cd /mnt/c/code/task-loom
python3 -m unittest discover -s tests -v
```
