// What every workspace is made of, so a new domain's workbench is its data and its rules, not new chrome.
//
//   bar(...)            the bar beside a workspace: the work object's title (or a picker), its state, the one
//                       next action, and the rest behind ⋯ (shell.js hands each workspace the bar's slot)
//   evidenceTable(...)  rows that open, by a click, onto their evidence; on a narrow container each row is a
//                       card with every field labelled (app.css: .ws-table), so nothing is dropped for width
//   facts(...)          the evidence itself: labelled facts, empty ones left out
//   pager(...)          Previous / Next over a long list
//   tabs(...)           the queue's views, with their counts
//
// Nothing here is shown only on hover. Workspaces keep their own state; this module keeps none.
import { badge, button, h, icon, openMenu } from "../dom.js";

export const when = (at) => {
  if (at == null || at === "") return "";
  const d = typeof at === "number" ? new Date(at * 1000) : new Date(at);
  return d.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
};

// The bar's contents: `title` (a node: text or a picker), `state` ([label, tone]), `primary` (a button or
// null), `menu` (items for dom.openMenu; empty: no ⋯).
export function bar(slot, { title, state, primary, menu = [] }) {
  if (!slot) return;
  const more = menu.length ? h("button", {
    class: "icon-btn", type: "button", "aria-label": "More actions", "aria-haspopup": "menu", "aria-expanded": "false", title: "More actions",
    onclick: (e) => openMenu(e.currentTarget, menu),
  }, icon("more", "dots")) : null;
  slot.replaceChildren(title, state ? badge(...state) : null, h("span", { class: "grow" }), primary || null, more);
}

export const barTitle = (text) => h("span", { class: "bar-title" }, text);

export function tabs(current, counts, labels, pick) {
  return h("div", { class: `seg n${Object.keys(labels).length} ws-filter`, role: "radiogroup", "aria-label": "Show" },
    Object.entries(labels).map(([k, label]) => h("button", {
      type: "button", role: "radio", "aria-checked": String(current === k), onclick: () => pick(k),
    }, counts[k] != null ? `${label} ${counts[k]}` : label)));
}

export function pager(offset, shown, total, size, go) {
  if (total <= size) return null;
  return h("div", { class: "recon-pager" },
    h("span", { class: "recon-note" }, `${offset + 1}–${offset + shown} of ${total}`),
    button("Previous", () => go(Math.max(0, offset - size)), "btn ghost small", { disabled: offset === 0 }),
    button("Next", () => go(offset + size), "btn ghost small", { disabled: offset + shown >= total }));
}

export function facts(pairs) {
  return h("dl", { class: "ws-facts" }, pairs.filter(([, v]) => v != null && v !== "").map(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
}

// head: [[label, class?], ...]; cells(row): [[label, value, class?], ...] in the same order (the label names
// the field on a card); idOf(row): a stable id, kept in `opened` while its evidence is shown; evidence(row):
// the node shown below it (built on first open); pick: { cell(row), head } for a column of checkboxes (head:
// the page's "all" box or null; on cards it stays, as a line of its own above them).
export function evidenceTable({ head, rows, idOf, cells, evidence, opened, pick = null }) {
  const cols = head.length + 1 + (pick ? 1 : 0);
  const tbody = h("tbody");
  for (const r of rows) {
    const id = idOf(r);
    const shown = opened.has(id);
    const toggle = h("button", { class: "icon-btn tiny ws-expand", type: "button", "aria-expanded": String(shown), "aria-label": shown ? "Hide the evidence" : "Show the evidence" }, icon("chev"));
    const tr = h("tr", { class: shown ? "on" : null },
      pick ? h("td", { class: "ws-pick" }, pick.cell(r)) : null,
      cells(r).map(([label, value, cls]) => h("td", { class: cls || null, "data-label": label }, value)),
      h("td", { class: "ws-more" }, toggle));
    const ev = h("tr", { class: "ws-evidence", hidden: !shown }, h("td", { colspan: cols }, shown ? evidence(r) : null));
    toggle.addEventListener("click", () => {
      const now = !opened.has(id);
      now ? opened.add(id) : opened.delete(id);
      toggle.setAttribute("aria-expanded", String(now));
      toggle.setAttribute("aria-label", now ? "Hide the evidence" : "Show the evidence");
      tr.classList.toggle("on", now);
      ev.hidden = !now;
      if (now && !ev.firstChild.childElementCount) ev.firstChild.append(evidence(r));
    });
    tbody.append(tr, ev);
  }
  return h("div", { class: "table ws-table" },
    h("table", null,
      h("thead", null, h("tr", null, pick ? h("th", { class: "ws-pick" }, pick.head ? h("label", { class: "ws-all" }, pick.head, h("span", { class: "ws-all-text" }, "All on this page")) : null) : null,
        head.map(([x, cls]) => h("th", { class: cls || null }, x)),
        h("th", { class: "ws-more" }, h("span", { class: "sr" }, "Evidence")))),
      tbody));
}
