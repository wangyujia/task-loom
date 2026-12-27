const state = {
  templates: [],
  runs: [],
  singles: [],
  approvals: [],
  selected: null,
  currentRun: null,
  currentTask: null,
  messages: [],
  selectedAttempts: {},
  detailDirty: false,
  composerDraft: "",
  composerFocused: false,
  composerCaret: null,
  detailScrollTop: 0,
  formScrollTop: 0,
};

async function api(path, options) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data.error || "请求失败");
  }
  return data;
}

function statusLabel(status) {
  return {
    draft: "草稿",
    ready: "排队",
    claimed: "已领取",
    running: "执行中",
    "awaiting-approval": "等待确认",
    completed: "已完成",
    failed: "失败",
    timeout: "超时",
    cancelled: "已取消",
  }[status] || status;
}

function el(html) {
  const box = document.createElement("div");
  box.innerHTML = html.trim();
  return box.firstElementChild;
}

function showError(err) {
  const banner = document.getElementById("banner");
  banner.textContent = err && err.message ? err.message : String(err || "请求失败");
  banner.classList.remove("hidden");
}

function clearError() {
  const banner = document.getElementById("banner");
  banner.textContent = "";
  banner.classList.add("hidden");
}

function isEditingDraft() {
  if (state.detailDirty) {
    return true;
  }
  const active = document.activeElement;
  const form = document.querySelector(".detail-form");
  if (!active || !form || !form.contains(active)) {
    return false;
  }
  return ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName);
}

function captureComposer() {
  const composer = document.getElementById("composer-input");
  if (composer) {
    state.composerDraft = composer.value;
    state.composerFocused = document.activeElement === composer;
    if (state.composerFocused) {
      state.composerCaret = [composer.selectionStart, composer.selectionEnd];
    }
  }
}

function currentViewKey() {
  return state.selected ? `${state.selected.type}:${state.selected.id}` : "";
}

function captureLiveViewState() {
  const detail = document.getElementById("detail");
  if (!detail || detail.dataset.viewKey !== currentViewKey()) {
    return;
  }
  captureComposer();
  const body = detail.querySelector(".detail-body");
  if (body) {
    state.detailScrollTop = body.scrollTop;
  }
  const form = detail.querySelector(".detail-form");
  if (form) {
    state.formScrollTop = form.scrollTop;
  }
}

function restoreDetailScroll() {
  const body = document.querySelector("#detail .detail-body");
  if (body) {
    body.scrollTop = state.detailScrollTop || 0;
  }
  const form = document.querySelector("#detail .detail-form");
  if (form) {
    form.scrollTop = state.formScrollTop || 0;
  }
}

async function refresh() {
  captureLiveViewState();
  try {
    await api("/api/health");
    document.getElementById("health").textContent = "核心已连接";
  } catch (err) {
    document.getElementById("health").textContent = "核心未连接";
    showError(err);
    return;
  }
  try {
    state.templates = await api("/api/templates");
    state.runs = await api("/api/runs");
    state.singles = await api("/api/tasks");
    state.approvals = await api("/api/approvals?status=pending");
    renderSidebar();
    renderTemplates();
    if (state.selected && !isEditingDraft()) {
      await renderSelected();
    }
  } catch (err) {
    showError(err);
  }
}

function renderSidebar() {
  const drafts = state.runs.filter((run) => run.status === "draft");
  const activeRuns = state.runs.filter((run) =>
    ["running", "awaiting-approval"].includes(run.status)
  );
  const doneRuns = state.runs.filter((run) =>
    !["draft", "running", "awaiting-approval"].includes(run.status)
  );
  document.getElementById("draft-count").textContent = String(drafts.length);
  renderList("draft-list", drafts.map((run) => ({
    type: "run",
    id: run.run_id,
    title: run.name,
    status: run.status,
    meta: `${run.progress.completed}/${run.progress.total} · ${run.steps.length} 步`,
  })), "当前没有草稿");
  renderList("run-active-list", activeRuns.map((run) => ({
    type: "run",
    id: run.run_id,
    title: run.name,
    status: run.status,
    meta: `${run.progress.completed}/${run.progress.total} · 当前 ${run.current_step ? run.current_step.name : "无"}`,
  })), "当前没有进行中的运行");
  renderList("run-done-list", doneRuns.map((run) => ({
    type: "run",
    id: run.run_id,
    title: run.name,
    status: run.status,
    meta: `${run.progress.completed}/${run.progress.total} 步`,
  })), "当前没有已结束的运行");
  renderList("single-list", state.singles.map((task) => ({
    type: "task",
    id: task.id,
    title: task.goal,
    status: task.status,
    meta: `${task.id} · ${task.worker}`,
  })), "当前没有单步任务");
}

