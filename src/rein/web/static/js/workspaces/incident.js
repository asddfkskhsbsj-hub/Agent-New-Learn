// The ops pack's workbench: the chat's incident, worked to resolution and a postmortem.
//
// The work object is the incident board the agent keeps with the incident tool (session.state["incident"],
// rein.tools.incident): severity and status, hypotheses with the evidence for and against each, a
// timeline, and once resolved the root cause, resolution and follow-ups. The agent updates it; the person
// reads it here, points the agent at hypotheses or evidence (selected rows go with the next prompt), and
// exports the postmortem once it is resolved. It follows the chat: another chat has its own incident.
import { api, emit, on, toast } from "../api.js";
import { insert } from "../chat.js";
import { badge, button, clock, empty, h, icon, plural } from "../dom.js";
import { registerWorkspace, showAgent, showView } from "../shell.js";
import { bar, barTitle, evidenceTable, facts, tabs, when } from "./kit.js";

const TONE = { sev1: "danger", sev2: "warn", sev3: "", sev4: "muted" };
const HYP = { open: ["open", ""], likely: ["likely", "warn"], confirmed: ["confirmed", "ok"], ruled_out: ["ruled out", "muted"] };
const TABS = { hypotheses: "Hypotheses", evidence: "Evidence", timeline: "Timeline" };
const NEXT = {
  investigating: "Next: test the hypotheses: evidence that supports or refutes each one, until one is confirmed.",
  mitigated: "Mitigated: find the root cause and resolve the incident, then export the postmortem.",
  resolved: "Resolved: export the postmortem.",
};

let W = null;

const fresh = (container, bar_) => ({ box: container, bar: bar_, inc: null, tab: "hypotheses", opened: new Set(), picked: new Set(), seq: 0 });
const forHyp = (inc, id, verdict) => inc.evidence.filter((e) => e.hypothesis === id && (!verdict || e.verdict === verdict));

async function load(incident) {
  if (!W) return;
  const mine = ++W.seq;
  const inc = incident !== undefined ? incident : (await api("incident"))?.incident ?? null;
  if (!W || mine !== W.seq) return;
  if (W.inc?.id !== inc?.id) { W.opened.clear(); W.picked.clear(); }
  W.inc = inc;
  render();
  announce();
}

function announce() {
  if (!W?.inc) return emit("selection", null);
  const ids = (prefix) => [...W.picked].filter((p) => p.startsWith(prefix)).map((p) => Number(p.slice(1)));
  const hypotheses = ids("H"), evidence = ids("E");
  const n = hypotheses.length + evidence.length;
  emit("selection", { label: n ? `${plural(n, "selected item")} on ${W.inc.id}` : W.inc.id, payload: { kind: "incident", hypotheses, evidence } });
}

function ask(text) {
  insert(text);
  showAgent();
}

function render() {
  if (!W) return;
  const inc = W.inc;
  if (!inc) {
    bar(W.bar, { title: barTitle("Incident") });
    return W.box.replaceChildren(h("div", { class: "ws-inner ws-empty" },
      icon("alert", "ws-empty-icon"),
      h("p", { class: "ws-empty-title" }, "No incident in this chat"),
      h("p", { class: "ws-empty-text" }, "When the agent finds a real problem it opens an incident here: severity, the hypotheses and the evidence for and against each, a timeline, then the root cause and the postmortem."),
      button([icon("chat"), "Ask the agent"], () => ask("Check the service's health and open an incident if something is wrong."), "btn primary")));
  }
  const resolved = inc.status === "resolved";
  bar(W.bar, {
    title: h("span", { class: "bar-title" }, inc.title, h("span", { class: "bar-sub" }, inc.id)),
    state: [`${inc.severity.toUpperCase()} · ${inc.status}`, resolved ? "ok" : TONE[inc.severity] ?? ""],
    primary: button([icon("download"), "Postmortem"], exportPostmortem, "btn primary small", { disabled: !resolved }),
    menu: [
      { label: "Export the postmortem", icon: "download", onclick: exportPostmortem, disabled: !resolved },
      "sep",
      { label: "Ask the agent where it stands", icon: "chat", onclick: () => ask("Where does the incident stand? What is the most likely cause, and what would confirm it?") },
    ],
  });
  W.box.replaceChildren(h("div", { class: "ws-inner" }, strip(inc), queue(inc), inc.root_cause ? resolution(inc) : null));
}

function strip(inc) {
  const counts = Object.fromEntries(Object.keys(HYP).map((k) => [k, inc.hypotheses.filter((x) => x.status === k).length]));
  const since = inc.opened_at ? `${when(inc.opened_at)}${inc.resolved_at ? ` – ${when(inc.resolved_at)}` : ""}` : "";
  return h("section", { class: "ws-strip", "aria-label": "Incident" },
    h("div", { class: "ws-state" }, h("span", { class: "ws-state-title" }, inc.title), h("span", { class: "bar-sub-id" }, inc.id), badge(`${inc.severity.toUpperCase()} · ${inc.status}`, TONE[inc.severity] ?? "")), // (narrow screens: the bar cuts them)
    inc.impact ? h("p", { class: "ws-impact" }, inc.impact) : null,
    h("div", { class: "ws-tie bare" },
      h("span", { class: "ws-num" }, h("span", { class: "ws-k" }, "Hypotheses"), String(inc.hypotheses.length)),
      h("span", { class: "ws-num" }, h("span", { class: "ws-k" }, "Confirmed"), String(counts.confirmed)),
      h("span", { class: "ws-num" }, h("span", { class: "ws-k" }, "Ruled out"), String(counts.ruled_out)),
      h("span", { class: "ws-num" }, h("span", { class: "ws-k" }, "Evidence"), String(inc.evidence.length))),
    h("p", { class: "ws-note" }, since ? `Open since ${since}.` : ""),
    h("p", { class: `ws-note${inc.status === "resolved" ? " ok" : ""}` }, NEXT[inc.status] || ""));
}

