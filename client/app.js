const I18N = window.TLOOM_I18N || { "zh-CN": {} };
const STATUS_KEYS = {
  draft: "status_draft",
  ready: "status_ready",
  claimed: "status_claimed",
  running: "status_running",
  "awaiting-approval": "status_awaiting",
  completed: "status_completed",
  failed: "status_failed",
  timeout: "status_timeout",
  cancelled: "status_cancelled",
  incomplete: "status_incomplete",
};

const state = {
  templates: [],
  runs: [],
  singles: [],
  allTasks: [],
  approvals: [],
  selected: null,
  currentRun: null,
  currentTask: null,
  messages: [],
  selectedAttempts: {},
  actionBusy: false,
  detailDirty: false,
  composerDraft: "",
  composerFocused: false,
  composerCaret: null,
  detailScrollTop: 0,
  formScrollTop: 0,
  health: "connecting",
};

const LANG_OPTIONS = [
  { code: "system", native: "" },
  { code: "en", native: "English" },
  { code: "fr", native: "Français" },
  { code: "de", native: "Deutsch" },
  { code: "es", native: "Español" },
  { code: "pt", native: "Português" },
  { code: "zh-CN", native: "简体中文" },
  { code: "zh-TW", native: "繁體中文" },
  { code: "ja", native: "日本語" },
  { code: "ko", native: "한국어" },
];

function langPref() {
  return localStorage.getItem("tloom-lang") || "system";
}

function detectLang(code) {
  const nav = String(code || "zh-CN").toLowerCase();
  if (nav.startsWith("zh-tw") || nav.startsWith("zh-hk") || nav.startsWith("zh-hant")) {
    return "zh-TW";
  }
  if (nav.startsWith("zh")) {
    return "zh-CN";
  }
  if (nav.startsWith("ja")) {
    return "ja";
  }
  if (nav.startsWith("ko")) {
    return "ko";
  }
  if (nav.startsWith("fr")) {
    return "fr";
  }
  if (nav.startsWith("de")) {
    return "de";
  }
  if (nav.startsWith("es")) {
    return "es";
  }
  if (nav.startsWith("pt")) {
    return "pt";
  }
  return "en";
}

function resolveLang(pref) {
  const code = pref === "system" ? detectLang(navigator.language || "zh-CN") : pref;
  if (I18N[code]) {
    return code;
  }
  return String(code).toLowerCase().startsWith("zh") ? "zh-CN" : "en";
}

function lang() {
  return resolveLang(langPref());
}

function t(key, vars) {
  const table = I18N[lang()] || I18N["zh-CN"];
  let text = table[key];
  if (text === undefined) {
    text = (I18N["zh-CN"] || {})[key];
  }
  if (text === undefined) {
    return key;
  }
  if (vars) {
    for (const [name, value] of Object.entries(vars)) {
      text = text.replaceAll(`{${name}}`, String(value));
    }
  }
  return text;
}

async function api(path, options) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data.error || t("err_request_failed"));
  }
  return data;
}

function statusLabel(status) {
  return STATUS_KEYS[status] ? t(STATUS_KEYS[status]) : status;
}

const MESSAGE_KIND_KEYS = {
  claim: "kind_claim",
  dispatch: "kind_dispatch",
  "awaiting-approval": "kind_awaiting",
  "approval-approved": "kind_approved",
  "approval-rejected": "kind_rejected",
  retry: "kind_retry",
  fail: "kind_fail",
  timeout: "kind_timeout",
  complete: "kind_complete",
  cancel: "kind_cancel",
  fork: "kind_fork",
  reply: "kind_reply",
  user: "kind_user",
};
const TIMING_KEYS = {
  before: "timing_before",
  during: "timing_during",
  after: "timing_after",
};
const ACTION_KEYS = {
  start: "action_start",
  review: "action_review",
  acceptance: "action_acceptance",
  permission: "action_permission",
  push: "action_push",
};
const ARTIFACT_KEYS = {
  prompt: "artifact_prompt",
  summary: "artifact_summary",
  log: "artifact_log",
  diff: "artifact_diff",
};

