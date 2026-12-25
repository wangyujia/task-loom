const state = {
  templates: [],
  runs: [],
  singles: [],
  currentRun: null,
  currentTask: null,
  selectedAttempts: {},
  detailDirty: false,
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

async function refresh() {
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
    const approvals = await api("/api/approvals");
    renderTemplates();
    renderRuns();
    renderSingles();
    renderApprovals(approvals);
    if (state.currentRun && !isEditingDetail()) {
      await openRun(state.currentRun.run_id, { preserveEdits: false });
    } else if (state.currentTask && !isEditingDetail()) {
      await openTask(state.currentTask.id);
    }
  } catch (err) {
    showError(err);
  }
}

function isEditingDetail() {
  if (state.detailDirty) {
    return true;
  }
  const active = document.activeElement;
  const detail = document.getElementById("detail");
  if (!active || !detail || !detail.contains(active)) {
    return false;
  }
  return ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName);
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
        <div class="actions">
          <button data-edit="${escapeAttr(tpl.template_id)}">编辑</button>
        </div>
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

function renderRuns() {
  const root = document.getElementById("runs");
  root.innerHTML = "";
  for (const run of state.runs) {
    const current = run.current_step;
    const agent = current && current.worker ? current.worker : "无执行中 Agent";
    root.appendChild(el(`
      <div class="card">
        <div class="row">
          <strong>${escapeHtml(run.name)}</strong>
          <span class="status ${escapeAttr(run.status)}">${statusLabel(run.status)}</span>
        </div>
        <div class="muted">${run.progress.completed}/${run.progress.total} · 当前 ${escapeHtml(current ? current.name : "无")} · ${escapeHtml(agent)}</div>
        <div class="actions"><button data-open="${escapeAttr(run.run_id)}">打开</button></div>
      </div>
    `));
  }
  root.querySelectorAll("[data-open]").forEach((btn) => {
    btn.onclick = () => openRun(btn.dataset.open, { preserveEdits: false }).catch(showError);
  });
}

function renderSingles() {
  const root = document.getElementById("singles");
  root.innerHTML = "";
  if (!state.singles.length) {
    root.appendChild(el(`<div class="muted">当前没有单步任务</div>`));
    return;
  }
  for (const task of state.singles) {
    const agent = ["claimed", "running"].includes(task.status) ? task.worker : "无执行中 Agent";
    root.appendChild(el(`
      <div class="card">
        <div class="row">
          <strong>${escapeHtml(task.goal)}</strong>
          <span class="status ${escapeAttr(task.status)}">${statusLabel(task.status)}</span>
        </div>
        <div class="muted">${escapeHtml(task.id)} · ${escapeHtml(agent)}</div>
        <div class="actions"><button data-task="${escapeAttr(task.id)}">打开</button></div>
      </div>
    `));
  }
  root.querySelectorAll("[data-task]").forEach((btn) => {
    btn.onclick = () => openTask(btn.dataset.task).catch(showError);
  });
}

