// The page's building blocks. Everything is built from elements and text nodes, never from HTML strings:
// the server's CSP allows scripts and styles from this origin only, so even inline styles go through
// the CSSOM (`style` below).

export const $ = (id) => document.getElementById(id);

// h("div", { class: "x", onclick: fn, style: "width:3px" }, child, [children], "text")
export function h(tag, props, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k === "style") n.style.cssText = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of kids.flat(3)) {
    if (c == null || c === false) continue;
    n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return n;
}

// The short form most of the chat uses: a tag, a class, a text.
export const el = (tag, cls, text) => h(tag, { class: cls || null, text: text ?? null });

const SVG = "http://www.w3.org/2000/svg";
const ICONS = {
  chev: "M8 6l4 4-4 4",
  check: "M5 10.5l3 3 7-7",
  x: "M6.5 6.5l7 7m0-7l-7 7",
  terminal: "M4.5 6.5l3.5 3.5-3.5 3.5M10 14h5.5",
  file: "M6 3.5h5l4 4v9H6zM11 3.5v4h4",
  edit: "M4.5 15.5l1-3.8 7.7-7.7 2.8 2.8-7.7 7.7zM11.8 5.4l2.8 2.8",
  search: "M8.8 4a4.8 4.8 0 1 0 0 9.6 4.8 4.8 0 0 0 0-9.6zM15.8 15.8l-3.6-3.6",
  db: "M4.5 5.5c0-1.4 2.5-2.5 5.5-2.5s5.5 1.1 5.5 2.5v9c0 1.4-2.5 2.5-5.5 2.5s-5.5-1.1-5.5-2.5zM4.5 5.5C4.5 6.9 7 8 10 8s5.5-1.1 5.5-2.5M4.5 10c0 1.4 2.5 2.5 5.5 2.5s5.5-1.1 5.5-2.5",
  book: "M5.5 4h8.5v12.5H6.5a1 1 0 0 1-1-1zM5.5 13.5h8.5",
  agent: "M10 3.5v2M6 8.5h8a1.5 1.5 0 0 1 1.5 1.5v4a1.5 1.5 0 0 1-1.5 1.5H6A1.5 1.5 0 0 1 4.5 14v-4A1.5 1.5 0 0 1 6 8.5zM8 12h.01M12 12h.01M6.5 5.5h7",
  list: "M8.5 6h7M8.5 10h7M8.5 14h7M4.5 6h.01M4.5 10h.01M4.5 14h.01",
  globe: "M10 3a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM3 10h14M10 3c2.3 2.4 2.3 11.6 0 14M10 3c-2.3 2.4-2.3 11.6 0 14",
  plug: "M7.5 3.5v3.5M12.5 3.5V7M5.5 7h9v2.5a4.5 4.5 0 0 1-9 0zM10 14v2.5",
  plan: "M3.5 5.5l4-2 5 2 4-2v11l-4 2-5-2-4 2zM7.5 3.5v11M12.5 5.5v11",
  shield: "M10 3l6 2.4v4.3c0 3.4-2.5 5.9-6 7.3-3.5-1.4-6-3.9-6-7.3V5.4z",
  warn: "M10 3.5l7 12.5H3zM10 8.5v3.5M10 14.3v.01",
  spark: "M10 3.5v3M10 13.5v3M3.5 10h3M13.5 10h3M5.4 5.4l2 2M12.6 12.6l2 2M14.6 5.4l-2 2M7.4 12.6l-2 2",
  memory: "M7 4.5h6M5.5 7.5h9a1 1 0 0 1 1 1V15a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1V8.5a1 1 0 0 1 1-1z",
  pulse: "M3 10.5h3l2-5 3.5 9 2-4h3.5",
  alert: "M10 3.5l7 12.5H3zM10 8.5v3.5M10 14.3v.01",
  open: "M8 4.5H5.5A1.5 1.5 0 0 0 4 6v8.5A1.5 1.5 0 0 0 5.5 16H14a1.5 1.5 0 0 0 1.5-1.5V12M11 4h5v5M16 4l-7 7",
  folder: "M3.5 6.5A1.5 1.5 0 0 1 5 5h3l1.5 1.5H15a1.5 1.5 0 0 1 1.5 1.5v6.5A1.5 1.5 0 0 1 15 16H5a1.5 1.5 0 0 1-1.5-1.5z",
  trash: "M5 6.5h10M8 6.5V5a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1v1.5M6.5 6.5l.6 9a1 1 0 0 0 1 .9h3.8a1 1 0 0 0 1-.9l.6-9",
  plus: "M10 4.5v11M4.5 10h11",
  box: "M10 3.5 16 7v6l-6 3.5L4 13V7zM4 7l6 3.5L16 7M10 10.5v6",
  gear: "M10 7.2a2.8 2.8 0 1 0 0 5.6 2.8 2.8 0 0 0 0-5.6z",
  up: "M10 15.5v-11m-4.5 4.5L10 4.5l4.5 4.5",
  back: "M12 5l-5 5 5 5",
  ledger: "M4.5 4.5h11v11h-11zM4.5 8.5h11M8.5 8.5v7",
  chat: "M4 5.5A1.5 1.5 0 0 1 5.5 4h9A1.5 1.5 0 0 1 16 5.5v6a1.5 1.5 0 0 1-1.5 1.5H9l-3.5 3v-3h0A1.5 1.5 0 0 1 4 11.5z",
  sign: "M4 14.5c2-1 3-4 4.5-4s.5 3 2 3 2-2.5 3.5-2.5M4 16.5h12",
  download: "M10 4.5v8m-3.5-3.5L10 12.5l3.5-3.5M4.5 15.5h11",
  more: "M5 10h.01M10 10h.01M15 10h.01",
};

