// The chat: the transcript as events arrive (live, or replayed from a Hello), tool calls folded into
// activity groups, approvals, the composer with its slash palette and model popover, and the event stream.
// One rendering path serves live and stored turns: a reconnecting tab gets the transcript as events.
import { TOKEN, announce, api, app, emit, locked, on, toast } from "./api.js";
import { $, diffView, el, fmtSecs, fmtTokens, fold, h, icon } from "./dom.js";
import { Prose, link, md, safeUrl } from "./md.js";
import { checkView, reconView, redactionNote } from "./results.js";

const MODES = {
  default: ["shield", "Ask before edits"],
  "accept-edits": ["edit", "Accept edits"],
  plan: ["plan", "Plan mode"],
  bypass: ["warn", "Bypass permissions"],
};
const VERBS = ["Working", "Thinking", "Pondering", "Considering", "Reasoning"];

const thread = $("thread"), scroller = $("scroll"), main = document.querySelector(".main"), input = $("input");

const S = {
  turn: null, // { el, prose, group, working, sources, started }
  tools: new Map(), // id -> { node, sum, body, group, name, label, done, err, t0 }
  asks: new Map(), // id -> card
  pending: null, // newest unanswered approval id
  replaying: false,
  root: thread, // where events add to: the thread, or a page of earlier turns being built
  before: 0, // message index the shown transcript starts at (0: nothing earlier)
  stick: true,
  activity: "",
  verb: VERBS[0],
  templates: [],
  history: [],
  hpos: -1,
  context: null, // what a workspace has selected: { label, payload } sent with the next prompt
};

// Text blocks re-render at most once per frame.
const dirty = new Set();
let frame = 0;
function schedule(p) {
  dirty.add(p);
  if (S.replaying) return;
  frame ||= requestAnimationFrame(() => {
    frame = 0;
    for (const d of dirty) d.render();
    dirty.clear();
    follow();
  });
}

function follow() {
  if (S.stick) scroller.scrollTop = scroller.scrollHeight;
  $("jump").hidden = S.stick || scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 40;
}

function ensureTurn() {
  if (!S.turn) {
    const t = el("section", "turn");
    S.root.append(t);
    S.turn = { el: t, prose: null, group: null, working: null, sources: new Map(), started: Date.now() };
    setEmpty(false);
  }
  return S.turn;
}

function closeProse() {
  if (S.turn?.prose) { dirty.delete(S.turn.prose); S.turn.prose.finish(); S.turn.prose = null; }
}
function closeGroup() {
  if (S.turn?.group) { S.turn.group.node.open = false; S.turn.group = null; }
}

function setEmpty(empty) {
  main.classList.toggle("empty", empty);
  $("welcome").hidden = !empty;
  if (!S.pending) input.placeholder = empty ? "How can I help you today?" : "Reply to rein…";
  $("starters").hidden = !empty || !$("starters").childElementCount;
}

// append before the working indicator, so it always stays last
function put(node) {
  const t = ensureTurn();
  if (t.working) t.working.before(node);
  else t.el.append(node);
  return node;
}

// ---------------------------------------------------------------------------- activity groups and tools

const KIND = {
  bash: ["terminal", "Ran", "command", "commands"],
  read_file: ["file", "Read", "file", "files"],
  write_file: ["edit", "Edited", "file", "files"],
  edit_file: ["edit", "Edited", "file", "files"],
  glob: ["search", "Searched for", "pattern", "patterns"],
  grep: ["search", "Searched for", "pattern", "patterns"],
  sql_query: ["db", "Ran", "query", "queries"],
  sql_schema: ["db", "Inspected", "schema", "schemas"],
  knowledge_search: ["book", "Searched the knowledge base", "", ""],
  memory_save: ["memory", "Updated memory", "", ""],
  memory_search: ["memory", "Searched memory", "", ""],
  memory_delete: ["memory", "Updated memory", "", ""],
  task: ["agent", "Ran", "sub-agent", "sub-agents"],
  todo_write: ["list", "Updated the task list", "", ""],
  exit_plan_mode: ["plan", "Presented a plan", "", ""],
  web_search: ["globe", "Searched the web", "", ""],
  web_fetch: ["globe", "Fetched", "page", "pages"],
  probe: ["pulse", "Ran", "probe", "probes"],
  log_search: ["search", "Searched the logs", "", ""],
  incident: ["alert", "Updated the incident board", "", ""],
  runbook: ["book", "Read", "runbook", "runbooks"],
  reconcile: ["ledger", "Reconciled", "pair of files", "pairs of files"],
  run_checks: ["terminal", "Ran", "check", "checks"],
};
const kindOf = (name) => KIND[name] || (name.startsWith("mcp__") ? ["plug", `Used ${name.split("__")[1]}`, "", ""] : ["spark", `Used ${name}`, "", ""]);