function renderList(containerId, items, emptyText) {
  const root = document.getElementById(containerId);
  root.innerHTML = "";
  if (!items.length) {
    root.appendChild(el(`<div class="muted">${escapeHtml(emptyText)}</div>`));
    return;
  }
  for (const item of items) {
    const chosen = state.selected && state.selected.type === item.type && state.selected.id === item.id;
    const card = el(`
      <div class="card ${chosen ? "selected" : ""}">
        <div class="row">
          <strong>${escapeHtml(item.title)}</strong>
          <span class="status ${escapeAttr(item.status)}">${statusLabel(item.status)}</span>
        </div>
        <div class="muted">${escapeHtml(item.meta)}</div>
      </div>
    `);
    card.onclick = () => select(item.type, item.id);
    root.appendChild(card);
  }
}

function select(type, id) {
  captureComposer();
  if (isEditingDraft()) {
    showError(new Error("草稿正在编辑，请先保存或放弃修改"));
    return;
  }
  state.detailDirty = false;
  state.composerDraft = "";
  state.composerFocused = false;
  state.composerCaret = null;
  state.detailScrollTop = 0;
  state.formScrollTop = 0;
  state.selected = { type, id };
  renderSidebar();
  renderSelected().catch(showError);
}

async function renderSelected() {
  if (!state.selected) {
    return;
  }
  const { type, id } = state.selected;
  if (type === "run") {
    const run = await api(`/api/runs/${id}`);
    state.currentRun = run;
    state.currentTask = null;
    if (run.status === "draft") {
      renderDraftForm(run);
      return;
    }
    const messages = await api(`/api/messages?run_id=${encodeURIComponent(id)}`);
    state.messages = messages;
    renderConversation(run, messages, "run");
  } else {
    const task = await api(`/api/tasks/${id}`);
    state.currentTask = task;
    state.currentRun = null;
    const messages = await api(`/api/messages?task_id=${encodeURIComponent(id)}`);
    state.messages = messages;
    renderConversation(task, messages, "task");
  }
}

function renderDraftForm(run) {
  captureLiveViewState();
  const detail = document.getElementById("detail");
  const steps = run.tasks && run.tasks.length ? tasksToSteps(run.tasks) : run.steps;
  detail.innerHTML = `
    <div class="detail-head">
      <div class="row">
        <h3>${escapeHtml(run.name)}</h3>
        <span class="status ${escapeAttr(run.status)}">${statusLabel(run.status)}</span>
      </div>
      <div class="muted">草稿副本 · revision ${escapeHtml(run.revision)} · 保存不派发</div>
    </div>
    <form id="edit-run" class="detail-form stack">
      <label>名称<input name="name" value="${escapeAttr(run.name || "")}"></label>
      <label>目标<input name="goal" value="${escapeAttr(run.goal || "")}" placeholder="本次目标"></label>
      <label>仓库<input name="repo" value="${escapeAttr(run.repo || "")}"></label>
      <label>起始引用<input name="base_ref" value="${escapeAttr(run.base_ref || "HEAD")}"></label>
      <label>工作树策略
        <select name="worktree_mode">
          <option value="per_step" ${run.worktree_mode === "per_step" ? "selected" : ""}>每步独立工作树</option>
          <option value="per_run" ${run.worktree_mode === "per_run" ? "selected" : ""}>本次运行串行共用</option>
        </select>
      </label>
      <label>步骤 JSON<textarea name="steps" rows="12">${escapeHtml(JSON.stringify(steps, null, 2))}</textarea></label>
      <div class="row">
        <button type="button" id="start-run" class="primary">开始运行</button>
        <button type="submit">保存草稿</button>
        <button type="button" id="discard-draft">放弃修改</button>
      </div>
    </form>
  `;
  detail.dataset.viewKey = `run:${run.run_id}`;
  restoreDetailScroll();
  const form = document.getElementById("edit-run");
  form.addEventListener("input", () => {
    state.detailDirty = true;
  });
  const draftPayload = () => {
    let steps;
    try {
      steps = JSON.parse(form.steps.value);
    } catch (err) {
      throw new Error(`步骤 JSON 解析失败：${err.message}`);
    }
    return {
      revision: run.revision,
      name: form.name.value,
      goal: form.goal.value,
      repo: form.repo.value,
      base_ref: form.base_ref.value,
      worktree_mode: form.worktree_mode.value,
      steps,
    };
  };
  const saveDraft = async () => {
    const saved = await api(`/api/runs/${run.run_id}`, {
      method: "PUT",
      body: JSON.stringify(draftPayload()),
    });
    run.revision = saved.revision;
    state.detailDirty = false;
    return saved;
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    try {
      clearError();
      await saveDraft();
      await refresh();
    } catch (err) {
      showError(err);
    }
  };
  document.getElementById("start-run").onclick = async () => {
    try {
      clearError();
      const saved = await saveDraft();
      await api(`/api/runs/${run.run_id}/start`, {
        method: "POST",
        body: JSON.stringify({ revision: saved.revision }),
      });
      state.detailDirty = false;
      await refresh();
    } catch (err) {
      showError(err);
    }
  };
  document.getElementById("discard-draft").onclick = async () => {
    try {
      clearError();
      state.detailDirty = false;
      await renderSelected();
    } catch (err) {
      showError(err);
    }
  };
}