function enumLabel(value, keys) {
  const key = keys[value];
  return key ? t(key) : value;
}

function worktreeModeLabel(mode) {
  if (mode === "per_step") {
    return t("per_step");
  }
  if (mode === "per_run") {
    return t("per_run");
  }
  return mode;
}

function messageKindLabel(kind) {
  return enumLabel(kind, MESSAGE_KIND_KEYS);
}

async function withBusy(button, task) {
  if (state.actionBusy || (button && button.dataset.busy === "1")) {
    return;
  }
  state.actionBusy = true;
  document.body.classList.add("action-busy");
  if (button) {
    button.dataset.busy = "1";
    button.disabled = true;
  }
  try {
    await task();
  } finally {
    state.actionBusy = false;
    document.body.classList.remove("action-busy");
    if (button) {
      button.dataset.busy = "";
      button.disabled = false;
    }
  }
}

function el(html) {
  const box = document.createElement("div");
  box.innerHTML = html.trim();
  return box.firstElementChild;
}

function showError(err) {
  const banner = document.getElementById("banner");
  banner.textContent = err && err.message ? err.message : String(err || t("err_request_failed"));
  banner.classList.remove("hidden");
}

function clearError() {
  const banner = document.getElementById("banner");
  banner.textContent = "";
  banner.classList.add("hidden");
}

function renderHealth() {
  const node = document.getElementById("health");
  if (!node) {
    return;
  }
  node.textContent = t(`health_${state.health}`);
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
    state.health = "ok";
  } catch (err) {
    state.health = "down";
    renderHealth();
    showError(err);
    return;
  }
  renderHealth();
  try {
    state.templates = await api("/api/templates");
    state.runs = await api("/api/runs");
    state.allTasks = await api("/api/tasks?singles=0");
    state.singles = state.allTasks.filter((task) => !task.parent);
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
    meta: t("meta_steps", {
      done: run.progress.completed,
      total: run.progress.total,
      count: run.steps.length,
    }),
  })), t("empty_drafts"));
  renderList("run-active-list", activeRuns.map((run) => ({
    type: "run",
    id: run.run_id,
    title: run.name,
    status: run.status,
    meta: t("meta_current", {
      done: run.progress.completed,
      total: run.progress.total,
      name: run.current_step ? run.current_step.name : t("none"),
    }),
  })), t("empty_active"));
  renderList("run-done-list", doneRuns.map((run) => ({
    type: "run",
    id: run.run_id,
    title: run.name,
    status: run.status,
    meta: t("meta_steps", {
      done: run.progress.completed,
      total: run.progress.total,
      count: run.steps.length,
    }),
  })), t("empty_done"));
  renderList("single-list", state.singles.map((task) => ({
    type: "task",
    id: task.id,
    title: task.goal,
    status: task.status,
    meta: `${task.id} · ${task.worker}`,
  })), t("empty_singles"));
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
          <span class="status ${escapeAttr(item.status)}">${escapeHtml(statusLabel(item.status))}</span>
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
    showError(new Error(t("err_draft_editing")));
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
        <span class="status ${escapeAttr(run.status)}" id="draft-status">${escapeHtml(statusLabel(run.status))}</span>
      </div>
      <div class="muted" id="draft-meta">${escapeHtml(t("draft_meta", { revision: run.revision }))}</div>
    </div>
    <form id="edit-run" class="detail-form stack">
      <label><span>${escapeHtml(t("label_name"))}</span><input name="name" value="${escapeAttr(run.name || "")}"></label>
      <label><span>${escapeHtml(t("label_goal"))}</span><input name="goal" value="${escapeAttr(run.goal || "")}" data-i18n-placeholder="goal_ph" placeholder="${escapeAttr(t("goal_ph"))}"></label>
      <label><span>${escapeHtml(t("label_repo"))}</span><input name="repo" value="${escapeAttr(run.repo || "")}"></label>
      <label><span>${escapeHtml(t("label_base_ref"))}</span><input name="base_ref" value="${escapeAttr(run.base_ref || "HEAD")}"></label>
      <label><span>${escapeHtml(t("label_worktree_mode"))}</span>
        <select name="worktree_mode">
          <option value="per_step" data-i18n="per_step" ${run.worktree_mode === "per_step" ? "selected" : ""}>${escapeHtml(t("per_step"))}</option>
          <option value="per_run" data-i18n="per_run" ${run.worktree_mode === "per_run" ? "selected" : ""}>${escapeHtml(t("per_run"))}</option>
        </select>
      </label>
      <label><span>${escapeHtml(t("label_steps_json"))}</span><textarea name="steps" rows="12">${escapeHtml(JSON.stringify(steps, null, 2))}</textarea></label>
      <div class="row">
        <button type="button" id="start-run" class="primary" data-i18n="start_run">${escapeHtml(t("start_run"))}</button>
        <button type="submit" data-i18n="save_draft">${escapeHtml(t("save_draft"))}</button>
        <button type="button" id="discard-draft" data-i18n="discard_draft">${escapeHtml(t("discard_draft"))}</button>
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
      throw new Error(t("err_steps_json", { error: err.message }));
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
  form.onsubmit = (event) => {
    event.preventDefault();
    const button = event.submitter || form.querySelector('button[type="submit"]');
    return withBusy(button, async () => {
      try {
        clearError();
        await saveDraft();
        await refresh();
      } catch (err) {
        showError(err);
      }
    });
  };
  document.getElementById("start-run").onclick = (event) => withBusy(event.currentTarget, async () => {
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
  });
  document.getElementById("discard-draft").onclick = (event) => withBusy(event.currentTarget, async () => {
    try {
      clearError();
      state.detailDirty = false;
      await renderSelected();
    } catch (err) {
      showError(err);
    }
  });
}