export function icon(name, cls) {
  const s = document.createElementNS(SVG, "svg");
  s.setAttribute("viewBox", "0 0 20 20");
  s.setAttribute("aria-hidden", "true");
  if (cls) s.setAttribute("class", cls);
  const p = document.createElementNS(SVG, "path");
  p.setAttribute("d", ICONS[name] || ICONS.spark);
  s.append(p);
  return s;
}

export const badge = (text, tone = "") => h("span", { class: `badge${tone ? ` ${tone}` : ""}` }, text);
export const button = (label, onclick, cls = "btn outline", extra = {}) =>
  h("button", { class: cls, type: "button", onclick, ...extra }, label);
export const empty = (text) => h("p", { class: "empty-note" }, text);

// A <details> fold: chevron, icon, a summary line, and a body.
export function fold(cls, summaryText, iconName, bodyNode, open) {
  return h("details", { class: `fold ${cls}`, open: !!open },
    h("summary", null, icon("chev", "chev"), icon(iconName, "state"), h("span", null, summaryText)),
    h("div", { class: "fold-body" }, bodyNode));
}

// A unified diff, one line per span, coloured by its first character.
export function diffView(diff) {
  const box = h("div", { class: "out diff" });
  for (const ln of diff.split("\n")) {
    if (ln.startsWith("---") || ln.startsWith("+++")) continue;
    box.append(h("span", { class: ln.startsWith("+") ? "a" : ln.startsWith("-") ? "d" : ln.startsWith("@@") ? "h" : "" }, ln || " "));
  }
  return box;
}

// A table: `numeric` lists the columns that are right-aligned. A cell is text, a node, or null ("–").
export function gridTable(head, rows, numeric = [], cls = "table") {
  return h("div", { class: cls },
    h("table", null,
      h("thead", null, h("tr", null, head.map((x, i) => h("th", { class: numeric.includes(i) ? "num" : null }, x)))),
      h("tbody", null, rows.map((r) => h("tr", null, r.map((c, i) =>
        h("td", { class: numeric.includes(i) ? "num" : null }, c instanceof Node ? c : c == null ? "–" : String(c))))))));
}

// ---------------------------------------------------------------------------- formatting

export const fmtSecs = (s) => (s >= 60 ? `${Math.floor(s / 60)}m ${Math.floor(s % 60)}s` : `${Math.max(0, Math.round(s))}s`);
export const fmtTokens = (n) => (n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}k` : String(n));
export const fmtBytes = (n) => (n == null ? "" : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);
export const fmtMoney = (x) => `$${(x || 0).toFixed((x || 0) < 1 ? 3 : 2)}`;
export const fmtNum = (n) => (n || 0).toLocaleString();
export const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
export const basename = (p) => p.split(/[\\/]/).filter(Boolean).pop() || p;
export const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });

export function ago(ts) {
  if (!ts) return "";
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  if (s < 86400 * 7) return `${Math.floor(s / 86400)} d ago`;
  return new Date(ts * 1000).toLocaleDateString();
}

// ---------------------------------------------------------------------------- menus

// A menu of actions at `anchor`: items are { label, icon, hint, onclick, disabled } or "sep". It closes on a
// pick, a click outside or Esc (focus goes back to the anchor), and the anchor's aria-expanded follows it.
// `place`: "below" (default) or "above" the anchor; it is kept inside the window either way.
let openOne = null;
export function openMenu(anchor, items, place = "below") {
  openOne?.close();
  const box = h("div", { class: "menu", role: "menu" }, items.map((it) => it === "sep"
    ? h("div", { class: "menu-sep", role: "separator" })
    : h("button", {
      class: "menu-item", type: "button", role: "menuitem", disabled: it.disabled,
      onclick: () => { close(); it.onclick(); },
    }, it.icon ? icon(it.icon) : null, h("span", { class: "menu-label" }, it.label), it.hint ? h("kbd", { class: "menu-hint" }, it.hint) : null)));
  document.body.append(box);
  const r = anchor.getBoundingClientRect();
  const left = Math.max(8, Math.min(r.left, innerWidth - box.offsetWidth - 8));
  const top = place === "above" ? r.top - box.offsetHeight - 4 : r.bottom + 4;
  box.style.left = `${left}px`;
  box.style.top = `${Math.max(8, Math.min(top, innerHeight - box.offsetHeight - 8))}px`;
  anchor.setAttribute("aria-expanded", "true");
  const outside = (e) => { if (!box.contains(e.target) && !anchor.contains(e.target)) close(); };
  const esc = (e) => { if (e.key === "Escape") { e.stopPropagation(); close(); anchor.focus(); } };
  function close() {
    box.remove();
    anchor.setAttribute("aria-expanded", "false");
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("keydown", esc, true);
    if (openOne?.box === box) openOne = null;
  }
  document.addEventListener("pointerdown", outside, true);
  document.addEventListener("keydown", esc, true);
  box.querySelector(".menu-item:not(:disabled)")?.focus();
  openOne = { box, close };
  return close;
}