function renderConversation(item, messages, kind) {
  captureLiveViewState();
  const detail = document.getElementById("detail");
  const isRun = kind === "run";
  const viewKey = isRun ? `run:${item.run_id}` : `task:${item.id}`;
  const steps = isRun ? (item.tasks || []) : [item];
  const current = isRun ? item.current_step : {
    name: "单步任务",
    status: item.status,
    worker: ["claimed", "running"].includes(item.status) ? item.worker : null,
    queued_worker: item.worker,
  };
  const agent = current && current.worker ? current.worker : "无执行中 Agent";
  const pending = (state.approvals || []).filter((approval) =>
    isRun ? approval.run_id === item.run_id : approval.task_id === item.id
  );
  const blocks = steps.map((step, index) => {
    const stepMessages = messages.filter((msg) => msg.task_id === step.id);
    const stepApprovals = pending.filter((approval) => approval.task_id === step.id);
    const stepAgent = ["claimed", "running"].includes(step.status) ? step.worker : null;
    const headerLeft = isRun
      ? `<strong>${index + 1}. ${escapeHtml(step.step_name || step.goal)}</strong>`
      : `<strong>${escapeHtml(step.goal)}</strong>`;
    return `
      <div class="step-block" data-step="${escapeAttr(step.id)}">
        <div class="step-head">
          <div>
            ${headerLeft}
            <div class="muted">${escapeHtml(step.id)} · ${stepAgent ? "当前 Agent: " + escapeHtml(stepAgent) : "Agent: " + escapeHtml(step.worker)}</div>
          </div>
          <span class="status ${escapeAttr(step.status)}">${statusLabel(step.status)}</span>
        </div>
        <div class="timeline">
          ${stepMessages.map(renderMessage).join("")}
          ${stepApprovals.map(renderApprovalCard).join("")}
        </div>
        ${stepAttempts(step)}
      </div>
    `;
  }).join("");
  const runLevel = isRun ? messages.filter((msg) => !msg.task_id) : [];
  const runLevelBlock = runLevel.length
    ? `
      <div class="step-block run-level" data-run-notes="1">
        <div class="step-head">
          <div>
            <strong>运行消息</strong>
            <div class="muted">不属于具体步骤的对话</div>
          </div>
        </div>
        <div class="timeline">${runLevel.map(renderMessage).join("")}</div>
      </div>
    `
    : "";
  const bodyContent = blocks + runLevelBlock || `<div class="muted">暂无内容</div>`;
  const hint = composerHint(item.status);
  detail.innerHTML = `
    <div class="detail-head">
      <div class="row">
        <h3>${escapeHtml(isRun ? item.name : item.goal)}</h3>
        <span class="status ${escapeAttr(item.status)}">${statusLabel(item.status)}</span>
      </div>
      <div class="muted">${isRun
        ? `${item.progress.completed}/${item.progress.total} 步 · 当前 ${escapeHtml(current ? current.name : "无")} · ${escapeHtml(agent)} · ${escapeHtml(item.worktree_mode)}`
        : `${escapeHtml(item.id)} · ${escapeHtml(agent)} · ${escapeHtml(item.repo || "")}`}</div>
    </div>
    <div class="detail-body">${bodyContent}</div>
    <div class="composer-hint">${escapeHtml(hint)}</div>
    <form id="composer" class="composer">
      <textarea id="composer-input" rows="2" placeholder="发送用户干预消息（自由文本不会放行审批）"></textarea>
      <button type="submit" class="primary">发送</button>
    </form>
  `;
  detail.dataset.viewKey = viewKey;
  const composer = document.getElementById("composer-input");
  composer.value = state.composerDraft;
  restoreDetailScroll();
  composer.oninput = () => {
    state.composerDraft = composer.value;
  };
  composer.onfocus = () => {
    state.composerFocused = true;
  };
  composer.onblur = () => {
    state.composerFocused = document.activeElement === composer;
  };
  document.getElementById("composer").onsubmit = async (event) => {
    event.preventDefault();
    const text = composer.value.trim();
    if (!text) {
      return;
    }
    try {
      clearError();
      const payload = isRun ? { run_id: item.run_id, text } : { task_id: item.id, text };
      await api("/api/messages", { method: "POST", body: JSON.stringify(payload) });
      state.composerDraft = "";
      state.composerCaret = null;
      composer.value = "";
      state.composerFocused = false;
      await refresh();
    } catch (err) {
      showError(err);
    }
  };
  bindStepActions(detail);
  restoreAttemptViews(detail);
  if (state.composerFocused) {
    composer.focus();
    const length = composer.value.length;
    const caret = state.composerCaret || [length, length];
    const start = Math.max(0, Math.min(caret[0], length));
    const end = Math.max(start, Math.min(caret[1], length));
    composer.setSelectionRange(start, end);
  }
}

