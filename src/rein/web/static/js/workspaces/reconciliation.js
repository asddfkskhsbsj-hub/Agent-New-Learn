// The finance pack's workbench: one reconciliation at a time, worked to sign-off.
//
// The work object is a saved report (.rein/reconciliations/*.json, written by the reconcile tool). Top to
// bottom: the strip says whether it ties out and what blocks sign-off; the queue lists what is still open,
// what you explained and what matched, each row with its evidence (where it is in its file, what it says,
// why the rules left it open or matched it, what was concluded, by whom and when, and before that); the bar
// above holds the report's title, its state and its actions. The agent sits beside it and is told what is
// selected. Nothing is shown only on hover: what a row's status rests on is one click away, in the row.
//
// Everything shown comes from the server (rein.web.reconciliation); amounts are the report's exact decimal
// strings, added here only as BigInt minor units (money.js).
import { api, emit, on, toast } from "../api.js";
import { insert } from "../chat.js";
import { badge, button, empty, h, icon, openMenu, plural } from "../dom.js";
import { fromMinor, grouped, minor } from "../money.js";
import { RECON_STATUS, REVIEW_KIND, reconView } from "../results.js";
import { registerWorkspace, showAgent, showView } from "../shell.js";

const PAGE = 100;
const SIGNOFF = { signed_off: ["Signed off", "ok"], changed: ["Changed since sign-off", "danger"] };
const SHORT = { timing: "Timing", adjustment: "Adjustment", bank_error: "Their error", investigate: "Investigating" };
const TABS = { open: "Open", explained: "Explained", matched: "Matched" };
// What each rule rests on: the basis of a match the engine made (rein.reconcile's docstring).
const RULE_BASIS = {
  "reference+amount": "Same reference, amount and currency",
  reversal: "An entry and its exact reversal, same reference, on one side",
  split: "One reference's rows sum to the same amount on both sides",
  "amount+date": "Same amount and currency within the date window, each the other's only candidate",
  combination: "One row equals the sum of 2 to 4 rows in the date window, and no other set does",
  manual: "Matched by hand",
};
const when = (iso) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "");

let W = null; // the one mounted instance (the shell mounts and unmounts it)

function fresh(container, bar) {
  return {
    box: container, bar,
    runs: [], report: null, data: null,
    tab: "open", offset: 0, matched: null, // matched: a page of the report's matches
    picked: new Map(), // `${side}:${key}` -> row (kept across pages and tabs)
    open: new Set(), // rows whose evidence is shown
    reason: "", actions: null, allBox: null, pageRows: [], boxes: new Map(), // (this page's: key -> checkbox)
    seq: 0, pending: false,
  };
}

const keyOf = (r) => `${r.side}:${r.key}`;
const sideName = (side) => W?.data?.head?.sources?.[side]?.name || side;
const locked = () => W?.data?.signoff?.state === "signed_off";
const money = (amount, currency) => `${grouped(amount)}${currency ? ` ${currency}` : ""}`;

// ---------------------------------------------------------------------------- loading

async function loadRuns() {
  const r = await api("reconciliation/runs");
  if (!W || !r) return false;
  W.runs = r.items || [];
  return true;
}

async function open(report, { keepPage = false } = {}) {
  if (!W) return;
  const mine = ++W.seq;
  if (report !== W.report) { W.picked.clear(); W.open.clear(); W.offset = 0; }
  if (!keepPage) W.offset = 0;
  W.report = report;
  const which = W.tab === "matched" ? "open" : W.tab;
  const [d, m] = report ? await Promise.all([
    api("reconciliation/open", { report, which, offset: W.tab === "matched" ? 0 : W.offset, limit: PAGE }),
    W.tab === "matched" ? api("reconciliation/page", { report, list: "matches", offset: W.offset, limit: PAGE }) : null,
  ]) : [null, null];
  if (!W || mine !== W.seq) return;
  W.data = d || null;
  W.matched = m || null;
  if (!d && report) W.report = null;
  render();
  announceSelection();
}

async function refresh() {
  if (!W) return;
  await loadRuns();
  const still = W.runs.some((r) => r.report === W.report);
  await open(still ? W.report : W.runs[0]?.report || null, { keepPage: still });
}

// ---------------------------------------------------------------------------- the agent's view

