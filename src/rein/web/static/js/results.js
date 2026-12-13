// Structured views of tool results, shown in the chat and in previews: what redaction removed, a
// run_checks result, and a reconciliation report (rein.tools.reconcile's display kind "reconciliation").
import { api, app, emit, toast } from "./api.js";
import { badge, el, fmtSecs, gridTable, h, icon } from "./dom.js";
import { fromMinor, minor } from "./money.js";

// ---------------------------------------------------------------------------- redaction note

// Kinds that look for identifiers in free text: what they can't find (a name nothing marks) is the risk.
const FREE_TEXT_KINDS = ["name", "address", "date", "zip", "age"];

// What redaction removed from one result, by kind, and where the result went. `live`: the call ran just
// now (a reloaded chat's model may have changed since, so its destination isn't stated).
export function redactionNote(counts, live) {
  const kinds = el("div", "redaction-kinds");
  kinds.append(icon("shield"), el("span", "redaction-label", "Redacted"));
  for (const [kind, n] of Object.entries(counts)) kinds.append(badge(`${kind} ${n}`, "muted"));
  const box = h("div", { class: "redaction" }, kinds);
  const dest = live ? app.state?.destination : null;
  if (dest) {
    const freeText = (app.state.redaction || []).some((k) => FREE_TEXT_KINDS.includes(k));
    // The residual is redaction's, not the destination's: it holds for any other machine, listed or not.
    const risky = freeText && dest.where !== "machine";
    const text = dest.where === "machine"
      ? `The model runs on this machine (${dest.host}): this result stayed here.`
      : (dest.where === "listed"
        ? `Sent to ${dest.host}, a server you listed for this pack, with these values removed.`
        : `Sent to ${dest.host} with these values removed.`) +
        (risky ? " A name that nothing marks as one (a first name in a sentence) is not found." : "");
    box.append(el("p", `redaction-dest${risky ? " warn" : ""}`, text));
  }
  return box;
}

// ---------------------------------------------------------------------------- a check's result

const CHECK_STATUS = { passed: ["Passed", "ok"], failed: ["Failed", "danger"], timed_out: ["Timed out", "danger"] };

// run_checks' result (parsed from the text the model got, see rein.tools.checks): the verdict and what
// ran, the tools' own counts, every failure the digest found, then the output's end.
export function checkView(d) {
  const [label, tone] = CHECK_STATUS[d.status] || [d.status, ""];
  const head = h("div", { class: "check-head" },
    badge(label, tone), el("code", "check-command", d.command),
    el("span", "check-time", d.seconds < 10 ? `${d.seconds.toFixed(1)}s` : fmtSecs(d.seconds)),
    d.status === "failed" && d.exit_code != null ? el("span", "check-time", `exit ${d.exit_code}`) : null);
  const box = h("div", { class: "check" }, head, (d.summary || []).map((line) => el("div", "check-summary", line)));
  const failures = d.failures || [];
  if (failures.length) {
    box.append(section("Failures and error locations", failures.length, [
      el("div", "out check-out", failures.join("\n")),
      d.failures_capped ? el("p", "recon-note", "The first ones; the end of the output, or the full log, has the rest.") : null,
    ], true));
  }
  if (d.log) box.append(el("p", "recon-note", d.log));
  if (d.tail != null) box.append(section("End of the output", "", [el("div", "out check-out", d.tail || "(no output)")], !failures.length));
  return box;
}

// ---------------------------------------------------------------------------- reconciliation report

export const RECON_STATUS = {
  reconciled: ["Reconciled", "ok"],
  differences: ["Differences", "warn"],
  incomplete: ["Incomplete: rows not read", "danger"],
};
export const REVIEW_KIND = { ambiguous: "Ambiguous", partial: "Partial", duplicate: "Duplicate", currency_mismatch: "Currency" };

export function section(title, count, nodes, open) {
  return h("details", { class: "recon-section", open: !!open },
    h("summary", null, icon("chev", "chev"), el("span", "recon-title", title), el("span", "recon-count", String(count))),
    nodes.filter(Boolean));
}

const rowList = (entries) => (entries || []).map((e) => e.row).join(", ");
export const money = (amount, currency) => `${amount}${currency ? ` ${currency}` : ""}`;
const PAGE = 200; // rows per page of a long list (the chat gets the first page)
const isSaved = (d) => Boolean(d.report_path && d.report_path.startsWith(".rein/"));