function composerHint(status) {
  if (status === "awaiting-approval") {
    return "等待确认：消息会立刻记录，但自由文本不自动当成同意或拒绝；请使用下方卡片做决定。";
  }
  if (status === "ready" || status === "claimed") {
    return "当前步骤尚未领取：消息会记入对话，并在随后派发时追加进 prompt。";
  }
  if (status === "running") {
    return "正在执行 CLI：消息先记录，当前尝试结束后若再次派发则并入下一次 prompt。";
  }
  return "运行已结束或步骤已终止：消息只记入对话；fork 请点击对应步骤的按钮。";
}

function renderMessage(msg) {
  const label = { system: "核心", assistant: "角色", user: "用户" }[msg.role] || msg.role;
  return `<div class="msg ${escapeAttr(msg.role)}"><div class="msg-meta">${escapeHtml(label)} · ${escapeHtml(msg.kind)}</div>${escapeHtml(msg.content)}</div>`;
}

function renderApprovalCard(approval) {
  const note = approval.note
    ? `<div class="muted">说明：${escapeHtml(approval.note)}</div>`
    : "";
  return `
    <div class="approval-card">
      <strong>等待确认</strong>
      <div>${escapeHtml(approval.summary)}</div>
      ${note}
      <div class="muted">${escapeHtml(approval.approval_id)} · ${escapeHtml(approval.timing)} · ${escapeHtml(approval.action)}</div>
      <div class="actions">
        <button type="button" class="primary" data-approve="${escapeAttr(approval.approval_id)}" data-ver="${escapeAttr(approval.content_version)}">同意</button>
        <button type="button" class="danger" data-reject="${escapeAttr(approval.approval_id)}" data-ver="${escapeAttr(approval.content_version)}">拒绝</button>
      </div>
    </div>
  `;
}

function stepAttempts(step) {
  const attempts = step.attempts || [];
  if (!attempts.length && !step.error_message) {
    return "";
  }
  const canFork = step.status === "completed";
  const picks = attempts.map((item) => {
    const selected = Number(state.selectedAttempts[step.id]) === Number(item.attempt) ? "primary" : "";
    const pick = `<button type="button" class="attempt-pick ${selected}" data-task="${escapeAttr(step.id)}" data-attempt="${escapeAttr(item.attempt)}">第 ${escapeHtml(item.attempt)} 次 · ${escapeHtml(item.status)}</button>`;
    const fork = canFork && item.output_commit
      ? `<button type="button" class="fork-task" data-task="${escapeAttr(step.id)}" data-attempt="${escapeAttr(item.attempt)}">从这次 fork</button>`
      : "";
    return `<span class="attempt-item">${pick}${fork}</span>`;
  }).join("");
  const error = step.error_message
    ? `<div class="error-line">失败原因: ${escapeHtml(step.error_type || "")} ${escapeHtml(step.error_message)}</div>`
    : "";
  const fallbackFork = !attempts.some((item) => item.output_commit)
    && step.status === "completed" && step.output_commit
    ? `<button type="button" class="fork-task" data-task="${escapeAttr(step.id)}">从这次提交 fork</button>`
    : "";
  return `<div class="attempts"><div class="attempt-picks">${picks}${fallbackFork}</div>${error}</div>`;
}

