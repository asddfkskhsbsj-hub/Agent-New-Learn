// Pages about the project: Projects, Artifacts, Library and Plugins. Read-only projections the server
// computes (rein.web.panels), plus the few actions that change the project list and its pack.
import { api, app, on, toast } from "./api.js";
import { insert } from "./chat.js";
import { $, ago, badge, basename, button, empty, fmtBytes, h, icon, plural } from "./dom.js";
import { md, codeBlock } from "./md.js";
import { reconView } from "./results.js";
import { currentView, openProject, registerView, showAgent } from "./shell.js";

function frame(label, actions, ...body) {
  return h("div", { class: "view-inner" },
    h("div", { class: "view-head" }, h("p", { class: "view-label" }, label), h("div", { class: "view-actions" }, actions || [])),
    ...body);
}

function mark(row) {
  for (const r of row.parentElement.querySelectorAll(".list-row.on")) r.classList.remove("on");
  row.classList.add("on");
}

function preview(target, item) {
  const body = h("div", { class: "preview-body" }, h("div", { class: "loading" }, "Loading…"));
  target.replaceChildren(
    h("div", { class: "preview-head" },
      h("p", { class: "preview-path", title: item.path }, item.path),
      button([icon("plus"), "Attach to chat"], () => { insert(/\s/.test(item.path) ? `@"${item.path}"` : `@${item.path}`); showAgent(); }, "btn outline small")),
    body);
  api("file", { path: item.path }).then((f) => {
    if (!f) return body.replaceChildren(empty("Could not open it."));
    if (f.display?.kind === "reconciliation") return body.replaceChildren(reconView(f.display));
    if (f.text == null) return body.replaceChildren(empty(f.reason || "Can't show this file."));
    if (/\.(md|markdown)$/i.test(f.path)) body.replaceChildren(h("div", { class: "prose compact" }, md(f.text)));
    else body.replaceChildren(codeBlock(f.text, f.path.split(".").pop()));
    if (f.truncated) body.append(empty("Showing the first 1 MB."));
  });
}

async function projects(view) {
  const data = await api("projects");
  if (currentView() !== "projects" || !data) return;
  const field = h("input", { class: "field", placeholder: "Add a folder: /path/to/project", spellcheck: "false", "aria-label": "Folder to add" });
  const add = () => field.value.trim() && openProject(field.value.trim());
  field.addEventListener("keydown", (e) => { if (e.key === "Enter") add(); });
  const cards = (data.items || []).map((p) =>
    h("article", { class: `card project-card${p.active ? " on" : ""}` },
      h("div", { class: "card-top" },
        h("span", { class: "project-ico" }, p.name.slice(0, 1).toUpperCase()),
        h("div", { class: "card-text" }, h("p", { class: "card-title" }, p.name), h("p", { class: "card-sub mono", title: p.path }, p.path)),
        p.busy ? h("span", { class: "dot busy", title: "A turn is running" }) : null),
      h("div", { class: "card-meta" },
        p.active ? badge("Current", "accent") : null,
        p.running_pack ? badge(`${p.running_pack} pack`) : badge("no pack", "muted"),
        !p.exists ? badge("folder missing", "danger") : null),
      h("div", { class: "card-actions" },
        p.active ? null : button("Open", () => openProject(p.path), "btn primary small", { disabled: !p.exists }),
        button("Rename", async () => {
          const name = prompt("Project name", p.name);
          if (name && name.trim() && (await api("project/rename", { path: p.path, name: name.trim() }))) projects(view);
        }, "btn ghost small"),
        p.active ? null : button("Remove", async () => { if (await api("project/remove", { path: p.path })) projects(view); }, "btn ghost small"))));
  view.replaceChildren(frame("Projects", [field, button("Add", add, "btn primary")],
    h("p", { class: "view-note" }, "A project is a folder on this machine. Its chats, memories, knowledge base and audit trail stay with it; removing it here forgets the folder, nothing else."),
    h("div", { class: "card-grid" }, cards)));
}

