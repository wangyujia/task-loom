# task-loom 落地缺口与前置清单

对应 `requirements.md` 与 `design.md`。目标：把「从蓝图到可运行」之间的缺口显式化，并与 `design.md` 第 8 节的阶段表一一对应。

- 版本：v0.2（讨论稿）
- 日期：2026-12-17
- 状态：待逐项验证与决策
- 约定（v0.2 更新）：原「只增补、不改写既有结论」的约束已解除。本轮三份文档已同步做方向调整：编排核心由 `hermes kanban` 改为自建确定性状态机。凡未核实的事实、未拍板的决策，仍一律标注状态，不写成既定事实；冲突时以本轮 `requirements.md` / `design.md` 的新结论为准。

## 1. 现状判定

- **文档**：三份文档已同步至 v0.2，编排核心归属已定（自建），Hermes 只做入口和回推；智能调用由编排进程在状态机之外发起、可替换、不落库。
- **代码**：0 行。未安装任何 CLI、未编写任何 adapter、未编写编排核心。
- **链路**：仅「飞书入口」验证过；编排核心（状态机、原子领取、依赖、重试、租约）尚未实现；适配层与执行引擎全部空白。
- **结论**：当前设计能支撑「单任务派发」的讨论，尚不能支撑「编排」。

三道坎（v0.2 更新）：

1. **地基未验证**——阶段 0 尚未开始，CLI 与跨 WSL/Windows 路径建立在「应该支持」之上。
2. **编排核心待实现**——v0.2 已决定自建状态机，不再依赖 `hermes kanban` 的并发语义；自建实现本身尚未写、未取证。这是**主动方向调整**，不是 kanban 被验证为不可用（其并发语义始终未测）。
3. **闭环缺决策**——验收判定（D1）、审批等待机制（D2）未定，挡住阶段 2 的自动闭环；`parent` 语义（D3）阶段 1 保持 `null` 即可，worktree 生命周期（D4）对应阶段 3。都不挡阶段 0。

## 2. 验证清单（按阶段取证）