function bindStepActions(root) {
  root.querySelectorAll("[data-approve], [data-reject]").forEach((btn) => {
    btn.onclick = () => decide(
      btn.dataset.approve || btn.dataset.reject,
      btn.dataset.approve ? "approved" : "rejected",
      btn.dataset.ver
    );
  });
  root.querySelectorAll(".attempt-pick").forEach((button) => {
    button.onclick = async () => {
      try {
        clearError();
        const taskId = button.dataset.task;
        const attempt = Number(button.dataset.attempt);
        state.selectedAttempts[taskId] = attempt;
        const block = button.closest(".step-block") || document.getElementById("detail");
        await showAttempt(taskId, attempt, block);
        block.querySelectorAll(".attempt-pick").forEach((item) => {
          item.classList.toggle("primary", Number(item.dataset.attempt) === attempt);
        });
      } catch (err) {
        showError(err);
      }
    };
  });
  root.querySelectorAll(".fork-task").forEach((button) => {
    button.onclick = async () => {
      try {
        clearError();
        const taskId = button.dataset.task;
        const attempt = Number(button.dataset.attempt || 0);
        const forked = await api(`/api/tasks/${taskId}/fork`, {
          method: "POST",
          body: JSON.stringify(attempt ? { attempt } : {}),
        });
        state.selectedAttempts[forked.id] = forked.attempt;
        await refresh();
        select("task", forked.id);
      } catch (err) {
        showError(err);
      }
    };
  });
}

async function showAttempt(taskId, attempt, host) {
  const detail = await api(`/api/tasks/${taskId}/attempts/${attempt}`);
  let box = host.querySelector(".attempt-view");
  if (!box) {
    box = document.createElement("div");
    box.className = "attempt-view";
    host.appendChild(box);
  }
  box.dataset.task = taskId;
  box.dataset.attempt = String(attempt);
  const texts = detail.artifact_texts || {};
  const error = detail.error_message
    ? `<div class="error-line">失败原因: ${escapeHtml(detail.error_type || "")} ${escapeHtml(detail.error_message)}</div>`
    : "";
  const commits = `<div class="muted">输入 ${escapeHtml(detail.input_commit || "无")} · 输出 ${escapeHtml(detail.output_commit || "无")} · ${escapeHtml(detail.status)}</div>`;
  const blocks = ["prompt", "summary", "log", "diff"].map((key) =>
    texts[key] ? `<div class="muted">${escapeHtml(key)}</div><pre class="artifact">${escapeHtml(texts[key])}</pre>` : ""
  ).join("");
  box.innerHTML = `${error}${commits}${blocks}`;
}

async function restoreAttemptViews(root) {
  const buttons = [...root.querySelectorAll(".attempt-pick")];
  for (const button of buttons) {
    const taskId = button.dataset.task;
    const attempt = Number(button.dataset.attempt);
    const block = button.closest(".step-block");
    if (!block || block.querySelector(".attempt-view")) {
      continue;
    }
    const latest = Number(buttons.filter((item) => item.dataset.task === taskId).at(-1).dataset.attempt);
    if (Number(state.selectedAttempts[taskId] ?? latest) !== attempt) {
      continue;
    }
    state.selectedAttempts[taskId] = attempt;
    await showAttempt(taskId, attempt, block);
  }
}

async function decide(approvalId, decision, contentVersion) {
  try {
    clearError();
    await api(`/api/approvals/${approvalId}/decide`, {
      method: "POST",
      body: JSON.stringify({
        decision,
        actor: "local-user",
        source: "client",
        content_version: contentVersion,
      }),
    });
    await refresh();
  } catch (err) {
    showError(err);
  }
}

function tasksToSteps(tasks) {
  return tasks.map((task) => ({
    key: task.step_key,
    name: task.step_name,
    goal: task.goal,
    worker: task.worker,
    model: task.model,
    confirm_before: Boolean(task.confirm_before),
    confirm_after: Boolean(task.confirm_after),
    code_step: (task.constraints || {}).code_step !== false,
    acceptance: task.acceptance,
    checks: task.checks,
    constraints: task.constraints,
    retry_policy: task.retry_policy,
  }));
}

