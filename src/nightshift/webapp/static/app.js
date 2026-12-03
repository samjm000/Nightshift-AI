"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const api = (name, ...args) => window.pywebview.api[name](...args);

let state = null;
let selectedId = "";
let rendered = {};
let lastHandover = null;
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
      out.push(`<li${match[1] ? ' class="sub"' : ""}>${inline(match[2])}</li>`);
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
  $("#projectName").textContent = s.project.connected ? s.project.name : "Connect a project";
  $("#projectSource").textContent = s.project.connected ? s.project.source : "—";
  $("#setupProject").textContent = s.project.connected ? s.project.name : "No project connected";
  $("#setupSource").textContent = s.project.connected ? `starts from ${s.project.source}` : "";
  $("#setupValidation").textContent = s.project.validation || "none";
  if (document.activeElement !== $("#publishing")) $("#publishing").value = s.publishing;
  $("#connectBtn").textContent = s.project.connected && !s.demo ? "Change project" : "Connect GitHub";
  $("#modelName").textContent = s.local.model || (s.local.provider === "mock" ? "Mock executor" : "No model");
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
    : s.local.model ? `Connected · ${s.local.model}` : "Mock demo · no model connected";

  $("#branchName").placeholder = s.default_branch;
  renderTasks();
  renderLedger();
  renderHandover();
  setHtml($("#log"), "log", escapeHtml(s.log || "Nothing has run yet."));
  renderPill();

  const busy = Boolean(s.busy);
  $("#startBtn").disabled = busy || !s.project.connected;
  $("#onceBtn").disabled = busy || !s.project.connected;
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
  const keys = state.architects.map(a => a.key).join(",");
  const list = $("#architects");
  if (list.dataset.keys === keys) return;
  list.dataset.keys = keys;
  list.innerHTML = state.architects.map((a, index) => `
    <li draggable="true" data-key="${a.key}">
      <svg class="grip"><use href="#i-grip"/></svg>
      <span class="rank">${index + 1}</span><span class="name">${escapeHtml(a.label)}</span>
      ${index === 0 ? '<span class="primary-tag">first choice</span>' : ""}
      ${a.key === "mock" ? "" : `<button class="x" title="Remove" data-remove="${a.key}"><svg><use href="#i-x"/></svg></button>`}
    </li>`).join("");
}

function renderTasks() {
  const tasks = state.tasks;
  $("#taskCount").textContent = tasks.length ? String(tasks.length) : "";
  if (!state.selected || !tasks.some(t => t.id === selectedId)) selectedId = state.selected?.id || "";
  const html = tasks.length ? tasks.map((task, index) => `
    <div class="task ${task.status}${task.id === selectedId ? " selected" : ""}" data-id="${task.id}">
      <span class="num">${index + 1}</span>
      <span class="title">${escapeHtml(task.title)}</span>
      <span class="meta">
        ${task.steps ? `<span>${task.done}/${task.steps}</span>` : ""}
        ${task.commit ? `<span title="Commit">${task.commit}</span>` : ""}
        <span class="state ${task.status}">${task.status}</span>
      </span>
    </div>`).join("")
    : `<div class="empty"><svg><use href="#i-list"/></svg><strong>No tasks yet</strong>
       Type one above, or drop a Markdown note anywhere.<br>
       ${state.project.connected ? "" : "Connect a project first, or try the demo in Setup."}</div>`;
  setHtml($("#tasklist"), "tasks", html);
}