async function artifacts(view) {
  const data = await api("artifacts");
  if (currentView() !== "artifacts" || !data) return;
  const pane = h("div", { class: "split-preview" }, empty("Select an artifact to preview it."));
  const kinds = { report: ["Report", "accent"], reconciliation: ["Reconciliation", "ok"], workpaper: ["Workpaper", "accent"], output: ["Saved output", "muted"], file: ["File", ""] };
  const icons = { report: "alert", reconciliation: "ledger", workpaper: "sign", output: "box", file: "file" };
  const list = (data.items || []).map((a) =>
    h("button", { class: "list-row", type: "button", onclick: (e) => { mark(e.currentTarget); preview(pane, a); } },
      icon(icons[a.kind] || "file"),
      h("span", { class: "list-main" }, h("span", { class: "list-title" }, basename(a.path)), h("span", { class: "list-sub" }, a.path)),
      badge(...(kinds[a.kind] || [a.kind, ""])),
      h("span", { class: "list-meta" }, ago(a.modified))));
  view.replaceChildren(frame("Artifacts", [],
    h("p", { class: "view-note" }, "What rein produced in this project: postmortems, reconciliation reports and workpapers, saved long outputs, and the files the agent wrote or edited."),
    list.length ? h("div", { class: "split" }, h("div", { class: "split-list" }, list), pane) : empty("Nothing yet. Reports, saved outputs and files the agent writes will appear here.")));
}

async function library(view, path = "") {
  const data = await api("library", { path });
  if (currentView() !== "library" || !data) return;
  const pane = h("div", { class: "split-preview" }, empty("Select a file to preview it, or attach it to the chat."));
  const crumbs = [h("button", { class: "crumb", type: "button", onclick: () => library(view, "") }, basename(app.state.project))];
  let acc = "";
  for (const part of (data.path || "").split("/").filter(Boolean)) {
    acc = acc ? `${acc}/${part}` : part;
    const to = acc;
    crumbs.push(h("span", { class: "crumb-sep" }, "/"), h("button", { class: "crumb", type: "button", onclick: () => library(view, to) }, part));
  }
  const rows = data.entries.map((e) =>
    h("button", {
      class: `list-row${e.ignored ? " dim" : ""}`,
      type: "button",
      disabled: e.secret && !e.dir,
      title: e.secret ? "Looks like it holds secrets: not shown" : e.path,
      onclick: (ev) => (e.dir ? library(view, e.path) : (mark(ev.currentTarget), preview(pane, e))),
    },
    icon(e.dir ? "folder" : "file"),
    h("span", { class: "list-main" }, h("span", { class: "list-title" }, e.name)),
    e.secret ? badge("secret", "danger") : e.ignored ? badge("ignored", "muted") : null,
    h("span", { class: "list-meta" }, e.dir ? "" : fmtBytes(e.size)),
    h("span", { class: "list-meta wide" }, ago(e.modified))));
  view.replaceChildren(frame("Library", [],
    h("nav", { class: "crumbs", "aria-label": "Folder" }, crumbs),
    h("div", { class: "split" }, h("div", { class: "split-list" }, rows.length ? rows : empty("Empty folder.")), pane),
    data.more ? empty("Showing the first 500 entries.") : null));
}

async function setPack(view, name) {
  if (app.state?.busy) return toast("Wait for the running turn to finish first.");
  if (await api("project/pack", { pack: name })) {
    toast(name === "none" ? "No pack: new chats are general-purpose." : `New chats in this project use the ${name} pack.`);
    if (currentView() === "plugins") plugins(view);
  }
}