function announceSelection() {
  if (!W || !W.data) return emit("selection", null);
  const rows = [...W.picked.values()].map((r) => ({ side: r.side, key: r.key }));
  const pair = `${sideName("left")} ↔ ${sideName("right")}`;
  emit("selection", { label: rows.length ? `${plural(rows.length, "selected row")} in ${pair}` : pair, payload: { kind: "reconciliation", report: W.report, rows } });
}

function ask(text) {
  insert(text);
  showAgent();
}

// ---------------------------------------------------------------------------- rendering

function render() {
  if (!W) return;
  renderBar();
  if (!W.runs.length) return W.box.replaceChildren(emptyState());
  if (!W.data) return W.box.replaceChildren(h("div", { class: "ws-inner" }, empty("Choose a reconciliation.")));
  W.box.replaceChildren(h("div", { class: "ws-inner" }, strip(), queue(), details()));
}

function emptyState() {
  return h("div", { class: "ws-inner ws-empty" },
    icon("ledger", "ws-empty-icon"),
    h("p", { class: "ws-empty-title" }, "No reconciliation yet"),
    h("p", { class: "ws-empty-text" }, "Ask the agent to reconcile two files, a bank export against the ledger for instance. Its report opens here, and you work it to sign-off."),
    button([icon("chat"), "Ask the agent"], () => ask("Reconcile the bank export against the ledger for last month."), "btn primary"));
}

// The bar: which report (a title you can switch), where it stands, the one next step, the rest folded.
function renderBar() {
  const bar = W.bar;
  if (!bar) return;
  if (!W.runs.length) return bar.replaceChildren(h("span", { class: "bar-title" }, "Reconciliation"));
  const d = W.data;
  const select = h("select", { class: "ws-run", "aria-label": "Reconciliation", onchange: (e) => open(e.target.value) },
    W.runs.map((r) => h("option", { value: r.report, selected: r.report === W.report },
      `${r.left} ↔ ${r.right} · ${new Date(r.modified * 1000).toLocaleDateString([], { dateStyle: "medium" })}`)));
  if (!d) return bar.replaceChildren(select);
  const [label, tone] = SIGNOFF[d.signoff.state] || RECON_STATUS[d.head.status] || [d.head.status, ""];
  const signed = d.signoff.state !== "open";
  const primary = signed
    ? button("Reopen", () => signoffForm("reopen"), "btn outline small")
    : button([icon("sign"), "Sign off"], () => signoffForm("signoff"), "btn primary small", { disabled: !d.summary.ready });
  const more = h("button", { class: "icon-btn", type: "button", "aria-label": "More actions", "aria-haspopup": "menu", "aria-expanded": "false", title: "More actions",
    onclick: (e) => openMenu(e.currentTarget, [
      { label: "Write the workpaper", icon: "download", onclick: exportWorkpaper },
      { label: "Report details", icon: "list", onclick: () => { const f = W.box.querySelector(".ws-details"); if (f) { f.open = true; f.scrollIntoView({ behavior: "smooth" }); } } },
      "sep",
      { label: "Ask the agent to reconcile again", icon: "chat", onclick: () => ask(`Reconcile ${d.head.sources.left.file} against ${d.head.sources.right.file} again.`) },
    ]) }, icon("more", "dots"));
  bar.replaceChildren(select, badge(label, tone), h("span", { class: "grow" }), primary, more);
}