| 编号 | 验证项 | 方法 | 通过标准 | 阶段 | 状态 | 证据 |
|---|---|---|---|---|---|---|
| V1 | grok CLI 安装与 headless 冒烟 | 安装后 `grok --version` + 临时目录跑一条 `grok -p` | 版本可查；单条 prompt 非 `Cancelled`；确认 `--no-auto-update`、`--output-format json` 可用；记录 `--always-approve` / `--permission-mode` 实际行为 | 0 | 未开始 | 待填 |
| V2 | agy CLI 安装与输出格式 | `agy --help` + 一条 `-p` 冒烟 | 确认是否存在 `--output-format`；若无，明确 adapter 自行封装 JSON 的方式 | 0 | 未开始 | 待填 |
| V3 | codebuddy CLI 安装与 `-y` 行为 | `codebuddy --help` + `-p "echo ok" -y` | 确认 `-y` 免交互范围；确认 Windows PATH 的 node 能驱动 CLI，或确定用 `cmd.exe` 包装 | 0 | 未开始 | 待填 |
| V6 | 跨 WSL / Windows 调用链 | `C:\code` 建测试仓库，从 WSL 建 worktree 到 `C:\code\.worktrees\`，经 `cmd.exe` 调一个 CLI | `git status` 无 filemode 噪音；diff 无 CRLF 噪音；路径转换正确 | 0 | 未开始 | `.gitattributes` 已就位 |
| V4 | 自建编排核心的领取、租约回收与并发上限 | WSL 本机 SQLite + `flock`：起第二个调度进程抢锁；并发触发领取；模拟进程在 `claimed` / `running` 中崩溃后由重启的调度进程回收；把持有有效租约的任务填到 `max_concurrent` 后再取新任务 | 第二进程被锁挡住并退出；同一任务只被领取一次；到期租约的任务回到 `ready` 而非 `timeout`（超限则 `failed`）；占满 `max_concurrent`（默认 `3`）后同一条领取事务不再取出新任务，`awaiting-approval` 不占名额 | 1 | 未开始 | 待填 |
| V5 | 自建编排核心的依赖与重试与级联 | 建有依赖的任务；分别模拟前置可重试、前置变为「不再完成」、插入时前置已「不再完成」、`depends_on` 成环、以及 `depends_on` 指向不存在的 id | 前置尚可重试（`failed` / `timeout` 按 `retry_policy` 有余量、同事务回 `ready` 且次数减一）时，依赖保持 `ready` 且不被派发；前置变为「不再完成」时，同一事务内所有 `ready` 的直接/间接依赖变为 `failed`（`dependency-failed`）；插入时前置已「不再完成」则新任务直接 `failed`；成环或指向不存在 id 的插入被拒绝 | 1 | 未开始 | 待填 |
| V7 | 飞书审批往返不变式 | 阶段 2 接通飞书入站/出站后，对一次危险动作请求用匹配与不匹配的回复各测一次；具体步骤随 D2 最终选定的机制（挂起或拆段）写 | 匹配「任务 id + 具体动作」的回复才放行 push / 删文件 / 装依赖，不匹配的回复不得放行；状态变化能回推飞书 | 2 | 未开始 | 待填 |

> V4/V5 口径说明：原版测的是 `hermes kanban` 的 `claim` 与依赖/重试；v0.2 改为测**自建编排核心**的对应能力，且依赖核心先写出来。这是方向调整，不是原验证失败后的修正。

**通过门槛（与 `design.md` 第 8 节阶段表一一对应）**：

- 阶段 0：V1、V2、V3、V6 留下证据即可进入阶段 1；阶段 0 不被 V4/V5/V7 挡住。
- 阶段 1：先写编排核心与 grok adapter、跑通本地夹具安全链路，再取证 V4、V5。
- 阶段 2：飞书入站/出站接通后取证 V7；D1/D2 在阶段 2 前拍板即可，不挡阶段 0。
- 任一项不通过，先回头改实现或设计，不写后续阶段的代码。

## 3. 待决策项（D1/D2 挡阶段 2；D3 阶段 1 保持 `parent: null`；D4 对应阶段 3；都不挡阶段 0）

### D1 验收判定（机器可判断）

- **问题**：acceptance 目前是自然语言，如何判定「完成」？
- **候选**：
  - A 脚本化断言——acceptance 附带可执行的 check 命令/脚本，全部通过才算完成
  - B LLM 评审——把 diff + acceptance 交给评审 agent，输出结构化结论
  - C 人工审——产出 diff 摘要，人工确认
- **建议**：阶段 1 只记录退出码与产物，不做验收判定（因 D1 未拍板）；脚本化判定从阶段 2、D1 拍板之后开始——能脚本化的检查留在编排核心的状态机内判定，脚本覆盖不了的才进智能调用或人工。B 作为阶段 3 增强。验收判定**不整段交给 LLM**。
- **影响**：决定 envelope 是否增加 `checks` 字段，以及 result 是否承载 `acceptance_evidence`。

### D2 审批等待机制

- **问题**：push / 删文件 / 装依赖要回飞书等人确认，等待态如何挂起与恢复？
- **不变式（已定）**：用户回复须对上**任务 id 与具体动作**（push / 删文件 / 装依赖）才放行，不匹配不放行。
- **候选（仍未定）**：
  - A 状态机——编排核心把任务置为 `awaiting-approval` 并挂起，经出站契约推飞书，用户回复后恢复或取消
  - B 任务拆段——执行段产出 diff 后结束；审批通过后新建「提交段」任务
  - C 全程人工——危险动作不自动化，只留手工入口
- **建议**：A，与小步提交配合；B 作为复杂场景退路。具体选择决定 V7 的步骤写法，不在清单里先定死。
- **影响**：决定编排核心任务表的字段、状态机与飞书往返契约；不依赖 Hermes skill 的等待/恢复实现。

### D3 parent 字段语义

- **问题**：是否用于子任务拆分与回溯？
- **候选**：A 仅回溯；B 支持拆分与聚合；C 暂不启用。
- **建议**：阶段 1 保留字段并设为 `null`，阶段 2 再定。
- **影响**：`parent` 是否表示子任务的拆分与聚合，进而决定是否需要在状态机中维护父子关系。

### D4 worktree 生命周期

- **候选**：A 验收通过即清理；B 保留 N 天；C 永久保留供复审。
- **建议**：A，但 diff / summary / log 产物单独留存，复审靠产物而非 worktree。
- **影响**：磁盘占用与复审能力。

## 4. 设计细化草案（供评审，未定稿）

### 4.1 任务状态机

```
落库即 ready（与插入同一事务，无 created 持久状态）；
前置已有「不再完成」时落库直接 failed（dependency-failed）
       ready → claimed → running ─┬→ awaiting-approval ─┬→ running → completed
         ↑   │  │        │                               └→ cancelled
         │   │  │        └─ 租约到期 → ready（重启的调度进程收回；收回次数超限 → failed）
         │   │  ├─ 失败且 retry_policy 有余量 → ready（同事务、次数减一、不级联）
         │   │  ├─ 失败且余量已尽 → failed（不再完成、同事务级联）
         │   │  ├─ 超时且 retry_policy 有余量 → ready（同上，不留 timeout）
         │   │  └─ 超时且余量已尽 → 保持 timeout（不再完成、同事务级联，不改 failed）
         │   └─ 依赖变为「不再完成」→ failed（dependency-failed，同事务级联）

