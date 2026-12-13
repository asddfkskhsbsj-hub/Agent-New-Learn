// The finance pack's workbench: one reconciliation at a time, worked to sign-off.
//
// The work object is a saved report (.rein/reconciliations/*.json, written by the reconcile tool). What a
// person does with it, top to bottom: see whether it ties out and what is still open (the strip); go
// through the open items (the queue), matching rows by hand or saying what each one is (a disposition,
// with a reason); sign it off once nothing is in the way; export the workpaper. A signed-off report is
// closed until reopened. The agent sits beside it and is told what is selected.
//
// Everything shown comes from the server (rein.web.reconciliation); amounts are the report's exact
// decimal strings, added here only as BigInt minor units (money.js).
import { api, emit, on, toast } from "../api.js";
import { insert } from "../chat.js";
import { badge, button, empty, gridTable, h, icon, plural } from "../dom.js";
import { fromMinor, grouped, minor } from "../money.js";
import { RECON_STATUS, REVIEW_KIND, reconView } from "../results.js";
import { registerWorkspace, showAgent, showView } from "../shell.js";

const PAGE = 100;
const SIGNOFF = {
  signed_off: ["Signed off", "ok"],
  changed: ["Changed since sign-off", "danger"],
  open: ["Not signed off", "muted"],
};
const FILTER_LABEL = { open: "Open", explained: "Explained", all: "All" };
const SHORT = { timing: "Timing", adjustment: "Adjustment", bank_error: "Their error", investigate: "Investigating" };

// One instance at a time (the shell mounts and unmounts it).
let W = null;

function fresh(container) {
  return {
    box: container,
    runs: [],
    report: null, // path of the open report
    data: null, // the server's view of it (rein.reconcile_review.view)
    which: "open",
    offset: 0,
    picked: new Map(), // `${side}:${key}` -> row (kept across pages and filters)
    reason: "", // what is typed in the action bar (kept while rows are picked and unpicked)
    bar: null, // the action bar's slot, redrawn alone when the picks change (focus and typing survive)
    allBox: null, // the page's "choose all" box
    seq: 0, // the newest load: an older answer that arrives later is dropped
    pending: false,
  };
}

const keyOf = (r) => `${r.side}:${r.key}`;
const sideName = (side) => {
  const src = W?.data?.head?.sources || {};
  return (side === "left" ? src.left?.name : src.right?.name) || side;
};
const locked = () => W?.data?.signoff?.state === "signed_off";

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
  if (report !== W.report) { W.picked.clear(); W.offset = 0; }
  if (!keepPage) W.offset = 0;
  W.report = report;
  const d = report ? await api("reconciliation/open", { report, which: W.which, offset: W.offset, limit: PAGE }) : null;
  if (!W || mine !== W.seq) return;
  W.data = d || null;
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
  const label = rows.length ? `${plural(rows.length, "selected row")} in ${sideName("left")} ↔ ${sideName("right")}` : `${sideName("left")} ↔ ${sideName("right")}`;
  emit("selection", { label, payload: { kind: "reconciliation", report: W.report, rows } });
}

function ask(text) {
  insert(text);
  showAgent();
}

// ---------------------------------------------------------------------------- rendering

function render() {
  if (!W) return;
  const box = W.box;
  if (!W.runs.length) return box.replaceChildren(emptyState());
  if (!W.data) return box.replaceChildren(h("div", { class: "ws-inner" }, header(), empty("Choose a reconciliation.")));
  box.replaceChildren(h("div", { class: "ws-inner" }, header(), strip(), queue(), details()));
}

function emptyState() {
  return h("div", { class: "ws-inner ws-empty" },
    icon("ledger", "ws-empty-icon"),
    h("p", { class: "ws-empty-title" }, "No reconciliation yet"),
    h("p", { class: "ws-empty-text" }, "Ask the agent to reconcile two files, a bank export against the ledger for instance. Its report opens here: what ties out, what is still open, and what you decide about each item, to sign-off."),
    button([icon("chat"), "Ask the agent"], () => ask("Reconcile the bank export against the ledger for last month."), "btn primary"));
}