// The strip: per currency, the difference and how much of it is explained; then what stands in the way.
function strip() {
  const d = W.data;
  const sum = d.summary;
  const c = sum.counts;
  const state = d.signoff;
  const total = c.open + c.investigating + c.explained + c.unkeyed;
  const rows = (d.head.totals || []).map((t) => {
    const p = t.decimals ?? 2;
    const explained = Object.values(sum.by_disposition).reduce((acc, per) => {
      const v = per[t.currency || ""];
      return v ? acc + minor(v.left, p) - minor(v.right, p) : acc;
    }, 0n);
    const diff = minor(t.difference, p);
    return h("div", { class: `ws-tie${t.currency ? "" : " bare"}` },
      t.currency ? h("span", { class: "ws-cur" }, t.currency) : null,
      h("span", { class: "ws-num" }, h("span", { class: "ws-k" }, "Difference"), grouped(t.difference)),
      h("span", { class: "ws-num" }, h("span", { class: "ws-k" }, "Explained"), grouped(fromMinor(explained, p))),
      h("span", { class: `ws-num${diff - explained ? " strong" : ""}` }, h("span", { class: "ws-k" }, "Unexplained"), grouped(fromMinor(diff - explained, p))),
      t.balanced ? null : badge("does not tie out", "danger"));
  });
  const note = state.state === "signed_off"
    ? h("p", { class: "ws-note ok" }, `Signed off by ${state.by}, ${when(state.at)}${state.note ? `: ${state.note}` : "."} Reopen it to change anything.`)
    : state.state === "changed"
      ? h("p", { class: "ws-note danger" }, `Signed off by ${state.by}, ${when(state.at)}, but the report changed afterwards: the sign-off doesn't cover it.`)
      : sum.blockers.length
        ? h("ul", { class: "ws-blockers", "aria-label": "Before sign-off" }, sum.blockers.map((b) => h("li", null, b)))
        : h("p", { class: "ws-note ok" }, "Every item is explained: ready to sign off.");
  const [label, tone] = SIGNOFF[state.state] || RECON_STATUS[d.head.status] || [d.head.status, ""];
  return h("section", { class: "ws-strip", "aria-label": "Tie-out" },
    h("div", { class: "ws-state" }, badge(label, tone)), // (a narrow screen's bar has no room for it)
    rows,
    h("div", { class: "ws-progress-row" },
      h("div", { class: "ws-progress", role: "progressbar", "aria-valuemin": 0, "aria-valuemax": total, "aria-valuenow": c.explained, "aria-label": "Items explained" },
        h("span", { style: `width:${((total ? c.explained / total : 1) * 100).toFixed(1)}%` })),
      h("span", { class: "ws-progress-label" }, `${c.explained} of ${total} items explained`)),
    note);
}

// ---------------------------------------------------------------------------- the queue

function queue() {
  const d = W.data;
  const c = d.summary.counts;
  const counts = { open: c.open + c.investigating + c.unkeyed, explained: c.explained, matched: d.head.counts?.matched_groups ?? 0 };
  const tabs = h("div", { class: "seg n3 ws-filter", role: "radiogroup", "aria-label": "Show" },
    Object.entries(TABS).map(([k, label]) => h("button", {
      type: "button", role: "radio", "aria-checked": String(W.tab === k),
      onclick: () => { W.tab = k; open(W.report); },
    }, `${label} ${counts[k]}`)));
  const body = W.tab === "matched" ? matchedTable() : itemsTable();
  W.actions = h("div", { class: "ws-bar" });
  const section = h("section", { class: "ws-queue", "aria-label": "Items" },
    h("div", { class: "ws-queue-head" }, tabs), body.node, body.pager, W.tab !== "matched" && !locked() ? W.actions : null);
  picksChanged(false);
  return section;
}

function pager(offset, shown, total) {
  if (total <= PAGE) return null;
  return h("div", { class: "recon-pager" },
    h("span", { class: "recon-note" }, `${offset + 1}–${offset + shown} of ${total}`),
    button("Previous", () => { W.offset = Math.max(0, offset - PAGE); open(W.report, { keepPage: true }); }, "btn ghost small", { disabled: offset === 0 }),
    button("Next", () => { W.offset = offset + PAGE; open(W.report, { keepPage: true }); }, "btn ghost small", { disabled: offset + shown >= total }));
}

