"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const api = (name, ...args) => window.pywebview.api[name](...args);
const RUNNING = ["planning", "implementing", "validating"];

let state = null;
let selectedId = "";
let rendered = {};
let lastHandover = null;
let draggedTask = null;
let sawRun = false;
let overDismissed = true;

/* ---------- small helpers ---------- */

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, ch => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]));
}

function inline(text) {
  return escapeHtml(text)
    .replace(/(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.\d+)?\+00:00/g, "$1 $2 UTC")
    .replace(/\b([0-9a-f]{10})[0-9a-f]{30}\b/g, "$1")
    .replace(/(https:\/\/github\.com\/[\w.\/-]+)/g, '<a data-url="$1">$1</a>')
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|\s)✓(\s)/g, '$1<span class="ok">✓</span>$2')
    .replace(/(^|\s)✗(\s)/g, '$1<span class="bad">✗</span>$2');
}

/* Renders the Markdown NightShift writes: headings, lists, checklists, tables, indented blocks. */
// Attempt results, coloured so a failure stands out from work that passed or was kept.
const OUTCOME_CLASS = {"failed": "bad", "timed out": "bad", "no changes": "bad", "kept, unfinished": "warn",
                       "passed": "good", "in progress": "live"};
function outcomeTag(text) {
  return text.replace(/(^|· |: )(failed|timed out|no changes|kept, unfinished|passed|in progress)( ·|$)/,
    (all, before, outcome, after) => `${before}<span class="outcome ${OUTCOME_CLASS[outcome]}">${outcome}</span>${after}`);
}

function markdown(source, {metaPrefixes = []} = {}) {
  const lines = source.replace(/\r/g, "").split("\n");
  const out = [];
  let list = null;
  let kv = null;
  const closeKv = () => { if (kv) { out.push(`<dl class="kv">${kv.join("")}</dl>`); kv = null; } };
  const closeList = () => { closeKv(); if (list) { out.push(`</${list}>`); list = null; } };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^ {4}\S/.test(line) || (line.startsWith("    ") && line.trim())) {
      const block = [];
      while (i < lines.length && (lines[i].startsWith("    ") || (!lines[i].trim() && lines[i + 1]?.startsWith("    ")))) {
        block.push(lines[i].slice(4)); i++;
      }
      i--;
      closeList();
      out.push(`<pre>${escapeHtml(block.join("\n"))}</pre>`);
      continue;
    }
    if (line.startsWith("|") && lines[i + 1]?.startsWith("|---")) {
      closeList();
      const cells = row => row.split("|").slice(1, -1).map(cell => inline(cell.trim()));
      let html = "<table><tr>" + cells(line).map(c => `<th>${c}</th>`).join("") + "</tr>";
      i += 2;
      while (i < lines.length && lines[i].startsWith("|")) {
        html += "<tr>" + cells(lines[i]).map(c => `<td>${c}</td>`).join("") + "</tr>"; i++;
      }
      i--;
      out.push(html + "</table>");
      continue;
    }
    let match;
    if ((match = /^(#{1,3}) (.*)$/.exec(line))) {
      closeList();
      const level = match[1].length;
      const over = level === 1 && match[2] === "NightShift over";
      out.push(`<h${level}${over ? ' class="over"' : ""}>${inline(match[2])}</h${level}>`);
    } else if ((match = /^(\s*)- \[([ x])\] (.*)$/.exec(line))) {
      if (list !== "ul") { closeList(); out.push("<ul>"); list = "ul"; }
      const done = match[2] === "x";
      out.push(`<li class="check${done ? " done" : ""}"><span class="box">${done ? "✓" : ""}</span><span>${inline(match[3])}</span></li>`);
    } else if ((match = /^(\s*)- (.*)$/.exec(line))) {
      if (list !== "ul") { closeList(); out.push("<ul>"); list = "ul"; }
      const attempt = /^Attempt \d+ · /.test(match[2]);
      const failed = attempt && / · (failed|timed out|no changes) · /.test(match[2] + " · ");
      out.push(`<li class="${[match[1] ? "sub" : "", attempt ? "attempt" : "", failed ? "failed" : ""].filter(Boolean).join(" ")}">${
        attempt ? outcomeTag(inline(match[2])) : inline(match[2]).replace(/^Validation: exit ([1-9]\d*)/, 'Validation: <span class="outcome bad">exit $1</span>')}</li>`);
    } else if ((match = /^\d+\. (.*)$/.exec(line))) {
      if (list !== "ol") { closeList(); out.push("<ol>"); list = "ol"; }
      out.push(`<li>${inline(match[1])}</li>`);
    } else if (!line.trim()) {
      if (!kv) closeList();
    } else if (metaPrefixes.some(prefix => line.startsWith(prefix)) && (match = /^([^:]+): (.*)$/.exec(line))) {
      if (list) { out.push(`</${list}>`); list = null; }
      kv = kv || [];
      const value = match[1] === "State" ? `<span class="s-${escapeHtml(match[2])}">${inline(match[2])}</span>` : inline(match[2]);
      kv.push(`<dt>${escapeHtml(match[1].replace(" (UTC)", ""))}</dt><dd>${value}</dd>`);
    } else if (/^Stopped: /.test(line)) {
      closeList();
      out.push(`<p class="stopped">${inline(line.slice(9))}</p>`);
    } else if (/^Attempt \d+: /.test(line)) {
      closeList();
      out.push(`<p class="attempt-head">${outcomeTag(inline(line))}</p>`);
    } else if (line === "Failing checks:") {
      closeList();
      out.push(`<p class="failing">Failing checks</p>`);
    } else if (/^(Token speed|Local model:)/.test(line)) {
      closeList();
      out.push(`<p class="note">${inline(line)}</p>`);
    } else {
      closeList();
      out.push(`<p>${inline(line)}</p>`);
    }
  }
  closeList();
  return out.join("\n");
}

function setHtml(element, key, html) {
  if (rendered[key] === html) return false;
  rendered[key] = html;
  const top = element.scrollTop;
  element.innerHTML = html;
  element.scrollTop = top;
  return true;
}

function say(message, isError = false) {
  const status = $("#status");
  status.textContent = message || "Ready";
  status.classList.toggle("error", isError);
}

async function act(promise, {onOk} = {}) {
  try {
    const result = await promise;
    if (result && result.ok === false) { say(result.message, true); return result; }
    if (result?.message) say(result.message.split("\n").pop());
    if (onOk) await onOk(result);
    return result;
  } catch (error) {
    say(String(error), true);
  } finally {
    refresh();
  }
}

/* ---------- rendering ---------- */

