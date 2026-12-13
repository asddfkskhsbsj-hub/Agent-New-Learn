// The activity panel: read-only views of the running chat (context, incident, changes, sub-agents, the
// audit trail) and the project's environment. Beside a workspace it takes the agent's place while open.
import { api, app, emit, on, toast } from "./api.js";
import { replayInto } from "./chat.js";
import { $, ago, badge, button, clock, diffView, empty, fmtTokens, h, icon } from "./dom.js";
import { narrow, showView } from "./shell.js";

const panel = $("panel"), tabsBox = $("panel-tabs"), body = $("panel-body");
const TABS = [
  ["context", "Context"],
  ["incident", "Incident"],
  ["changes", "Changes"],
  ["agents", "Agents"],
  ["audit", "Audit"],
  ["environment", "Environment"],
];
let tab = localStorage.getItem("rein-panel-tab") || "context";
let subagentOpen = null;

export function panelOpen(open) {
  panel.hidden = !open;
  $("app").classList.toggle("with-panel", open);
  $("panel-toggle").setAttribute("aria-expanded", String(open));
  localStorage.setItem("rein-panel", open ? "open" : "closed");
  if (open) renderPanel();
}
$("panel-toggle").addEventListener("click", () => panelOpen(panel.hidden));
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); panelOpen(panel.hidden); }
});

function visibleTabs() {
  const st = app.state || {};
  // The incident board is the incident workspace's where the pack has it: one place to read it.
  const ops = st.pack && st.pack.tools.includes("incident") && !(st.workspaces || []).includes("incident");
  return TABS.filter(([k]) => k !== "incident" || ops || (st.incident && !(st.workspaces || []).includes("incident")));
}
function pick(k) { tab = k; subagentOpen = null; localStorage.setItem("rein-panel-tab", k); renderPanel(); }
function renderTabs() {
  const list = visibleTabs();
  if (!list.some(([k]) => k === tab)) tab = "context";
  tabsBox.replaceChildren(...list.map(([k, label]) =>
    h("button", { class: `tab${k === tab ? " on" : ""}`, type: "button", role: "tab", "aria-selected": String(k === tab), onclick: () => pick(k) }, label)));
}

let renderSeq = 0;
async function renderPanel() {
  if (panel.hidden) return;
  renderTabs();
  const seq = ++renderSeq;
  const out = await PANELS[tab]();
  if (seq !== renderSeq || !out) return;
  body.replaceChildren(out);
}
let refreshTimer = 0;
function refreshSoon() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => { if (!panel.hidden && tab !== "environment" && !subagentOpen) renderPanel(); }, 700);
}

const DECISION = {
  allowed: ["allowed", ""],
  approved: ["approved", "ok"],
  approved_always: ["always", "ok"],
  denied: ["denied", "danger"],
  denied_by_user: ["you denied", "warn"],
  by_user: ["you decided", "ok"],
  blocked: ["blocked", "danger"],
  needs_approval: ["no approver", "warn"],
  invalid: ["invalid", "danger"],
};
const HYP = { open: "", likely: "warn", confirmed: "ok", ruled_out: "muted" };
const pane = (...kids) => h("div", { class: "pane" }, ...kids);
const folded = (label, rows) => h("details", { class: "fold pane-fold" },
  h("summary", null, icon("chev", "chev"), h("span", null, label)), h("div", { class: "fold-body" }, rows));
const kvStack = (key, val) => h("div", { class: "kv-row stack" }, h("span", { class: "kv-key mono" }, key), h("span", { class: "kv-val" }, val));