// A table whose rows can open their evidence below them. On a narrow screen each row is a card with every
// field labelled (td[data-label]): nothing is dropped, the reference least of all.
function evidenceTable(head, rows, cells, evidence, { pickable }) {
  const cols = head.length + 1 + (pickable ? 1 : 0);
  const tbody = h("tbody");
  for (const r of rows) {
    const id = r.key ? keyOf(r) : `${r.rule}:${(r.left || []).map((x) => x.row).join(",")}:${(r.right || []).map((x) => x.row).join(",")}`;
    const shown = W.open.has(id);
    const toggle = h("button", { class: "icon-btn tiny ws-expand", type: "button", "aria-expanded": String(shown), "aria-label": shown ? "Hide the evidence" : "Show the evidence" }, icon("chev"));
    const tr = h("tr", { class: shown ? "on" : null },
      pickable ? h("td", { class: "ws-pick" }, pickBox(r)) : null,
      cells(r).map(([label, value, cls]) => h("td", { class: cls || null, "data-label": label }, value)),
      h("td", { class: "ws-more" }, toggle));
    const ev = h("tr", { class: "ws-evidence", hidden: !shown }, h("td", { colspan: cols }, shown ? evidence(r) : null));
    toggle.addEventListener("click", () => {
      const now = !W.open.has(id);
      now ? W.open.add(id) : W.open.delete(id);
      toggle.setAttribute("aria-expanded", String(now));
      toggle.setAttribute("aria-label", now ? "Hide the evidence" : "Show the evidence");
      tr.classList.toggle("on", now);
      ev.hidden = !now;
      if (now && !ev.firstChild.childElementCount) ev.firstChild.append(evidence(r));
    });
    tbody.append(tr, ev);
  }
  const all = pickable ? h("th", { class: "ws-pick" }, allBox(rows)) : null;
  return h("div", { class: "table ws-table" },
    h("table", null, h("thead", null, h("tr", null, all, head.map(([x, cls]) => h("th", { class: cls || null }, x)), h("th", { class: "ws-more" }, h("span", { class: "sr" }, "Evidence")))), tbody));
}

function itemsTable() {
  const it = W.data.items;
  W.pageRows = it.rows;
  W.boxes = new Map();
  if (!it.rows.length) {
    return { node: empty(W.tab === "explained" ? "Nothing explained yet." : "No open items: every row is matched or explained."), pager: null };
  }
  const node = evidenceTable(
    [["Source"], ["Date"], ["Reference"], ["Description"], ["Amount", "num"], ["Status"]],
    it.rows,
    (r) => [
      ["Source", `${sideName(r.side)} · ${r.row}`, "ws-src"],
      ["Date", r.date || "–", "ws-date"],
      ["Reference", r.reference || "–", "ws-ref"],
      ["Description", r.description || "–", "ws-desc"],
      ["Amount", money(r.amount, r.currency), "num"],
      ["Status", status(r)],
    ],
    rowEvidence, { pickable: !locked() });
  return { node, pager: pager(it.offset, it.rows.length, it.total) };
}

function matchedTable() {
  const m = W.matched;
  W.pageRows = [];
  if (!m || !m.rows.length) return { node: empty("Nothing matched yet."), pager: null };
  const rowsOf = (list) => (list || []).map((x) => x.row).join(", ");
  const node = evidenceTable(
    [["Rule"], [sideName("left")], [sideName("right")], ["Amount", "num"], ["Basis"]],
    m.rows,
    (x) => [
      ["Rule", badge(x.decision ? "by hand" : x.rule, x.decision ? "accent" : "muted")],
      [sideName("left"), `rows ${rowsOf(x.left)}`, "ws-src"],
      [sideName("right"), `rows ${rowsOf(x.right)}`, "ws-src"],
      ["Amount", money(x.amount, x.currency), "num"],
      ["Basis", x.decision ? `${x.decision.note} · ${x.decision.by || "someone"}, ${when(x.decision.decided_at)}` : basis(x), "ws-desc"],
    ],
    matchEvidence, { pickable: false });
  return { node, pager: pager(m.offset, m.rows.length, m.total) };
}

const basis = (x) => [RULE_BASIS[x.rule] || x.rule, x.days_apart ? `${plural(x.days_apart, "day")} apart` : null].filter(Boolean).join(", ");

// The status of an open row, in words, not only a colour: its conclusion and the reason, the review notes.
function status(r) {
  const parts = [];
  if (r.disposition) parts.push(badge(SHORT[r.disposition] || r.disposition, r.disposition === "investigate" ? "warn" : "ok"));
  for (const n of r.review || []) parts.push(badge(REVIEW_KIND[n.kind] || n.kind, "warn"));
  if (r.category === "charge") parts.push(badge("fee or interest", "muted"));
  if (!parts.length) parts.push(h("span", { class: "muted" }, "Open"));
  return h("div", { class: "ws-status" }, h("div", { class: "ws-badges" }, parts), r.disposition_note ? h("p", { class: "ws-status-note" }, r.disposition_note) : null);
}

