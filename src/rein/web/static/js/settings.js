// Settings: appearance (this browser only), personal instructions, models and keys, permissions,
// usage and long-term memory. Writes go through the same code as the terminal (rein.web.panels).
import { api, toast } from "./api.js";
import { $, badge, button, empty, fmtMoney, fmtNum, fmtTokens, h, icon, openMenu } from "./dom.js";

// ---------------------------------------------------------------------------- appearance

const PREFS = { theme: "system", font: "serif", width: "standard" };
function prefs() {
  try { return { ...PREFS, ...JSON.parse(localStorage.getItem("rein-appearance") || "{}") }; } catch { return { ...PREFS }; }
}
function applyPrefs(p = prefs()) {
  const root = document.documentElement;
  if (p.theme === "system") root.removeAttribute("data-theme");
  else root.dataset.theme = p.theme;
  root.dataset.font = p.font;
  root.dataset.width = p.width;
}
function setPref(key, value) {
  const p = { ...prefs(), [key]: value };
  localStorage.setItem("rein-appearance", JSON.stringify(p));
  applyPrefs(p);
}
applyPrefs();

// ---------------------------------------------------------------------------- the dialog

const dialog = $("settings");
const SECTIONS = [
  ["general", "General", "gear"],
  ["instructions", "Instructions", "edit"],
  ["models", "Models & keys", "spark"],
  ["permissions", "Permissions", "shield"],
  ["usage", "Usage", "pulse"],
  ["memory", "Memory", "memory"],
];
let section = "general";

function seg(options, value, onpick) {
  return h("div", { class: `seg n${options.length}`, role: "radiogroup" }, options.map(([v, label]) =>
    h("button", { type: "button", role: "radio", "aria-checked": String(v === value), onclick: () => onpick(v) }, label)));
}
const setting = (label, hint, control) => h("div", { class: "set-row" },
  h("div", { class: "set-text" }, h("p", { class: "set-label" }, label), hint ? h("p", { class: "set-hint" }, hint) : null),
  h("div", { class: "set-control" }, control));
const kvNote = (text) => h("div", { class: "kv-row" }, h("span", { class: "kv-val" }, text));

export function openSettings(which) {
  if (which) section = which;
  if (!dialog.open) dialog.showModal();
  renderSettings();
}
// The sidebar's foot: the settings people go to most, one click from anywhere (Ctrl+, opens them all).
$("settings-btn").addEventListener("click", (e) => openMenu(e.currentTarget, [
  { label: "Settings", icon: "gear", hint: "Ctrl+,", onclick: () => openSettings("general") },
  "sep",
  { label: "Usage", icon: "pulse", onclick: () => openSettings("usage") },
  { label: "Permissions", icon: "shield", onclick: () => openSettings("permissions") },
  { label: "Memory", icon: "memory", onclick: () => openSettings("memory") },
  { label: "Instructions", icon: "edit", onclick: () => openSettings("instructions") },
], "above"));
$("settings-close").addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (e) => { if (e.target === dialog) dialog.close(); });
document.addEventListener("keydown", (e) => {
  if (e.key === "," && (e.ctrlKey || e.metaKey)) { e.preventDefault(); openSettings(); }
});

async function renderSettings() {
  $("settings-nav").replaceChildren(...SECTIONS.map(([k, label, ic]) =>
    h("button", { class: `side-item${k === section ? " current" : ""}`, type: "button", "aria-current": k === section ? "page" : null, onclick: () => { section = k; renderSettings(); } }, icon(ic), h("span", null, label))));
  const out = $("settings-body");
  out.replaceChildren(h("div", { class: "loading" }, "Loading…"));
  const want = section;
  const node = await SETTINGS[section]();
  if (want === section && node) out.replaceChildren(node);
}