const PANELS = {
  async context() {
    const c = await api("context");
    if (!c) return null;
    const pct = c.used / Math.max(1, c.budget);
    const total = Object.values(c.breakdown).reduce((a, b) => a + b, 0) || 1;
    const groups = { system: "Built-in tools", pack: "Pack tools", mcp: "MCP tools", server: "Server tools" };
    return pane(
      h("div", { class: "meter-head" }, h("span", { class: "big-num" }, fmtTokens(c.used)), h("span", { class: "muted" }, ` of ${fmtTokens(c.budget)} tokens`)),
      h("div", { class: "meter", role: "meter", "aria-valuenow": Math.round(pct * 100), "aria-valuemin": 0, "aria-valuemax": 100, "aria-label": "Context used" },
        h("span", { class: `meter-fill${pct >= c.compact_at ? " hot" : ""}`, style: `width:${Math.min(100, pct * 100).toFixed(1)}%` }),
        h("span", { class: "meter-tick", style: `left:${(c.compact_at * 100).toFixed(0)}%`, title: `Compacts at ${(c.compact_at * 100).toFixed(0)}%` })),
      h("p", { class: "pane-note" }, `${(pct * 100).toFixed(0)}% used · compacts at ${(c.compact_at * 100).toFixed(0)}% (${c.compaction}) · ${c.messages} messages in the window`),
      h("div", { class: "bars" }, Object.entries(c.breakdown).map(([k, v]) =>
        h("div", { class: "bar-row" }, h("span", { class: "bar-label" }, k), h("span", { class: "bar-track" }, h("span", { class: "bar-fill", style: `width:${((v / total) * 100).toFixed(1)}%` })), h("span", { class: "bar-val" }, fmtTokens(v))))),
      button("Compact now", async () => { if (await api("prompt", { text: "/compact" })) toast("Compacting the conversation…"); }, "btn outline small", { disabled: app.state?.busy }),
      ...Object.entries(groups).map(([g, label]) => {
        const tools = c.tools.filter((t) => t.group === g);
        return tools.length ? folded(`${label} · ${tools.length}`, tools.map((t) => kvStack(t.name, `${t.kind} · ${t.description}`))) : null;
      }),
      c.templates.length ? folded(`Commands · ${c.templates.length}`, c.templates.map((t) => kvStack(`/${t.name}`, `${t.origin} · ${t.description}`))) : null,
      c.runbooks.length ? folded(`Runbooks · ${c.runbooks.length}`, c.runbooks.map((r) => kvStack(r.name, `${r.title} · ${r.source}`))) : null);
  },

  async incident(data) {
    const inc = data !== undefined ? data : (await api("incident"))?.incident;
    if (!inc) return pane(empty("No incident in this chat. When the ops agent finds a real problem it opens one here: severity, hypotheses, evidence and timeline, live."));
    const tone = { sev1: "danger", sev2: "warn", sev3: "", sev4: "muted" }[inc.severity] || "";
    const evid = (hid) => inc.evidence.filter((e) => e.hypothesis === hid);
    return pane(
      h("div", { class: "inc-head" }, badge(inc.severity.toUpperCase(), tone), badge(inc.status, inc.status === "resolved" ? "ok" : inc.status === "mitigated" ? "warn" : "accent"), h("span", { class: "muted mono small" }, inc.id)),
      h("p", { class: "inc-title" }, inc.title),
      inc.impact ? h("p", { class: "pane-note" }, inc.impact) : null,
      h("p", { class: "section-label" }, "Hypotheses"),
      inc.hypotheses.length ? inc.hypotheses.map((hy) => {
        const ev = evid(hy.id);
        return h("div", { class: `hyp ${hy.status}` },
          h("span", { class: "hyp-id" }, `H${hy.id}`),
          h("span", { class: "hyp-text" }, hy.text),
          badge(hy.status.replace("_", " "), HYP[hy.status]),
          ev.length ? h("span", { class: "hyp-tally", title: "supporting / refuting evidence" }, `+${ev.filter((e) => e.verdict === "supports").length} −${ev.filter((e) => e.verdict === "refutes").length}`) : null);
      }) : empty("None yet."),
      h("p", { class: "section-label" }, `Evidence · ${inc.evidence.length}`),
      inc.evidence.slice().reverse().map((e) =>
        h("div", { class: "ev" },
          h("span", { class: "ev-id" }, `E${e.id}`),
          h("div", { class: "ev-main" },
            h("p", null, e.text),
            h("p", { class: "ev-meta" }, clock(e.ts), e.source ? ` · ${e.source}` : "", e.hypothesis ? ` · ${e.verdict} H${e.hypothesis}` : "")))),
      folded(`Timeline · ${inc.timeline.length}`, inc.timeline.map((t) => h("div", { class: `tl ${t.kind}` }, h("span", { class: "tl-time" }, clock(t.ts)), h("span", null, t.text)))),
      inc.root_cause ? h("div", { class: "card resolved" },
        h("p", { class: "section-label" }, "Root cause"), h("p", null, inc.root_cause),
        h("p", { class: "section-label" }, "Resolution"), h("p", null, inc.resolution),
        inc.follow_ups.length ? h("ul", { class: "follow" }, inc.follow_ups.map((f) => h("li", null, f))) : null) : null,
      button([icon("open"), "Export postmortem"], async () => {
        const r = await api("incident/export");
        if (r) { toast(`Postmortem saved: ${r.path}`); showView("artifacts"); }
      }, "btn outline small"));
  },

  async changes() {
    const c = await api("changes");
    if (!c) return null;
    if (!c.files.length) return pane(empty("No files changed in this chat yet."));
    return pane(
      h("p", { class: "pane-note" }, `${c.files.length} file${c.files.length === 1 ? "" : "s"} changed in this chat`),
      c.files.map((f) =>
        h("details", { class: "fold pane-fold", open: c.files.length <= 3 },
          h("summary", null, icon("chev", "chev"), icon("edit"), h("span", { class: "mono" }, f.path), h("span", { class: "muted small" }, `${f.edits.length} edit${f.edits.length === 1 ? "" : "s"}`)),
          h("div", { class: "fold-body" }, f.edits.map((e) => (e.kind === "edit" ? diffView(e.diff) : h("div", { class: "out" }, `Wrote ${e.lines} lines\n\n${e.preview}`)))))));
  },

  async agents() {
    if (subagentOpen) {
      const data = await api("subagent", { id: subagentOpen.id });
      if (!data) return null;
      const host = h("div", { class: "sub-transcript" });
      replayInto(host, data.events);
      return pane(
        h("button", { class: "link-btn", type: "button", onclick: () => { subagentOpen = null; renderPanel(); } }, icon("back"), h("span", null, "All sub-agents")),
        h("p", { class: "inc-title" }, subagentOpen.description),
        host);
    }
    const data = await api("subagents");
    if (!data) return null;
    if (!data.items.length) return pane(empty("No sub-agents in this chat. The agent launches them for broad read-only investigations; each one's work shows up here."));
    return pane(data.items.map((s) =>
      h("button", { class: "list-row", type: "button", onclick: () => { subagentOpen = s; renderPanel(); } },
        icon("agent"),
        h("span", { class: "list-main" }, h("span", { class: "list-title" }, s.description), h("span", { class: "list-sub" }, `${s.messages} messages · ${ago(s.started)}`)),
        icon("chev"))));
  },

  async audit() {
    const scope = localStorage.getItem("rein-audit-scope") || "chat";
    const data = await api("audit", { scope, limit: 200 });
    if (!data) return null;
    const seg = h("div", { class: "seg two" }, ["chat", "project"].map((s) =>
      h("button", { type: "button", role: "radio", "aria-checked": String(s === scope), onclick: () => { localStorage.setItem("rein-audit-scope", s); renderPanel(); } }, s === "chat" ? "This chat" : "This project")));
    return pane(seg,
      h("p", { class: "pane-note" }, "Every tool call, how it was authorized and how it ended. Inputs are stored redacted."),
      data.items.length ? data.items.map((a) => {
        const [label, tone] = DECISION[a.decision] || [a.decision, ""];
        return h("div", { class: `audit-row${a.is_error ? " err" : ""}` },
          h("span", { class: "audit-time" }, clock(a.ts)),
          badge(label, tone),
          h("div", { class: "audit-main" },
            h("p", { class: "mono" }, a.label || a.tool),
            h("p", { class: "ev-meta" }, [a.summary, a.reason && a.decision !== "allowed" ? a.reason : null, a.redacted ? `redacted ${a.redacted}` : null].filter(Boolean).join(" · "))));
      }) : empty("No tool calls yet."));
  },

  async environment() {
    const e = await api("environment");
    if (!e) return null;
    const row = (k, v) => (v == null || v === "" ? null : h("div", { class: "kv-row stack" }, h("span", { class: "kv-key" }, k), h("span", { class: "kv-val mono" }, v)));
    const trustBtn = e.trust === "trusted"
      ? button("Stop trusting this project", async () => { if (await api("project/trust", { trusted: false })) renderPanel(); }, "btn ghost small")
      : button("Trust this project…", async () => {
        if (!confirm("Trust this project's own configuration?\n\nIts hooks and MCP servers will be able to run programs, and its settings can change permission rules and where API requests go. Only trust folders whose files you know.")) return;
        if (await api("project/trust", { trusted: true, confirm: "trust" })) { toast("Trusted: the project's own configuration now applies."); renderPanel(); }
      }, "btn outline small");
    return pane(
      h("div", { class: "kv" },
        row("Project", e.project), row("Working directory", e.cwd !== e.project ? e.cwd : null), row("Git", e.git),
        row("Model", `${e.model} (${e.provider})`), row("Domain pack", e.pack ? `${e.pack.title} (${e.pack.name})` : "none"),
        row("Sandbox", e.sandbox), row("Redaction", e.redaction.length ? e.redaction.join(", ") : "off"),
        row("Knowledge base", e.knowledge ? `${e.knowledge.documents} documents, ${e.knowledge.chunks} chunks` : null),
        row("SQL", e.sql.join(", ")), row("Memory", e.memory ? "on" : "off"),
        row("Platform", `${e.platform} · Python ${e.python} · rein ${e.rein}`), row("State", e.state_dir)),
      h("p", { class: "section-label" }, "Trust"),
      h("p", { class: "pane-note" }, e.trust === "trusted" ? "This project's own configuration (.rein/config.toml, hooks, MCP servers, .env) applies." : `This project's own configuration is ignored${e.ignored_config.length ? ` (${e.ignored_config.join(", ")})` : ""}.`),
      trustBtn);
  },
};