function render() {
  const s = state;
  $("#demoBadge").hidden = !s.demo;
  // Top bar chips show short names; the tooltip has the full ones.
  $("#projectName").textContent = s.project.connected ? s.project.name.split("/").pop() : "Connect a project";
  $("#projectSource").textContent = s.project.connected ? s.project.source.replace(/^origin\//, "") : "—";
  $("#projectChip").title = s.project.connected ? `${s.project.name}, starting from ${s.project.source}` : "Project and starting branch";
  $("#setupProject").textContent = s.project.connected ? s.project.name : "No project connected";
  $("#setupSource").textContent = s.project.connected ? `starts from ${s.project.source}` : "";
  const validation = $("#setupValidation");
  if (validation.dataset.saved !== s.project.validation && document.activeElement !== validation) {
    validation.value = s.project.validation;
    validation.dataset.saved = s.project.validation;
  }
  validation.disabled = !s.project.connected;
  $("#saveValidationBtn").disabled = !s.project.connected || !validation.value.trim();
  if (!s.busy) $("#detectValidationBtn").disabled = !s.project.connected;
  if (document.activeElement !== $("#publishing")) $("#publishing").value = s.publishing;
  if (document.activeElement !== $("#attempts")) $("#attempts").value = s.retries.attempts;
  if (document.activeElement !== $("#takeover")) $("#takeover").value = s.retries.takeover;
  $("#rotateWriters").checked = Boolean(s.retries.rotate);
  $("#nightPlan").checked = s.retries.night_plan !== "off";
  $("#nightReview").checked = s.retries.night_review !== "off";
  $("#connectBtn").textContent = s.project.connected && !s.demo ? "Change project" : "Connect GitHub";
  $("#modelName").textContent = s.local.model ? s.local.model.split("/").pop() : (s.demo ? "Demo coder" : "Set up coder");
  $("#modelChip").title = s.local.model ? `Local model: ${s.local.model}` : "Local model";
  $("#modelLed").classList.toggle("on", Boolean(s.local.model));
  $("#demoBtn").textContent = s.demo ? "Leave the demo" : "Try the demo";
  $("#demoBtn").hidden = s.project.connected && !s.demo;

  renderArchitects();

  const endpoint = $("#endpoint");
  if (document.activeElement !== endpoint && endpoint.dataset.saved !== s.local.endpoint) {
    endpoint.value = s.local.endpoint; endpoint.dataset.saved = s.local.endpoint;
  }
  $("#modelStatus").textContent = endpoint.value.trim() !== s.local.endpoint
    ? "Test this address before running."
    : s.local.model ? `Aider · ${s.local.model}`
      : s.demo ? "Demo coder writes sample text without an AI model." : "Install Aider and connect a model to run real tasks.";

  const branch = $("#branchName");
  branch.placeholder = s.default_branch;
  if (!branch.dataset.edited && document.activeElement !== branch) branch.value = s.default_branch;
  $(".window-controls").hidden = !s.custom_frame;
  $(".window-resize").hidden = !s.custom_frame || $('[data-window="restore"]') !== null;
  renderTasks();
  renderDash();
  renderLedger();
  renderHandover();
  setHtml($("#log"), "log", escapeHtml(s.log || "Nothing has run yet."));
  renderPill();

  const busy = Boolean(s.busy);
  $("#startBtn").disabled = busy || !s.project.connected;
  $("#onceBtn").disabled = busy || !s.project.connected;
  $("#readyBtn").disabled = busy || !s.project.connected;
  $("#stopBtn").hidden = !s.running;
  $("#stopBtn").disabled = s.stopping;
  $("#startBtn").hidden = s.running;
  $("#awakeHint").textContent = s.keep_awake || "This computer can't be kept awake automatically; turn off sleep for tonight.";
  if (busy) {
    const status = $("#status");
    const label = `<span class="spinner"></span>${escapeHtml(s.busy)}…`;
    if (status.innerHTML !== label) { status.innerHTML = label; status.classList.remove("error"); }
  } else if ($("#status .spinner")) {
    say("Ready");
  }
}

function renderPill() {
  const s = state;
  const pill = $("#pill");
  const active = s.tasks.find(task => ["planning", "implementing", "validating"].includes(task.status));
  let text = "Idle", kind = "";
  if (s.running || active) {
    kind = "running";
    text = active ? `Working on “${active.title}”` : "NightShift starting…";
  } else if (!overDismissed && s.handover) {
    kind = "over"; text = "NightShift over";
  } else if (s.busy) {
    text = s.busy;
  }
  pill.className = `pill ${kind}`;
  $("#pillText").textContent = text;
}

function renderArchitects() {
  const keys = [state.demo, ...state.architects.map(a => a.key)].join(",");
  const architects = state.architects.filter(a => state.demo || a.key !== "mock");
  $("#architectNames").textContent = architects.length ? architects.map(a => a.label).join(" → ") : "Add architect";
  $("#architectChip").title = architects.length ? `Asked in this order: ${architects.map(a => a.label).join(", then ")}` : "Add an architect";
  $("#architectLed").classList.toggle("on", architects.length > 0);
  // The Setup list and the top bar's Architects dialog show the same order.
  $$("[data-architects]").forEach(list => {
    if (list.dataset.keys === keys) return;
    list.dataset.keys = keys;
    list.innerHTML = architects.length ? architects.map((a, index) => `
      <li draggable="true" data-key="${a.key}">
        <svg class="grip"><use href="#i-grip"/></svg>
        <span class="rank">${index + 1}</span><span class="name">${escapeHtml(a.label)}</span>
        ${index === 0 ? '<span class="primary-tag">first choice</span>' : ""}
        ${a.key === "mock" ? "" : `<button class="x" title="Remove" data-remove="${a.key}"><svg><use href="#i-x"/></svg></button>`}
      </li>`).join("") : '<li>Add an architect to plan and review real tasks.</li>';
  });
}

async function taskDialog(taskId) {
  const details = await api("task_details", taskId);
  if (!details.ok || !details.editable) { say(details.message || "This task has started, so it can't be edited."); return; }
  const modal = openModal("tpl-task");
  const description = $('[name="description"]', modal);
  const steps = $('[name="steps"]', modal);
  description.value = details.description;
  steps.value = details.steps.join("\n");
  setTimeout(() => description.focus(), 30);
  const files = $('[data-part="attachments"]', modal);
  const showFiles = list => {
    files.innerHTML = list.length ? list.map(file =>
      `<span class="chip-file ${file.kind}">${escapeHtml(file.name)}<button title="Remove attachment" data-detach="${escapeHtml(file.name)}">×</button></span>`).join("")
      : '<span class="hint">None yet. Screenshots, mock-ups, a screen recording of a bug, or notes all help.</span>';
  };
  showFiles(details.attachments);
  const reload = async () => showFiles((await api("task_details", taskId)).attachments || []);
  modal.addEventListener("click", async event => {
    const name = event.target.closest("[data-detach]")?.dataset.detach;
    if (name) {
      const result = await api("detach_file", taskId, name);
      if (result.ok) { reload(); refresh(); } else notice(modal, result.message, "error");
      return;
    }
    const action = event.target.closest("[data-act]")?.dataset.act;
    if (action === "close") closeModal();
    if (action === "attach") {
      let picked;
      try { picked = await api("choose_attachments"); }
      catch (error) { notice(modal, `Couldn't open the file picker: ${error}`, "error"); return; }
      if (picked.message) notice(modal, picked.message, "error");
      if (!picked.files?.length) return;
      notice(modal, picked.files.some(file => file.kind === "video") ? "Attaching… videos take a moment to turn into frames." : "Attaching…");
      const result = await api("attach_files", taskId, picked.files.map(file => file.path));
      if (result.ok) { notice(modal, ""); reload(); refresh(); } else notice(modal, result.message, "error");
    }
    if (action === "save" || action === "remove") {
      const result = await (action === "save" ? api("edit_task", taskId, description.value, steps.value) : api("remove_task", taskId));
      if (result.ok) { closeModal(); say(action === "save" ? "Task saved." : "Task removed."); refresh(); }
      else notice(modal, result.message, "error");
    }
  });
}

function architectsDialog() {
  const modal = openModal("tpl-architects");
  wireArchitectList($("[data-architects]", modal));
  renderArchitects();
  modal.addEventListener("click", event => {
    const action = event.target.closest("[data-act]")?.dataset.act;
    if (action === "close") closeModal();
    if (action === "add") architectDialog();
  });
}

// Architect order: drag to reorder, × to remove.
function wireArchitectList(list) {
  let dragged = null;
  list.addEventListener("dragstart", event => { dragged = event.target.closest("li"); dragged?.classList.add("dragging"); });
  list.addEventListener("dragend", () => { dragged?.classList.remove("dragging"); $$("li", list).forEach(li => li.classList.remove("over")); });
  list.addEventListener("dragover", event => {
    event.preventDefault();
    const target = event.target.closest("li");
    $$("li", list).forEach(li => li.classList.toggle("over", li === target && li !== dragged));
  });
  list.addEventListener("drop", event => {
    event.preventDefault();
    const target = event.target.closest("li");
    if (!dragged || !target || target === dragged) return;
    const keys = $$("li", list).map(li => li.dataset.key);
    const from = keys.indexOf(dragged.dataset.key);
    keys.splice(from, 1);
    keys.splice(keys.indexOf(target.dataset.key) + (from <= keys.indexOf(target.dataset.key) ? 1 : 0), 0, dragged.dataset.key);
    act(api("save_architects", keys));
  });
  list.addEventListener("click", event => {
    const key = event.target.closest("[data-remove]")?.dataset.remove;
    if (key) act(api("save_architects", state.architects.map(a => a.key).filter(k => k !== key)));
  });
}

const SHELVED = ["backlog", "written_off"];
const UNFINISHED = ["failed", "blocked", "interrupted"];
let showWrittenOff = false;

function renderTasks() {
  // Redrawing mid-drag would drop the row being dragged; the next refresh catches up.
  if (draggedTask) return;
  // Finished work from earlier nights lives in History; the list keeps tonight and what's waiting.
  const tasks = state.tasks.filter(task => !SHELVED.includes(task.status) && !task.earlier);
  $("#taskCount").textContent = tasks.length ? String(tasks.length) : "";
  if (!state.selected || !state.tasks.some(t => t.id === selectedId)) selectedId = state.selected?.id || "";
  const stepDots = task => task.step_lights.length
    ? `<span class="lights" aria-hidden="true">${task.step_lights.map(step =>
        `<i class="${step.light}" title="${escapeHtml(step.label)}: ${escapeHtml(step.description)}"></i>`).join("")}</span>`
    : "";
  const steps = task => task.id === selectedId && task.step_lights.length
    ? `<ul class="steps-list">${task.step_lights.map(step => `
        <li><span class="light ${step.light}">${escapeHtml(step.label)}</span>
        <span class="desc">${escapeHtml(step.description)}</span>${step.commit ? `<code>${step.commit}</code>` : ""}</li>`).join("")}</ul>`
    : "";
  const html = tasks.length ? tasks.map((task, index) => `
    <div class="task ${task.status}${task.id === selectedId ? " selected" : ""}" data-id="${task.id}"${
      task.status === "pending" ? ' draggable="true" title="Drag to change the order"' : ""}>
      <span class="num">${index + 1}</span>
      <span class="title">${escapeHtml(task.title)}</span>
      <span class="meta">
        ${stepDots(task)}
        ${task.steps ? `<span>${task.done}/${task.steps}</span>` : ""}
        ${task.commit ? `<span title="Commit">${task.commit}</span>` : ""}
        ${task.attachments ? `<span class="clip" title="${task.attachments} attachment${task.attachments > 1 ? "s" : ""}"><svg><use href="#i-clip"/></svg>${task.attachments}</span>` : ""}
        <span class="light ${task.light}">${escapeHtml(task.light_label)}</span>
        ${UNFINISHED.includes(task.status) ? `<span class="fate">
          <button data-fate="retry" data-fate-id="${task.id}" title="Run it again on the next night, from its last finished step">Next night</button>
          <button data-fate="backlog" data-fate-id="${task.id}" title="Keep it for later">Backlog</button>
          <button data-fate="writeoff" data-fate-id="${task.id}" title="Give up on it; it stays on record">Write off</button></span>` : ""}
        ${task.editable ? `<button class="icon-btn edit-task" data-edit="${task.id}" title="Edit this task"><svg><use href="#i-edit"/></svg></button>` : ""}
        ${RUNNING.includes(task.status) ? "" : `<button class="icon-btn remove-task" data-remove-task="${task.id}" title="Delete this task"><svg><use href="#i-trash"/></svg></button>`}
      </span>
    </div>${steps(task)}`).join("")
    : `<div class="empty"><svg><use href="#i-list"/></svg><strong>No tasks yet</strong>
       Type one above, or drop a Markdown note anywhere.<br>
       ${state.project.connected ? "" : "Connect a project first, or try the demo in Setup."}</div>`;
  setHtml($("#tasklist"), "tasks", html);
  renderEarlier(tasks);
  renderBacklog();
  // The colour key sits in its own panel under the list, once a night has started on it.
  const legend = $("#legend");
  legend.hidden = !tasks.some(task => !task.editable);
  setHtml(legend, "legend", `<span class="legend-title">Key</span>${Object.entries(state.lights).map(([key, label]) =>
    `<span class="light ${key}">${escapeHtml(label)}</span>`).join("")}`);
}

// A line under the list: how much finished work has moved to History, and a way to tidy the list now.
function renderEarlier(listed) {
  const earlier = state.tasks.filter(task => task.earlier).length;
  const finished = listed.filter(task => task.status === "completed").length;
  const panel = $("#earlier");
  panel.hidden = !earlier && !finished;
  setHtml(panel, "earlier", `${earlier
      ? `<button data-show-history title="Every night's tasks, with their results">${earlier} done on earlier nights · History</button>`
      : ""}<span class="grow"></span>${finished
      ? `<button data-clear-finished title="Move finished tasks to History now instead of when the next night starts">Clear finished</button>`
      : ""}`);
}

// Work kept for later, and (on request) work written off. Neither runs until sent back to the queue.
function renderBacklog() {
  const parked = state.tasks.filter(task => task.status === "backlog");
  const off = state.tasks.filter(task => task.status === "written_off");
  const panel = $("#backlog");
  panel.hidden = !parked.length && !off.length;
  const row = task => `
    <div class="task ${task.status}${task.id === selectedId ? " selected" : ""}" data-id="${task.id}">
      <span class="num">${task.status === "backlog" ? "·" : "×"}</span>
      <span class="title">${escapeHtml(task.title)}</span>
      <span class="meta">
        ${task.steps ? `<span>${task.done}/${task.steps}</span>` : ""}
        <span class="fate">
          <button data-fate="retry" data-fate-id="${task.id}" title="Put it back in the queue for the next night">Next night</button>
          ${task.status === "backlog"
            ? `<button data-fate="writeoff" data-fate-id="${task.id}" title="Give up on it; it stays on record">Write off</button>`
            : `<button data-fate="backlog" data-fate-id="${task.id}" title="Keep it for later">Backlog</button>`}
        </span>
        <button class="icon-btn remove-task" data-remove-task="${task.id}" title="Delete this task"><svg><use href="#i-trash"/></svg></button>
      </span>
    </div>`;
  setHtml(panel, "backlog", `<div class="backlog-head"><span>Backlog${parked.length ? ` · ${parked.length}` : ""}</span>
      <span class="grow"></span>${off.length ? `<button data-toggle-off>${showWrittenOff ? "Hide" : "Show"} written off (${off.length})</button>` : ""}</div>
    ${parked.map(row).join("")}${showWrittenOff ? off.map(row).join("") : ""}`);
}

function clock(seconds) {
  if (seconds == null) return "—";
  const h = Math.floor(seconds / 3600), m = Math.floor(seconds % 3600 / 60);
  return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m ${String(Math.floor(seconds % 60)).padStart(2, "0")}s`;
}

function renderDash() {
  const d = state.dashboard;
  const tiles = [
    [d.architect || "—", "Architect"],
    [d.model || "—", "Local model"],
    [d.active || (state.running ? "Starting…" : "—"), "Working on"],
    [clock(d.elapsed_seconds), "Shift time"],
    [`${d.completed} / ${d.outstanding}`, "Done / to do"],
    [String(d.retries), "Retries"],
    [d.pull_request ? `<a data-url="${escapeHtml(d.pull_request)}">${escapeHtml(d.latest_commit || "PR")}</a>`
      : escapeHtml(d.latest_commit || "—"), d.github_problem ? "Push failed" : "Latest commit", Boolean(d.github_problem)],
    [String(d.handovers), "Handovers"],
    [d.local_share == null ? "—" : `${d.local_share}%`, "Local share"],
  ];
  setHtml($("#dash"), "dash", tiles.map(([value, label, problem], index) =>
    `<div${problem ? ' class="problem"' : ""} title="${index === 6 && d.github_problem ? escapeHtml(d.github_problem) : ""}">
      <b>${index === 6 ? value : escapeHtml(value)}</b><span>${label}</span></div>`).join(""));
}

function renderLedger() {
  const chosen = state.selected;
  const task = state.tasks.find(t => t.id === chosen?.id);
  $("#retryBtn").hidden = !chosen?.can_retry;
  $("#backlogBtn").hidden = !chosen?.can_backlog;
  $("#writeOffBtn").hidden = !chosen?.can_write_off;
  const steps = task?.steps || 0;
  $("#ledgerSteps").textContent = steps ? `${task.done} of ${steps} steps` : "";
  const fraction = steps ? task.done / steps : task?.status === "completed" ? 1 : 0;
  $("#progress").style.width = `${Math.round(fraction * 100)}%`;
  const html = chosen
    ? markdown(chosen.ledger.replace(/^# NightShift ledger · \w+\n\n/, "# "),
        {metaPrefixes: ["Branch:", "Source:", "State:", "Architect:", "Updated", "Run time:", "Local model:", "Base revision:", "Commit:"]})
    : `<div class="empty"><svg><use href="#i-terminal"/></svg><strong>Nothing selected</strong>
       Pick a task to see its plan, attempts, validation and review.</div>`;
  setHtml($("#ledger"), "ledger", html);
}

const KIND_NAMES = {project: "Fix in the project", setting: "Change a setting", nightshift: "For NightShift"};

function renderReview() {
  const review = state.review;
  const card = $("#reviewCard");
  card.hidden = !review || !review.findings.length;
  if (card.hidden) return;
  setHtml(card, "review", `<div class="review-head"><svg><use href="#i-sunrise"/></svg><div><h3>What kept going wrong</h3>
      <p>${escapeHtml(review.summary)} <span class="faint">Reviewed by ${escapeHtml(review.architect)}.</span></p></div></div>
    ${review.findings.map((finding, index) => `<div class="finding ${finding.kind}">
      <div class="finding-top"><span class="kind">${KIND_NAMES[finding.kind]}</span>
        ${finding.attempts ? `<span class="cost">${finding.attempts} attempts tonight</span>` : ""}
        ${finding.recurring ? `<span class="cost recurring">also on ${finding.recurring} earlier night${finding.recurring === 1 ? "" : "s"}</span>` : ""}
        <span class="confidence">${escapeHtml(finding.confidence)} confidence</span></div>
      <div class="problem">${escapeHtml(finding.problem)}</div>
      <div class="suggestion">${escapeHtml(finding.suggestion)}</div>
      ${finding.task ? `<button class="btn small" data-review-add="${index + 1}" title="${escapeHtml(finding.task)}"><svg><use href="#i-plus"/></svg>Add as task</button>` : ""}
      ${finding.kind === "nightshift" ? `<button class="btn small" data-review-report="${index + 1}">Copy report</button>` : ""}
    </div>`).join("")}`);
}

function renderHandover() {
  renderReview();
  const handover = state.handover;
  const html = handover
    ? markdown(handover.content, {metaPrefixes: ["Branch:", "Started:", "Finished:", "Result:", "Still queued:", "GitHub:"]})
    : `<div class="empty"><svg><use href="#i-sunrise"/></svg><strong>No handover yet</strong>
       When a NightShift ends, a summary lands here: what got done, any problems, and where the time went.</div>`;
  setHtml($("#handover"), "handover", html);

  const updated = handover?.updated ?? null;
  if (lastHandover !== null && updated !== null && updated > lastHandover && sawRun) {
    showOver(handover.content);
    sawRun = false;
  }
  if (lastHandover === null || updated !== null) lastHandover = updated ?? 0;
}

function showOver(content) {
  // Older engines only wrote the handover; the finish screen needs the shift record.
  if (state?.finale) { showFinale(state.finale); return; }
  overDismissed = false;
  $("#handoverNew").hidden = false;
  const result = /Result: (\d+) of (\d+)/.exec(content);
  const modal = openModal("tpl-over");
  $('[data-part="lead"]', modal).textContent = result ? `${result[1]} of ${result[2]} tasks done.` : "Here's how the night went.";
  modal.addEventListener("click", event => {
    if (event.target.dataset.act === "read") { showTab("handover"); closeModal(); }
    if (event.target.dataset.act === "close") closeModal();
  });
}

/* The finish screen: what got done, where it is, and a little celebration when it all got done. */
function showFinale(f) {
  localStorage.setItem("nightshift.finale", f.id);
  overDismissed = false;
  $("#handoverNew").hidden = false;
  closeModal();
  const modal = openModal("tpl-over");
  const all = f.total > 0 && f.done === f.total && !f.stopped;
  modal.classList.toggle("tada", all);
  $('[data-part="title"]', modal).textContent = all ? "Tada!" : f.stopped ? "Stopped" : "NightShift over";
  const unfinished = f.tasks.filter(task => !task.done && task.status !== "pending");
  $('[data-part="lead"]', modal).textContent = all
    ? `Everything on the list is done${f.pushed != null ? " and on GitHub" : ""}.`
    : f.stopped ? "You stopped the night. Progress is saved; Retry carries on."
    : f.stopped_at ? `Stopped at “${f.stopped_at}”: its problem would have stopped every task after it.`
    : unfinished.length ? `${unfinished.length} task${unfinished.length === 1 ? "" : "s"} didn't finish; the night carried on with the rest.`
    : "Here's how the night went.";
  $('[data-part="stats"]', modal).innerHTML = [
    [`${f.done}/${f.total}`, "tasks done"],
    [f.pushed != null ? `${f.pushed}/${f.commits}` : `${f.commits}`, f.pushed != null ? "commits pushed" : "commits"],
    [escapeHtml(shortDuration(f.seconds) || "—"), "worked"],
  ].map(([value, label]) => `<div><b>${value}</b><span>${label}</span></div>`).join("");
  $('[data-part="tasks"]', modal).innerHTML = f.tasks.slice(0, 12).map(task =>
    `<li class="${task.done ? "ok" : task.status === "pending" ? "wait" : "bad"}"><span class="mark">${
      task.done ? "✓" : task.status === "pending" ? "·" : "!"}</span>${escapeHtml(task.title)}</li>`).join("")
    + (f.tasks.length > 12 ? `<li class="wait"><span class="mark">…</span>and ${f.tasks.length - 12} more</li>` : "");
  const offload = $('[data-part="offload"]', modal);
  offload.innerHTML = f.offload ? offloadCharts(f.offload) : "";
  offload.hidden = !offload.innerHTML;
  $('[data-part="badges"]', modal).innerHTML = f.badges.map(name => `<span class="award">★ ${escapeHtml(name)}</span>`).join("");
  $('[data-act="pr"]', modal).hidden = !f.pull_request;
  $('[data-act="share"]', modal).hidden = !f.done;
  if (all && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
    const colours = ["#8b7cf6", "#4ade80", "#fbbf24", "#60a5fa", "#f472b6"];
    $(".confetti", modal).innerHTML = Array.from({length: 46}, (_, i) =>
      `<i style="left:${(i * 37) % 100}%;background:${colours[i % colours.length]};animation-delay:${(i % 9) * 0.09}s;animation-duration:${1.6 + (i % 5) * 0.25}s;transform:rotate(${i * 29}deg)"></i>`).join("");
  }
  modal.addEventListener("click", event => {
    const action = event.target.closest("[data-act]")?.dataset.act;
    if (action === "read") { showTab("handover"); closeModal(); }
    if (action === "pr") api("open_link", f.pull_request);
    if (action === "share") { closeModal(); shareDialog(f.id); }
    if (action === "close") closeModal();
  });
}

/* How much of the night the local model carried: a donut of the accepted work by writer, and
   bars for where the time went, including local attempts that were thrown away. */
const OFFLOAD = {local: "#338ced", architect: "#e76624", checks: "#6b7280"};
function offloadCharts(o) {
  const s = o.seconds;
  const total = Object.values(s).reduce((a, b) => a + b, 0);
  const share = o.local_utilisation_percent;
  if (share == null || !total) return "";
  const hours = value => value >= 3600 ? `${(value / 3600).toFixed(1)} h` : `${Math.round(value / 60)} min`;
  const pct = value => `${Math.round(100 * value / total)}%`;
  const basis = o.local_code_percent != null
    ? `${o.local_lines} of ${o.local_lines + o.architect_lines} lines changed` : "attempts that were kept";
  // Donut: two arcs with a 2px surface gap where they meet.
  const r = 46, c = 2 * Math.PI * r, localLen = c * share / 100;
  const gap = share > 0 && share < 100 ? 2 : 0;
  const arc = (length, offset, colour, label) => length > 0 ? `<circle r="${r}" cx="60" cy="60" fill="none" stroke="${colour}"
      stroke-width="16" stroke-dasharray="${Math.max(0, length - gap)} ${c}" stroke-dashoffset="${-offset}"
      transform="rotate(-90 60 60)"><title>${label}</title></circle>` : "";
  const donut = `<svg viewBox="0 0 120 120" class="donut" role="img" aria-label="Local model wrote ${share}% of the accepted work">
      <circle r="${r}" cx="60" cy="60" fill="none" stroke="var(--raised)" stroke-width="16"/>
      ${arc(localLen, 0, OFFLOAD.local, `Local model: ${share}% (${basis})`)}
      ${arc(c - localLen, localLen, OFFLOAD.architect, `Architects: ${Math.round((100 - share) * 10) / 10}%`)}
      <text x="60" y="60" class="big">${Math.round(share)}%</text><text x="60" y="76" class="small">local</text></svg>`;
  const rows = [
    ["Local model · kept", s.local_kept, OFFLOAD.local, ""],
    ["Local model · thrown away", s.local_wasted, OFFLOAD.local, "hatch"],
    ["Architects · planning & review", s.architect_planning, OFFLOAD.architect, ""],
    ["Architects · writing code", s.architect_writing, OFFLOAD.architect, ""],
    ["Checks (tests)", s.checks, OFFLOAD.checks, ""],
  ];
  const widest = Math.max(...rows.map(row => row[1]), 1);
  const bars = rows.map(([label, value, colour, style]) => `
    <div class="bar-row" title="${label}: ${hours(value)} (${pct(value)} of the working time)">
      <span class="bar-label">${label}</span>
      <span class="bar-track"><i class="${style}" style="width:${Math.max(value ? 1.5 : 0, 100 * value / widest)}%;--c:${colour}"></i></span>
      <span class="bar-value">${hours(value)}</span>
    </div>`).join("");
  const architects = s.architect_planning + s.architect_writing;
  const verdict = s.local_wasted > architects
    ? `The local model's thrown-away attempts took longer than all of the architects' work.`
    : s.local_wasted > s.local_kept
      ? `Most of the local model's time went on attempts that were thrown away.`
      : `Most of the local model's time went into work that was kept.`;
  return `<div class="offload-head">How much the local model carried</div>
    <div class="offload-body">
      <figure class="offload-share">${donut}
        <figcaption><span class="key" style="--c:${OFFLOAD.local}"></span>Local model ${share}%<br>
          <span class="key" style="--c:${OFFLOAD.architect}"></span>Architects ${Math.round((100 - share) * 10) / 10}%<br>
          <small>of ${basis}; ${o.local_steps} of ${o.steps_with_attempts} steps with no takeover</small></figcaption>
      </figure>
      <div class="offload-time"><div class="time-head">Where the time went</div>${bars}</div>
    </div>
    <p class="offload-verdict">${verdict} ${o.attempts.local} local attempts, ${o.attempts.architect} written by architects.</p>`;
}

function shortDuration(seconds) {
  if (seconds == null) return "";
  const minutes = Math.round(seconds / 60);
  return minutes < 60 ? `${minutes}m` : `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

function maybeShowFinale() {
  const f = state?.finale;
  if (!f || state.running || $(".scrim")) return;
  if (localStorage.getItem("nightshift.finale") === f.id) return;
  if (Date.now() - Date.parse(f.finished) > 18 * 3600 * 1000) return;
  showFinale(f);
}

/* ---------- polling ---------- */

async function refresh() {
  try {
    state = await api("state", selectedId);
    if (state.running || state.tasks.some(t => ["planning", "implementing", "validating"].includes(t.status))) sawRun = true;
    render();
    maybeShowFinale();
  } catch (error) {
    say(`Could not read NightShift state: ${error}`, true);
  }
}

/* ---------- tabs ---------- */

function showTab(name) {
  if (name === "history") renderHistory();
  if (name === "usage") renderUsage();
  $$(".tab").forEach(tab => tab.classList.toggle("active", tab.dataset.tab === name));
  $$(".pane").forEach(pane => pane.classList.toggle("active", pane.id === `pane-${name}`));
  if (name === "handover") { $("#handoverNew").hidden = true; overDismissed = true; renderPill(); }
}

/* ---------- modals ---------- */

function openModal(templateId) {
  closeModal();
  const scrim = document.createElement("div");
  scrim.className = "scrim";
  scrim.append($(`#${templateId}`).content.cloneNode(true));
  scrim.addEventListener("mousedown", event => { if (event.target === scrim) closeModal(); });
  document.body.append(scrim);
  return scrim.firstElementChild;
}

function closeModal() {
  const scrim = $(".scrim");
  if (scrim?.onclose) scrim.onclose();
  scrim?.remove();
}

function notice(modal, message, kind = "") {
  const element = $('[data-part="notice"]', modal);
  element.textContent = message || "";
  element.className = `notice ${kind}`;
}

function projectDialog() {
  const modal = openModal("tpl-project");
  const repo = $('[name="repo"]', modal);
  const list = $('[data-part="repos"]', modal);
  const branch = $('[name="branch"]', modal);
  const validation = $('[name="validation"]', modal);
  const publish = $('[name="publish"]', modal);
  const connect = $('[data-act="connect"]', modal);
  let found = null;
  let polling = null;
  let account = null;
  let repositories = null;
  // A repository to open again once sign-in finishes: probably private.
  let pendingRepo = "";
  let autoSignIn = true;
  validation.value = state.project.validation;
  if (state.project.connected && !state.demo && state.project.name.includes("/")) repo.value = state.project.name;
  publish.checked = state.publishing !== "off" || !state.project.connected || state.demo;
  setTimeout(() => repo.focus(), 30);

  const typedRepo = text => /^[\w.-]+\/[\w.-]+$/.test(text) || /^(https:\/\/|git@)\S+$/.test(text);
  const row = (name, title, detail, tag) =>
    `<button class="repo" data-repo="${escapeHtml(name)}" role="option"><svg><use href="#i-repo"/></svg>` +
    `<span class="text"><div class="name">${escapeHtml(title)}</div>${detail ? `<div class="desc">${escapeHtml(detail)}</div>` : ""}</span>` +
    `${tag ? `<span class="tag">${tag}</span>` : ""}</button>`;

  const render = () => {
    if (repositories === null) { list.innerHTML = '<div class="empty-row">Loading your repositories…</div>'; return; }
    const query = repo.value.trim();
    const lower = query.toLowerCase();
    const matches = repositories.filter(r =>
      r.name.toLowerCase().includes(lower) || (r.description || "").toLowerCase().includes(lower));
    let rows = matches.slice(0, 60).map(r => row(r.name, r.name, r.description, r.private ? "Private" : "Public")).join("");
    if (typedRepo(query) && !repositories.some(r => r.name.toLowerCase() === lower)) {
      rows = row(query, `Use ${query}`, "Any public repository, or a private one your GitHub account can see") + rows;
    }
    list.innerHTML = rows || `<div class="empty-row">${
      !account ? "Type owner/name or paste a GitHub link to use a public repository."
      : query ? "None of your repositories match. Paste owner/name or a link to use another one."
      : "This GitHub account has no repositories it can push to."}</div>`;
  };

  const showAccount = () => {
    $('[data-part="led"]', modal).classList.toggle("on", !!account);
    $('[data-part="who"]', modal).innerHTML = account
      ? `Signed in to GitHub as <b>@${escapeHtml(account)}</b>`
      : "Sign in to GitHub to pick from your repositories, including private ones.";
    $('[data-act="signin"]', modal).hidden = !!account;
  };

  const load = async (tries = 3) => {
    repositories = null;
    render();
    const result = await api("github_repositories");
    if (result.ok === false && tries > 1) {
      await new Promise(resolve => setTimeout(resolve, 1200));
      return load(tries - 1);
    }
    account = result.account || null;
    repositories = result.repositories || [];
    showAccount();
    if (result.ok === false) $('[data-part="who"]', modal).textContent = "Couldn't reach GitHub. Check the connection, or sign in again.";
    render();
  };

  const busy = async (message, promise) => {
    notice(modal, message);
    $$("button", modal).forEach(b => b.disabled = true);
    try { return await promise; } finally {
      $$("button", modal).forEach(b => b.disabled = false);
      connect.disabled = !found;
    }
  };

  const showChosen = (title, hint) => {
    $('[data-part="chosen-name"]', modal).textContent = title;
    $('[data-part="chosen-hint"]', modal).textContent = hint;
    $('[data-part="pick"]', modal).hidden = true;
    $('[data-part="chosen"]', modal).hidden = false;
    $('[data-part="details"]', modal).hidden = false;
  };

  const opened = (result, title) => {
    if (!result.ok) {
      if (result.cancelled) return;
      const auth = /access failed|sign in|authentication|not found/i.test(result.message);
      if (auth && autoSignIn && !account) {
        autoSignIn = false;
        pendingRepo = title;
        notice(modal, "That repository looks private. Sign in to GitHub to open it.");
        $('[data-act="signin"]', modal).click();
        return;
      }
      notice(modal, auth ? "Couldn't open that repository. Check the name, and that your GitHub account can see it." : result.message, "error");
      return;
    }
    found = result;
    branch.innerHTML = result.branches.map(b =>
      `<option value="${escapeHtml(b.ref)}"${b.ref === result.selected ? " selected" : ""}>${escapeHtml(b.label)}</option>`).join("");
    connect.disabled = false;
    showChosen(title || result.repository, title ? `Starts from ${result.protected_branch} unless you choose another branch.`
      : "A folder on this computer.");
    notice(modal, "");
    if (!validation.value) validation.focus();
  };

  const openRepository = async name => opened(await busy(`Opening ${name}…`, api("inspect_github", name)), name);

  const stopPolling = () => { if (polling) clearInterval(polling); polling = null; };
  $(".scrim").onclose = () => { stopPolling(); api("cancel_github_sign_in"); };

  const signedIn = async () => {
    await load();
    if (pendingRepo) { const name = pendingRepo; pendingRepo = ""; await openRepository(name); }
  };

  const pollSignIn = () => {
    polling = setInterval(async () => {
      const status = await api("github_sign_in_status");
      if (status.pending) {
        if (status.code) {
          $('[data-part="device"]', modal).hidden = false;
          $('[data-part="code"]', modal).textContent = status.code;
          notice(modal, "Open GitHub and enter the code. This window notices when you're done.");
        }
        return;
      }
      stopPolling();
      $('[data-part="device"]', modal).hidden = true;
      notice(modal, status.message || "", status.ok === false ? "error" : "ok");
      if (status.ok !== false) signedIn();
    }, 700);
  };

  repo.addEventListener("input", render);
  repo.addEventListener("keydown", event => {
    if (event.key === "Enter") $("[data-repo]", list)?.click();
  });
  modal.addEventListener("click", async event => {
    const picked = event.target.closest("[data-repo]");
    if (picked) return openRepository(picked.dataset.repo);
    const action = event.target.closest("[data-act]")?.dataset.act;
    if (!action) return;
    if (action === "close") closeModal();
    if (action === "local") opened(await busy("Opening folder…", api("inspect_local")));
    if (action === "change") {
      found = null;
      connect.disabled = true;
      $('[data-part="pick"]', modal).hidden = false;
      $('[data-part="chosen"]', modal).hidden = true;
      $('[data-part="details"]', modal).hidden = true;
      notice(modal, "");
      repo.focus();
    }
    if (action === "signin" || action === "install") {
      const result = await busy(action === "install" ? "Downloading GitHub CLI…" : "Checking GitHub sign-in…",
        action === "install" ? api("install_github_cli").then(r => r.ok ? api("github_sign_in") : r) : api("github_sign_in"));
      $('[data-part="install"]', modal).hidden = !result.needs_install;
      notice(modal, result.message, result.ok === false ? "error" : result.account ? "ok" : "");
      if (result.pending) pollSignIn();
      if (result.account) signedIn();
    }
    if (action === "copycode") {
      navigator.clipboard?.writeText($('[data-part="code"]', modal).textContent);
      notice(modal, "Code copied.", "ok");
    }
    if (action === "opengithub") {
      if (!await api("open_github_device_page")) notice(modal, "Open github.com/login/device in your browser.");
    }
    if (action === "cancelsignin") {
      stopPolling(); await api("cancel_github_sign_in");
      pendingRepo = "";
      $('[data-part="device"]', modal).hidden = true; notice(modal, "Sign-in cancelled.");
    }
    if (action === "connect" && found) {
      const result = await busy("Connecting…",
        api("connect_project", found.repository, found.protected_branch, branch.value, validation.value));
      if (result.ok) {
        // The ready check confirms the push actually works before the night starts.
        const mode = publish.checked ? "pull-request" : "off";
        if (mode !== state.publishing) await api("set_publishing", mode);
        closeModal(); say("Project connected."); await refresh();
        if (!validation.value.trim()) await detectValidation();
        loadSuggestion();
      }
      else notice(modal, result.message, "error");
    }
  });
  load();
}

function architectDialog() {
  if (!state.available_architects.length) { say("Every supported architect is already in the list."); return; }
  const modal = openModal("tpl-architect");
  const provider = $('[name="provider"]', modal);
  const add = $('[data-act="add"]', modal);
  provider.innerHTML = state.available_architects.map(a => `<option value="${a.key}">${escapeHtml(a.label)}</option>`).join("");
  const cmd = $('[data-part="cmd"]', modal);
  const copy = $('[data-act="copylogin"]', modal);
  const label = () => provider.selectedOptions[0].textContent;
  const named = () => { add.textContent = `Test and add ${label()}`; };
  // Antigravity only works with NightShift's rules in its own settings: show the choice.
  const rules = $('[data-part="agy"]', modal);
  const elm = $('[data-part="elm"]', modal);
  // ELM: find the key in the Keychain and list its chat models by family, once per dialog.
  const signin = $('[data-act="signin"]', modal);
  let elmOptions = null;
  const loadElm = async () => {
    if (!elmOptions) {
      elmOptions = await api("elm_options");
      const select = $('[name="elm-model"]', modal);
      const fallback = `<option value="${escapeHtml(elmOptions.default)}">${escapeHtml(elmOptions.default)}</option>`;
      select.innerHTML = elmOptions.groups.length ? elmOptions.groups.map(group =>
        `<optgroup label="${escapeHtml(group.label)}">${group.models.map(model =>
          `<option value="${escapeHtml(model)}"${model === elmOptions.default ? " selected" : ""}>${escapeHtml(model)}</option>`
        ).join("")}</optgroup>`).join("") : fallback;
      $('[data-part="elm-key"]', modal).textContent = elmOptions.key_stored
        ? `✓ ELM key found in your login Keychain.${elmOptions.message ? " " + elmOptions.message : ""}`
        : elmOptions.message;
    }
    if (provider.value === "elm") signin.textContent = elmOptions.key_stored ? "Replace the stored key" : "Store your ELM key";
  };
  const showRules = async () => {
    elm.hidden = provider.value !== "elm";
    signin.textContent = "Sign in";
    if (!elm.hidden) loadElm();
    rules.hidden = provider.value !== "agy";
    if (rules.hidden) return;
    const status = await api("antigravity_rules");
    $('[data-part="agy-state"]', modal).textContent = status.profile === "editing"
      ? "✓ Plan-and-take-over rules are in place." : status.profile === "planning"
      ? "✓ Plan-only rules are in place." : "Not set up yet: choose one before Test and add.";
  };
  named();
  showRules();
  provider.addEventListener("change", () => {
    named();
    showRules();
    cmd.hidden = copy.hidden = true;
    notice(modal, "");
  });
  modal.addEventListener("click", async event => {
    const action = event.target.closest("[data-act]")?.dataset.act;
    if (action === "close") closeModal();
    if (action === "copylogin") {
      try {
        await navigator.clipboard.writeText(cmd.textContent);
        notice(modal, "Sign-in command copied. Paste it into Terminal, finish signing in, then come back and select Test and add.");
      } catch {
        notice(modal, "Select the sign-in command and copy it into your terminal.");
      }
    }
    if (action === "agy-editing" || action === "agy-planning") {
      const result = await api("antigravity_rules", action === "agy-editing" ? "editing" : "planning");
      notice(modal, result.message, result.ok ? "ok" : "error");
      showRules();
      return;
    }
    if (!["signin", "add"].includes(action)) return;
    const buttons = [provider, add, $('[data-act="signin"]', modal)];
    buttons.forEach(button => button.disabled = true);
    try {
      if (action === "signin") {
        const result = await api("architect_sign_in", provider.value);
        notice(modal, result.ok ? `${result.message} When you’re signed in, select Test and add.` : result.message, result.ok ? "" : "error");
        if (result.command) {
          cmd.hidden = copy.hidden = false;
          cmd.textContent = result.command;
        }
      }
      if (action === "add") {
        // Only an architect that answers a test request joins the list. ELM is Codex routed
        // through the university gateway, so it joins the list as Codex.
        const choice = provider.value;
        const key = choice === "elm" ? "codex" : choice;
        if (key === "codex") {
          const routed = await api("set_codex_route", choice === "elm" ? "elm" : "plan",
                                   choice === "elm" ? $('[name="elm-model"]', modal).value : "");
          if (!routed.ok) { notice(modal, routed.message, "error"); return; }
        }
        notice(modal, `Testing ${label()}… this can take up to a minute.`);
        const checked = await api("check_architect", key);
        if (!checked.ok) {
          notice(modal, key === "agy" && /deny rules/.test(checked.message)
            ? "Antigravity is signed in but needs NightShift's safety rules: choose one in step 2, then try again."
            : choice === "elm"
            ? `${checked.message} Check the model ID and that your ELM key is stored (step 2), then try again.`
            : `${checked.message} Sign in (step 2), then try again.`, "error");
          return;
        }
        const keys = [...state.architects.map(a => a.key).filter(k => k !== "mock"), key];
        const result = await api("save_architects", keys);
        if (result.ok) { closeModal(); say(`${label()} works and was added.`); refresh(); }
        else notice(modal, result.message, "error");
      }
    } catch (error) {
      notice(modal, String(error), "error");
    } finally {
      buttons.forEach(button => button.disabled = false);
    }
  });
}

async function detectValidation() {
  const status = $("#validationStatus");
  status.textContent = "Finding how to check this project: trying its tests on an untouched copy…";
  status.className = "notice setting";
  status.hidden = false;
  $("#detectValidationBtn").disabled = true;
  const result = await api("detect_validation");
  $("#detectValidationBtn").disabled = false;
  status.textContent = result.message;
  status.className = `notice setting ${result.ok ? "ok" : "error"}`;
  say(result.ok ? "Check found." : "Couldn't find a check that passes.", !result.ok);
  refresh();
}

/* ---------- suggested first task ---------- */

let suggested = null;

function suggestionKey() { return `nightshift.suggestion.${state?.project?.name || ""}`; }

async function loadSuggestion() {
  if (!state?.project?.connected || state.running) { $("#suggestion").hidden = true; return; }
  const result = await api("suggestion", false);
  suggested = result.ok ? result.suggestion : null;
  let dismissed = "";
  try { dismissed = localStorage.getItem(suggestionKey()) || ""; } catch {}
  const box = $("#suggestion");
  if (!suggested || suggested.queued || dismissed === suggested.description + suggested.files.map(f => f.name).join()) {
    box.hidden = true; return;
  }
  const names = suggested.files.map(f => `${f.name.split("/").pop()} (${f.kb} KB)`);
  $('[data-part="lead"]', box).textContent =
    `${names.length} file${names.length === 1 ? " is" : "s are"} too big for ${suggested.model} to work on alongside others: `
    + `${names.join(", ")}. Splitting them (one step each, done by the architect) lets the local model take on `
    + `much more of the work from then on.`;
  box.hidden = false;
}

async function addSuggestion() {
  const result = await api("suggestion", true);
  if (!result.ok || !result.suggestion?.queued) { say(result.message || "Couldn't add the task.", true); return; }
  $("#suggestion").hidden = true;
  selectedId = result.task_id || selectedId;
  say("Added as the first task.");
  refresh();
}

/* ---------- ready for tonight ---------- */

let startNight = null;

function checkRows(checks) {
  const marks = {ok: "✓", warn: "!", fail: "✗"};
  const fixes = {connect_project: "Connect", github_sign_in: "Sign in to GitHub", detect_model: "Find model",
    publishing: "Publishing…", architect_sign_in: "Sign in", validation: "Change"};
  return checks.map(check => {
    const [fix, key] = check.fix.split(":");
    const label = fixes[fix];
    const button = label && check.state !== "ok"
      ? `<button class="btn small" data-fix="${escapeHtml(check.fix)}">${label}</button>` : "<span></span>";
    return `<div class="check-row ${check.state}"><span class="mark" aria-label="${check.state}">${marks[check.state]}</span>
      <span class="name">${escapeHtml(check.label)}</span><span class="detail">${escapeHtml(check.detail)}</span>${button}</div>`;
  }).join("");
}

async function fixCheck(fix) {
  const [action, key] = fix.split(":");
  closeModal();
  if (action === "connect_project") projectDialog();
  if (action === "github_sign_in") { projectDialog(); setTimeout(() => $('[data-act="signin"]')?.click(), 60); }
  if (action === "detect_model" || action === "publishing") showTab("setup");
  if (action === "validation") { showTab("setup"); setTimeout(() => $("#setupValidation")?.focus(), 60); }
  if (action === "architect_sign_in") {
    if (key) {
      const result = await api("architect_sign_in", key);
      say(result.message + (result.command && !result.opened ? ` ${result.command}` : ""), !result.ok);
    } else showTab("setup");
  }
}

async function readyDialog({thenStart}) {
  const modal = openModal("tpl-ready");
  const run = async () => {
    $('[data-part="lead"]', modal).textContent = "Checking sign-ins, GitHub, the model and sleep settings…";
    $('[data-part="checks"]', modal).innerHTML = "";
    $('[data-act="start"]', modal).hidden = true;
    const result = await api("ready", false);
    if (!result.ok) { $('[data-part="lead"]', modal).textContent = result.message; return; }
    $('[data-part="checks"]', modal).innerHTML = checkRows(result.checks);
    // Only warnings that need a decision (a skipped architect, no sleep prevention) hold up the start.
    const warnings = result.checks.filter(c => c.state === "warn" && (c.key.startsWith("architect") || c.key === "awake")).length;
    if (result.ready && thenStart && !warnings) { closeModal(); startNight(false); return; }
    $('[data-part="title"]', modal).textContent = result.ready ? "Ready for tonight" : "Not ready yet";
    $('[data-part="lead"]', modal).textContent = result.ready
      ? (warnings ? "NightShift can run. Check the notes marked ! before you go to bed." : "Everything checks out.")
      : "Fix the items marked ✗ now, so nothing stops the night while you sleep.";
    $('[data-act="start"]', modal).hidden = !result.ready;
  };
  modal.addEventListener("click", event => {
    const fix = event.target.closest("[data-fix]")?.dataset.fix;
    if (fix) { fixCheck(fix); return; }
    const action = event.target.dataset.act;
    if (action === "close") closeModal();
    if (action === "recheck") run();
    if (action === "start") { closeModal(); startNight(false); }
  });
  run();
}

async function readySetup(live) {
  const list = $("#readyList");
  list.innerHTML = `<div class="hint">${live ? "Sending each architect a tiny test request. This can take a minute…" : "Checking…"}</div>`;
  const result = await api("ready", live);
  list.innerHTML = result.ok ? checkRows(result.checks) : `<div class="hint">${escapeHtml(result.message)}</div>`;
  list.onclick = event => { const fix = event.target.closest("[data-fix]")?.dataset.fix; if (fix) fixCheck(fix); };
}

/* ---------- history and sharing ---------- */

async function renderHistory() {
  const kind = $("#compareKind").value;
  const data = await api("history", $("#compareBy").value, kind);
  const shifts = data.shifts.filter(shift => !kind || shift.kind === kind);
  const compare = data.compare;
  const pct = value => value === "unavailable" ? "—" : escapeHtml(value);
  $("#compare").innerHTML = compare.length
    ? `<table><tr><th>Group</th><th>Shifts</th><th>Completion</th><th>First pass</th><th>Retry rate</th><th title="Share of accepted code the local model wrote itself">Local share</th><th>Tokens/s</th><th>Interventions</th><th>Per step</th></tr>${
      compare.map(row => `<tr><td>${escapeHtml(row.group)}</td><td>${row.shifts}</td>
        <td>${row.completion_percent ?? "—"}%</td><td>${row.first_pass_percent ?? "—"}%</td>
        <td>${row.retry_rate_percent ?? "—"}%</td><td>${row.local_utilisation_percent ?? "—"}%</td><td>${row.tokens_per_second ?? "—"}</td>
        <td>${row.corrective_interventions ?? "—"}</td><td>${row.average_successful_subtask_seconds != null ? clock(row.average_successful_subtask_seconds) : "—"}</td></tr>`).join("")}</table>`
    : `<p class="hint">Finished shifts appear here, grouped for comparison.</p>`;
  $("#shifts").innerHTML = shifts.length
    ? `<table><tr><th>Started</th><th>Kind</th><th>Model</th><th>Steps</th><th>Completion</th><th>Duration</th><th>Badges</th><th></th></tr>${
      shifts.map(shift => {
        const s = shift.summary;
        return `<tr><td>${escapeHtml(shift.started.slice(0, 16).replace("T", " "))}</td>
          <td><span class="kind">${shift.kind === "benchmark" ? `bench · ${escapeHtml(shift.benchmark)}` : escapeHtml(shift.status)}</span></td>
          <td>${s ? escapeHtml(s.model) : "—"}</td><td>${s ? escapeHtml(s.tasks) : "—"}</td>
          <td>${s ? pct(s.completion) : "—"}</td><td>${s ? escapeHtml(s.duration) : "—"}</td>
          <td><span class="badges">${s ? s.badges.map(b => `<span>${escapeHtml(b)}</span>`).join("") : ""}</span></td>
          <td>${s ? `<button class="btn small" data-share="${shift.id}"><svg><use href="#i-share"/></svg>Share</button>` : ""}</td></tr>${
          shift.tasks.length ? `<tr class="shift-tasks"><td colspan="8"><details><summary>${shift.tasks.length} task${shift.tasks.length === 1 ? "" : "s"}</summary><ul>${
            shift.tasks.map(task => `<li><span class="status ${escapeHtml(task.status)}">${escapeHtml(task.status.replace("_", " "))}</span>
              ${escapeHtml(task.title)}${task.commit ? ` <code>${escapeHtml(task.commit)}</code>` : ""}</li>`).join("")}</ul></details></td></tr>` : ""}`;
      }).join("")}</table>`
    : `<div class="empty"><svg><use href="#i-chart"/></svg><strong>No shifts yet</strong>Each run is recorded here with its benchmark results.</div>`;
}

/* ---------- plan usage ---------- */

const WINDOW_NAMES = {five_hour: "5-hour", weekly: "Weekly"};
let usageRows = [];

function gaugePoint(fraction, radius) {
  const angle = Math.PI * (1 - Math.min(Math.max(fraction, 0), 1));
  return [100 + radius * Math.cos(angle), 100 - radius * Math.sin(angle)];
}

function gaugeArc(from, to, radius) {
  if (to - from < 0.001) return "";
  const [x1, y1] = gaugePoint(from, radius), [x2, y2] = gaugePoint(to, radius);
  return `M${x1.toFixed(2)} ${y1.toFixed(2)} A${radius} ${radius} 0 0 1 ${x2.toFixed(2)} ${y2.toFixed(2)}`;
}

function untilText(epochSeconds) {
  const minutes = Math.round((epochSeconds * 1000 - Date.now()) / 60000);
  if (minutes <= 0) return "now";
  if (minutes < 60) return `in ${minutes} min`;
  if (minutes < 48 * 60) return `in ${Math.floor(minutes / 60)} h ${minutes % 60} min`;
  return `in ${Math.round(minutes / 1440)} days`;
}

function agoText(epochSeconds) {
  const minutes = Math.round((Date.now() - epochSeconds * 1000) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min ago`;
}

function gauge(row, key) {
  const values = row.windows[key];
  const reserve = row.reserve[key];
  const used = values ? Math.min(Math.max(values.used, 0), 100) : 0;
  const limit = 1 - reserve / 100;
  const tone = !values ? "" : used / 100 >= limit ? "bad" : used / 100 >= limit - 0.15 ? "warn" : "ok";
  const angle = -90 + 180 * used / 100;
  const resets = values?.resets_at
    ? `resets ${new Date(values.resets_at * 1000).toLocaleString([], {weekday: "short", hour: "2-digit", minute: "2-digit"})} (${untilText(values.resets_at)})`
    : values?.reset ? "reset since the last reading" : "";
  return `<div class="gauge${values ? "" : " empty"}">
    <svg viewBox="0 0 200 112" aria-hidden="true">
      <path class="track" d="${gaugeArc(0, 1, 80)}" fill="none" stroke-width="14"/>
      <path class="reserve" d="${gaugeArc(limit, 1, 80)}" fill="none" stroke-width="14"/>
      ${values ? `<path class="used ${tone}" d="${gaugeArc(0, used / 100, 80)}" fill="none" stroke-width="14"/>` : ""}
      ${values ? `<line class="needle" x1="100" y1="100" x2="100" y2="34" style="transform: rotate(${angle}deg)"/>` : ""}
      <circle class="hub" cx="100" cy="100" r="5"/>
    </svg>
    <div class="value">${values ? `${Math.round(used)}%` : "—"}</div>
    <div class="label">${WINDOW_NAMES[key]} limit used</div>
    <div class="resets">${escapeHtml(resets)}</div>
    <label class="reserve-control" title="Share of this limit NightShift leaves for you">Reserve
      <input type="range" min="0" max="90" step="5" value="${reserve}" data-reserve="${row.key}" data-window="${key}">
      <span>${reserve}%</span></label>
  </div>`;
}

function renderUsageRows() {
  const html = usageRows.length ? usageRows.map(row => `
    <div class="usage-card${row.at_reserve ? " at-reserve" : ""}">
      <h3>${escapeHtml(row.label)}${row.plan ? `<span class="plan">${escapeHtml(row.plan)} plan</span>` : ""}</h3>
      ${row.reported ? `
        <div class="read">${row.fetched_at ? `Read ${agoText(row.fetched_at)}` : "Not read yet: press Refresh."}</div>
        <div class="gauges">${gauge(row, "five_hour")}${gauge(row, "weekly")}</div>
        ${row.at_reserve ? `<div class="warning">At your reserve: ${escapeHtml(row.at_reserve)}. Tonight its work goes to the next architect.</div>` : ""}`
      : `<div class="silent">${escapeHtml(row.note || `${row.label} doesn't report its limits, so NightShift can't keep a reserve for it.`)}</div>`}
    </div>`).join("")
    : `<div class="empty"><svg><use href="#i-gauge"/></svg><strong>No architects yet</strong>Choose them in Setup.</div>`;
  setHtml($("#usage"), "usage", html);
}

async function renderUsage(refreshNow = false) {
  if (refreshNow) say("Refreshing reported plan limits…");
  const data = await api("usage", refreshNow);
  usageRows = data.rows;
  renderUsageRows();
  if (refreshNow) say(data.message || "Usage updated.", data.ok === false);
}

const SHARE_FIELDS = [
  ["model", "Local model", true], ["hardware", "Hardware", true], ["architect", "Architect", false],
  ["duration", "Shift duration", true], ["completion", "Task completion", true], ["tasks", "Steps done", true],
  ["first_pass", "First-pass success", false], ["retry_rate", "Retry rate", true],
  ["interventions", "Architect interventions", true], ["tokens_per_second", "Tokens per second", false],
  ["badges", "Achievement badges", true],
];

function drawCard(canvas, summary, chosen) {
  const g = canvas.getContext("2d");
  const W = canvas.width, H = canvas.height;
  const sky = g.createLinearGradient(0, 0, W, H);
  sky.addColorStop(0, "#2c2163"); sky.addColorStop(.45, "#191533"); sky.addColorStop(1, "#0f0e18");
  g.fillStyle = sky; g.fillRect(0, 0, W, H);
  for (let i = 0; i < 70; i++) {  // a fixed starfield
    const x = (i * 397) % W, y = (i * 211) % (H * .55);
    g.fillStyle = `rgba(255,255,255,${.15 + (i % 5) * .1})`; g.fillRect(x, y, i % 3 ? 2 : 3, i % 3 ? 2 : 3);
  }
  // The Zz logo
  g.save(); g.translate(70, 60); g.scale(3.2, 3.2);
  g.strokeStyle = "#c4bcfb"; g.lineWidth = 2.6; g.lineCap = "round"; g.lineJoin = "round";
  g.beginPath(); g.moveTo(4.5, 11.5); g.lineTo(17.5, 11.5); g.lineTo(4.5, 25.5); g.lineTo(17.5, 25.5); g.stroke();
  g.globalAlpha = .7; g.beginPath(); g.moveTo(20, 4.5); g.lineTo(27, 4.5); g.lineTo(20, 12); g.lineTo(27, 12); g.stroke();
  g.restore();
  g.fillStyle = "#ececf1"; g.font = "600 52px -apple-system, Segoe UI, sans-serif";
  g.fillText("Night Shift AI", 190, 118);
  g.fillStyle = "#9d9daa"; g.font = "26px -apple-system, Segoe UI, sans-serif";
  g.fillText(summary.kind === "benchmark" ? "Controlled benchmark" : "My computer worked while I slept", 192, 158);
  // Shrink text to fit its column rather than letting it run into the next one.
  const fit = (text, width, size, weight, family) => {
    let px = size;
    do { g.font = `${weight} ${px}px ${family}`; px -= 2; } while (g.measureText(text).width > width && px > 14);
    if (g.measureText(text).width > width) {
      while (text.length > 1 && g.measureText(text + "…").width > width) text = text.slice(0, -1);
      text += "…";
    }
    return text;
  };
  const MONO = "ui-monospace, Menlo, Consolas, monospace", SANS = "-apple-system, Segoe UI, sans-serif";
  const stats = SHARE_FIELDS.filter(([key]) => chosen[key] && !["badges", "model", "hardware", "architect"].includes(key));
  stats.slice(0, 6).forEach(([key, label], index) => {
    const x = 70 + (index % 3) * 360, y = 260 + Math.floor(index / 3) * 125;
    g.fillStyle = "#ffffff";
    g.fillText(fit(String(summary[key]), 330, 54, 600, MONO), x, y);
    g.fillStyle = "#9d9daa"; g.font = `22px ${SANS}`;
    g.fillText(label, x, y + 34);
  });
  if (chosen.badges && summary.badges.length) {
    let x = 70;
    g.font = `600 20px ${SANS}`;
    summary.badges.forEach(badge => {
      const w = g.measureText(badge).width + 28;
      if (x + w > W - 70) return;
      g.fillStyle = "rgba(139,124,246,.28)"; g.fillRect(x, 452, w, 38);
      g.fillStyle = "#e0dbff"; g.fillText(badge, x + 14, 478); x += w + 10;
    });
  }
  const facts = [chosen.model && summary.model, chosen.hardware && summary.hardware,
    chosen.architect && `Architect: ${summary.architect}`].filter(Boolean);
  g.fillStyle = "#c4bcfb";
  facts.slice(-2).forEach((fact, index, shown) =>
    g.fillText(fit(fact, W - 140, 24, 400, MONO), 70, 552 + index * 32 - (shown.length - 1) * 16));
  g.fillStyle = "#9d9daa"; g.font = "20px -apple-system, Segoe UI, sans-serif"; g.textAlign = "right";
  g.fillText("A Doctors that Code project", W - 70, 78);
  g.textAlign = "left";
}

async function shareDialog(shiftId) {
  const result = await api("share_card", shiftId);
  if (!result.ok) { say(result.message, true); return; }
  const summary = result.summary;
  const modal = openModal("tpl-share");
  const chosen = Object.fromEntries(SHARE_FIELDS.map(([key, , on]) => [key, on]));
  const caption = $('[name="caption"]', modal);
  const approve = $('[name="approve"]', modal);
  const canvas = $('[data-part="card"]', modal);
  caption.value = result.caption;
  $('[data-part="fields"]', modal).innerHTML = SHARE_FIELDS.map(([key, label, on]) =>
    `<label><input type="checkbox" data-field="${key}"${on ? " checked" : ""}> ${escapeHtml(label)}</label>`).join("");
  const text = () => {
    const lines = SHARE_FIELDS.filter(([key]) => chosen[key] && key !== "badges")
      .map(([key, label]) => `${label}: ${summary[key]}`);
    if (chosen.badges && summary.badges.length) lines.push(`Badges: ${summary.badges.join(", ")}`);
    return `${caption.value.trim()}\n\n${lines.join("\n")}`;
  };
  const redraw = () => {
    drawCard(canvas, summary, chosen);
    $$("[data-act]:not([data-act=close])", modal).forEach(button => button.disabled = !approve.checked);
  };
  modal.addEventListener("change", event => {
    if (event.target.dataset.field) { chosen[event.target.dataset.field] = event.target.checked; approve.checked = false; }
    redraw();
  });
  caption.addEventListener("input", () => { approve.checked = false; redraw(); });
  modal.addEventListener("click", async event => {
    const button = event.target.closest("[data-act]");
    if (!button) return;
    const action = button.dataset.act;
    if (action === "close") { closeModal(); return; }
    if (!approve.checked) return;
    if (action === "copy") { await navigator.clipboard?.writeText(text()); notice(modal, "Copied. Paste it wherever you like.", "ok"); }
    if (action === "png") {
      const saved = await api("save_share_image", canvas.toDataURL("image/png"));
      if (!saved.cancelled) notice(modal, saved.message, saved.ok ? "ok" : "error");
    }
    if (action === "site") {
      await navigator.clipboard?.writeText(text());
      const opened = await api("share_to", button.dataset.site, text());
      notice(modal, opened ? "Opened in your browser with the text filled in. Attach the PNG there if you want the card." :
        "Couldn't open the browser. The text is copied.", opened ? "ok" : "error");
    }
  });
  redraw();
}

/* ---------- notes ---------- */

async function importFile(file) {
  if (!file) return;
  if (/\.(png|jpe?g|gif|webp|mp4|mov|m4v|webm|zip)$/i.test(file.name)) {
    say("To give a task pictures, videos or a zip, use the paperclip next to Add. This upload is for task notes.", true);
    return;
  }
  if (file.size > 24000) { say("Task notes must be 24 KB or smaller. For bigger files, use the paperclip next to Add.", true); return; }
  const text = await file.text();
  await act(api("add_note", file.name, text), {onOk: result => { selectedId = result.task_id || selectedId; }});
}

/* ---------- wiring ---------- */

function wire() {
  $$(".tab").forEach(tab => tab.addEventListener("click", () => showTab(tab.dataset.tab)));
  $("#connectBtn").addEventListener("click", projectDialog);
  $("#projectChip").addEventListener("click", projectDialog);
  $("#modelChip").addEventListener("click", () => showTab("setup"));
  $("#architectChip").addEventListener("click", architectsDialog);
  $("#addArchitectBtn").addEventListener("click", architectDialog);
  $("#demoBtn").addEventListener("click", () => act(api(state?.demo ? "leave_demo" : "start_demo"),
    {onOk: result => { selectedId = result.task_id || ""; rendered = {}; lastHandover = null; }}));
  $("#detectBtn").addEventListener("click", async () => {
    await act(api("detect_model", $("#endpoint").value));
    loadSuggestion();  // A different model or context changes which files are too big.
  });
  const validation = $("#setupValidation");
  validation.addEventListener("input", () => {
    $("#saveValidationBtn").disabled = !validation.value.trim();
    $("#validationStatus").hidden = true;
  });
  $("#detectValidationBtn").addEventListener("click", detectValidation);
  $("#suggestion").addEventListener("click", event => {
    const action = event.target.closest("[data-act]")?.dataset.act;
    if (action === "add") addSuggestion();
    if (action === "dismiss" && suggested) {
      try { localStorage.setItem(suggestionKey(), suggested.description + suggested.files.map(f => f.name).join()); } catch {}
      $("#suggestion").hidden = true;
    }
  });
  $("#saveValidationBtn").addEventListener("click", async () => {
    const result = await act(api("set_validation", validation.value));
    const status = $("#validationStatus");
    status.textContent = result?.message || "Could not save validation.";
    status.className = `notice setting ${result?.ok ? "ok" : "error"}`;
    status.hidden = false;
  });
  $(".window-controls").addEventListener("click", event => {
    const button = event.target.closest("[data-window]");
    if (!button) return;
    const action = button.dataset.window;
    api("window_action", action);
    if (action === "maximize" || action === "restore") {
      const maximized = action === "maximize";
      button.dataset.window = maximized ? "restore" : "maximize";
      button.setAttribute("aria-label", maximized ? "Restore" : "Maximize");
      button.textContent = maximized ? "❐" : "□";
      $(".window-resize").hidden = maximized;
    }
  });
  $(".window-resize").addEventListener("pointerdown", event => {
    const grip = event.currentTarget;
    const {screenX, screenY, pointerId} = event;
    grip.setPointerCapture(pointerId);
    grip.onpointerup = end => {
      api("resize_window", window.innerWidth + end.screenX - screenX, window.innerHeight + end.screenY - screenY);
    };
  });
  $("#publishing").addEventListener("change", event => act(api("set_publishing", event.target.value)));
  const saveRetries = () => {
    const typed = parseInt($("#attempts").value, 10);
    const attempts = Math.min(20, Math.max(0, Number.isNaN(typed) ? 5 : typed));
    const takeover = Math.min(5, Math.max(0, parseInt($("#takeover").value, 10) || 0));
    act(api("set_retries", attempts, takeover));
  };
  $("#attempts").addEventListener("change", saveRetries);
  $("#takeover").addEventListener("change", saveRetries);
  $("#rotateWriters").addEventListener("change", event => act(api("set_rotation", event.target.checked)));
  $("#nightPlan").addEventListener("change", event => act(api("set_night_plan", event.target.checked)));
  $("#nightReview").addEventListener("change", event => act(api("set_night_review", event.target.checked)));
  $("#reviewCard").addEventListener("click", async event => {
    const add = event.target.closest("[data-review-add]");
    const copy = event.target.closest("[data-review-report]");
    if (add) act(api("add_review_task", Number(add.dataset.reviewAdd)));
    if (copy) {
      const result = await api("review_report", Number(copy.dataset.reviewReport));
      if (!result.ok) { say(result.message, true); return; }
      try { await navigator.clipboard.writeText(result.report); say("Report copied. Read it, then paste it where NightShift's developers collect issues."); }
      catch { say("Couldn't copy the report.", true); }
    }
  });
  document.addEventListener("click", event => {
    const link = event.target.closest("a[data-url]");
    if (link) { event.preventDefault(); api("open_link", link.dataset.url); }
  });
  $("#endpoint").addEventListener("input", () => state && render());

  // Files picked with the paperclip wait here and go with the next task added.
  let staged = [];
  const showStaged = () => {
    const box = $("#staged");
    box.hidden = !staged.length;
    box.innerHTML = staged.length ? `<span class="hint">Attached to this task:</span>` + staged.map((file, index) =>
      `<span class="chip-file ${file.kind}">${escapeHtml(file.name)}<button title="Don't attach" data-unstage="${index}">×</button></span>`).join("") : "";
  };
  $("#attachBtn").addEventListener("click", async () => {
    let result;
    try { result = await api("choose_attachments"); }
    catch (error) { say(`Couldn't open the file picker: ${error}`, true); return; }
    if (result.message) say(result.message, !result.ok);
    const names = new Set(staged.map(file => file.path));
    staged = [...staged, ...(result.files || []).filter(file => !names.has(file.path))];
    showStaged();
    $("#newTask").focus();
  });
  $("#staged").addEventListener("click", event => {
    const index = event.target.closest("[data-unstage]")?.dataset.unstage;
    if (index !== undefined) { staged.splice(Number(index), 1); showStaged(); }
  });
  const addTask = () => {
    const input = $("#newTask");
    if (!input.value.trim()) {
      input.focus();
      if (staged.length) say("Describe the task, then add it: the attachments go with it.");
      return;
    }
    act(api("add_task", input.value, staged.map(file => file.path)), {onOk: result => {
      input.value = ""; staged = []; showStaged(); readyToAdd(); selectedId = result.task_id || selectedId;
    }});
  };
  // Pasting several lines queues one task per line, in order: a list of features and fixes.
  $("#newTask").addEventListener("paste", event => {
    const text = event.clipboardData?.getData("text") || "";
    if (text.split(/\r?\n/).filter(line => line.trim()).length < 2) return;
    event.preventDefault();
    act(api("add_tasks", text), {onOk: result => { selectedId = result.task_id || selectedId; }});
  });
  $("#addTaskBtn").addEventListener("click", addTask);
  // Edit a queued task: its pencil, or double-click the row.
  $("#tasklist").addEventListener("click", event => {
    const id = event.target.closest("[data-edit]")?.dataset.edit;
    if (id) { event.stopPropagation(); taskDialog(id); }
  }, true);
  // Delete any task that isn't running. What it committed stays on the night branch.
  for (const where of ["#tasklist", "#backlog"]) $(where).addEventListener("click", event => {
    const id = event.target.closest("[data-remove-task]")?.dataset.removeTask;
    if (!id) return;
    event.stopPropagation();
    const task = state.tasks.find(item => item.id === id);
    const kept = task?.commit || task?.done ? " What it already committed stays on the night branch." : "";
    if (confirm(`Delete “${task?.title || "this task"}”?${kept}`)) act(api("remove_task", id));
  }, true);
  // Drag waiting tasks to change the order they run in, even during a night.
  const list = $("#tasklist");
  const dropSpot = event => {
    const target = event.target.closest(".task[draggable=true]");
    if (!target || target === draggedTask) return null;
    const box = target.getBoundingClientRect();
    return {target, after: event.clientY > box.top + box.height / 2};
  };
  const clearMarks = () => $$(".task", list).forEach(row => row.classList.remove("over-before", "over-after"));
  list.addEventListener("dragstart", event => {
    draggedTask = event.target.closest?.(".task[draggable=true]") || null;
    if (!draggedTask) return;
    draggedTask.classList.add("dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", draggedTask.dataset.id);
  });
  list.addEventListener("dragend", () => {
    draggedTask?.classList.remove("dragging");
    draggedTask = null;
    clearMarks();
    refresh();
  });
  list.addEventListener("dragover", event => {
    if (!draggedTask) return;
    event.preventDefault();
    const spot = dropSpot(event);
    clearMarks();
    spot?.target.classList.add(spot.after ? "over-after" : "over-before");
  });
  list.addEventListener("drop", event => {
    if (!draggedTask) return;
    event.preventDefault();
    event.stopPropagation();
    const spot = dropSpot(event);
    const moved = draggedTask.dataset.id;
    if (!spot) return;
    const ids = state.tasks.filter(task => task.status === "pending").map(task => task.id).filter(id => id !== moved);
    ids.splice(ids.indexOf(spot.target.dataset.id) + (spot.after ? 1 : 0), 0, moved);
    act(api("reorder_tasks", ids));
  });
  $("#tasklist").addEventListener("dblclick", event => {
    const row = event.target.closest(".task");
    if (row && state.tasks.find(task => task.id === row.dataset.id)?.editable) taskDialog(row.dataset.id);
  });
  $("#newTask").addEventListener("keydown", event => { if (event.key === "Enter") addTask(); });
  // The Add button lights up once there's something to add.
  const readyToAdd = () => $("#addTaskBtn").classList.toggle("primary", Boolean($("#newTask").value.trim()));
  $("#newTask").addEventListener("input", readyToAdd);
  $("#noteBtn").addEventListener("click", () => $("#noteInput").click());
  $("#noteInput").addEventListener("change", event => { importFile(event.target.files[0]); event.target.value = ""; });

  $("#tasklist").addEventListener("click", event => {
    const row = event.target.closest(".task");
    if (row) { selectedId = row.dataset.id; rendered.tasks = null; rendered.backlog = null; refresh(); }
  });
  $("#retryBtn").addEventListener("click", () => act(api("retry_task", state.selected.id)));
  $("#backlogBtn").addEventListener("click", () => act(api("backlog_task", state.selected.id)));
  $("#writeOffBtn").addEventListener("click", () => {
    if (confirm("Write this task off? It leaves the queue but stays on record; you can bring it back from the backlog panel."))
      act(api("write_off_task", state.selected.id));
  });
  // Next night, backlog or write off, from a task's own row in the queue or the backlog panel.
  for (const where of ["#tasklist", "#backlog"]) {
    $(where).addEventListener("click", event => {
      const button = event.target.closest("[data-fate]");
      if (!button) return;
      event.stopPropagation();
      const {fate, fateId} = button.dataset;
      if (fate === "writeoff" && !confirm("Write this task off? It leaves the queue but stays on record.")) return;
      act(api({retry: "retry_task", backlog: "backlog_task", writeoff: "write_off_task"}[fate], fateId));
    }, true);
  }
  $("#earlier").addEventListener("click", event => {
    if (event.target.closest("[data-show-history]")) showTab("history");
    else if (event.target.closest("[data-clear-finished]")) act(api("clear_finished"));
  });
  $("#backlog").addEventListener("click", event => {
    if (event.target.closest("[data-toggle-off]")) { showWrittenOff = !showWrittenOff; renderBacklog(); return; }
    const row = event.target.closest(".task");
    if (row) { selectedId = row.dataset.id; rendered.tasks = null; rendered.backlog = null; refresh(); }
  });

  const branchInput = $("#branchName");
  branchInput.addEventListener("input", () => {
    const slug = branchInput.value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-/, "").slice(0, 48);
    if (slug !== branchInput.value) branchInput.value = slug;
    branchInput.dataset.edited = "true";
  });
  const start = onlyNext => act(api("start_night",
    branchInput.dataset.edited ? branchInput.value.replace(/-$/, "") : "", onlyNext),
    {onOk: () => { sawRun = true; overDismissed = true; }});
  startNight = start;
  $("#startBtn").addEventListener("click", () => readyDialog({thenStart: true}));
  $("#onceBtn").addEventListener("click", () => start(true));
  $("#readyBtn").addEventListener("click", () => readyDialog({thenStart: false}));
  $("#stopBtn").addEventListener("click", () => {
    if (confirm("Stop NightShift? The current step is saved as interrupted, and Retry carries on from it.")) act(api("stop_night"));
  });
  $("#readyQuickBtn").addEventListener("click", () => readySetup(false));
  $("#readyLiveBtn").addEventListener("click", () => readySetup(true));
  $("#findBtn").addEventListener("click", () => act(api("find_model"), {onOk: result => {
    if (result.endpoint) { $("#endpoint").value = result.endpoint; }
  }}));
  $("#usageRefreshBtn").addEventListener("click", async event => {
    event.currentTarget.disabled = true;
    try { await renderUsage(true); } finally { $("#usageRefreshBtn").disabled = false; }
  });
  $("#usage").addEventListener("input", event => {
    const slider = event.target.closest("[data-reserve]");
    if (slider) slider.nextElementSibling.textContent = `${slider.value}%`;
  });
  $("#usage").addEventListener("change", event => {
    const slider = event.target.closest("[data-reserve]");
    if (!slider) return;
    act(api("set_reserve", slider.dataset.reserve, slider.dataset.window, Number(slider.value)),
        {onOk: () => renderUsage()});
  });
  $("#compareBy").addEventListener("change", renderHistory);
  $("#compareKind").addEventListener("change", renderHistory);
  $("#exportCsvBtn").addEventListener("click", () => act(api("export_history", "csv")));
  $("#exportJsonBtn").addEventListener("click", () => act(api("export_history", "json")));
  $("#deleteHistoryBtn").addEventListener("click", () => {
    if (confirm("Delete finished tasks, shift records, ledgers and reports from this computer? Queued tasks are kept. This can't be undone."))
      act(api("delete_history"), {onOk: () => { rendered = {}; renderHistory(); }});
  });
  $("#shifts").addEventListener("click", event => {
    const id = event.target.closest("[data-share]")?.dataset.share;
    if (id) shareDialog(id);
  });

  wireArchitectList($("#architects"));

  // Drop a note anywhere in the window.
  let depth = 0;
  const hasFiles = event => [...(event.dataTransfer?.types || [])].includes("Files");
  window.addEventListener("dragenter", event => { if (hasFiles(event)) { depth++; $("#drop").classList.add("show"); } });
  window.addEventListener("dragleave", event => { if (hasFiles(event) && --depth <= 0) { depth = 0; $("#drop").classList.remove("show"); } });
  window.addEventListener("dragover", event => { if (hasFiles(event)) event.preventDefault(); });
  window.addEventListener("drop", event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    depth = 0; $("#drop").classList.remove("show");
    showTab("tasks");
    importFile(event.dataTransfer.files[0]);
  });

  document.addEventListener("keydown", event => { if (event.key === "Escape") closeModal(); });
}

window.addEventListener("pywebviewready", async () => {
  wire();
  await refresh();
  setInterval(refresh, 1000);
  loadSuggestion();
});