function newGroup() {
  closeProse();
  const sum = h("summary", null, icon("chev", "chev"), el("span", "spin"), el("span", "label"));
  const body = el("div", "fold-body");
  const node = h("details", { class: "fold group" }, sum, body);
  put(node);
  const g = { node, sum, body, tools: [] };
  S.turn.group = g;
  return g;
}

function groupSummary(g) {
  const running = g.tools.find((t) => !t.done);
  const label = g.sum.querySelector(".label");
  const lead = g.sum.firstElementChild.nextElementSibling;
  if (running) {
    if (!lead.classList.contains("spin")) lead.replaceWith(el("span", "spin"));
    label.textContent = running.label;
    return;
  }
  const counts = new Map();
  for (const t of g.tools) {
    const [, verb, one, many] = kindOf(t.name);
    const key = `${verb}|${one}|${many}`;
    counts.set(key, (counts.get(key) || 0) + 1);
  }
  const parts = [...counts].map(([k, n]) => {
    const [verb, one, many] = k.split("|");
    return one ? `${verb} ${n} ${n === 1 ? one : many}` : verb;
  });
  let text = parts.slice(0, 3).map((p, k) => (k ? p[0].toLowerCase() + p.slice(1) : p)).join(", ");
  if (parts.length > 3) text += `, and ${parts.length - 3} more`;
  const failed = g.tools.filter((t) => t.err).length;
  if (g.tools.length === 1) text = g.tools[0].label;
  const ic = g.tools.length === 1 ? kindOf(g.tools[0].name)[0] : failed ? "warn" : "check";
  lead.replaceWith(icon(ic, "state"));
  label.textContent = text + (failed ? ` · ${failed} failed` : "");
  g.node.classList.toggle("err", failed > 0);
}

function splitLabel(label, fallback) {
  const k = label.indexOf("(");
  if (k < 0) return { name: label || fallback, arg: "" };
  return { name: label.slice(0, k), arg: label.slice(k + 1, label.endsWith(")") ? -1 : undefined) };
}

function describeInput(ev) {
  const inp = ev.input || {};
  if (ev.name === "bash" && inp.command) return `$ ${inp.command}`;
  if (["read_file", "write_file", "edit_file", "todo_write", "exit_plan_mode"].includes(ev.name)) return null;
  const s = JSON.stringify(inp, null, 2);
  return s && s !== "{}" ? (s.length > 2400 ? s.slice(0, 2400) + "\n…" : s) : null;
}

function addTool(g, id, t) {
  g.body.append(t.node);
  g.tools.push(t);
  if (id != null) S.tools.set(id, t);
  // A group of one shows that tool's details directly instead of a nested row.
  g.node.classList.toggle("single", g.tools.length === 1);
  for (const x of g.tools) {
    x.sum.hidden = g.tools.length === 1;
    if (g.tools.length === 1) x.node.open = true;
    else if (x.node.open && g.tools.length === 2 && x === g.tools[0]) x.node.open = false;
  }
  groupSummary(g);
}

function toolReady(ev) {
  const g = S.turn?.group || newGroup();
  const { name, arg } = splitLabel(ev.label, ev.name);
  const sum = h("summary", null, icon("chev", "chev"), icon(kindOf(ev.name)[0], "state"), el("span", "name", name), el("span", "arg", arg));
  const described = describeInput(ev);
  const body = h("div", { class: "fold-body" }, described ? el("div", "out", described) : null);
  const node = h("details", { class: "fold tool" }, sum, body);
  addTool(g, ev.id, { node, sum, body, group: g, name: ev.name, label: ev.label, done: false, err: false });
  S.activity = `Running ${name}`;
}

const STRUCTURED = { checks: checkView, reconciliation: reconView };