// The bar under the unmatched rows: what is chosen on each side, the difference, the reason, and Match,
// which is enabled only when the server would accept it (both sides, one currency, a zero difference).
function resolveBar(d, picked, sideName, replace) {
  const places = Object.fromEntries((d.totals || []).map((t) => [t.currency || "", t.decimals ?? 2]));
  const state = el("p", "recon-resolve-state");
  const note = h("input", { class: "field recon-reason", maxlength: 500, placeholder: "Why these rows match (recorded with the decision)", "aria-label": "Reason for the match" });
  const go = h("button", { class: "btn primary small", type: "button" }, "Match");
  const node = h("div", { class: "recon-resolve" }, state, note, go);
  const count = (rows, s) => rows.filter((e) => e.side === s).length;
  function update() {
    const rows = [...picked.values()];
    const currencies = new Set(rows.map((e) => e.currency || ""));
    const cur = currencies.size === 1 ? [...currencies][0] : null;
    const sum = (side) => rows.filter((e) => e.side === side).reduce((a, e) => a + minor(e.amount, places[e.currency || ""] ?? 2), 0n);
    node.hidden = rows.length === 0;
    const p = cur == null ? 2 : places[cur] ?? 2;
    const parts = ["left", "right"].map((s) => {
      const n = count(rows, s);
      return `${sideName(s)}: ${n} row${n === 1 ? "" : "s"}${n && cur != null ? `, ${fromMinor(sum(s), p)}` : ""}`;
    });
    let why = "";
    if (cur == null && rows.length) why = "Choose rows in one currency.";
    else if (!count(rows, "left") || !count(rows, "right")) why = "Choose rows on both sides.";
    else if (sum("left") !== sum("right")) why = `Difference ${fromMinor(sum("left") - sum("right"), p)}${cur ? ` ${cur}` : ""}: a match has to balance.`;
    state.textContent = `${parts.join(" · ")}${why ? ` — ${why}` : " — balances."}`;
    state.classList.toggle("warn", Boolean(why));
    go.disabled = Boolean(why) || !note.value.trim();
  }
  note.addEventListener("input", update);
  go.addEventListener("click", async () => {
    go.disabled = true;
    const rows = [...picked.values()];
    const r = await api("reconciliation/resolve", {
      report: d.report_path,
      left: rows.filter((e) => e.side === "left").map((e) => e.key),
      right: rows.filter((e) => e.side === "right").map((e) => e.key),
      note: note.value,
    });
    if (r && r.display) {
      toast("Matched by hand: recorded, and applied again when these files are reconciled.");
      replace(r.display);
    } else update();
  });
  update();
  return { node, update };
}

// A match made by hand: its reason, and Undo (recorded too; later runs then leave the rows open).
function decided(decision, report, replace) {
  const cell = h("span", { class: "recon-decided", title: `Decided ${decision.decided_at}` }, "manual", el("span", "recon-note", decision.note));
  if (report) {
    const undo = h("button", { class: "btn outline small recon-undo", type: "button", "aria-label": `Undo the match: ${decision.note}` }, "Undo");
    undo.addEventListener("click", async () => {
      if (!confirm("Undo this match? Its rows go back to the unmatched, and later runs won't match them by this decision.")) return;
      undo.disabled = true;
      const r = await api("reconciliation/revoke", { report, id: decision.id });
      if (r && r.display) { toast("Match undone: recorded."); replace(r.display); }
      else undo.disabled = false;
    });
    cell.append(undo);
  }
  return cell;
}

// A list longer than a page: every row stays reachable, a page at a time, from the saved report.
// makeTable builds the table for a page's rows.
function paged(d, key, makeTable) {
  const total = d.truncated?.[key];
  const first = makeTable(d[key] || []);
  if (!total) return [first];
  if (!isSaved(d)) {
    return [first, el("p", "recon-note", `Showing the first ${(d[key] || []).length} of ${total}: the report wasn't saved, so the rest can't be shown.`)];
  }
  const holder = h("div", { class: "recon-paged" }, first);
  const where = h("span", { class: "recon-note", "aria-live": "polite" });
  const nav = h("div", { class: "recon-pager", role: "group", "aria-label": "Pages" });
  let offset = 0;
  let length = total; // (the latest a page reported: the report can change meanwhile)
  let asked = 0; // the newest request: an older answer that arrives later is dropped
  const go = async (to) => {
    const mine = ++asked;
    for (const b of nav.querySelectorAll("button")) b.disabled = true;
    const r = await api("reconciliation/page", { report: d.report_path, list: key, offset: to, limit: PAGE });
    if (mine !== asked) return;
    if (r && r.rows) {
      offset = r.offset;
      holder.firstChild.replaceWith(makeTable(r.rows));
      update(r.total, r.rows.length);
    } else update(length, holder.querySelectorAll("tbody tr").length);
  };
  const step = (label, target) => h("button", { class: "btn ghost small", type: "button", onclick: () => go(target()) }, label);
  const firstB = step("First", () => 0);
  const prevB = step("Previous", () => Math.max(0, offset - PAGE));
  const nextB = step("Next", () => offset + PAGE);
  const lastB = step("Last", () => Math.floor((length - 1) / PAGE) * PAGE);
  function update(n, shown) {
    length = n;
    where.textContent = `Rows ${(offset + 1).toLocaleString()}–${(offset + shown).toLocaleString()} of ${n.toLocaleString()}`;
    firstB.disabled = prevB.disabled = offset === 0;
    nextB.disabled = lastB.disabled = offset + shown >= n;
  }
  nav.append(where, firstB, prevB, nextB, lastB);
  update(total, (d[key] || []).length);
  return [holder, nav];
}