on("hello", () => { if (!panel.hidden) renderPanel(); });
on("state", (st) => {
  const chip = $("incident-chip");
  // (where the pack has the incident workspace, the bar there says it: no second copy in the header)
  if (st.incident && st.incident.status !== "resolved" && !(st.workspaces || []).includes("incident")) {
    chip.hidden = false;
    chip.replaceChildren(h("span", { class: `dot ${st.incident.severity === "sev1" || st.incident.severity === "sev2" ? "bad" : "busy"}` }), h("span", null, `${st.incident.severity.toUpperCase()} · ${st.incident.status}`));
    chip.title = st.incident.title;
  } else chip.hidden = true;
  if (!panel.hidden) renderTabs();
});
$("incident-chip").addEventListener("click", () => {
  if ((app.state?.workspaces || []).includes("incident")) return emit("open-workspace", { name: "incident" });
  tab = "incident";
  subagentOpen = null;
  panelOpen(true);
});
on("incident", (inc) => {
  if (!panel.hidden && tab === "incident") PANELS.incident(inc).then((n) => n && body.replaceChildren(n));
});
on("activity", refreshSoon);
on("subagent", () => { if (!panel.hidden && tab === "agents" && !subagentOpen) refreshSoon(); });
on("open-subagent", async (id) => {
  const list = await api("subagents");
  subagentOpen = (list && list.items.find((s) => s.id === id)) || { id, description: "Sub-agent" };
  tab = "agents";
  panelOpen(true);
});
if (localStorage.getItem("rein-panel") === "open" && !narrow()) panelOpen(true);