function toolFinished(ev) {
  const t = S.tools.get(ev.id);
  if (!t) return;
  t.done = true;
  t.err = ev.is_error;
  t.node.classList.toggle("err", ev.is_error);
  t.sum.querySelector(".state").replaceWith(icon(ev.is_error ? "x" : kindOf(t.name)[0], "state"));
  if (ev.seconds >= 0.5) t.sum.append(el("span", "took", fmtSecs(ev.seconds)));
  t.body.querySelector(".progress")?.remove();
  const removed = Object.keys(ev.redacted || {}).length > 0;
  // The redaction note says what the summary's "· redacted ..." suffix says, by kind.
  const summary = removed ? (ev.summary || "").replace(/ · redacted .*$/, "") : ev.summary;
  const view = STRUCTURED[ev.display?.kind];
  // A structured view states the verdict in its own header; the plain summary would repeat it.
  if (summary && !view) t.body.append(el("div", "summary", summary));
  if (removed) t.body.append(redactionNote(ev.redacted, !ev.replay));
  if (ev.display?.kind === "diff" && ev.display.diff) t.body.append(diffView(ev.display.diff));
  else if (view) t.body.append(view(ev.display));
  else if (ev.preview) t.body.append(el("div", "out", ev.preview));
  groupSummary(t.group);
}

// ---------------------------------------------------------------------------- working indicator

function showWorking() {
  const t = ensureTurn();
  if (t.working) return;
  const mark = $("welcome").querySelector(".mark").cloneNode(true);
  mark.setAttribute("class", "mark");
  t.working = h("div", { class: "working" }, mark, el("span", "what"), el("span", "t"));
  t.el.append(t.working);
  S.verb = VERBS[Math.floor(Math.random() * VERBS.length)];
  tick();
}
function hideWorking() {
  S.turn?.working?.remove();
  if (S.turn) S.turn.working = null;
}
function tick() {
  const w = S.turn?.working;
  if (!w) return;
  const secs = (Date.now() - S.turn.started) / 1000;
  w.querySelector(".what").textContent = `${S.activity || S.verb}…`;
  w.querySelector(".t").textContent = `${fmtSecs(secs)} · esc to stop`;
}
setInterval(tick, 1000);

// ---------------------------------------------------------------------------- approvals