claimed 与 running 都带租约、都适用上面那条收回边；
awaiting-approval 不带租约，不因到期被重新派发；
不变式：前置尚未 completed 时，依赖任务只应处于 ready 或已被级联为 failed，
不进入 claimed / running，因此级联只需处理 ready 的任务
```

| 状态 | 含义 | 触发方 |
|---|---|---|
| `ready` | 提案校验后落库即为此状态（与插入同一事务，无 `created` 持久状态）；`depends_on` 里已有「不再完成」的前置时，插入事务直接写 `failed`（`dependency-failed`）。可领取，租约回收后、按 `retry_policy` 有余量时也回到这里。worker 已在落库时写入任务字段，不是独立状态 | 编排进程落库 / 编排核心回收 |
| `claimed` | 单进程持锁原子领取成功，写入租约 | 编排核心 |
| `running` | adapter 执行中，带租约 | 适配层 |
| `awaiting-approval` | 危险动作等待飞书确认（D2）；**不带租约，不因到期被重新派发** | 编排核心 |
| `completed` | acceptance 判定通过（D1） | 编排核心 |
| `failed` | **执行失败**且 `retry_policy` 留空或余量已尽才写成此态（「不再完成」）并同事务级联；余量还在则同事务回 `ready`、次数减一、不进此态。另含租约收回次数超限、以及前置「不再完成」引发的级联（`dependency-failed`，永不重试）；这两种不参与 retry 回退 | adapter 回报 / 编排核心（级联与回退同事务） |
| `timeout` | **CLI 运行超过 `timeout_minutes`** 且 `retry_policy` 留空或余量已尽写成此态（「不再完成」、同事务级联，前置保持 `timeout` 不改成 `failed`）；与租约回收是两条独立路径。余量还在则同事务回 `ready`、次数减一、不留此态 | 编排核心 |
| `cancelled` | 用户取消或审批拒绝 | 入口层 |

租约回收由**重新启动的调度进程**执行，崩溃的进程自己不会回收；收回次数有上限，超限进 `failed`，避免必崩任务永远 `running → ready`。执行失败与超时是两条独立路径，终态分成两个：执行失败且 `retry_policy` 留空或余量已尽写 `failed`；CLI 超过 `timeout_minutes` 且留空或余量已尽写 `timeout`（前置保持 `timeout`，不改成 `failed`）；两者都是「不再完成」，在同一事务级联依赖。余量还在时，无论失败还是超时，都同事务回到 `ready`、由编排核心把次数减一，不级联，也不把这次尝试留在 `failed` / `timeout`。不参与这次回退的两类：`dependency-failed` 永不重试；租约收回超限进的 `failed` 只看租约收回次数、不看 `retry_policy` 的余量（这是两个独立的计数，前者与此处的重试次数无关）。

### 4.2 adapter result 契约

统一 `dispatch(envelope) -> result`，result 建议形态：

```
result:
  status: success | failed | timeout | awaiting-approval
  exit_code: int | null
  artifacts: { diff, summary, log }
  acceptance_evidence: []        # 供 D1 判定
  error: { type, message } | null