function renderLedger() {
  const chosen = state.selected;
  const task = state.tasks.find(t => t.id === chosen?.id);
  $("#retryBtn").hidden = !chosen?.can_retry;
  const steps = task?.steps || 0;
  $("#ledgerSteps").textContent = steps ? `${task.done} of ${steps} steps` : "";
  const fraction = steps ? task.done / steps : task?.status === "completed" ? 1 : 0;
  $("#progress").style.width = `${Math.round(fraction * 100)}%`;
  const html = chosen
    ? markdown(chosen.ledger.replace(/^# NightShift ledger · \w+\n\n/, "# "),
        {metaPrefixes: ["Branch:", "Source:", "State:", "Architect:", "Updated", "Run time:", "Base revision:", "Commit:"]})
    : `<div class="empty"><svg><use href="#i-terminal"/></svg><strong>Nothing selected</strong>
       Pick a task to see its plan, attempts, validation and review.</div>`;
  setHtml($("#ledger"), "ledger", html);
}

function renderHandover() {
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
  overDismissed = false;
  $("#handoverNew").hidden = false;
  const result = /Result: (\d+) of (\d+)/.exec(content);
  const commits = /(\d+) commits? to review/.exec(content);
  const branch = /Branch: `([^`]+)`/.exec(content);
  const stopped = /stopped at "([^"]+)"/.exec(content);
  const modal = openModal("tpl-over");
  $('[data-part="lead"]', modal).textContent = stopped
    ? `Stopped at “${stopped[1]}” so later tasks don't build on a broken change.`
    : result && result[1] === result[2] && result[2] !== "0" ? "Everything on the list is done." : "Here's how the night went.";
  $('[data-part="stats"]', modal).innerHTML = [
    result && [`${result[1]}/${result[2]}`, "tasks done"],
    [commits ? commits[1] : "0", "commits"],
    branch && [escapeHtml(branch[1].replace("nightshift/", "")), "branch"],
  ].filter(Boolean).map(([value, label]) => `<div><b>${value}</b><span>${label}</span></div>`).join("");
  modal.addEventListener("click", event => {
    const action = event.target.dataset.act;
    if (action === "read") { showTab("handover"); closeModal(); }
    if (action === "close") closeModal();
  });
}

/* ---------- polling ---------- */

async function refresh() {
  try {
    state = await api("state", selectedId);
    if (state.running || state.tasks.some(t => ["planning", "implementing", "validating"].includes(t.status))) sawRun = true;
    render();
  } catch (error) {
    say(`Could not read NightShift state: ${error}`, true);
  }
}

/* ---------- tabs ---------- */

function showTab(name) {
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
  const branch = $('[name="branch"]', modal);
  const validation = $('[name="validation"]', modal);
  const connect = $('[data-act="connect"]', modal);
  let found = null;
  let polling = null;
  validation.value = state.project.validation;
  if (state.project.connected && !state.demo && state.project.name.includes("/")) repo.value = state.project.name;
  setTimeout(() => repo.focus(), 30);

  const listed = result => {
    if (!result.ok) {
      if (result.cancelled) return;
      const auth = /access failed|sign in|authentication|not found/i.test(result.message);
      notice(modal, auth ? "Couldn't read that repository. If it's private, sign in to GitHub first." : result.message, "error");
      return;
    }
    found = result;
    branch.innerHTML = result.branches.map(b =>
      `<option value="${escapeHtml(b.ref)}"${b.ref === result.selected ? " selected" : ""}>${escapeHtml(b.label)}</option>`).join("");
    branch.disabled = false;
    connect.disabled = false;
    notice(modal, "Choose the branch NightShift should start from.", "ok");
  };
  const busy = async (message, promise) => {
    notice(modal, message);
    $$("button", modal).forEach(b => b.disabled = true);
    try { return await promise; } finally {
      $$("button", modal).forEach(b => b.disabled = false);
      connect.disabled = !found;
    }
  };
  const stopPolling = () => { if (polling) clearInterval(polling); polling = null; };
  $(".scrim").onclose = () => { stopPolling(); api("cancel_github_sign_in"); };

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
    }, 700);
  };

  repo.addEventListener("keydown", event => { if (event.key === "Enter") $('[data-act="find"]', modal).click(); });
  modal.addEventListener("click", async event => {
    const action = event.target.dataset.act;
    if (!action) return;
    if (action === "close") closeModal();
    if (action === "find") listed(await busy("Loading branches…", api("inspect_github", repo.value)));
    if (action === "local") listed(await busy("Loading branches…", api("inspect_local")));
    if (action === "signin" || action === "install") {
      const result = await busy(action === "install" ? "Downloading GitHub CLI…" : "Checking GitHub sign-in…",
        action === "install" ? api("install_github_cli").then(r => r.ok ? api("github_sign_in") : r) : api("github_sign_in"));
      $('[data-part="install"]', modal).hidden = !result.needs_install;
      notice(modal, result.message, result.ok === false ? "error" : result.account ? "ok" : "");
      if (result.pending) pollSignIn();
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
      $('[data-part="device"]', modal).hidden = true; notice(modal, "Sign-in cancelled.");
    }
    if (action === "connect" && found) {
      const result = await busy("Connecting…",
        api("connect_project", found.repository, found.protected_branch, branch.value, validation.value));
      if (result.ok) { closeModal(); say("Project connected."); refresh(); }
      else notice(modal, result.message, "error");
    }
  });
}