function approval(ev) {
  closeProse();
  hideWorking();
  const plan = ev.kind === "plan";
  const body = el("div", "ask-body");
  if (plan) {
    const p = el("div", "prose");
    p.append(md(ev.detail || ""));
    body.append(p);
  } else if (ev.diff) body.append(diffView(ev.diff));
  else body.append(el("div", "out", ev.detail ? (ev.tool === "bash" ? `$ ${ev.detail}` : ev.detail) : ev.label));
  if (ev.warning) body.append(el("p", "ask-warn", ev.warning));
  const btn = (cls, text, choice) => h("button", { class: `btn ${cls}`, type: "button", onclick: () => answer(ev.id, choice) }, text);
  const actions = h("div", { class: "ask-actions" }, plan
    ? [btn("primary", "Start, accepting edits", "plan-auto"), btn("outline", "Start, asking for each edit", "plan-manual"), btn("ghost", "Keep planning", "deny")]
    : [btn("primary", "Allow", "allow"), ev.always ? btn("outline", ev.always.replace(/`/g, ""), "always") : null, btn("ghost", "Deny", "deny")]);
  const card = h("div", { class: "ask" },
    h("div", { class: "ask-head" }, icon(plan ? "plan" : "shield"), el("span", null, plan ? "Ready to start on this plan?" : ev.title)),
    body, actions,
    el("p", "ask-hint", plan ? "Or type what should change, and press Enter." : "Or type what rein should do instead, and press Enter to deny with it."));
  put(card);
  S.asks.set(ev.id, card);
  S.pending = ev.id;
  input.placeholder = plan ? "What should change in the plan?" : "Tell rein what to do instead…";
  if (!S.replaying) announce(`rein needs your approval: ${ev.title}`);
}

function approvalDone(ev) {
  S.asks.get(ev.id)?.remove(); // the tool's own row shows what happened next
  S.asks.delete(ev.id);
  if (S.pending === ev.id) {
    S.pending = null;
    setEmpty(!thread.childElementCount);
  }
  if (app.state?.busy && !S.replaying) showWorking();
}

async function answer(id, choice, feedback) {
  const ok = await api("approve", { id, choice, feedback: feedback || null });
  if (ok && feedback) input.value = "";
}

// ---------------------------------------------------------------------------- events

const H = {
  Hello(ev) {
    S.replaying = true;
    thread.replaceChildren();
    Object.assign(S, { turn: null, pending: null });
    S.tools.clear();
    S.asks.clear();
    dirty.clear();
    $("model-list").replaceChildren(...(ev.models || []).map((m) => h("option", { value: m })));
    S.templates = ev.templates || [];
    H.State(ev.state);
    for (const e of ev.events) handle(e);
    S.replaying = false;
    for (const d of dirty) d.render();
    dirty.clear();
    if (ev.state.busy) showWorking();
    S.before = ev.before || 0;
    showEarlierRow();
    setEmpty(!thread.childElementCount);
    S.stick = true;
    requestAnimationFrame(follow);
    emit("hello", ev);
  },
  State(st) {
    app.state = st;
    main.classList.toggle("busy", st.busy);
    document.title = st.title && st.title !== "New chat" ? `${st.title} · rein` : "rein";
    $("chat-title").textContent = st.title === "New chat" ? "" : st.title;
    const [mi, ml] = MODES[st.mode] || MODES.default;
    const mode = $("mode");
    mode.dataset.mode = st.mode;
    mode.replaceChildren(icon(mi), el("span", null, ml));
    const btn = $("model-btn");
    btn.replaceChildren(el("span", null, st.model.replace(/^claude-/, "")), el("span", "soft", st.effort));
    btn.title = `${st.model} (${st.provider}) · effort ${st.effort}`;
    $("model-input").value = st.model;
    renderEffort(st);
    renderSessions(st);
    renderStarters(st);
    const pct = Math.round(st.context * 100);
    $("meta").replaceChildren(el("span", pct >= 80 ? "hot" : "", `${pct}% context`), st.priced ? el("span", null, `$${st.cost.toFixed(2)}`) : "");
    if (!st.busy) { hideWorking(); S.activity = ""; }
    updateSend();
    emit("state", st);
  },
  User(ev) {
    closeProse();
    closeGroup();
    if (S.turn?.working) hideWorking();
    S.turn = null;
    const t = ensureTurn();
    t.el.append(el("div", "user", ev.text));
    if (ev.notes?.length) t.el.append(h("div", { class: "notes" }, ev.notes.map((n) => el("span", `note ${n.level === "warn" ? "warn" : ""}`, n.text))));
    S.activity = "";
    if (!S.replaying) { showWorking(); S.stick = true; }
  },
  TurnStarted() { S.activity = ""; },
  TextDelta(ev) {
    const t = ensureTurn();
    if (!t.prose) {
      closeGroup();
      t.prose = new Prose(t.el, schedule);
      if (t.working) t.el.append(t.working);
    }
    t.prose.append(ev.text);
    S.activity = "Writing";
  },
  TextEnd() { closeProse(); },
  ThinkingStarted() { S.activity = "Thinking"; },
  ThinkingEnded(ev) {
    S.activity = "";
    const text = (ev.text || "").trim();
    if (!text) return;
    closeProse();
    closeGroup();
    // Claude's progress updates are short: the first line is the summary, the rest folds away.
    // Raw reasoning (OpenAI-compatible models) is long: it folds behind its duration.
    const first = text.split("\n").find((l) => l.trim()).replace(/[*_`#>]/g, "").trim();
    const label = ev.kind === "thinking"
      ? (first.length > 96 ? `${first.slice(0, 95)}…` : first)
      : ev.seconds ? `Reasoned for ${fmtSecs(ev.seconds)}` : "Reasoning";
    put(fold("thinking", label, "spark", el("div", null, text)));
  },
  ToolCallStreaming(ev) { S.activity = `Preparing ${ev.name}`; },
  ToolCallReady(ev) { closeProse(); toolReady(ev); },
  ToolProgress(ev) {
    const t = S.tools.get(ev.id);
    if (!t) return;
    let p = t.body.querySelector(".progress");
    if (!p) t.body.append((p = el("div", "sub progress")));
    p.textContent = ev.text;
  },
  ToolCallFinished(ev) { toolFinished(ev); S.activity = ""; },
  SubagentEvent(ev) {
    const parent = S.tools.get(ev.parent_id);
    const inner = ev.event;
    if (!parent || !inner) return;
    if (inner.type === "ToolCallReady") parent.body.append(el("div", "sub", `${ev.description}: ${inner.label}`));
    else if ((inner.type === "ToolCallFinished" && inner.is_error) || (inner.type === "Notice" && inner.level === "error")) {
      parent.body.append(el("div", "sub err", `✕ ${inner.summary || inner.text}`));
    }
  },
  ServerToolUse(ev) {
    closeProse();
    const g = S.turn?.group || newGroup();
    const sum = h("summary", null, icon("chev", "chev"), icon("globe", "state"), el("span", "name", ev.name), el("span", "arg", ev.detail));
    const node = h("details", { class: "fold tool" }, sum, el("div", "fold-body"));
    addTool(g, null, { node, sum, body: node.lastChild, group: g, name: ev.name, label: `${ev.name}(${ev.detail})`, done: true, err: false });
  },
  Citation(ev) { ensureTurn().sources.set(ev.source, ev.title); },
  Usage(ev) {
    if (!app.state) return;
    app.state.context = ev.context_tokens / Math.max(1, ev.context_budget);
    app.state.cost = ev.session_cost_usd;
    H.State(app.state);
  },
  Notice(ev) {
    const n = el("div", `notice ${ev.level}`, ev.text);
    if (S.turn) put(n);
    else { S.root.append(n); setEmpty(false); }
  },
  StreamReset(ev) {
    const t = S.turn;
    if (t?.prose) { dirty.delete(t.prose); t.prose.el.remove(); t.prose = null; }
    put(el("div", "notice", `Retrying (${ev.reason})`));
  },
  CompactionStarted() { S.activity = "Compacting the conversation"; showWorking(); },
  CompactionFinished(ev) {
    S.activity = "";
    if (ev.ok) put(el("div", "divider", `Conversation compacted · ${fmtTokens(ev.tokens_before)} tokens → ${fmtTokens(Math.round(ev.summary_chars / 4))}`));
  },
  Compacted() { closeProse(); closeGroup(); S.turn = null; S.root.append(el("div", "divider", "Conversation compacted")); },
  TodosUpdated(ev) { renderTasks(ev.todos || []); },
  ModeChanged(ev) {
    if (app.state) { app.state.mode = ev.mode; H.State(app.state); }
  },
  MemoryRecalled(ev) {
    put(fold("memo", `Recalled ${ev.count} ${ev.count === 1 ? "memory" : "memories"}`, "memory", h("div", null, (ev.items || []).map((it) => el("div", "sub", it)))));
  },
  Refusal(ev) {
    closeProse();
    put(el("div", "notice error", `The model declined this request${ev.category ? ` (${ev.category})` : ""}.${ev.explanation ? " " + ev.explanation : ""}`));
  },
  Interrupted() {
    closeProse();
    put(el("div", "notice warning", "Interrupted · tell rein what to do instead"));
  },
  Approval: approval,
  ApprovalDone: approvalDone,
  IncidentUpdated(ev) {
    if (app.state) app.state.incident = ev.incident && { id: ev.incident.id, title: ev.incident.title, severity: ev.incident.severity, status: ev.incident.status };
    emit("incident", ev.incident);
  },
  SubagentStarted(ev) {
    const t = S.tools.get(ev.parent_id);
    if (t && !t.body.querySelector(".sub-open")) {
      t.body.prepend(h("button", { class: "link-btn sub-open", type: "button", onclick: () => emit("open-subagent", ev.session_id) },
        icon("open"), el("span", null, "Open the sub-agent's transcript")));
    }
    if (!S.replaying) emit("subagent", ev);
  },
  TurnEnded(ev) {
    const t = S.turn;
    closeProse();
    closeGroup();
    hideWorking();
    if (!t) return;
    if (t.sources.size) {
      const ol = el("ol");
      for (const [src, title] of t.sources) {
        const li = el("li"), href = safeUrl(src);
        if (href) { const a = link(href); a.textContent = title || src; li.append(a); } else li.textContent = title || src;
        ol.append(li);
      }
      t.el.append(fold("sources", `Sources · ${t.sources.size}`, "book", ol));
    }
    if (!ev.replay) announce("rein finished its reply");
    if (!ev.replay && (ev.seconds >= 30 || ev.tool_calls >= 8)) {
      const cost = app.state?.priced ? ` · $${ev.cost_usd.toFixed(3)}` : "";
      t.el.append(el("div", "footnote", `Worked for ${fmtSecs(ev.seconds)} · ${ev.tool_calls} tool calls${cost}`));
    }
    S.activity = "";
  },
};

function handle(ev) {
  const fn = H[ev.type];
  if (fn) fn(ev);
  if (!S.replaying) follow();
  if (!S.replaying && (ev.type === "ToolCallFinished" || ev.type === "TurnEnded")) emit("activity", ev);
}

// Renders stored events into `container` with the chat's own handlers (a sub-agent's transcript, a page
// of earlier turns), leaving the live thread as it was.
export function replayInto(container, events) {
  const saved = { root: S.root, turn: S.turn, pending: S.pending };
  Object.assign(S, { root: container, turn: null, replaying: true });
  try {
    for (const e of events) handle(e);
    closeProse();
  } finally {
    Object.assign(S, saved, { replaying: false });
  }
}

// ---------------------------------------------------------------------------- earlier turns

// The transcript arrives a page of turns at a time, newest first. A page is rendered by the same
// handlers into a detached box, then put above what is shown, keeping the reader's place.
function showEarlierRow() {
  let row = $("earlier");
  if (!S.before) return row?.remove();
  row ||= h("button", { class: "earlier", id: "earlier", type: "button", onclick: loadEarlier }, "Show earlier messages");
  thread.prepend(row);
}

async function loadEarlier() {
  const row = $("earlier");
  if (!row || row.disabled) return;
  row.disabled = true;
  const session = app.state.session;
  const data = await api("history", { session, before: S.before });
  row.disabled = false;
  if (!data || !Array.isArray(data.events) || session !== app.state?.session) return;
  const page = document.createDocumentFragment();
  replayInto(page, data.events);
  const height = scroller.scrollHeight;
  row.after(page);
  scroller.scrollTop += scroller.scrollHeight - height; // stay on what you were reading
  S.before = data.before;
  showEarlierRow();
}

// ---------------------------------------------------------------------------- the chrome around it

function renderSessions(st) {
  const nav = $("sessions");
  nav.replaceChildren();
  if (!st.sessions.length) nav.append(el("p", "empty", "Your chats in this project will show up here."));
  for (const s of st.sessions) {
    const current = s.id === st.session;
    nav.append(h("button", {
      class: `side-item${current ? " current" : ""}`,
      type: "button",
      title: `${s.title}\n${s.messages} messages · ${new Date(s.updated * 1000).toLocaleString()}`,
      "aria-current": current ? "page" : null,
      onclick: async () => { if (current || (await api("session/open", { id: s.id }))) emit("chat-opened"); },
    }, el("span", null, s.title)));
  }
}

function renderEffort(st) {
  const seg = $("effort");
  if (seg.childElementCount !== st.efforts.length) {
    seg.replaceChildren(...st.efforts.map((e) => h("button", { type: "button", role: "radio", onclick: () => api("effort", { effort: e }) }, e)));
  }
  for (const b of seg.children) b.setAttribute("aria-checked", String(b.textContent === st.effort));
}

function renderStarters(st) {
  const box = $("starters");
  const list = (st.pack && st.pack.starters) || [];
  const key = st.pack ? st.pack.name : "";
  if (box.dataset.pack !== key) {
    box.dataset.pack = key;
    box.replaceChildren();
  }
  box.hidden = !list.length || !main.classList.contains("empty");
  if (!list.length || box.childElementCount) return;
  box.replaceChildren(...list.slice(0, 3).map((t) =>
    h("button", { class: "starter", type: "button", onclick: () => { input.value = t; autosize(); input.focus(); } }, t)));
}

function renderTasks(todos) {
  const box = $("tasks");
  box.hidden = !todos.length;
  if (!todos.length) return;
  const done = todos.filter((t) => t.status === "completed").length;
  const current = todos.find((t) => t.status === "in_progress");
  $("tasks-ring").style.setProperty("--p", String(done / todos.length));
  $("tasks-label").textContent = current ? current.active_form || current.content : done === todos.length ? `All ${todos.length} tasks done` : `${done} of ${todos.length} tasks done`;
  $("tasks-list").replaceChildren(...todos.map((t) => el("li", t.status || "pending", t.content || "")));
}

// ---------------------------------------------------------------------------- slash palette

const BUILTIN_COMMANDS = [
  { name: "new", description: "Start a new chat", origin: "rein" },
  { name: "compact", description: "Summarize the conversation to free context [focus]", origin: "rein" },
  { name: "model", description: "Switch the model [id]", origin: "rein" },
  { name: "effort", description: "Set the effort [low … max]", origin: "rein" },
  { name: "mode", description: "Set the permission mode [default, accept-edits, plan, bypass]", origin: "rein" },
];
const slash = { items: [], index: 0, q: null };
const slashBox = $("slash");
function closeSlash() { slashBox.hidden = true; slash.items = []; slash.q = null; }
function updateSlash() {
  const m = input.value.match(/^\/([\w-]*)$/);
  if (!m) return closeSlash();
  const q = m[1].toLowerCase();
  if (q !== slash.q) { slash.q = q; slash.index = 0; } // a new query starts at its best match
  // an exact name first (/mode must not pick /model), then the rest in order
  slash.items = [...S.templates, ...BUILTIN_COMMANDS]
    .filter((c) => c.name.startsWith(q))
    .sort((a, b) => (b.name === q) - (a.name === q))
    .slice(0, 8);
  slash.index = Math.min(slash.index, Math.max(0, slash.items.length - 1));
  slashBox.hidden = !slash.items.length;
  slashBox.replaceChildren(...slash.items.map((c, i) =>
    h("button", {
      class: `slash-item${i === slash.index ? " on" : ""}`, type: "button", role: "option", "aria-selected": String(i === slash.index),
      onmousedown: (e) => { e.preventDefault(); pickSlash(i); },
    }, el("span", "slash-name", `/${c.name}`), el("span", "slash-desc", c.description), el("span", "slash-origin", c.origin))));
}
function pickSlash(i) {
  const c = slash.items[i];
  if (!c) return;
  input.value = `/${c.name} `;
  closeSlash();
  autosize();
  input.focus();
}

// ---------------------------------------------------------------------------- composer

function autosize() {
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, window.innerHeight * 0.4)}px`;
  updateSend();
}
function updateSend() {
  $("send").disabled = !app.state?.busy && !input.value.trim();
  $("send").setAttribute("aria-label", app.state?.busy ? "Stop" : "Send");
}

// What a workspace has selected rides along with the next prompt (the server builds the model's text
// from its own data: the page only names what is selected). Shown as a chip above the box.
on("selection", (sel) => {
  S.context = sel && sel.label ? sel : null;
  const chip = $("context-chip");
  chip.hidden = !S.context;
  if (S.context) chip.replaceChildren(icon(S.context.payload?.kind === "incident" ? "alert" : "ledger"), el("span", null, S.context.label),
    h("button", { class: "icon-btn tiny", type: "button", "aria-label": "Don't send the selection", title: "Don't send the selection", onclick: () => emit("selection", null) }, icon("x")));
});

async function submit() {
  const text = input.value;
  if (S.pending && text.trim()) return answer(S.pending, "deny", text.trim());
  if (app.state?.busy) {
    if (!text.trim()) return api("interrupt");
    return toast("rein is still working: press Esc to stop it first");
  }
  if (!text.trim()) return;
  input.value = "";
  autosize();
  sessionStorage.removeItem("rein-draft");
  S.history.push(text);
  S.hpos = -1;
  const body = { text };
  if (S.context && !text.trim().startsWith("/")) body.context = S.context.payload;
  if (!(await api("prompt", body))) { input.value = text; autosize(); }
}

$("composer").addEventListener("submit", (e) => { e.preventDefault(); submit(); });
input.addEventListener("input", () => { autosize(); updateSlash(); sessionStorage.setItem("rein-draft", input.value); });
input.addEventListener("blur", () => setTimeout(() => (slashBox.hidden = true), 120));
input.addEventListener("keydown", (e) => {
  if (slash.items.length && !slashBox.hidden) {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      slash.index = (slash.index + (e.key === "ArrowDown" ? 1 : slash.items.length - 1)) % slash.items.length;
      updateSlash();
      return;
    }
    const typed = slash.items[slash.index] && input.value === `/${slash.items[slash.index].name}`;
    if (e.key === "Enter" && typed && !e.shiftKey && !e.isComposing) {
      closeSlash(); // the whole command is typed: Enter sends it (falls through to submit)
    } else if ((e.key === "Enter" || e.key === "Tab") && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      pickSlash(slash.index);
      return;
    }
  }
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    submit();
  } else if (e.key === "Tab" && e.shiftKey) {
    e.preventDefault();
    cycleMode();
  } else if (e.key === "ArrowUp" && !input.value && S.history.length) {
    e.preventDefault();
    S.hpos = S.hpos < 0 ? S.history.length - 1 : Math.max(0, S.hpos - 1);
    input.value = S.history[S.hpos];
    autosize();
  }
});

function cycleMode() {
  const order = ["default", "accept-edits", "plan"];
  const k = order.indexOf(app.state?.mode);
  api("mode", { mode: order[(k + 1) % order.length] });
}
$("mode").addEventListener("click", cycleMode);

// ---------------------------------------------------------------------------- model popover

const pop = $("model-pop");
function openPop() {
  const b = $("model-btn").getBoundingClientRect(), m = main.getBoundingClientRect();
  pop.hidden = false;
  pop.style.left = `${Math.max(12, Math.min(b.right - m.left - pop.offsetWidth, m.width - pop.offsetWidth - 12))}px`;
  pop.style.top = `${b.top - m.top - pop.offsetHeight - 8}px`;
  $("model-btn").setAttribute("aria-expanded", "true");
  $("model-input").focus();
  $("model-input").select();
}
function closePop() {
  pop.hidden = true;
  $("model-btn").setAttribute("aria-expanded", "false");
}
$("model-btn").addEventListener("click", () => (pop.hidden ? openPop() : closePop()));
$("model-input").addEventListener("keydown", async (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    const v = e.target.value.trim();
    if (v && v !== app.state.model && (await api("model", { model: v }))) closePop();
  }
});
document.addEventListener("pointerdown", (e) => {
  if (!pop.hidden && !pop.contains(e.target) && !$("model-btn").contains(e.target)) closePop();
});

// Esc closes the palette or the popover, else denies the pending approval, else stops the turn. (The
// shell's own Esc handling, for menus and the drawer, runs first and stops the event when it acts.)
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape" || e.isComposing) return;
  if (!slashBox.hidden) return closeSlash();
  if (document.querySelector("dialog[open]")) return; // the dialog closes itself
  if (!pop.hidden) return closePop();
  if (S.pending) { e.preventDefault(); answer(S.pending, "deny"); }
  else if (app.state?.busy) { e.preventDefault(); api("interrupt"); }
});

scroller.addEventListener("scroll", () => {
  S.stick = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 80;
  $("jump").hidden = S.stick;
}, { passive: true });
$("jump").addEventListener("click", () => { S.stick = true; scroller.scrollTo({ top: scroller.scrollHeight, behavior: "smooth" }); });

// ---------------------------------------------------------------------------- for the other modules

// Put text into the composer (a file to attach, a question about a row) and focus it.
export function insert(text) {
  input.value = input.value ? `${input.value.replace(/\s*$/, "")} ${text} ` : `${text} `;
  autosize();
  input.focus();
}
export const focusInput = () => input.focus();

// ---------------------------------------------------------------------------- the event stream

function connect() {
  const es = new EventSource(`/api/events?token=${encodeURIComponent(TOKEN)}`);
  es.onopen = () => ($("conn").hidden = true);
  es.onmessage = (m) => {
    let ev;
    try { ev = JSON.parse(m.data); } catch (err) { console.error("rein: bad event", err); return; }
    try { handle(ev); } catch (err) { console.error(`rein: rendering a ${ev.type} event failed`, err); }
  };
  es.onerror = () => {
    $("conn").hidden = false;
    if (es.readyState !== EventSource.CLOSED) return; // the browser retries by itself
    // Refused outright: a stale token (ping gets the 401 and locks), or rein stopped (keep trying).
    setTimeout(async () => {
      if (await api("ping", {}, true)) connect();
      else if (document.getElementById("thread")) setTimeout(connect, 3000);
    }, 1500);
  };
}

export function start() {
  input.value = sessionStorage.getItem("rein-draft") || "";
  autosize();
  setEmpty(true);
  if (TOKEN) {
    connect();
    input.focus();
  } else locked();
}