const SETTINGS = {
  async general() {
    const p = prefs();
    const pick = (key) => (v) => { setPref(key, v); renderSettings(); };
    return h("div", { class: "set-list" },
      setting("Theme", "Follows the system unless you pick one.", seg([["system", "System"], ["light", "Light"], ["dark", "Dark"]], p.theme, pick("theme"))),
      setting("Reply font", "How rein's answers are set.", seg([["serif", "Serif"], ["sans", "Sans"]], p.font, pick("font"))),
      setting("Chat width", null, seg([["standard", "Standard"], ["wide", "Wide"]], p.width, pick("width"))),
      h("p", { class: "set-foot" }, "Appearance is saved in this browser only."));
  },

  async instructions() {
    const s = await api("settings");
    if (!s) return null;
    const box = h("textarea", { class: "field area", rows: 12, maxlength: 24000, placeholder: "How rein should work for you in every project: tone, language, conventions you always want…", "aria-label": "Personal instructions" });
    box.value = s.instructions.personal;
    const count = h("span", { class: "muted small" }, `${box.value.length.toLocaleString()} / 24,000`);
    box.addEventListener("input", () => (count.textContent = `${box.value.length.toLocaleString()} / 24,000`));
    return h("div", { class: "set-list" },
      h("p", { class: "set-label" }, "Personal instructions"),
      h("p", { class: "set-hint" }, `Saved to ${s.instructions.personal_path}. Every new chat in every project reads them; chats already open keep the instructions they started with.`),
      box,
      h("div", { class: "set-actions" }, count, button("Save", async () => { if (await api("instructions/save", { text: box.value })) toast("Saved: new chats will use these instructions."); }, "btn primary")),
      h("p", { class: "set-label" }, "This project"),
      h("p", { class: "set-hint" }, s.instructions.project_files.length ? `Read from ${s.instructions.project_files.join(", ")} in the project folder. Edit them like any project file.` : "No AGENTS.md, REIN.md or CLAUDE.md in this project. Ask rein to /init one."));
  },

  async models() {
    const s = await api("settings");
    if (!s) return null;
    return h("div", { class: "set-list" },
      setting("Model in this chat", "Change it from the composer; new chats start with the default.", h("span", { class: "mono" }, s.models.current)),
      setting("Default model", "model.name in ~/.rein/config.toml, or rein -m.", h("span", { class: "mono" }, s.models.default)),
      h("p", { class: "set-label" }, "API keys"),
      h("p", { class: "set-hint" }, "Keys stay on this machine and go only to their provider. Store one with `rein keys set <provider>` in a terminal; values are never shown in full."),
      h("div", { class: "kv card" }, s.models.keys.map((k) =>
        h("div", { class: "kv-row" },
          h("span", { class: `dot ${!k.needs_key || k.value ? "ok" : ""}` }),
          h("span", { class: "kv-key" }, k.label),
          h("span", { class: "kv-val mono" }, !k.needs_key ? "no key needed" : k.value ? `${k.env} = ${k.value}` : `${k.env} not set`),
          k.source ? badge(k.source.replace(/^.*[\\/]/, ""), "muted") : null))));
  },

  async permissions() {
    const s = await api("settings");
    if (!s) return null;
    const p = s.permissions;
    const modes = [["default", "Ask before edits"], ["accept-edits", "Accept edits"], ["plan", "Plan only"]];
    const rules = (list, render) => h("div", { class: "kv card" }, list.length ? list.map(render) : kvNote("None."));
    return h("div", { class: "set-list" },
      setting("Mode for this chat", "Bypass (nothing asked) is available only by typing /mode bypass.", seg(modes, p.mode, async (v) => { if (await api("mode", { mode: v })) renderSettings(); })),
      setting("Protect secrets", "Reading .env files, keys and credentials always asks.", h("span", null, p.protect_secrets ? "On" : "Off")),
      h("p", { class: "set-label" }, "Allowed without asking"),
      h("p", { class: "set-hint" }, p.persist ? "Rules you granted with “Always allow” are saved for this project and can be removed here; the others come from configuration files and packs." : "This project isn't trusted, so grants last for this session only."),
      rules(p.allow, (r) => h("div", { class: "kv-row" }, h("span", { class: "kv-key mono grow" }, r.rule),
        r.granted ? button("Remove", async () => { if (await api("permissions/revoke", { rule: r.rule })) renderSettings(); }, "btn ghost small") : badge("config", "muted"))),
      h("p", { class: "set-label" }, "Never allowed"),
      rules(p.deny, (r) => h("div", { class: "kv-row" }, h("span", { class: "kv-key mono grow" }, r.rule))));
  },

  async usage() {
    const days = Number(localStorage.getItem("rein-usage-days") || 30);
    const u = await api("usage", { days });
    if (!u) return null;
    const t = u.total;
    // One slot per day of the period, so the bars sit on a real time axis. Plot spend when the period has
    // any, tokens otherwise (local models and the scripted model cost nothing).
    const byDay = new Map(u.by_day.map((d) => [d.day, d]));
    const metric = t.cost > 0 ? "cost" : "tokens";
    const value = (d) => (!d ? 0 : metric === "cost" ? d.cost : (d.input || 0) + (d.output || 0));
    const slots = [];
    for (let i = days - 1; i >= 0; i--) {
      const dt = new Date(Date.now() - i * 86400000);
      const key = `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")}`;
      slots.push([key, byDay.get(key)]);
    }
    const max = Math.max(1e-9, ...slots.map(([, d]) => value(d)));
    const tiles = [["Spend", fmtMoney(t.cost)], ["Model calls", fmtNum(t.calls)], ["Input tokens", fmtTokens(t.input || 0)], ["Output tokens", fmtTokens(t.output || 0)], ["Cache reads", fmtTokens(t.cache_read || 0)]];
    const label = metric === "cost" ? "Spend per day" : "Tokens per day";
    return h("div", { class: "set-list" },
      setting("Period", "This project's chats, their sub-agents included.", seg([[7, "7 days"], [30, "30 days"], [90, "90 days"]], days, (v) => { localStorage.setItem("rein-usage-days", v); renderSettings(); })),
      h("div", { class: "tiles" }, tiles.map(([k, v]) => h("div", { class: "tile" }, h("p", { class: "tile-val" }, v), h("p", { class: "tile-key" }, k)))),
      u.by_day.length ? h("div", { class: "spark-wrap" },
        h("p", { class: "spark-label" }, label),
        h("div", { class: "spark", role: "img", "aria-label": label }, slots.map(([day, d]) =>
          h("span", { class: `spark-bar${d ? "" : " zero"}`, style: `height:${d ? Math.max(4, (value(d) / max) * 100).toFixed(0) : 0}%`, title: d ? `${day}: ${fmtMoney(d.cost)} · ${fmtNum(d.calls)} calls · ${fmtTokens((d.input || 0) + (d.output || 0))} tokens` : `${day}: nothing` }))),
        h("div", { class: "spark-axis" }, h("span", null, slots[0][0]), h("span", null, "today"))) : empty("No model calls in this period."),
      u.by_model.length ? h("table", { class: "grid-table" },
        h("thead", null, h("tr", null, h("th", null, "Model"), h("th", null, "Calls"), h("th", null, "Tokens in / out"), h("th", null, "Spend"))),
        h("tbody", null, u.by_model.map((m) => h("tr", null, h("td", { class: "mono" }, m.model), h("td", null, fmtNum(m.calls)), h("td", null, `${fmtTokens(m.input)} / ${fmtTokens(m.output)}`), h("td", null, fmtMoney(m.cost)))))) : null,
      u.by_chat.length ? h("p", { class: "set-label" }, "Costliest chats") : null,
      u.by_chat.length ? h("div", { class: "kv card" }, u.by_chat.slice(0, 8).map((c) => h("div", { class: "kv-row" }, h("span", { class: "kv-key grow" }, c.title || "(untitled)"), h("span", { class: "kv-val" }, `${fmtNum(c.calls)} calls`), h("span", { class: "kv-val strong" }, fmtMoney(c.cost))))) : null,
      h("p", { class: "set-foot" }, "Costs are computed locally from each response's token usage and the model catalog's prices."));
  },

  async memory() {
    const q = h("input", { class: "field", placeholder: "Search memories", "aria-label": "Search memories" });
    const list = h("div", { class: "kv card" });
    const load = async () => {
      const m = await api("memory/list", { query: q.value });
      if (!m) return;
      if (!m.enabled) return list.replaceChildren(kvNote("Long-term memory is off (memory.enabled in the config)."));
      list.replaceChildren(...(m.items.length ? m.items.map((it) =>
        h("div", { class: "kv-row" },
          badge(it.scope === "user" ? "you" : "project", it.scope === "user" ? "accent" : "muted"),
          h("span", { class: "kv-val grow" }, it.content),
          button([icon("trash")], async () => { if (await api("memory/delete", { id: it.id })) load(); }, "icon-btn", { "aria-label": "Forget this memory", title: "Forget" }))) : [kvNote(q.value ? "No match." : "Nothing remembered yet.")]));
    };
    let t = 0;
    q.addEventListener("input", () => { clearTimeout(t); t = setTimeout(load, 250); });
    const add = h("input", { class: "field", placeholder: "Something rein should remember", maxlength: 2000, "aria-label": "New memory" });
    let scope = "project";
    const scopeSeg = h("div", null);
    const drawScope = () => scopeSeg.replaceChildren(seg([["project", "This project"], ["user", "Everywhere"]], scope, (v) => { scope = v; drawScope(); }));
    drawScope();
    const save = async () => { if (add.value.trim() && (await api("memory/add", { text: add.value.trim(), scope }))) { add.value = ""; load(); } };
    add.addEventListener("keydown", (e) => { if (e.key === "Enter") save(); });
    load();
    return h("div", { class: "set-list" },
      h("p", { class: "set-hint" }, "rein remembers durable facts and preferences from your chats and recalls them when relevant. Project memories stay with this project; “everywhere” ones apply in all."),
      h("div", { class: "set-actions" }, add, scopeSeg, button("Remember", save, "btn primary")),
      q, list);
  },
};