function header() {
  const d = W.data;
  const select = h("select", { class: "field ws-run", "aria-label": "Reconciliation", onchange: (e) => open(e.target.value) },
    W.runs.map((r) => h("option", { value: r.report, selected: r.report === W.report },
      `${r.left} ↔ ${r.right} · ${new Date(r.modified * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}${r.signoff === "signed_off" ? " · signed off" : ""}`)));
  const head = h("div", { class: "ws-head" }, select);
  if (d) {
    const [label, tone] = RECON_STATUS[d.head.status] || [d.head.status, ""];
    const [slabel, stone] = SIGNOFF[d.signoff.state] || [d.signoff.state, ""];
    head.append(badge(label, tone), badge(slabel, stone),
      button([icon("download"), "Workpaper"], exportWorkpaper, "btn ghost small ws-push", { title: "Write the workpaper (Markdown) next to the report" }),
      signoffButton());
  }
  return head;
}

function signoffButton() {
  const s = W.data.signoff.state;
  if (s === "signed_off" || s === "changed") return button("Reopen", () => signoffForm("reopen"), "btn outline small");
  const ready = W.data.summary.ready;
  return button([icon("sign"), "Sign off"], () => signoffForm("signoff"), "btn primary small", {
    disabled: !ready, title: ready ? "Nothing stands in the way" : W.data.summary.blockers.join("\n"),
  });
}

// The strip: per currency, the difference and how much of it is explained; then what stands in the way.
function strip() {
  const d = W.data;
  const sum = d.summary;
  const c = sum.counts;
  const total = c.open + c.investigating + c.explained + c.unkeyed;
  const done = total ? c.explained / total : 1;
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
  const progress = h("div", { class: "ws-progress", role: "progressbar", "aria-valuemin": 0, "aria-valuemax": total, "aria-valuenow": c.explained, "aria-label": "Items explained" },
    h("span", { style: `width:${(done * 100).toFixed(1)}%` }));
  const state = d.signoff;
  const note = state.state === "signed_off"
    ? h("p", { class: "ws-note ok" }, `Signed off by ${state.by}, ${new Date(state.at).toLocaleString()}${state.note ? `: ${state.note}` : "."} Reopen it to change anything.`)
    : state.state === "changed"
      ? h("p", { class: "ws-note danger" }, `Signed off by ${state.by}, but the report changed afterwards: the sign-off doesn't cover it. Reopen it, review, and sign off again.`)
      : sum.blockers.length
        ? h("ul", { class: "ws-blockers", "aria-label": "Before sign-off" }, sum.blockers.map((b) => h("li", null, b)))
        : h("p", { class: "ws-note ok" }, "Every item is explained: ready to sign off.");
  return h("section", { class: "ws-strip", "aria-label": "Tie-out" },
    rows,
    h("div", { class: "ws-progress-row" }, progress, h("span", { class: "ws-progress-label" }, `${c.explained} of ${total} items explained`)),
    note);
}