async function plugins(view) {
  const [settings, conn, ctx] = await Promise.all([api("settings"), api("connectors"), api("context")]);
  if (currentView() !== "plugins" || !settings) return;
  const active = settings.packs.active;
  const packCard = (p) =>
    h("article", { class: `card pack-card${p.name === active ? " on" : ""}` },
      h("div", { class: "card-top" },
        h("div", { class: "card-text" }, h("p", { class: "card-title" }, p.title), h("p", { class: "card-sub" }, p.description))),
      h("div", { class: "card-meta" },
        badge(p.origin === "builtin" ? "built in" : p.origin, "muted"),
        p.workspace ? badge("workspace", "accent") : null,
        ...p.tools.map((t) => badge(t)),
        p.runbooks.length ? badge(plural(p.runbooks.length, "runbook")) : null),
      // Each on its own line, so the action row stays one line and lines up across a row of cards.
      p.redact.length ? h("p", { class: "card-line" }, h("span", { class: "card-line-key" }, "Redacts"), p.redact.join(", ")) : null,
      p.prompts.length ? h("p", { class: "card-line card-hint" }, p.prompts.map((x) => `/${x.name}`).join("  ")) : null,
      h("div", { class: "card-actions" },
        p.name === active ? badge("Active in this project", "accent") : button("Use in this project", () => setPack(view, p.name), "btn primary small")));
  const none = h("article", { class: `card pack-card${!active ? " on" : ""}` },
    h("div", { class: "card-top" }, h("div", { class: "card-text" }, h("p", { class: "card-title" }, "No domain pack"), h("p", { class: "card-sub" }, "The general-purpose agent, with no domain instructions, extra tools or redaction."))),
    h("div", { class: "card-actions" }, !active ? badge("Active in this project", "accent") : button("Use no pack", () => setPack(view, "none"), "btn outline small")));
  const kv = (dot, key, val) => h("div", { class: "kv-row" }, dot != null ? h("span", { class: `dot ${dot}` }) : null, key != null ? h("span", { class: "kv-key" }, key) : null, h("span", { class: "kv-val" }, val));
  const servers = (conn?.mcp || []).map((m) => kv(m.state === "connected" ? "ok" : m.state === "failed" ? "bad" : "", m.name, m.state === "connected" ? `${m.tools} tools · ${m.transport}` : m.error || m.state));
  const commands = (ctx?.templates || []).map((t) => h("div", { class: "kv-row" }, h("span", { class: "kv-key mono" }, `/${t.name}`), h("span", { class: "kv-val" }, t.description), badge(t.origin, "muted")));
  view.replaceChildren(frame("Plugins", [],
    h("p", { class: "section-label" }, "Domain packs"),
    h("p", { class: "view-note" }, "A pack shapes new chats in this project: its instructions, tools, permission rules, redaction and commands, and for some a workspace of their own. Your own packs go in ~/.rein/packs."),
    h("div", { class: "card-grid" }, [...(settings.packs.available || []).map(packCard), none]),
    settings.packs.problems.length ? h("div", { class: "notice-box" }, settings.packs.problems.map((p) => h("p", null, `${p.name} (${p.origin}): ${p.error}`))) : null,
    h("p", { class: "section-label" }, "Connectors"),
    h("div", { class: "kv card" },
      servers.length ? servers : kv(null, null, conn?.trusted ? "No MCP servers. Add them to .mcp.json in the project, or to ~/.rein/config.toml." : "This project's own MCP servers run only once you trust it (Environment panel)."),
      (conn?.sql || []).map((n) => kv("ok", n, "SQL connection")),
      conn?.knowledge ? kv("ok", "Knowledge base", `${conn.knowledge.documents} documents, ${conn.knowledge.chunks} chunks`) : null),
    h("p", { class: "section-label" }, "Commands"),
    h("div", { class: "kv card" }, commands.length ? commands : kv(null, null, "No prompt templates. Add Markdown files to ~/.rein/commands or .rein/commands."))));
}

registerView("projects", projects);
registerView("artifacts", artifacts);
registerView("library", (view) => library(view, ""));
registerView("plugins", plugins);
// The Projects page shows which projects are busy: it follows the state.
on("state", () => { if (currentView() === "projects") projects($("view")); });