// ---------------------------------------------------------------------------- evidence

function facts(pairs) {
  return h("dl", { class: "ws-facts" }, pairs.filter(([, v]) => v != null && v !== "").map(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
}

function rowEvidence(r) {
  const src = W.data.head.sources?.[r.side] || {};
  const cols = Object.entries(src.columns || {}).map(([k, v]) => `${k} = ${v}`).join(" · ");
  const window_ = W.data.head.settings?.date_window_days;
  const why = (r.review || []).length
    ? h("ul", { class: "ws-reasons" }, r.review.map((n) => h("li", null, h("strong", null, REVIEW_KIND[n.kind] || n.kind), n.detail ? ` — ${n.detail}` : "")))
    : `No rule found a counterpart on the other side (dates up to ${plural(window_ ?? 0, "day")} apart).`;
  const history = (r.history || []).slice(r.disposition ? 1 : 0);
  return h("div", { class: "ws-evidence-body" },
    facts([
      ["Source", `${src.file || sideName(r.side)}, row ${r.row}`],
      ["Columns read", cols],
      ["As recorded", [r.date, r.reference, r.description, money(r.amount, r.currency)].filter(Boolean).join(" · ")],
      ["Why it is open", why],
      ["Hint", r.category === "charge" ? "Its text names a fee or interest: often booked as an adjustment." : null],
      ["Conclusion", r.disposition ? `${SHORT[r.disposition]}: ${r.disposition_note} — ${r.disposed_by || "someone"}, ${when(r.disposed_at)}` : "None yet"],
      ["Before that", history.length ? h("ol", { class: "ws-history" }, history.map((x) => h("li", null, `${x.disposition ? SHORT[x.disposition] : "Cleared"}${x.note ? `: ${x.note}` : ""} — ${x.by || "someone"}, ${when(x.at)}`))) : null],
    ]),
    locked() ? null : button([icon("chat"), "Ask about this row"], () => { W.picked = new Map([[keyOf(r), r]]); syncBoxes(); picksChanged(); ask("What explains this row?"); }, "btn ghost small"));
}

function matchEvidence(x) {
  const list = (side) => h("ul", { class: "ws-reasons" }, (x[side] || []).map((e) =>
    h("li", null, `row ${e.row} · ${[e.date, e.reference, e.description, money(e.amount, x.currency)].filter(Boolean).join(" · ")}`)));
  return h("div", { class: "ws-evidence-body" }, facts([
    ["Rule", x.decision ? "Matched by hand" : `${x.rule}: ${RULE_BASIS[x.rule] || ""}`],
    ["Basis", x.decision ? null : [x.references?.length ? `references ${x.references.join(", ")}` : null, x.days_apart != null ? `${plural(x.days_apart, "day")} apart` : null].filter(Boolean).join(" · ")],
    ["Reason", x.decision ? `${x.decision.note} — ${x.decision.by || "someone"}, ${when(x.decision.decided_at)}` : null],
    [sideName("left"), list("left")],
    [sideName("right"), list("right")],
  ]), x.decision && !locked() ? button("Undo this match", () => undo(x.decision), "btn ghost small") : null);
}

// ---------------------------------------------------------------------------- picking and acting

function pickBox(r) {
  const box = h("input", { type: "checkbox", "aria-label": `Choose ${sideName(r.side)} row ${r.row}`, checked: W.picked.has(keyOf(r)),
    onchange: (e) => { e.target.checked ? W.picked.set(keyOf(r), r) : W.picked.delete(keyOf(r)); picksChanged(); } });
  W.boxes.set(keyOf(r), box);
  return box;
}

function allBox(rows) {
  W.allBox = h("input", { type: "checkbox", "aria-label": "Choose every row on this page", disabled: !rows.length,
    onchange: (e) => {
      for (const r of rows) e.target.checked ? W.picked.set(keyOf(r), r) : W.picked.delete(keyOf(r));
      syncBoxes();
      picksChanged();
    } });
  return W.allBox;
}

// The page's boxes say what is picked (after a change made elsewhere: "Ask about this row").
function syncBoxes() {
  for (const [k, box] of W.boxes) box.checked = W.picked.has(k);
}

// The picks changed: redraw the action bar and the page's "all" box only (focus and typing survive).
function picksChanged(announce = true) {
  if (!W) return;
  const rows = W.pageRows || [];
  if (W.allBox) W.allBox.checked = rows.length > 0 && rows.every((r) => W.picked.has(keyOf(r)));
  W.actions?.replaceChildren(...(locked() ? [] : [actionBar()].filter(Boolean)));
  if (announce) announceSelection();
}

function actionBar() {
  const rows = [...W.picked.values()];
  if (!rows.length) return null;
  const places = Object.fromEntries((W.data.head.totals || []).map((t) => [t.currency || "", t.decimals ?? 2]));
  const currencies = new Set(rows.map((r) => r.currency || ""));
  const cur = currencies.size === 1 ? [...currencies][0] : null;
  const p = cur == null ? 2 : places[cur] ?? 2;
  const of = (side) => rows.filter((r) => r.side === side);
  const sum = (side) => of(side).reduce((a, r) => a + minor(r.amount, places[r.currency || ""] ?? 2), 0n);
  const sides = ["left", "right"].map((s) => `${sideName(s)} ${of(s).length}${of(s).length && cur != null ? ` · ${grouped(fromMinor(sum(s), p))}` : ""}`);
  // Why Match is off (it needs rows on both sides, in one currency, that balance); marking needs none of it.
  let why = "";
  if (cur == null) why = "to match, pick rows in one currency";
  else if (!of("left").length || !of("right").length) why = "to match, pick rows on both sides";
  else if (sum("left") !== sum("right")) why = `to match, they differ by ${grouped(fromMinor(sum("left") - sum("right"), p))}`;
  const note = h("input", { class: "field ws-reason", maxlength: 500, placeholder: "Reason (recorded)", "aria-label": "Reason" });
  note.value = W.reason;
  const pick = h("select", { class: "field ws-disp", "aria-label": "Disposition" },
    h("option", { value: "" }, "Mark as…"),
    Object.entries(W.data.dispositions).map(([k, label]) => h("option", { value: k }, `${SHORT[k] || k} — ${label}`)),
    h("option", { value: "clear" }, "No disposition"));
  const matchB = button("Match", () => act("match"), "btn outline small", { disabled: true });
  const markB = button("Apply", () => act("mark"), "btn primary small", { disabled: true });
  const sync = () => {
    const reason = note.value.trim();
    matchB.disabled = Boolean(why) || !reason || W.pending;
    markB.disabled = !pick.value || (pick.value !== "clear" && !reason) || W.pending;
  };
  note.addEventListener("input", () => { W.reason = note.value; sync(); });
  pick.addEventListener("change", sync);
  async function act(what) {
    W.pending = true;
    sync();
    let ok;
    if (what === "match") {
      ok = await api("reconciliation/resolve", { report: W.report, left: of("left").map((r) => r.key), right: of("right").map((r) => r.key), note: note.value });
      if (ok) toast("Matched by hand: recorded, and applied again when these files are reconciled.");
    } else {
      const disposition = pick.value === "clear" ? null : pick.value;
      ok = await api("reconciliation/dispose", { report: W.report, rows: rows.map((r) => ({ side: r.side, key: r.key })), disposition, note: note.value });
      if (ok) toast(disposition ? `${plural(ok.count, "item")} marked: ${SHORT[disposition] || disposition}.` : "Disposition cleared.");
    }
    if (!W) return;
    W.pending = false;
    if (ok) { W.picked.clear(); W.reason = ""; await open(W.report, { keepPage: true }); }
    else sync();
  }
  sync();
  return h("div", { class: "ws-actions", role: "group", "aria-label": "Selected rows" },
    h("p", { class: `ws-picked${why ? "" : " ok"}` }, `${plural(rows.length, "row")} · ${sides.join(" · ")} · ${why || "they balance: Match records them as one"}`),
    note, pick, markB, matchB,
    button("Clear", () => { W.picked.clear(); render(); announceSelection(); }, "btn ghost small"));
}

// Folded: where the report came from and how it was read, and the report itself.
function details() {
  const d = W.data;
  const s = d.head.settings || {};
  const row = (k, v) => h("div", { class: "kv-row stack" }, h("span", { class: "kv-key" }, k), h("span", { class: "kv-val" }, v));
  return h("details", { class: "fold pane-fold ws-fold ws-details" },
    h("summary", null, icon("chev", "chev"), h("span", null, "Report details")),
    h("div", { class: "fold-body" },
      h("div", { class: "kv" },
        ["left", "right"].map((side) => {
          const src = d.head.sources[side] || {};
          return row(src.name || side, `${src.file} · ${src.rows} rows`);
        }),
        row("Matching", `dates up to ${plural(s.date_window_days ?? 0, "day")} apart${s.period_start || s.period_end ? ` · period ${s.period_start || "…"} to ${s.period_end || "…"}` : ""}`),
        row("Report", d.report)),
      h("div", { class: "ws-report" }, button("Show the full report", (e) => showReport(e.currentTarget.parentElement), "btn ghost small"))));
}

async function showReport(host) {
  const f = await api("file", { path: W.report });
  if (f && f.display?.kind === "reconciliation") host.replaceChildren(reconView(f.display));
}

async function undo(decision) {
  if (!confirm("Undo this match? Its rows go back to the open items, and later runs won't match them by this decision.")) return;
  if (await api("reconciliation/revoke", { report: W.report, id: decision.id })) { toast("Match undone: recorded."); open(W.report, { keepPage: true }); }
}

// ---------------------------------------------------------------------------- sign-off and the workpaper

function signoffForm(kind) {
  const dialog = h("dialog", { class: "modal small ws-dialog", "aria-label": kind === "signoff" ? "Sign off" : "Reopen" });
  const note = h("textarea", { class: "field area", rows: 3, maxlength: 500, placeholder: kind === "signoff" ? "Note (optional): what was checked" : "Why it is reopened (recorded)", "aria-label": "Note" });
  const go = button(kind === "signoff" ? "Sign off" : "Reopen", async () => {
    go.disabled = true;
    const r = await api(`reconciliation/${kind}`, { report: W.report, note: note.value });
    if (r) { dialog.close(); toast(kind === "signoff" ? "Signed off: the report is closed until reopened." : "Reopened."); refresh(); }
    else go.disabled = false;
  }, "btn primary", { disabled: kind === "reopen" });
  if (kind === "reopen") note.addEventListener("input", () => (go.disabled = !note.value.trim()));
  dialog.append(
    h("p", { class: "modal-title" }, kind === "signoff" ? "Sign off this reconciliation" : "Reopen this reconciliation"),
    h("p", { class: "set-hint" }, kind === "signoff"
      ? `${W.data.summary.counts.explained} items explained, every currency ties out. The sign-off is recorded with your name and pins this version of the report: a later change shows as not covered.`
      : "The report can be changed again (matches, dispositions) and needs a new sign-off."),
    note,
    h("div", { class: "set-actions" }, button("Cancel", () => dialog.close(), "btn ghost"), go));
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
  note.focus();
}

async function exportWorkpaper() {
  const r = await api("reconciliation/export", { report: W.report });
  if (r) { toast(`Workpaper written: ${r.path}`); showView("artifacts"); }
}

// ---------------------------------------------------------------------------- following the agent

// The agent ran reconcile (here or from the chat): show its report.
on("activity", (ev) => {
  if (!W || ev.type !== "ToolCallFinished" || ev.name !== "reconcile" || ev.is_error) return;
  const report = ev.display?.report_path;
  loadRuns().then(() => (report && report.startsWith(".rein/") ? open(report) : refresh()));
});
// Another tab changed something (a turn ended): stay current without losing your place.
on("hello", () => { if (W) refresh(); });

registerWorkspace("reconciliation", {
  title: "Reconciliation",
  icon: "ledger",
  async mount(container, ctx) {
    W = fresh(container, ctx.bar);
    container.replaceChildren(h("div", { class: "ws-inner" }, h("div", { class: "loading" }, "Loading…")));
    if (!(await loadRuns())) return;
    await open(ctx.report && W.runs.some((r) => r.report === ctx.report) ? ctx.report : W.runs[0]?.report || null);
  },
  show(ctx) { if (W && ctx.report) loadRuns().then(() => open(ctx.report)); },
  unmount() { W = null; emit("selection", null); },
});

on("state", (st) => { if (W && !(st.workspaces || []).includes("reconciliation")) emit("selection", null); });