// The queue: the unmatched rows, a page at a time, filtered by what you concluded about them.
function queue() {
  const d = W.data;
  const it = d.items;
  const c = d.summary.counts;
  const counts = { open: c.open + c.investigating + c.unkeyed, explained: c.explained, all: c.open + c.investigating + c.explained + c.unkeyed };
  const filters = h("div", { class: "seg n3 ws-filter", role: "radiogroup", "aria-label": "Show" },
    Object.entries(FILTER_LABEL).map(([k, label]) => h("button", {
      type: "button", role: "radio", "aria-checked": String(W.which === k),
      onclick: () => { W.which = k; open(W.report); },
    }, `${label} ${counts[k]}`)));
  const editable = !locked();
  const boxes = [];
  const all = h("input", { type: "checkbox", "aria-label": "Choose every row on this page", disabled: !editable || !it.rows.length,
    onchange: (e) => {
      for (const r of it.rows) e.target.checked ? W.picked.set(keyOf(r), r) : W.picked.delete(keyOf(r));
      for (const b of boxes) b.checked = e.target.checked;
      picksChanged();
    } });
  const rowBox = (r) => {
    const b = h("input", { type: "checkbox", "aria-label": `Choose ${sideName(r.side)} row ${r.row}`, disabled: !editable, checked: W.picked.has(keyOf(r)),
      onchange: (e) => { e.target.checked ? W.picked.set(keyOf(r), r) : W.picked.delete(keyOf(r)); picksChanged(); } });
    boxes.push(b);
    return b;
  };
  W.allBox = all;
  W.pageRows = it.rows;
  const table = it.rows.length ? gridTable(
    [all, "File", "Row", "Date", "Reference", "Description", "Amount", "Status"],
    it.rows.map((r) => [
      rowBox(r),
      sideName(r.side), r.row, r.date, r.reference || null, r.description || null,
      `${grouped(r.amount)}${r.currency ? ` ${r.currency}` : ""}`,
      status(r),
    ]), [2, 6], "table ws-table") : empty(W.which === "explained" ? "Nothing explained yet." : W.which === "open" ? "No open items: every row is matched or explained." : "Every row matched.");
  const pager = it.total > PAGE ? h("div", { class: "recon-pager" },
    h("span", { class: "recon-note" }, `Rows ${it.offset + 1}–${it.offset + it.rows.length} of ${it.total}`),
    button("Previous", () => { W.offset = Math.max(0, it.offset - PAGE); open(W.report, { keepPage: true }); }, "btn ghost small", { disabled: it.offset === 0 }),
    button("Next", () => { W.offset = it.offset + PAGE; open(W.report, { keepPage: true }); }, "btn ghost small", { disabled: it.offset + it.rows.length >= it.total })) : null;
  W.bar = h("div", { class: "ws-bar" });
  const section = h("section", { class: "ws-queue", "aria-label": "Items" },
    h("div", { class: "ws-queue-head" }, h("p", { class: "section-label" }, "Items"), filters),
    table, pager, editable ? W.bar : null);
  picksChanged(false);
  return section;
}

// The picks changed: redraw the action bar and the page's "all" box only, and tell the agent pane.
function picksChanged(announce = true) {
  if (!W) return;
  const rows = W.pageRows || [];
  if (W.allBox) W.allBox.checked = rows.length > 0 && rows.every((r) => W.picked.has(keyOf(r)));
  W.bar?.replaceChildren(...(locked() ? [] : [actionBar()].filter(Boolean)));
  if (announce) announceSelection();
}

function status(r) {
  const parts = [];
  if (r.disposition) {
    const tone = r.disposition === "investigate" ? "warn" : "ok";
    const b = badge(SHORT[r.disposition] || r.disposition, tone);
    if (r.disposition_note) b.title = r.disposition_note;
    parts.push(b);
  } // (an open row says nothing: in the Open list that is every row)
  for (const k of r.review || []) parts.push(badge(REVIEW_KIND[k] || k, "warn"));
  if (r.category === "charge") parts.push(badge("fee or interest", "muted"));
  return h("span", { class: "ws-status" }, parts);
}