// Status and tie-out first, then what needs a decision, then what didn't match, then the evidence of
// each match. In a project with the finance workspace, a link opens the report there.
export function reconView(d) {
  const src = d.sources || {};
  const left = src.left?.name || "left";
  const right = src.right?.name || "right";
  const sideName = (side) => (side === "left" ? left : right);
  const c = d.counts || {};
  const saved = isSaved(d);
  const box = h("div", { class: "recon" });
  const replace = (next) => box.replaceWith(reconView(next));
  const [label, tone] = RECON_STATUS[d.status] || [d.status, ""];
  const head = h("div", { class: "recon-head" }, badge(label, tone), el("span", "recon-sources", `${left} ↔ ${right}`));
  if (saved && (app.state?.workspaces || []).includes("reconciliation")) {
    head.append(h("button", { class: "btn outline small recon-open", type: "button", onclick: () => emit("open-workspace", { name: "reconciliation", report: d.report_path }) },
      icon("ledger"), "Open in workspace"));
  }
  box.append(head);
  // The tie-out per currency: the difference of the totals is the difference of what didn't match.
  for (const t of d.totals || []) {
    // Balanced means the unmatched rows explain the whole difference; the report states it as a fact.
    const explained = h("span", { class: "recon-explained" }, t.balanced ? t.difference : "?",
      t.balanced ? badge("ties out", "ok") : badge("does not tie out", "danger"));
    box.append(gridTable([t.currency || "", left, right, "Difference"],
      [["Total", t.left, t.right, t.difference], ["Unmatched", t.unmatched_left, t.unmatched_right, explained]],
      [1, 2, 3], "table recon-table recon-tieout"));
  }
  const rules = Object.entries(c.by_rule || {});
  if (rules.length) box.append(h("div", { class: "recon-rules" }, el("span", "recon-label", "Matched by"), rules.map(([rule, n]) => badge(`${rule} ${n}`, "muted"))));
  const table = (head_, rows, numeric) => gridTable(head_, rows, numeric, "table recon-table");
  const rejected = d.rejected || [];
  if (rejected.length) {
    box.append(section("Rows not read", c.rejected ?? rejected.length, paged(d, "rejected", (rows) =>
      table(["File", "Row", "Why"], rows.map((r) => [sideName(r.side), r.row, r.reason]), [1])), true));
  }
  const review = d.review || [];
  if (review.length) {
    box.append(section("Needs review", c.review ?? review.length, paged(d, "review", (rows) =>
      table(["Kind", `${left} rows`, `${right} rows`, "Why"],
        rows.map((r) => [badge(REVIEW_KIND[r.kind] || r.kind, "warn"), rowList(r.left), rowList(r.right), r.detail]), [1, 2])), true));
  }
  const unmatched = d.unmatched || [];
  if (unmatched.length) {
    // Rows the rules left open can be matched by hand: tick them on both sides, give the reason.
    const resolvable = saved && unmatched.some((e) => e.key);
    const picked = new Map();
    const bar = resolvable ? resolveBar(d, picked, sideName, replace) : null;
    const pick = (e) => {
      if (!e.key) return "";
      return h("input", {
        type: "checkbox",
        checked: picked.has(e.key), // (a choice made on another page is kept)
        "aria-label": `Choose ${sideName(e.side)} row ${e.row}`,
        onchange: (ev) => { ev.target.checked ? picked.set(e.key, e) : picked.delete(e.key); bar.update(); },
      });
    };
    box.append(section("Unmatched", (c.unmatched_left ?? 0) + (c.unmatched_right ?? 0), [
      ...paged(d, "unmatched", (rows) =>
        table([...(resolvable ? [""] : []), "File", "Row", "Date", "Reference", "Amount", ""],
          rows.map((e) => [...(resolvable ? [pick(e)] : []), sideName(e.side), e.row, e.date, e.reference || null,
            money(e.amount, e.currency), e.category === "charge" ? badge("fee or interest", "muted") : ""]),
          resolvable ? [2, 5] : [1, 4])),
      bar?.node], true));
  }
  const matches = d.matches || [];
  if (matches.length) {
    box.append(section("Matched", c.matched_groups ?? matches.length, paged(d, "matches", (rows) =>
      table(["Rule", `${left} rows`, `${right} rows`, "Amount", "References", "Days apart"],
        rows.map((m) => [m.decision ? decided(m.decision, saved ? d.report_path : null, replace) : m.rule, rowList(m.left), rowList(m.right),
          money(m.amount, m.currency), (m.references || []).join(", "), m.days_apart]), [1, 2, 3, 5])), false));
  }
  for (const n of d.notes || []) box.append(el("p", "recon-note", n));
  if (d.report_path) box.append(el("p", "recon-path", d.report_path));
  return box;
}