function renderTemplates() {
  const root = document.getElementById("templates");
  const select = document.getElementById("template-select");
  const selected = select.value;
  root.innerHTML = "";
  select.innerHTML = "";
  for (const tpl of state.templates) {
    root.appendChild(el(`
      <div class="card">
        <strong>${escapeHtml(tpl.name)}</strong>
        <div class="muted">v${escapeHtml(tpl.version)} · ${escapeHtml(tpl.worktree_mode)} · ${tpl.steps.length} 步</div>
        <div class="actions"><button type="button" data-edit="${escapeAttr(tpl.template_id)}">编辑</button></div>
      </div>
    `));
    select.appendChild(el(`<option value="${escapeAttr(tpl.template_id)}">${escapeHtml(tpl.name)}</option>`));
  }
  if (selected && [...select.options].some((opt) => opt.value === selected)) {
    select.value = selected;
  }
  root.querySelectorAll("[data-edit]").forEach((btn) => {
    btn.onclick = () => editTemplate(btn.dataset.edit);
  });
}

function editTemplate(templateId) {
  const tpl = state.templates.find((item) => item.template_id === templateId);
  const form = document.getElementById("template-form");
  form.classList.remove("hidden");
  form.dataset.templateId = templateId;
  form.name.value = tpl.name;
  form.worktree_mode.value = tpl.worktree_mode;
  form.steps.value = JSON.stringify(tpl.steps, null, 2);
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function escapeAttr(value) {
  return escapeHtml(value).replaceAll('"', "&quot;");
}

function applyPreferences() {
  const theme = localStorage.getItem("tloom-theme") || "dark";
  const effective = theme === "system"
    ? (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark")
    : theme;
  document.body.classList.toggle("theme-light", effective === "light");
  document.getElementById("theme-select").value = theme;
  document.getElementById("lang-select").value = localStorage.getItem("tloom-lang") || "zh-CN";
}

document.getElementById("refresh").onclick = () => refresh();
document.getElementById("open-settings").onclick = () => {
  document.getElementById("settings").classList.remove("hidden");
};
document.getElementById("close-settings").onclick = () => {
  document.getElementById("settings").classList.add("hidden");
};
document.getElementById("theme-select").onchange = (event) => {
  localStorage.setItem("tloom-theme", event.target.value);
  applyPreferences();
};
document.getElementById("lang-select").onchange = (event) => {
  localStorage.setItem("tloom-lang", event.target.value);
};
document.getElementById("new-template").onclick = () => {
  const form = document.getElementById("template-form");
  form.classList.remove("hidden");
  form.dataset.templateId = "";
  form.name.value = "";
  form.worktree_mode.value = "per_step";
  form.steps.value = JSON.stringify([
    {
      key: "step-1",
      name: "步骤 1",
      goal: "",
      worker: "grok",
      confirm_after: true,
      code_step: true,
      acceptance: ["目标已完成且产物可复查"],
      checks: [],
    },
  ], null, 2);
};
document.getElementById("cancel-template").onclick = () => {
  document.getElementById("template-form").classList.add("hidden");
};
document.getElementById("template-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.target;
  try {
    clearError();
    const payload = {
      name: form.name.value,
      worktree_mode: form.worktree_mode.value,
      steps: JSON.parse(form.steps.value),
    };
    if (form.dataset.templateId) {
      await api(`/api/templates/${form.dataset.templateId}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      });
    } else {
      await api("/api/templates", { method: "POST", body: JSON.stringify(payload) });
    }
    form.classList.add("hidden");
    await refresh();
  } catch (err) {
    showError(err);
  }
};
document.getElementById("draft-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.target;
  try {
    clearError();
    const run = await api("/api/runs", {
      method: "POST",
      body: JSON.stringify({
        template_id: form.template_id.value,
        goal: form.goal.value,
        repo: form.repo.value,
        base_ref: form.base_ref.value || "HEAD",
        worktree_mode: form.worktree_mode.value || undefined,
      }),
    });
    document.getElementById("settings").classList.add("hidden");
    await refresh();
    select("run", run.run_id);
  } catch (err) {
    showError(err);
  }
};
document.getElementById("single-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.target;
  try {
    clearError();
    const task = await api("/api/tasks", {
      method: "POST",
      body: JSON.stringify({ text: form.text.value }),
    });
    form.text.value = "";
    document.getElementById("settings").classList.add("hidden");
    await refresh();
    select("task", task.id);
  } catch (err) {
    showError(err);
  }
};

applyPreferences();
refresh();
setInterval(refresh, 3000);