function renderConversation(item, messages, kind) {
  captureLiveViewState();
  const detail = document.getElementById("detail");
  const isRun = kind === "run";
  const viewKey = isRun ? `run:${item.run_id}` : `task:${item.id}`;
  const steps = isRun ? (item.tasks || []) : [item];
  const current = isRun ? item.current_step : {
    name: t("single_task"),
    status: item.status,
    worker: ["claimed", "running"].includes(item.status) ? item.worker : null,
    queued_worker: item.worker,
  };
  const agent = current && current.worker ? current.worker : t("no_agent");
  const pending = (state.approvals || []).filter((approval) =>
    isRun ? approval.run_id === item.run_id : approval.task_id === item.id
  );
  const runActive = isRun && ["running", "awaiting-approval"].includes(item.status);
  const taskActive = !isRun && ["ready", "claimed", "running", "awaiting-approval"].includes(item.status);
  const taskRetriable = !isRun && canRetryTask(item, state.allTasks);
  const headActions = [
    runActive
      ? `<button type="button" class="danger" data-cancel-run="${escapeAttr(item.run_id)}">${escapeHtml(t("cancel_run"))}</button>`
      : "",
    taskActive
      ? `<button type="button" class="danger" data-cancel-task="${escapeAttr(item.id)}">${escapeHtml(t("cancel_task"))}</button>`
      : "",
    taskRetriable
      ? `<button type="button" data-retry-task="${escapeAttr(item.id)}">${escapeHtml(t("retry"))}</button>`
      : "",
  ].join("");
  const blocks = steps.map((step, index) => {
    const stepMessages = messages.filter((msg) => msg.task_id === step.id);
    const stepApprovals = pending.filter((approval) => approval.task_id === step.id);
    const stepAgent = ["claimed", "running"].includes(step.status) ? step.worker : null;
    const headerLeft = isRun
      ? `<strong>${index + 1}. ${escapeHtml(step.step_name || step.goal)}</strong>`
      : `<strong>${escapeHtml(step.goal)}</strong>`;
    const agentText = stepAgent
      ? t("current_agent", { agent: stepAgent })
      : t("agent", { agent: step.worker });
    const canCancelStep = isRun && ["ready", "claimed", "running", "awaiting-approval"].includes(step.status);
    const cancelStep = canCancelStep
      ? `<button type="button" class="danger" data-cancel-task="${escapeAttr(step.id)}">${escapeHtml(t("cancel_step"))}</button>`
      : "";
    return `
      <div class="step-block" data-step="${escapeAttr(step.id)}">
        <div class="step-head">
          <div>
            ${headerLeft}
            <div class="muted">${escapeHtml(step.id)} · ${escapeHtml(agentText)}</div>
          </div>
          <div class="row">
            <span class="status ${escapeAttr(step.status)}">${escapeHtml(statusLabel(step.status))}</span>
            ${cancelStep}
          </div>
        </div>
        <div class="timeline">
          ${stepMessages.map(renderMessage).join("")}
          ${stepApprovals.map(renderApprovalCard).join("")}
        </div>
        ${stepAttempts(step, isRun, steps)}
      </div>
    `;
  }).join("");
  const runLevel = isRun ? messages.filter((msg) => !msg.task_id) : [];
  const runLevelBlock = runLevel.length
    ? `
      <div class="step-block run-level" data-run-notes="1">
        <div class="step-head">
          <div>
            <strong>${escapeHtml(t("run_messages"))}</strong>
            <div class="muted">${escapeHtml(t("run_messages_desc"))}</div>
          </div>
        </div>
        <div class="timeline">${runLevel.map(renderMessage).join("")}</div>
      </div>
    `
    : "";
  const bodyContent = blocks + runLevelBlock || `<div class="muted">${escapeHtml(t("no_content"))}</div>`;
  const hint = t(composerHint(item.status));
  const headerMeta = isRun
    ? t("run_meta", {
        done: item.progress.completed,
        total: item.progress.total,
        name: current ? current.name : t("none"),
        agent,
        mode: worktreeModeLabel(item.worktree_mode),
      })
    : `${item.id} · ${agent} · ${item.repo || ""}`;
  detail.innerHTML = `
    <div class="detail-head">
      <div class="row">
        <h3>${escapeHtml(isRun ? item.name : item.goal)}</h3>
        <div class="row">
          <span class="status ${escapeAttr(item.status)}">${escapeHtml(statusLabel(item.status))}</span>
          ${headActions}
        </div>
      </div>
      <div class="muted">${escapeHtml(headerMeta)}</div>
    </div>
    <div class="detail-body">${bodyContent}</div>
    <div class="composer-hint">${escapeHtml(hint)}</div>
    <form id="composer" class="composer">
      <textarea id="composer-input" rows="2" placeholder="${escapeAttr(t("composer_ph"))}"></textarea>
      <button type="submit" class="primary">${escapeHtml(t("send"))}</button>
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
    const submitButton = event.submitter || event.target.querySelector('button[type="submit"]');
    await withBusy(submitButton, async () => {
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
    });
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
    return "hint_awaiting";
  }
  if (status === "ready" || status === "claimed") {
    return "hint_ready";
  }
  if (status === "running") {
    return "hint_running";
  }
  return "hint_terminal";
}

function renderMessage(msg) {
  const roleKey = { system: "role_system", assistant: "role_assistant", user: "role_user" }[msg.role];
  const label = roleKey ? t(roleKey) : msg.role;
  return `<div class="msg ${escapeAttr(msg.role)}"><div class="msg-meta">${escapeHtml(label)} · ${escapeHtml(messageKindLabel(msg.kind))}</div>${escapeHtml(msg.content)}</div>`;
}

function renderApprovalCard(approval) {
  const note = approval.note
    ? `<div class="muted">${escapeHtml(t("approval_note", { note: approval.note }))}</div>`
    : "";
  return `
    <div class="approval-card">
      <strong>${escapeHtml(t("awaiting_confirm"))}</strong>
      <div>${escapeHtml(approval.summary)}</div>
      ${note}
      <div class="muted">${escapeHtml(approval.approval_id)} · ${escapeHtml(enumLabel(approval.timing, TIMING_KEYS))} · ${escapeHtml(enumLabel(approval.action, ACTION_KEYS))}</div>
      <div class="actions">
        <button type="button" class="primary" data-approve="${escapeAttr(approval.approval_id)}" data-ver="${escapeAttr(approval.content_version)}">${escapeHtml(t("approve"))}</button>
        <button type="button" class="danger" data-reject="${escapeAttr(approval.approval_id)}" data-ver="${escapeAttr(approval.content_version)}">${escapeHtml(t("reject"))}</button>
      </div>
    </div>
  `;
}

function depsCompleted(task, tasks) {
  const depends = task.depends_on || [];
  if (!depends.length) {
    return true;
  }
  const statuses = new Map((tasks || []).map((item) => [item.id, item.status]));
  return depends.every((id) => statuses.get(id) === "completed");
}

function canRetryTask(task, tasks) {
  if (!["failed", "timeout", "cancelled"].includes(task.status)) {
    return false;
  }
  return depsCompleted(task, tasks);
}

function stepAttempts(step, isRun, siblingTasks) {
  const attempts = step.attempts || [];
  const canRetryStep = isRun && canRetryTask(step, siblingTasks);
  if (!attempts.length && !step.error_message && !canRetryStep) {
    return "";
  }
  const canFork = step.status === "completed";
  const picks = attempts.map((item) => {
    const selected = Number(state.selectedAttempts[step.id]) === Number(item.attempt) ? "primary" : "";
    const label = t("attempt_label", { attempt: item.attempt, status: statusLabel(item.status) });
    const pick = `<button type="button" class="attempt-pick ${selected}" data-task="${escapeAttr(step.id)}" data-attempt="${escapeAttr(item.attempt)}">${escapeHtml(label)}</button>`;
    const fork = canFork && item.output_commit
      ? `<button type="button" class="fork-task" data-task="${escapeAttr(step.id)}" data-attempt="${escapeAttr(item.attempt)}">${escapeHtml(t("fork_this"))}</button>`
      : "";
    return `<span class="attempt-item">${pick}${fork}</span>`;
  }).join("");
  const error = step.error_message
    ? `<div class="error-line">${escapeHtml(t("failure_reason", { type: step.error_type || "", message: step.error_message }))}</div>`
    : "";
  const retry = canRetryStep
    ? `<button type="button" class="retry-step" data-retry-task="${escapeAttr(step.id)}">${escapeHtml(t("retry_step"))}</button>`
    : "";
  const fallbackFork = !attempts.some((item) => item.output_commit)
    && step.status === "completed" && step.output_commit
    ? `<button type="button" class="fork-task" data-task="${escapeAttr(step.id)}">${escapeHtml(t("fork_commit"))}</button>`
    : "";
  return `<div class="attempts"><div class="attempt-picks">${picks}${retry}${fallbackFork}</div>${error}</div>`;
}

function bindStepActions(root) {
  root.querySelectorAll("[data-approve], [data-reject]").forEach((btn) => {
    btn.onclick = () => withBusy(btn, () => decide(
      btn.dataset.approve || btn.dataset.reject,
      btn.dataset.approve ? "approved" : "rejected",
      btn.dataset.ver
    ));
  });
  root.querySelectorAll(".attempt-pick").forEach((button) => {
    button.onclick = () => withBusy(button, async () => {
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
    });
  });
  root.querySelectorAll(".fork-task").forEach((button) => {
    button.onclick = () => withBusy(button, async () => {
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
    });
  });
  root.querySelectorAll("[data-cancel-run]").forEach((button) => {
    button.onclick = () => withBusy(button, async () => {
      if (!window.confirm(t("confirm_cancel_run"))) {
        return;
      }
      try {
        clearError();
        await api(`/api/runs/${button.dataset.cancelRun}/cancel`, {
          method: "POST",
          body: "{}",
        });
        await refresh();
      } catch (err) {
        showError(err);
      }
    });
  });
  root.querySelectorAll("[data-cancel-task]").forEach((button) => {
    button.onclick = () => withBusy(button, async () => {
      if (!window.confirm(t("confirm_cancel_task"))) {
        return;
      }
      try {
        clearError();
        await api(`/api/tasks/${button.dataset.cancelTask}/cancel`, {
          method: "POST",
          body: "{}",
        });
        await refresh();
      } catch (err) {
        showError(err);
      }
    });
  });
  root.querySelectorAll("[data-retry-task]").forEach((button) => {
    button.onclick = () => withBusy(button, async () => {
      try {
        clearError();
        await api(`/api/tasks/${button.dataset.retryTask}/retry`, {
          method: "POST",
          body: "{}",
        });
        await refresh();
      } catch (err) {
        showError(err);
      }
    });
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
    ? `<div class="error-line">${escapeHtml(t("failure_reason", { type: detail.error_type || "", message: detail.error_message }))}</div>`
    : "";
  const commits = `<div class="muted">${escapeHtml(t("attempt_commits", {
    input: detail.input_commit || t("none"),
    output: detail.output_commit || t("none"),
    status: statusLabel(detail.status),
  }))}</div>`;
  const blocks = Object.entries(ARTIFACT_KEYS).map(([key, labelKey]) =>
    texts[key] ? `<div class="muted">${escapeHtml(t(labelKey))}</div><pre class="artifact">${escapeHtml(texts[key])}</pre>` : ""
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
        <div class="muted">${escapeHtml(t("template_meta", {
          version: tpl.version,
          mode: worktreeModeLabel(tpl.worktree_mode),
          steps: tpl.steps.length,
        }))}</div>
        <div class="actions"><button type="button" data-edit="${escapeAttr(tpl.template_id)}">${escapeHtml(t("edit"))}</button></div>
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
  openModal("templates-modal");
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

function applyStaticText() {
  document.documentElement.lang = lang();
  document.querySelectorAll("[data-i18n]").forEach((node) => {
    node.textContent = t(node.dataset.i18n);
  });
  document.querySelectorAll("[data-i18n-placeholder]").forEach((node) => {
    node.placeholder = t(node.dataset.i18nPlaceholder);
  });
  document.querySelectorAll("[data-i18n-title]").forEach((node) => {
    const text = t(node.dataset.i18nTitle);
    node.title = text;
    node.setAttribute("aria-label", text);
  });
  renderHealth();
}

function themePref() {
  return localStorage.getItem("tloom-theme") || "system";
}

function renderLangPicker() {
  const root = document.getElementById("lang-picker");
  const current = langPref();
  root.innerHTML = "";
  LANG_OPTIONS.forEach((option) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "picker-chip" + (current === option.code ? " active" : "");
    button.textContent = option.code === "system" ? t("follow_system") : option.native;
    button.onclick = () => {
      localStorage.setItem("tloom-lang", option.code);
      applyPreferences();
      root.classList.add("hidden");
      refresh();
    };
    root.appendChild(button);
  });
}

function renderThemePicker() {
  const root = document.getElementById("theme-picker");
  const current = themePref();
  root.innerHTML = "";
  [["system", "theme_system"], ["light", "theme_light"], ["dark", "theme_dark"]].forEach(([code, key]) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "picker-chip" + (current === code ? " active" : "");
    button.textContent = t(key);
    button.onclick = () => {
      localStorage.setItem("tloom-theme", code);
      applyPreferences();
      root.classList.add("hidden");
    };
    root.appendChild(button);
  });
}

function applyPreferences() {
  const theme = themePref();
  const effective = theme === "system"
    ? (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark")
    : theme;
  document.body.classList.toggle("theme-light", effective === "light");
  if (window.tloomSetTheme) {
    window.tloomSetTheme(effective);
  }
  const langOption = LANG_OPTIONS.find((item) => item.code === langPref()) || LANG_OPTIONS[0];
  document.getElementById("setting-lang-value").textContent = langOption.code === "system"
    ? t("follow_system")
    : langOption.native;
  document.getElementById("setting-theme-value").textContent = t(
    theme === "light" ? "theme_light" : theme === "dark" ? "theme_dark" : "theme_system"
  );
  applyStaticText();
  renderLangPicker();
  renderThemePicker();
  const draftMeta = document.getElementById("draft-meta");
  if (draftMeta && state.currentRun && state.currentRun.status === "draft") {
    draftMeta.textContent = t("draft_meta", { revision: state.currentRun.revision });
    const draftStatus = document.getElementById("draft-status");
    if (draftStatus) {
      draftStatus.textContent = statusLabel(state.currentRun.status);
    }
  }
}

function closeModal(id) {
  document.getElementById(id).classList.add("hidden");
}

function openModal(id) {
  closeModal("settings");
  closeModal("templates-modal");
  closeModal("create-modal");
  document.getElementById("lang-picker").classList.add("hidden");
  document.getElementById("theme-picker").classList.add("hidden");
  document.getElementById(id).classList.remove("hidden");
}

document.getElementById("refresh").onclick = () => refresh();
document.getElementById("open-create").onclick = () => openModal("create-modal");
document.getElementById("close-create").onclick = () => closeModal("create-modal");
document.getElementById("create-modal").onclick = (event) => {
  if (event.target.id === "create-modal") {
    closeModal("create-modal");
  }
};
document.getElementById("open-templates").onclick = () => openModal("templates-modal");
document.getElementById("close-templates").onclick = () => closeModal("templates-modal");
document.getElementById("templates-modal").onclick = (event) => {
  if (event.target.id === "templates-modal") {
    closeModal("templates-modal");
  }
};
document.getElementById("open-settings").onclick = () => openModal("settings");
document.getElementById("close-settings").onclick = () => closeModal("settings");
document.getElementById("settings").onclick = (event) => {
  if (event.target.id === "settings") {
    closeModal("settings");
  }
};
document.getElementById("edit-lang").onclick = () => {
  document.getElementById("theme-picker").classList.add("hidden");
  document.getElementById("lang-picker").classList.toggle("hidden");
};
document.getElementById("edit-theme").onclick = () => {
  document.getElementById("lang-picker").classList.add("hidden");
  document.getElementById("theme-picker").classList.toggle("hidden");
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
      name: t("default_step_name"),
      goal: "",
      worker: "grok",
      confirm_after: true,
      code_step: true,
      acceptance: [t("default_acceptance")],
      checks: [],
    },
  ], null, 2);
};
document.getElementById("cancel-template").onclick = () => {
  document.getElementById("template-form").classList.add("hidden");
};
document.getElementById("template-form").onsubmit = (event) => {
  event.preventDefault();
  const form = event.target;
  const button = event.submitter || form.querySelector('button[type="submit"]');
  return withBusy(button, async () => {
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
  });
};
document.getElementById("draft-form").onsubmit = (event) => {
  event.preventDefault();
  const form = event.target;
  const button = event.submitter || form.querySelector('button[type="submit"]');
  return withBusy(button, async () => {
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
      closeModal("create-modal");
      await refresh();
      select("run", run.run_id);
    } catch (err) {
      showError(err);
    }
  });
};
document.getElementById("single-form").onsubmit = (event) => {
  event.preventDefault();
  const form = event.target;
  const button = event.submitter || form.querySelector('button[type="submit"]');
  return withBusy(button, async () => {
    try {
      clearError();
      const task = await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({ text: form.text.value }),
      });
      form.text.value = "";
      closeModal("create-modal");
      await refresh();
      select("task", task.id);
    } catch (err) {
      showError(err);
    }
  });
};

if (window.matchMedia) {
  const lightScheme = window.matchMedia("(prefers-color-scheme: light)");
  const onSchemeChange = () => {
    if ((localStorage.getItem("tloom-theme") || "system") === "system") {
      applyPreferences();
    }
  };
  if (lightScheme.addEventListener) {
    lightScheme.addEventListener("change", onSchemeChange);
  } else if (lightScheme.addListener) {
    lightScheme.addListener(onSchemeChange);
  }
}

window.addEventListener("languagechange", () => {
  if (langPref() === "system") {
    applyPreferences();
    refresh();
  }
});

applyPreferences();
refresh();
setInterval(refresh, 3000);