```

错误分类（便于重试与统计）：`cli-unavailable` / `auth-failed` / `permission-denied` / `timeout` / `worktree-conflict` / `agent-error` / `check-failed` / `dependency-failed`（级联所致，永不重试）。

adapter 只返回 result，**回写任务表由编排核心完成**；adapter 不持有数据库、不持有任务状态、不等待审批、不判定验收。

### 4.3 envelope 建议增补字段

| 字段 | 用途 | 阶段 1 |
|---|---|---|
| `depends_on` | 依赖任务 id 列表 | 阶段 1 字段即存在；无依赖的任务留空，由领取谓词跳过，V5 验证谓词本身 |
| `checks` | 验收检查命令（D1 候选 A） | 待 D1 拍板 |
| `retry_policy` | 次数、退避、可重试错误类型 | 可留空；留空即无重试余量，进 `failed` / `timeout` 不回 `ready` |
| `lease_recovery_count` | 任务表运行时字段（**非 envelope**）：租约收回次数，超限进 `failed` | 随编排核心实现，V4 取证 |

并发上限另以配置值 `max_concurrent`（默认 `3`；「2～3」是 NFR-3 的运行建议）表示，不写死在领取谓词里；`lease_recovery_count` 与它一样属于任务表/编排核心，不属于 envelope。

### 4.4 验收与审批的接口约定

- **验收**：adapter 只产出 `acceptance_evidence`，判定逻辑放在编排核心，保持 adapter 无状态。能脚本化的检查由编排核心判定；脚本覆盖不了的自然语言评审才调智能调用。
- **审批不变式（已定）**：用户回复对上任务 id 与具体动作才放行，不匹配不放行（V7）。状态机挂起还是拆成两段任务仍是 D2 建议，步骤随其最终选择写。
- **智能调用无副作用**：文本进、结构化结果出，不得放开工具，避免控制面泄漏到建任务环节；提案落库前由编排进程按 schema 与策略白名单校验。

## 5. 与既有文档的对齐

- v0.2 起本文不再是「只增补、不改结论」：三份文档已同步做方向调整，编排核心归属以 `requirements.md` / `design.md` 的新结论为准。
- 第 2 节的 V1~V7 与 `design.md` 第 8 节阶段表一一对应；第 3 节对应需求/设计末尾的开放问题；第 4 节为细化草案。
- 未变的原结论继续有效：MCP/ACP 不做编排、不上 n8n/Dify、不追求跨工具续会话、git worktree 隔离、危险动作审批、不另写会自由决策的 AI 总调度器。

## 6. 下一步

1. 阶段 0：按 V1/V2/V3/V6 取证；不依赖 D1/D2。
2. 阶段 1：写编排核心与 grok adapter，跑通本地夹具安全链路，再取证 V4/V5。
3. 阶段 2 前拍板 D1/D2；接通飞书后取证 V7，补齐其余 adapter。
4. 把结果填入「证据」列。
5. 当前状态：**仅完成文档，未安装任何 CLI，未编写任何 adapter 与编排核心**。