function architectDialog() {
  if (!state.available_architects.length) { say("Every supported architect is already in the list."); return; }
  const modal = openModal("tpl-architect");
  const provider = $('[name="provider"]', modal);
  const add = $('[data-act="add"]', modal);
  let tested = null;
  provider.innerHTML = state.available_architects.map(a => `<option value="${a.key}">${escapeHtml(a.label)}</option>`).join("");
  provider.addEventListener("change", () => { tested = null; add.disabled = true; notice(modal, "Sign in to the provider, then test the connection."); });
  modal.addEventListener("click", async event => {
    const action = event.target.dataset.act;
    if (action === "close") closeModal();
    if (action === "signin") {
      const result = await api("architect_sign_in", provider.value);
      notice(modal, result.message, result.ok ? "" : "error");
      if (result.command) {
        const cmd = $('[data-part="cmd"]', modal);
        cmd.hidden = false; cmd.textContent = result.command;
        navigator.clipboard?.writeText(result.command);
      }
    }
    if (action === "test") {
      notice(modal, "Testing…");
      const key = provider.value;
      const result = await api("check_architect", key);
      notice(modal, result.message, result.ok ? "ok" : "error");
      tested = result.ok ? key : null;
      add.disabled = !result.ok;
    }
    if (action === "add" && tested === provider.value) {
      const keys = [...state.architects.map(a => a.key).filter(k => k !== "mock"), tested];
      const result = await api("save_architects", keys);
      if (result.ok) { closeModal(); say(`${provider.selectedOptions[0].textContent} added.`); refresh(); }
      else notice(modal, result.message, "error");
    }
  });
}

/* ---------- notes ---------- */

async function importFile(file) {
  if (!file) return;
  if (file.size > 24000) { say("Task notes must be 24 KB or smaller.", true); return; }
  const text = await file.text();
  await act(api("add_note", file.name, text), {onOk: result => { selectedId = result.task_id || selectedId; }});
}

/* ---------- wiring ---------- */

function wire() {
  $$(".tab").forEach(tab => tab.addEventListener("click", () => showTab(tab.dataset.tab)));
  $("#connectBtn").addEventListener("click", projectDialog);
  $("#projectChip").addEventListener("click", projectDialog);
  $("#modelChip").addEventListener("click", () => showTab("setup"));
  $("#addArchitectBtn").addEventListener("click", architectDialog);
  $("#demoBtn").addEventListener("click", () => act(api(state?.demo ? "leave_demo" : "start_demo"),
    {onOk: result => { selectedId = result.task_id || ""; rendered = {}; lastHandover = null; }}));
  $("#detectBtn").addEventListener("click", () => act(api("detect_model", $("#endpoint").value)));
  $("#publishing").addEventListener("change", event => act(api("set_publishing", event.target.value)));
  document.addEventListener("click", event => {
    const link = event.target.closest("a[data-url]");
    if (link) { event.preventDefault(); api("open_link", link.dataset.url); }
  });
  $("#endpoint").addEventListener("input", () => state && render());

  const addTask = () => {
    const input = $("#newTask");
    if (!input.value.trim()) { input.focus(); return; }
    act(api("add_task", input.value), {onOk: result => { input.value = ""; selectedId = result.task_id || selectedId; }});
  };
  $("#addTaskBtn").addEventListener("click", addTask);
  $("#newTask").addEventListener("keydown", event => { if (event.key === "Enter") addTask(); });
  $("#noteBtn").addEventListener("click", () => $("#noteInput").click());
  $("#noteInput").addEventListener("change", event => { importFile(event.target.files[0]); event.target.value = ""; });

  $("#tasklist").addEventListener("click", event => {
    const row = event.target.closest(".task");
    if (row) { selectedId = row.dataset.id; rendered.tasks = null; refresh(); }
  });
  $("#retryBtn").addEventListener("click", () => act(api("retry_task", state.selected.id)));

  const branchInput = $("#branchName");
  branchInput.addEventListener("input", () => {
    const slug = branchInput.value.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-/, "").slice(0, 48);
    if (slug !== branchInput.value) branchInput.value = slug;
  });
  const start = onlyNext => act(api("start_night", branchInput.value.replace(/-$/, ""), onlyNext),
    {onOk: () => { sawRun = true; overDismissed = true; }});
  $("#startBtn").addEventListener("click", () => start(false));
  $("#onceBtn").addEventListener("click", () => start(true));

  // Architect order: drag to reorder, × to remove.
  const list = $("#architects");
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

window.addEventListener("pywebviewready", () => {
  wire();
  refresh();
  setInterval(refresh, 1000);
});