function renderApprovals(items) {
  const root = document.getElementById("approvals");
  root.innerHTML = "";
  if (!items.length) {
    root.appendChild(el(`<div class="muted">当前没有待确认项</div>`));
    return;
  }
  for (const item of items) {
    root.appendChild(el(`
      <div class="card">
        <div class="status awaiting-approval">等待确认</div>
        <div>${escapeHtml(item.summary)}</div>
        <div class="muted">${escapeHtml(item.approval_id)} · ${escapeHtml(item.timing)} · ${escapeHtml(item.action)}</div>
        <div class="actions">
          <button class="primary" data-approve="${escapeAttr(item.approval_id)}" data-ver="${escapeAttr(item.content_version)}">同意</button>
          <button data-reject="${escapeAttr(item.approval_id)}" data-ver="${escapeAttr(item.content_version)}">拒绝</button>
        </div>
      </div>
    `));
  }
  root.querySelectorAll("[data-approve]").forEach((btn) => {
    btn.onclick = () => decide(btn.dataset.approve, "approved", btn.dataset.ver);
  });
  root.querySelectorAll("[data-reject]").forEach((btn) => {
    btn.onclick = () => decide(btn.dataset.reject, "rejected", btn.dataset.ver);
  });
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

function artifactBlock(task) {
  const texts = task.artifact_texts || {};
  const error = task.error_message
    ? `<div class="muted">失败原因: ${escapeHtml(task.error_type || "")} ${escapeHtml(task.error_message)}</div>`
    : "";
  const commits = `<div class="muted">输入 ${escapeHtml(task.input_commit || "无")} · 输出 ${escapeHtml(task.output_commit || "无")}</div>`;
  const blocks = ["prompt", "summary", "log", "diff"].map((key) => {
    if (!texts[key]) {
      return "";
    }
    return `<div class="muted">${escapeHtml(key)}</div><pre class="artifact">${escapeHtml(texts[key])}</pre>`;
  }).join("");
  return `${error}${commits}${historyBlock(task)}${blocks}`;
}

function historyBlock(task) {
  const attempts = task.attempts || [];
  const events = task.events || [];
  if (!attempts.length && !events.length) {
    return "";
  }
  const attemptButtons = attempts.map((item) => {
    const selected = Number(state.selectedAttempts[task.id]) === Number(item.attempt) ? "primary" : "";
    return `<button type="button" class="attempt-pick ${selected}" data-task="${escapeAttr(task.id)}" data-attempt="${escapeAttr(item.attempt)}">第 ${escapeHtml(item.attempt)} 次 · ${escapeHtml(item.status)}</button>`;
  }).join("");
  const timeline = events.map((item) => {
    return `<div class="muted">${escapeHtml(item.kind)} · ${escapeHtml(item.detail || "")}</div>`;
  }).join("");
  const fork = task.status === "completed" && task.output_commit
    ? `<button type="button" class="fork-task" data-task="${escapeAttr(task.id)}">从这次提交 fork</button>`
    : "";
  return `<div class="history">${attemptButtons}${timeline}${fork}</div>`;
}

function bindHistoryActions(root) {
  root.querySelectorAll(".attempt-pick").forEach((button) => {
    button.onclick = async () => {
      try {
        clearError();
        const taskId = button.dataset.task;
        const attempt = button.dataset.attempt;
        state.selectedAttempts[taskId] = Number(attempt);
        await showAttempt(taskId, Number(attempt), button.closest(".step") || document.getElementById("detail"));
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
        const attempt = state.selectedAttempts[taskId];
        const task = await api(`/api/tasks/${taskId}/fork`, {
          method: "POST",
          body: JSON.stringify(attempt ? { attempt } : {}),
        });
        await refresh();
        await openTask(task.id);
      } catch (err) {
        showError(err);
      }
    };
  });
}

async function openRun(runId, options) {
  const preserveEdits = Boolean(options && options.preserveEdits);
  if (preserveEdits && isEditingDetail() && state.currentRun && state.currentRun.run_id === runId) {
    return;
  }
  const run = await api(`/api/runs/${runId}`);
  state.currentRun = run;
  state.currentTask = null;
  state.detailDirty = false;
  const detail = document.getElementById("detail");
  detail.classList.remove("hidden");
  const steps = (run.tasks && run.tasks.length ? run.tasks : run.steps).map((step, index) => {
    const status = step.status || "draft";
    const worker = step.worker;
    const showAgent = ["claimed", "running"].includes(status);
    return `
      <div class="step">
        <div>${index + 1}</div>
        <div>
          <strong>${escapeHtml(step.step_name || step.name)}</strong>
          <div class="muted">${escapeHtml(step.goal || "")}</div>
          <div class="muted">${showAgent ? "当前 Agent: " + escapeHtml(worker) : "指定 Agent: " + escapeHtml(worker)}</div>
          ${step.id ? artifactBlock(step) : ""}
        </div>
        <div class="status ${escapeAttr(status)}">${statusLabel(status)}</div>
      </div>
    `;
  }).join("");
  const editable = run.status === "draft" || run.status === "running" || run.status === "awaiting-approval";
  detail.innerHTML = `
    <div class="row">
      <h3>${escapeHtml(run.name)}</h3>
      <span class="status ${escapeAttr(run.status)}">${statusLabel(run.status)}</span>
    </div>
    <div class="muted">revision ${escapeHtml(run.revision)} · ${escapeHtml(run.worktree_mode)} · ${escapeHtml(run.repo || "")}</div>
    <div class="steps">${steps}</div>
    ${editable ? `
      <form id="edit-run" class="stack">
        <input name="goal" value="${escapeAttr(run.goal || "")}" placeholder="本次目标">
        <textarea name="steps" rows="12">${escapeHtml(JSON.stringify(run.tasks && run.tasks.length ? tasksToSteps(run.tasks) : run.steps, null, 2))}</textarea>
        <div class="row">
          <button type="submit">保存修改</button>
          ${run.status === "draft" ? '<button type="button" id="start-run" class="primary">开始运行</button>' : ""}
        </div>
      </form>
    ` : ""}
    <pre>${escapeHtml(JSON.stringify(run.approvals || [], null, 2))}</pre>
  `;
  bindHistoryActions(detail);
  await restoreAttemptViews(detail);
  const form = document.getElementById("edit-run");
  if (form) {
    form.addEventListener("input", () => {
      state.detailDirty = true;
    });
    form.onsubmit = async (event) => {
      event.preventDefault();
      try {
        clearError();
        const steps = JSON.parse(form.steps.value);
        await api(`/api/runs/${run.run_id}`, {
          method: "PUT",
          body: JSON.stringify({
            revision: run.revision,
            goal: form.goal.value,
            steps,
          }),
        });
        state.detailDirty = false;
        await refresh();
      } catch (err) {
        showError(err);
      }
    };
  }
  const start = document.getElementById("start-run");
  if (start) {
    start.onclick = async () => {
      try {
        clearError();
        await api(`/api/runs/${run.run_id}/start`, {
          method: "POST",
          body: JSON.stringify({ revision: run.revision }),
        });
        state.detailDirty = false;
        await refresh();
      } catch (err) {
        showError(err);
      }
    };
  }
}

async function showAttempt(taskId, attempt, host) {
  const detail = await api(`/api/tasks/${taskId}/attempts/${attempt}`);
  const box = host.querySelector(".attempt-view") || document.createElement("div");
  box.className = "attempt-view";
  box.dataset.task = taskId;
  box.dataset.attempt = String(attempt);
  box.innerHTML = artifactBlock({
    artifact_texts: detail.artifact_texts || {},
    input_commit: detail.input_commit,
    output_commit: detail.output_commit,
    error_type: detail.error_type,
    error_message: detail.error_message,
    attempts: [],
    events: [],
  });
  if (!host.querySelector(".attempt-view")) {
    host.appendChild(box);
  }
}

async function restoreAttemptViews(root) {
  const buttons = [...root.querySelectorAll(".attempt-pick")];
  for (const button of buttons) {
    const taskId = button.dataset.task;
    const attempt = Number(button.dataset.attempt);
    if (Number(state.selectedAttempts[taskId]) !== attempt) {
      continue;
    }
    await showAttempt(taskId, attempt, button.closest(".step") || document.getElementById("detail"));
  }
}

async function openTask(taskId) {
  const task = await api(`/api/tasks/${taskId}`);
  state.currentTask = task;
  state.currentRun = null;
  state.detailDirty = false;
  const detail = document.getElementById("detail");
  detail.classList.remove("hidden");
  const showAgent = ["claimed", "running"].includes(task.status);
  detail.innerHTML = `
    <div class="row">
      <h3>${escapeHtml(task.goal)}</h3>
      <span class="status ${escapeAttr(task.status)}">${statusLabel(task.status)}</span>
    </div>
    <div class="muted">${escapeHtml(task.id)} · ${showAgent ? "当前 Agent: " + escapeHtml(task.worker) : "指定 Agent: " + escapeHtml(task.worker)}</div>
    <div class="muted">${escapeHtml(task.repo || "")}</div>
    ${artifactBlock(task)}
    <pre>${escapeHtml(JSON.stringify(task.approvals || [], null, 2))}</pre>
  `;
  bindHistoryActions(detail);
  await restoreAttemptViews(detail);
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

document.getElementById("refresh").onclick = () => refresh();
document.getElementById("new-template").onclick = () => {
  const form = document.getElementById("template-form");
  form.classList.remove("hidden");
  form.dataset.templateId = "";
  form.name.value = "";
  form.worktree_mode.value = "per_step";
  form.steps.value = JSON.stringify([
    { key: "step-1", name: "步骤 1", goal: "", worker: "grok", confirm_after: true, code_step: true }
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
    await refresh();
    await openRun(run.run_id, { preserveEdits: false });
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
    await refresh();
    await openTask(task.id);
  } catch (err) {
    showError(err);
  }
};

refresh();
setInterval(refresh, 3000);