// The bar for what is picked: the sums per side, then a reason and what to do with it.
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
    Object.entries(W.data.dispositions).map(([k, label]) => h("option", { value: k, title: label }, SHORT[k] || k)),
    h("option", { value: "clear" }, "No disposition"));
  const matchB = button("Match", () => act("match"), "btn outline small", { disabled: true, title: why || "Record these rows as a match" });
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
    const reason = note.value;
    let ok;
    if (what === "match") {
      ok = await api("reconciliation/resolve", { report: W.report, left: of("left").map((r) => r.key), right: of("right").map((r) => r.key), note: reason });
      if (ok) toast("Matched by hand: recorded, and applied again when these files are reconciled.");
    } else {
      const disposition = pick.value === "clear" ? null : pick.value;
      ok = await api("reconciliation/dispose", { report: W.report, rows: rows.map((r) => ({ side: r.side, key: r.key })), disposition, note: reason });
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
    button([icon("chat"), "Ask"], () => ask("What explains the selected rows?"), "btn ghost small", { title: "Ask the agent about these rows" }),
    button("Clear", () => { W.picked.clear(); render(); announceSelection(); }, "btn ghost small", { title: "Unpick every row" }));
}

// Folded: what was matched by hand, the full report, the run's settings.
function details() {
  const d = W.data;
  const manual = d.manual || [];
  const fold = (label, open_, ...kids) => h("details", { class: "fold pane-fold ws-fold", open: open_ },
    h("summary", null, icon("chev", "chev"), h("span", null, label)), h("div", { class: "fold-body" }, kids));
  const rowsOf = (list) => (list || []).map((r) => r.row).join(", ");
  const s = d.head.settings || {};
  return h("div", { class: "ws-details" },
    manual.length ? fold(`Matched by hand · ${manual.length}`, false, gridTable(["Reason", sideName("left"), sideName("right"), "Amount", "When", ""],
      manual.map((m) => [m.decision.note, rowsOf(m.left), rowsOf(m.right), `${grouped(m.amount)} ${m.currency || ""}`, new Date(m.decision.decided_at).toLocaleString(),
        locked() ? "" : button("Undo", () => undo(m.decision), "btn ghost small", { "aria-label": `Undo the match: ${m.decision.note}` })]), [3], "table ws-table")) : null,
    fold("The full report", false, h("div", { class: "ws-report", "data-report": d.report }, button("Show the report", (e) => showReport(e.currentTarget.parentElement), "btn ghost small"))),
    fold("Sources and settings", false, h("div", { class: "kv" },
      ["left", "right"].map((side) => {
        const src = d.head.sources[side] || {};
        return h("div", { class: "kv-row stack" }, h("span", { class: "kv-key" }, src.name || side), h("span", { class: "kv-val mono" }, `${src.file} · ${src.rows} rows · ${Object.entries(src.columns || {}).map(([k, v]) => `${k}=${v}`).join(", ")}`));
      }),
      h("div", { class: "kv-row stack" }, h("span", { class: "kv-key" }, "Matching"), h("span", { class: "kv-val" }, `dates up to ${s.date_window_days} days apart${s.period_start || s.period_end ? ` · period ${s.period_start || "…"} to ${s.period_end || "…"}` : ""}`)),
      h("div", { class: "kv-row stack" }, h("span", { class: "kv-key" }, "Report"), h("span", { class: "kv-val mono" }, d.report)))));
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
  const sum = W.data.summary;
  dialog.append(
    h("p", { class: "modal-title" }, kind === "signoff" ? "Sign off this reconciliation" : "Reopen this reconciliation"),
    h("p", { class: "set-hint" }, kind === "signoff"
      ? `${sum.counts.explained} items explained, every currency ties out. The sign-off is recorded with your name and pins this version of the report: a later change shows as not covered.`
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
    W = fresh(container);
    container.replaceChildren(h("div", { class: "ws-inner" }, h("div", { class: "loading" }, "Loading…")));
    if (!(await loadRuns())) return;
    await open(ctx.report && W.runs.some((r) => r.report === ctx.report) ? ctx.report : W.runs[0]?.report || null);
  },
  show(ctx) { if (W && ctx.report) loadRuns().then(() => open(ctx.report)); },
  unmount() { W = null; emit("selection", null); },
});

// (A project switch rebuilds the state: a workspace that is gone has nothing selected.)
on("state", (st) => { if (W && !(st.workspaces || []).includes("reconciliation")) emit("selection", null); });