function queue(inc) {
  const counts = { hypotheses: inc.hypotheses.length, evidence: inc.evidence.length, timeline: inc.timeline.length };
  const views = tabs(W.tab, counts, TABS, (k) => { W.tab = k; render(); });
  const body = W.tab === "hypotheses" ? hypotheses(inc) : W.tab === "evidence" ? evidenceList(inc) : timeline(inc);
  return h("section", { class: "ws-queue", "aria-label": TABS[W.tab] }, h("div", { class: "ws-queue-head" }, views), body);
}

function pick(id, label) {
  return {
    head: null,
    cell: (r) => h("input", { type: "checkbox", "aria-label": `Choose ${label(r)}`, checked: W.picked.has(id(r)),
      onchange: (e) => { e.target.checked ? W.picked.add(id(r)) : W.picked.delete(id(r)); announce(); } }),
  };
}

function hypotheses(inc) {
  if (!inc.hypotheses.length) return empty("No hypotheses yet: the agent records them as it investigates.");
  return evidenceTable({
    head: [["ID"], ["Hypothesis"], ["Status"], ["Evidence"]],
    rows: inc.hypotheses,
    idOf: (x) => `H${x.id}`,
    opened: W.opened,
    pick: pick((x) => `H${x.id}`, (x) => `hypothesis H${x.id}`),
    cells: (x) => [
      ["ID", `H${x.id}`, "ws-src"],
      ["Hypothesis", x.text, "ws-desc"],
      ["Status", badge(...(HYP[x.status] || [x.status, ""]))],
      ["Evidence", `${forHyp(inc, x.id, "supports").length} for · ${forHyp(inc, x.id, "refutes").length} against`, "ws-src"],
    ],
    evidence: (x) => {
      const list = (verdict) => {
        const items = forHyp(inc, x.id, verdict);
        return items.length ? h("ul", { class: "ws-reasons" }, items.map((e) => h("li", null, `E${e.id} · ${e.text}${e.source ? ` (${e.source})` : ""} · ${clock(e.ts)}`))) : "None yet";
      };
      return h("div", { class: "ws-evidence-body" },
        facts([["Hypothesis", x.text], ["Status", `${(HYP[x.status] || [x.status])[0]}${x.updated_at ? `, since ${when(x.updated_at)}` : ""}`], ["For", list("supports")], ["Against", list("refutes")]]),
        button([icon("chat"), "Ask the agent to test it"], () => { W.picked = new Set([`H${x.id}`]); announce(); render(); ask(`What would confirm or rule out H${x.id}? Test it.`); }, "btn ghost small"));
    },
  });
}

function evidenceList(inc) {
  if (!inc.evidence.length) return empty("No evidence yet.");
  return evidenceTable({
    head: [["ID"], ["Time"], ["Finding"], ["Source"], ["About"]],
    rows: inc.evidence.slice().reverse(),
    idOf: (e) => `E${e.id}`,
    opened: W.opened,
    pick: pick((e) => `E${e.id}`, (e) => `evidence E${e.id}`),
    cells: (e) => [
      ["ID", `E${e.id}`, "ws-src"],
      ["Time", clock(e.ts), "ws-date"],
      ["Finding", e.text, "ws-desc"],
      ["Source", e.source || "–", "ws-ref"],
      ["About", e.hypothesis ? `${e.verdict} H${e.hypothesis}` : "–", "ws-src"],
    ],
    evidence: (e) => {
      const hyp = inc.hypotheses.find((x) => x.id === e.hypothesis);
      return h("div", { class: "ws-evidence-body" }, facts([
        ["Finding", e.text], ["Source", e.source || "none recorded"], ["When", when(e.ts)],
        ["About", hyp ? `${e.verdict} H${hyp.id}: ${hyp.text} (${(HYP[hyp.status] || [hyp.status])[0]})` : "No hypothesis"],
      ]));
    },
  });
}

function timeline(inc) {
  return h("ol", { class: "ws-timeline" }, inc.timeline.map((t) =>
    h("li", { class: `tl ${t.kind}` }, h("span", { class: "tl-time" }, clock(t.ts)), h("span", null, t.text))));
}

function resolution(inc) {
  return h("section", { class: "card resolved ws-resolution", "aria-label": "Resolution" }, facts([
    ["Root cause", inc.root_cause],
    ["Resolution", inc.resolution],
    ["Follow-ups", inc.follow_ups.length ? h("ul", { class: "ws-reasons" }, inc.follow_ups.map((f) => h("li", null, f))) : null],
  ]));
}

async function exportPostmortem() {
  const r = await api("incident/export");
  if (r) { toast(`Postmortem saved: ${r.path}`); showView("artifacts"); }
}

// The board changes as the agent works, and with the chat.
on("incident", (inc) => { if (W) load(inc); });
on("hello", () => { if (W) load(); });

registerWorkspace("incident", {
  title: "Incident",
  icon: "alert",
  async mount(container, ctx) {
    W = fresh(container, ctx.bar);
    container.replaceChildren(h("div", { class: "ws-inner" }, h("div", { class: "loading" }, "Loading…")));
    await load();
  },
  unmount() { W = null; emit("selection", null); },
});
