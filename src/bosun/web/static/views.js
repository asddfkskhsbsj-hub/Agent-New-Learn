"use strict";
// bosun web: the project switcher, the views (Projects, Artifacts, Library, Plugins), the activity
// panel and Settings. Like app.js, it builds the page from text: nothing here is parsed as HTML.
{
  const R = window.bosunApp;
  if (!R) throw new Error("app.js must load first");
  const { api, icon, toast, md } = R;
  const $ = (id) => document.getElementById(id);

  function h(tag, props, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k === "style") n.style.cssText = v; // CSSOM: the CSP blocks style attributes, not this
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? "" : String(v));
    }
    for (const c of kids.flat(3)) {
      if (c == null || c === false) continue;
      n.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return n;
  }
  const button = (label, onclick, cls = "btn outline", extra = {}) => h("button", { class: cls, type: "button", onclick, ...extra }, label);
  const badge = (text, tone = "") => h("span", { class: `badge ${tone}` }, text);
  const empty = (text) => h("p", { class: "empty-note" }, text);
  const fmtBytes = (n) => (n == null ? "" : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);
  const fmtMoney = (x) => `$${(x || 0).toFixed((x || 0) < 1 ? 3 : 2)}`;
  const fmtNum = (n) => (n || 0).toLocaleString();
  function ago(ts) {
    if (!ts) return "";
    const s = Date.now() / 1000 - ts;
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)} min ago`;
    if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
    if (s < 86400 * 7) return `${Math.floor(s / 86400)} d ago`;
    return new Date(ts * 1000).toLocaleDateString();
  }
  const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
  const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
  const basename = (p) => p.split(/[\\/]/).filter(Boolean).pop() || p;

  // ------------------------------------------------------------------ appearance (this browser only)

  const PREFS = { theme: "system", font: "sans", width: "standard" };
  // Only what you chose is stored. Before v2 every save wrote the then-default font (serif) as well, so
  // a stored font from then is no choice: it is dropped once.
  function stored() {
    try {
      const s = JSON.parse(localStorage.getItem("bosun-appearance") || "{}");
      if (s.v !== 2) delete s.font;
      return s;
    } catch { return {}; }
  }
  function prefs() {
    return { ...PREFS, ...stored() };
  }
  function applyPrefs(p = prefs()) {
    const root = document.documentElement;
    if (p.theme === "system") root.removeAttribute("data-theme");
    else root.dataset.theme = p.theme;
    root.dataset.font = p.font;
    root.dataset.width = p.width;
  }
  function setPref(key, value) {
    localStorage.setItem("bosun-appearance", JSON.stringify({ ...stored(), [key]: value, v: 2 }));
    applyPrefs(prefs());
  }
  applyPrefs();

  // ------------------------------------------------------------------ project switcher

  let projectsCache = [];
  function renderProjectButton(st) {
    const name = basename(st.project);
    const active = (st.projects || []).find((p) => p.active);
    $("project-name").textContent = active ? active.name : name;
    $("project-pack").textContent = st.pack ? st.pack.title : "No domain pack";
    $("project-ico").textContent = (active ? active.name : name).slice(0, 1).toUpperCase();
    $("project-btn").title = st.project;
    projectsCache = st.projects || [];
  }

  const menu = $("project-menu");
  function closeMenu() {
    menu.hidden = true;
    $("project-btn").setAttribute("aria-expanded", "false");
  }
  function openMenu() {
    const r = $("project-btn").getBoundingClientRect();
    menu.style.left = `${r.left}px`;
    menu.style.top = `${r.bottom + 6}px`;
    menu.style.width = `${Math.max(r.width, 260)}px`;
    const items = projectsCache.map((p) =>
      h(
        "button",
        {
          class: `menu-item${p.active ? " on" : ""}`,
          type: "button",
          role: "menuitem",
          title: p.path,
          disabled: !p.exists && !p.active,
          onclick: async () => {
            closeMenu();
            if (!p.active && (await api("project/open", { path: p.path }))) { R.showChat(); R.closeDrawer(); }
          },
        },
        h("span", { class: "project-ico small" }, p.name.slice(0, 1).toUpperCase()),
        h("span", { class: "menu-text" }, h("span", null, p.name), h("span", { class: "menu-sub" }, p.exists ? p.path : "folder not found")),
        p.busy ? h("span", { class: "dot busy", title: "A turn is running" }) : null,
        p.active ? icon("check", "menu-check") : null,
      ),
    );
    const field = h("input", { class: "menu-input", placeholder: "/path/to/folder", spellcheck: "false", "aria-label": "Folder to add" });
    const add = async () => {
      const path = field.value.trim();
      if (!path) return field.focus();
      if (await api("project/open", { path })) { closeMenu(); R.showChat(); }
    };
    field.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); add(); } });
    menu.replaceChildren(
      ...items,
      h("div", { class: "menu-sep" }),
      h("div", { class: "menu-add" }, field, button("Add", add, "btn primary small")),
      h("button", { class: "menu-item quiet", type: "button", role: "menuitem", onclick: () => { closeMenu(); showView("projects"); } }, icon("folder"), h("span", null, "Manage projects")),
    );
    menu.hidden = false;
    $("project-btn").setAttribute("aria-expanded", "true");
  }
  $("project-btn").addEventListener("click", () => (menu.hidden ? openMenu() : closeMenu()));
  document.addEventListener("pointerdown", (e) => {
    if (!menu.hidden && !menu.contains(e.target) && !$("project-btn").contains(e.target)) closeMenu();
  });

  // ------------------------------------------------------------------ views

  const view = $("view"), chat = $("chat");
  let current = null;
  function markNav(name) {
    for (const b of document.querySelectorAll(".side-nav [data-view]")) b.classList.toggle("current", b.dataset.view === name);
  }
  function showChat() {
    current = null;
    delete document.body.dataset.view;
    view.hidden = true;
    chat.hidden = false;
    markNav(null);
  }
  async function showView(name) {
    current = name;
    document.body.dataset.view = name;
    chat.hidden = true;
    view.hidden = false;
    markNav(name);
    R.closeDrawer();
    view.replaceChildren(h("div", { class: "view-inner" }, h("div", { class: "loading" }, "Loading…")));
    await VIEWS[name]();
  }
  for (const b of document.querySelectorAll(".side-nav [data-view]")) b.addEventListener("click", () => showView(b.dataset.view));
  $("new-chat").addEventListener("click", showChat);
  $("sessions").addEventListener("click", showChat);
  R.on("show-chat", showChat);

  function frame(label, actions, ...body) {
    return h("div", { class: "view-inner" }, h("div", { class: "view-head" }, h("p", { class: "view-label" }, label), h("div", { class: "view-actions" }, actions || [])), ...body);
  }

  function preview(target, item) {
    const body = h("div", { class: "preview-body" }, h("div", { class: "loading" }, "Loading…"));
    target.replaceChildren(
      h("div", { class: "preview-head" },
        h("p", { class: "preview-path", title: item.path }, item.path),
        button([icon("plus"), "Attach to chat"], () => { R.insert(/\s/.test(item.path) ? `@"${item.path}"` : `@${item.path}`); showChat(); }, "btn outline small")),
      body,
    );
    api("file", { path: item.path }).then((f) => {
      if (!f) return body.replaceChildren(empty("Could not open it."));
      if (f.display?.kind === "reconciliation") return body.replaceChildren(R.reconView(f.display));
      if (f.text == null) return body.replaceChildren(empty(f.reason || "Can't show this file."));
      if (/\.(md|markdown)$/i.test(f.path)) {
        const p = h("div", { class: "prose compact" });
        p.append(md(f.text));
        body.replaceChildren(p);
      } else {
        body.replaceChildren(R.codeBlock(f.text, f.path.split(".").pop()));
      }
      if (f.truncated) body.append(empty("Showing the first 1 MB."));
    });
  }

  const VIEWS = {
    async projects() {
      const data = await api("projects");
      if (current !== "projects") return;
      const field = h("input", { class: "field", placeholder: "Add a folder: /path/to/project", spellcheck: "false", "aria-label": "Folder to add" });
      const add = async () => { if (field.value.trim() && (await api("project/open", { path: field.value.trim() }))) showChat(); };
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
            p.active ? null : button("Open", async () => { if (await api("project/open", { path: p.path })) showChat(); }, "btn primary small", { disabled: !p.exists }),
            button("Rename", async () => {
              const name = prompt("Project name", p.name);
              if (name && name.trim() && (await api("project/rename", { path: p.path, name: name.trim() }))) VIEWS.projects();
            }, "btn ghost small"),
            p.active ? null : button("Remove", async () => { if (await api("project/remove", { path: p.path })) VIEWS.projects(); }, "btn ghost small")),
        ));
      view.replaceChildren(frame("Projects", [field, button("Add", add, "btn primary")],
        h("p", { class: "view-note" }, "A project is a folder on this machine. Its chats, memories, knowledge base and audit trail stay with it; removing it here forgets the folder, nothing else."),
        h("div", { class: "card-grid" }, cards)));
    },

    async artifacts() {
      const data = await api("artifacts");
      if (current !== "artifacts") return;
      const pane = h("div", { class: "split-preview" }, empty("Select an artifact to preview it."));
      const kinds = { report: ["Report", "accent"], reconciliation: ["Reconciliation", "ok"], output: ["Saved output", "muted"], file: ["File", ""] };
      const icons = { report: "alert", reconciliation: "list", output: "box", file: "file" };
      const list = (data.items || []).map((a) =>
        h("button", { class: "list-row", type: "button", onclick: (e) => { mark(e.currentTarget); preview(pane, a); } },
          icon(icons[a.kind] || "file"),
          h("span", { class: "list-main" }, h("span", { class: "list-title" }, basename(a.path)), h("span", { class: "list-sub" }, a.path)),
          badge(...kinds[a.kind]),
          h("span", { class: "list-meta" }, ago(a.modified))));
      view.replaceChildren(frame("Artifacts", [],
        h("p", { class: "view-note" }, "What bosun produced in this project: postmortems, reconciliation reports, saved long outputs, and the files the agent wrote or edited."),
        list.length ? h("div", { class: "split" }, h("div", { class: "split-list" }, list), pane) : empty("Nothing yet. Reports, saved outputs and files the agent writes will appear here.")));
    },

    async library(path = "") {
      const data = await api("library", { path });
      if (current !== "library") return;
      if (!data) return;
      const pane = h("div", { class: "split-preview" }, empty("Select a file to preview it, or attach it to the chat."));
      const crumbs = [h("button", { class: "crumb", type: "button", onclick: () => VIEWS.library("") }, basename(R.state().project))];
      let acc = "";
      for (const part of (data.path || "").split("/").filter(Boolean)) {
        acc = acc ? `${acc}/${part}` : part;
        const to = acc;
        crumbs.push(h("span", { class: "crumb-sep" }, "/"), h("button", { class: "crumb", type: "button", onclick: () => VIEWS.library(to) }, part));
      }
      const rows = data.entries.map((e) =>
        h("button", {
          class: `list-row${e.ignored ? " dim" : ""}`,
          type: "button",
          disabled: e.secret && !e.dir,
          title: e.secret ? "Looks like it holds secrets: not shown" : e.path,
          onclick: (ev) => (e.dir ? VIEWS.library(e.path) : (mark(ev.currentTarget), preview(pane, e))),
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
    },

    async plugins() {
      const [settings, conn, ctx] = await Promise.all([api("settings"), api("connectors"), api("context")]);
      if (current !== "plugins" || !settings) return;
      const active = settings.packs.active;
      const packCard = (p) =>
        h("article", { class: `card pack-card${p.name === active ? " on" : ""}` },
          h("div", { class: "card-top" },
            h("div", { class: "card-text" }, h("p", { class: "card-title" }, p.title), h("p", { class: "card-sub", title: p.description }, p.description))),
          h("div", { class: "card-meta" },
            badge(p.origin === "builtin" ? "built in" : p.origin, "muted"),
            ...p.tools.map((t) => badge(t)),
            p.runbooks.length ? badge(plural(p.runbooks.length, "runbook")) : null),
          // Each on its own line, so the action row stays one line and lines up across a row of cards.
          p.redact.length ? h("p", { class: "card-line" }, h("span", { class: "card-line-key" }, "Redacts"), p.redact.join(", ")) : null,
          p.prompts.length ? h("p", { class: "card-line card-hint" }, p.prompts.map((x) => `/${x.name}`).join("  ")) : null,
          h("div", { class: "card-actions" },
            p.name === active
              ? badge("Active in this project", "accent")
              : button("Use in this project", () => setPack(p.name), "btn primary small")));
      const none = h("article", { class: `card pack-card${!active ? " on" : ""}` },
        h("div", { class: "card-top" }, h("div", { class: "card-text" }, h("p", { class: "card-title" }, "No domain pack"), h("p", { class: "card-sub" }, "The general-purpose agent, with no domain instructions, extra tools or redaction."))),
        h("div", { class: "card-actions" }, !active ? badge("Active in this project", "accent") : button("Use no pack", () => setPack("none"), "btn outline small")));
      const servers = (conn?.mcp || []).map((m) =>
        h("div", { class: "kv-row" },
          h("span", { class: `dot ${m.state === "connected" ? "ok" : m.state === "failed" ? "bad" : ""}` }),
          h("span", { class: "kv-key" }, m.name),
          h("span", { class: "kv-val" }, m.state === "connected" ? `${m.tools} tools · ${m.transport}` : m.error || m.state)));
      const commands = (ctx?.templates || []).map((t) => h("div", { class: "kv-row" }, h("span", { class: "kv-key mono" }, `/${t.name}`), h("span", { class: "kv-val" }, t.description), badge(t.origin, "muted")));
      view.replaceChildren(frame("Plugins", [],
        h("p", { class: "section-label" }, "Domain packs"),
        h("p", { class: "view-note" }, "A pack shapes new chats in this project: its instructions, tools, permission rules, redaction and commands. Your own packs go in ~/.bosun/packs."),
        h("div", { class: "card-grid" }, [...(settings.packs.available || []).map(packCard), none]),
        settings.packs.problems.length ? h("div", { class: "notice-box" }, settings.packs.problems.map((p) => h("p", null, `${p.name} (${p.origin}): ${p.error}`))) : null,
        h("p", { class: "section-label" }, "Connectors"),
        h("div", { class: "kv card" },
          servers.length ? servers : h("div", { class: "kv-row" }, h("span", { class: "kv-val" }, conn?.trusted ? "No MCP servers. Add them to .mcp.json in the project, or to ~/.bosun/config.toml." : "This project's own MCP servers run only once you trust it (Environment panel).")),
          (conn?.sql || []).map((n) => h("div", { class: "kv-row" }, h("span", { class: "dot ok" }), h("span", { class: "kv-key" }, n), h("span", { class: "kv-val" }, "SQL connection"))),
          conn?.knowledge ? h("div", { class: "kv-row" }, h("span", { class: "dot ok" }), h("span", { class: "kv-key" }, "Knowledge base"), h("span", { class: "kv-val" }, `${conn.knowledge.documents} documents, ${conn.knowledge.chunks} chunks`)) : null),
        h("p", { class: "section-label" }, "Commands"),
        h("div", { class: "kv card" }, commands.length ? commands : h("div", { class: "kv-row" }, h("span", { class: "kv-val" }, "No prompt templates. Add Markdown files to ~/.bosun/commands or .bosun/commands.")))));
    },
  };

  function mark(row) {
    for (const r of row.parentElement.querySelectorAll(".list-row.on")) r.classList.remove("on");
    row.classList.add("on");
  }

  async function setPack(name) {
    if (R.state()?.busy) return toast("Wait for the running turn to finish first.");
    if (await api("project/pack", { pack: name })) {
      toast(name === "none" ? "No pack: new chats are general-purpose." : `New chats in this project use the ${name} pack.`);
      if (current === "plugins") VIEWS.plugins();
    }
  }

  // ------------------------------------------------------------------ activity panel

  const panel = $("panel"), tabsBox = $("panel-tabs"), body = $("panel-body");
  const TABS = [
    ["context", "Context"],
    ["incident", "Incident"],
    ["changes", "Changes"],
    ["agents", "Agents"],
    ["audit", "Audit"],
    ["environment", "Environment"],
  ];
  let tab = localStorage.getItem("bosun-panel-tab") || "context";
  let subagentOpen = null;

  function panelOpen(open) {
    panel.hidden = !open;
    $("app").classList.toggle("with-panel", open);
    $("panel-toggle").setAttribute("aria-expanded", String(open));
    localStorage.setItem("bosun-panel", open ? "open" : "closed");
    if (open) renderPanel();
  }
  $("panel-toggle").addEventListener("click", () => panelOpen(panel.hidden));
  function openPanelTab(name) {
    tab = name;
    subagentOpen = null;
    localStorage.setItem("bosun-panel-tab", name);
    if (panel.hidden) panelOpen(true);
    else renderPanel();
  }
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); panelOpen(panel.hidden); }
    if (e.key === "," && (e.ctrlKey || e.metaKey)) { e.preventDefault(); openSettings(); }
  });

  function visibleTabs() {
    const st = R.state() || {};
    const ops = st.pack && st.pack.tools.includes("incident");
    return TABS.filter(([k]) => k !== "incident" || ops || st.incident);
  }
  function renderTabs() {
    const list = visibleTabs();
    // Until you pick a tab, an incident pack opens on its board.
    if (!localStorage.getItem("bosun-panel-tab") && list.some(([k]) => k === "incident")) tab = "incident";
    if (!list.some(([k]) => k === tab)) tab = "context";
    tabsBox.replaceChildren(...list.map(([k, label]) =>
      h("button", { class: `tab${k === tab ? " on" : ""}`, type: "button", role: "tab", "aria-selected": String(k === tab), onclick: () => { tab = k; subagentOpen = null; localStorage.setItem("bosun-panel-tab", k); renderPanel(); } }, label)));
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

  function diffBox(diff) {
    const box = h("div", { class: "out diff" });
    for (const ln of diff.split("\n")) {
      if (ln.startsWith("---") || ln.startsWith("+++")) continue;
      box.append(h("span", { class: ln.startsWith("+") ? "a" : ln.startsWith("-") ? "d" : ln.startsWith("@@") ? "h" : "" }, ln || " "));
    }
    return box;
  }

  const PANELS = {
    async context() {
      const c = await api("context");
      if (!c) return null;
      const pct = c.used / Math.max(1, c.budget);
      const total = Object.values(c.breakdown).reduce((a, b) => a + b, 0) || 1;
      const groups = { system: "Built-in tools", pack: "Pack tools", mcp: "MCP tools", server: "Server tools" };
      return h("div", { class: "pane" },
        h("div", { class: "meter-head" }, h("span", { class: "big-num" }, R.fmtTokens(c.used)), h("span", { class: "muted" }, ` of ${R.fmtTokens(c.budget)} tokens`)),
        h("div", { class: "meter", role: "meter", "aria-valuenow": Math.round(pct * 100), "aria-valuemin": 0, "aria-valuemax": 100, "aria-label": "Context used" },
          h("span", { class: `meter-fill${pct >= c.compact_at ? " hot" : ""}`, style: `width:${Math.min(100, pct * 100).toFixed(1)}%` }),
          h("span", { class: "meter-tick", style: `left:${(c.compact_at * 100).toFixed(0)}%`, title: `Compacts at ${(c.compact_at * 100).toFixed(0)}%` })),
        h("p", { class: "pane-note" }, `${(pct * 100).toFixed(0)}% used · compacts at ${(c.compact_at * 100).toFixed(0)}% (${c.compaction}) · ${c.messages} messages in the window`),
        h("div", { class: "bars" }, Object.entries(c.breakdown).map(([k, v]) =>
          h("div", { class: "bar-row" }, h("span", { class: "bar-label" }, k), h("span", { class: "bar-track" }, h("span", { class: "bar-fill", style: `width:${((v / total) * 100).toFixed(1)}%` })), h("span", { class: "bar-val" }, R.fmtTokens(v))))),
        button("Compact now", async () => { if (await api("prompt", { text: "/compact" })) toast("Compacting the conversation…"); }, "btn outline small", { disabled: R.state()?.busy }),
        ...Object.entries(groups).map(([g, label]) => {
          const tools = c.tools.filter((t) => t.group === g);
          if (!tools.length) return null;
          return h("details", { class: "fold pane-fold" },
            h("summary", null, icon("chev", "chev"), h("span", null, `${label} · ${tools.length}`)),
            h("div", { class: "fold-body" }, tools.map((t) => h("div", { class: "kv-row stack" }, h("span", { class: "kv-key mono" }, t.name), h("span", { class: "kv-val" }, `${t.kind} · ${t.description}`)))));
        }),
        c.templates.length ? h("details", { class: "fold pane-fold" },
          h("summary", null, icon("chev", "chev"), h("span", null, `Commands · ${c.templates.length}`)),
          h("div", { class: "fold-body" }, c.templates.map((t) => h("div", { class: "kv-row stack" }, h("span", { class: "kv-key mono" }, `/${t.name}`), h("span", { class: "kv-val" }, `${t.origin} · ${t.description}`))))) : null,
        c.runbooks.length ? h("details", { class: "fold pane-fold" },
          h("summary", null, icon("chev", "chev"), h("span", null, `Runbooks · ${c.runbooks.length}`)),
          h("div", { class: "fold-body" }, c.runbooks.map((r) => h("div", { class: "kv-row stack" }, h("span", { class: "kv-key mono" }, r.name), h("span", { class: "kv-val" }, `${r.title} · ${r.source}`))))) : null);
    },

    async incident(data) {
      const inc = data !== undefined ? data : (await api("incident"))?.incident;
      if (!inc) return h("div", { class: "pane" }, empty("No incident in this chat. When the ops agent finds a real problem it opens one here: severity, hypotheses, evidence and timeline, live."));
      const tone = { sev1: "danger", sev2: "warn", sev3: "", sev4: "muted" }[inc.severity] || "";
      const evid = (hid) => inc.evidence.filter((e) => e.hypothesis === hid);
      return h("div", { class: "pane" },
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
        h("details", { class: "fold pane-fold" },
          h("summary", null, icon("chev", "chev"), h("span", null, `Timeline · ${inc.timeline.length}`)),
          h("div", { class: "fold-body" }, inc.timeline.map((t) => h("div", { class: `tl ${t.kind}` }, h("span", { class: "tl-time" }, clock(t.ts)), h("span", null, t.text))))),
        inc.root_cause ? h("div", { class: "card resolved" },
          h("p", { class: "section-label" }, "Root cause"), h("p", null, (inc.root_cause_hypothesis ? `H${inc.root_cause_hypothesis}: ` : "") + inc.root_cause),
          h("p", { class: "section-label" }, "Resolution"), h("p", null, inc.resolution),
          inc.verification ? h("p", { class: "section-label" }, "Verified by") : null, inc.verification ? h("p", null, inc.verification) : null,
          inc.follow_ups.length ? h("ul", { class: "follow" }, inc.follow_ups.map((f) => h("li", null, f))) : null) : null,
        button([icon("open"), "Export postmortem"], async () => {
          const r = await api("incident/export");
          if (r) { toast(`Postmortem saved: ${r.path}`); showView("artifacts"); }
        }, "btn outline small"));
    },

    async changes() {
      const c = await api("changes");
      if (!c) return null;
      if (!c.files.length) return h("div", { class: "pane" }, empty("No files changed in this chat yet."));
      return h("div", { class: "pane" },
        h("p", { class: "pane-note" }, `${c.files.length} file${c.files.length === 1 ? "" : "s"} changed in this chat`),
        c.files.map((f) =>
          h("details", { class: "fold pane-fold", open: c.files.length <= 3 },
            h("summary", null, icon("chev", "chev"), icon("edit"), h("span", { class: "mono" }, f.path), h("span", { class: "muted small" }, `${f.edits.length} edit${f.edits.length === 1 ? "" : "s"}`)),
            h("div", { class: "fold-body" }, f.edits.map((e) => (e.kind === "edit" ? diffBox(e.diff) : h("div", { class: "out" }, `Wrote ${e.lines} lines\n\n${e.preview}`)))))));
    },

    async agents() {
      if (subagentOpen) {
        const data = await api("subagent", { id: subagentOpen.id });
        if (!data) return null;
        const host = h("div", { class: "sub-transcript" });
        R.replayInto(host, data.events);
        return h("div", { class: "pane" },
          h("button", { class: "link-btn", type: "button", onclick: () => { subagentOpen = null; renderPanel(); } }, icon("back"), h("span", null, "All sub-agents")),
          h("p", { class: "inc-title" }, subagentOpen.description),
          host);
      }
      const data = await api("subagents");
      if (!data) return null;
      if (!data.items.length) return h("div", { class: "pane" }, empty("No sub-agents in this chat. The agent launches them for broad read-only investigations; each one's work shows up here."));
      return h("div", { class: "pane" }, data.items.map((s) =>
        h("button", { class: "list-row", type: "button", onclick: () => { subagentOpen = s; renderPanel(); } },
          icon("agent"),
          h("span", { class: "list-main" }, h("span", { class: "list-title" }, s.description), h("span", { class: "list-sub" }, `${s.messages} messages · ${ago(s.started)}`)),
          icon("chev"))));
    },

    async audit() {
      const scope = localStorage.getItem("bosun-audit-scope") || "chat";
      const data = await api("audit", { scope, limit: 200 });
      if (!data) return null;
      const seg = h("div", { class: "seg two" }, ["chat", "project"].map((s) =>
        h("button", { type: "button", role: "radio", "aria-checked": String(s === scope), onclick: () => { localStorage.setItem("bosun-audit-scope", s); renderPanel(); } }, s === "chat" ? "This chat" : "This project")));
      return h("div", { class: "pane" }, seg,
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
      return h("div", { class: "pane" },
        h("div", { class: "kv" },
          row("Project", e.project), row("Working directory", e.cwd !== e.project ? e.cwd : null), row("Git", e.git),
          row("Model", `${e.model} (${e.provider})`), row("Domain pack", e.pack ? `${e.pack.title} (${e.pack.name})` : "none"),
          row("Redaction", e.redaction.length ? e.redaction.join(", ") : "off"),
          row("Knowledge base", e.knowledge ? `${e.knowledge.documents} documents, ${e.knowledge.chunks} chunks` : null),
          row("SQL", e.sql.join(", ")), row("Memory", e.memory ? "on" : "off"),
          row("Platform", `${e.platform} · Python ${e.python} · bosun ${e.bosun}`), row("State", e.state_dir)),
        h("p", { class: "section-label" }, "Trust"),
        h("p", { class: "pane-note" }, e.trust === "trusted" ? "This project's own configuration (.bosun/config.toml, hooks, MCP servers, .env) applies." : `This project's own configuration is ignored${e.ignored_config.length ? ` (${e.ignored_config.join(", ")})` : ""}.`),
        trustBtn);
    },
  };

  R.on("hello", () => { if (!panel.hidden) renderPanel(); });
  R.on("state", (st) => {
    renderProjectButton(st);
    const chip = $("incident-chip");
    if (st.incident && st.incident.status !== "resolved") {
      chip.hidden = false;
      chip.replaceChildren(h("span", { class: `dot ${st.incident.severity === "sev1" || st.incident.severity === "sev2" ? "bad" : "busy"}` }), h("span", null, `${st.incident.severity.toUpperCase()} · ${st.incident.status}`));
      chip.title = st.incident.title;
    } else chip.hidden = true;
    if (!panel.hidden) renderTabs();
    if (current === "projects") VIEWS.projects();
  });
  $("incident-chip").addEventListener("click", () => { tab = "incident"; subagentOpen = null; panelOpen(true); });
  R.on("incident", (inc) => {
    if (!panel.hidden && tab === "incident") PANELS.incident(inc).then((n) => n && body.replaceChildren(n));
  });
  R.on("activity", refreshSoon);
  R.on("subagent", () => { if (!panel.hidden && tab === "agents" && !subagentOpen) refreshSoon(); });
  R.on("open-subagent", async (id) => {
    const list = await api("subagents");
    const found = list && list.items.find((s) => s.id === id);
    subagentOpen = found || { id, description: "Sub-agent" };
    tab = "agents";
    panelOpen(true);
  });
  if (localStorage.getItem("bosun-panel") === "open" && !R.narrow()) panelOpen(true);

  // ------------------------------------------------------------------ settings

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
  const setting = (label, hint, control) => h("div", { class: "set-row" }, h("div", { class: "set-text" }, h("p", { class: "set-label" }, label), hint ? h("p", { class: "set-hint" }, hint) : null), h("div", { class: "set-control" }, control));

  async function openSettings(which) {
    if (which) section = which;
    if (!dialog.open) dialog.showModal();
    renderSettings();
  }
  $("settings-btn").addEventListener("click", () => openSettings());
  $("settings-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (e) => { if (e.target === dialog) dialog.close(); });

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
      const redraw = () => renderSettings();
      return h("div", { class: "set-list" },
        setting("Theme", "Follows the system unless you pick one.", seg([["system", "System"], ["light", "Light"], ["dark", "Dark"]], p.theme, (v) => { setPref("theme", v); redraw(); })),
        setting("Reply font", "How bosun's answers are set.", seg([["sans", "Sans"], ["serif", "Serif"]], p.font, (v) => { setPref("font", v); redraw(); })),
        setting("Chat width", null, seg([["standard", "Standard"], ["wide", "Wide"]], p.width, (v) => { setPref("width", v); redraw(); })),
        h("p", { class: "set-foot" }, "Appearance is saved in this browser only."));
    },

    async instructions() {
      const s = await api("settings");
      if (!s) return null;
      const box = h("textarea", { class: "field area", rows: 12, maxlength: 24000, placeholder: "How bosun should work for you in every project: tone, language, conventions you always want…", "aria-label": "Personal instructions" });
      box.value = s.instructions.personal;
      const count = h("span", { class: "muted small" }, `${box.value.length.toLocaleString()} / 24,000`);
      box.addEventListener("input", () => (count.textContent = `${box.value.length.toLocaleString()} / 24,000`));
      return h("div", { class: "set-list" },
        h("p", { class: "set-label" }, "Personal instructions"),
        h("p", { class: "set-hint" }, `Saved to ${s.instructions.personal_path}. Every new chat in every project reads them; chats already open keep the instructions they started with.`),
        box,
        h("div", { class: "set-actions" }, count, button("Save", async () => { if (await api("instructions/save", { text: box.value })) toast("Saved: new chats will use these instructions."); }, "btn primary")),
        h("p", { class: "set-label" }, "This project"),
        h("p", { class: "set-hint" }, s.instructions.project_files.length ? `Read from ${s.instructions.project_files.join(", ")} in the project folder. Edit them like any project file.` : "No AGENTS.md, BOSUN.md or CLAUDE.md in this project. Ask bosun to /init one."));
    },

    async models() {
      const s = await api("settings");
      if (!s) return null;
      return h("div", { class: "set-list" },
        setting("Model in this chat", "Change it from the composer; new chats start with the default.", h("span", { class: "mono" }, s.models.current)),
        setting("Default model", "model.name in ~/.bosun/config.toml, or bosun -m.", h("span", { class: "mono" }, s.models.default)),
        h("p", { class: "set-label" }, "API keys"),
        h("p", { class: "set-hint" }, "Keys stay on this machine and go only to their provider. Store one with `bosun keys set <provider>` in a terminal; values are never shown in full."),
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
      return h("div", { class: "set-list" },
        setting("Mode for this chat", "Bypass (nothing asked) is available only by typing /mode bypass.", seg(modes, p.mode, async (v) => { if (await api("mode", { mode: v })) renderSettings(); })),
        setting("Sandbox", "Where the agent's commands run: [sandbox] in ~/.bosun/config.toml, or bosun --sandbox.", h("span", null, s.sandbox.mode === "off" ? "Off" : s.sandbox.summary)),
        setting("Protect secrets", "Reading .env files, keys and credentials always asks.", h("span", null, p.protect_secrets ? "On" : "Off")),
        h("p", { class: "set-label" }, "Allowed without asking"),
        h("p", { class: "set-hint" }, p.persist ? "Rules you granted with “Always allow” are saved for this project and can be removed here; the others come from configuration files and packs." : "This project isn't trusted, so grants last for this session only."),
        h("div", { class: "kv card" }, p.allow.length ? p.allow.map((r) =>
          h("div", { class: "kv-row" }, h("span", { class: "kv-key mono grow" }, r.rule), r.granted ? button("Remove", async () => { if (await api("permissions/revoke", { rule: r.rule })) renderSettings(); }, "btn ghost small") : badge("config", "muted"))) : h("div", { class: "kv-row" }, h("span", { class: "kv-val" }, "None."))),
        h("p", { class: "set-label" }, "Never allowed"),
        h("div", { class: "kv card" }, p.deny.length ? p.deny.map((r) => h("div", { class: "kv-row" }, h("span", { class: "kv-key mono grow" }, r.rule))) : h("div", { class: "kv-row" }, h("span", { class: "kv-val" }, "None."))));
    },

    async usage() {
      const days = Number(localStorage.getItem("bosun-usage-days") || 30);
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
      const tiles = [["Spend", fmtMoney(t.cost)], ["Model calls", fmtNum(t.calls)], ["Input tokens", R.fmtTokens(t.input || 0)], ["Output tokens", R.fmtTokens(t.output || 0)], ["Cache reads", R.fmtTokens(t.cache_read || 0)]];
      return h("div", { class: "set-list" },
        setting("Period", "This project's chats, their sub-agents included.", seg([[7, "7 days"], [30, "30 days"], [90, "90 days"]], days, (v) => { localStorage.setItem("bosun-usage-days", v); renderSettings(); })),
        h("div", { class: "tiles" }, tiles.map(([k, v]) => h("div", { class: "tile" }, h("p", { class: "tile-val" }, v), h("p", { class: "tile-key" }, k)))),
        u.by_day.length ? h("div", { class: "spark-wrap" },
          h("p", { class: "spark-label" }, metric === "cost" ? "Spend per day" : "Tokens per day"),
          h("div", { class: "spark", role: "img", "aria-label": metric === "cost" ? "Spend per day" : "Tokens per day" }, slots.map(([day, d]) =>
            h("span", { class: `spark-bar${d ? "" : " zero"}`, style: `height:${d ? Math.max(4, (value(d) / max) * 100).toFixed(0) : 0}%`, title: d ? `${day}: ${fmtMoney(d.cost)} · ${fmtNum(d.calls)} calls · ${R.fmtTokens((d.input || 0) + (d.output || 0))} tokens` : `${day}: nothing` }))),
          h("div", { class: "spark-axis" }, h("span", null, slots[0][0]), h("span", null, "today"))) : empty("No model calls in this period."),
        u.by_model.length ? h("table", { class: "grid-table" },
          h("thead", null, h("tr", null, h("th", null, "Model"), h("th", null, "Calls"), h("th", null, "Tokens in / out"), h("th", null, "Spend"))),
          h("tbody", null, u.by_model.map((m) => h("tr", null, h("td", { class: "mono" }, m.model), h("td", null, fmtNum(m.calls)), h("td", null, `${R.fmtTokens(m.input)} / ${R.fmtTokens(m.output)}`), h("td", null, fmtMoney(m.cost)))))) : null,
        u.by_chat.length ? h("p", { class: "set-label" }, "Costliest chats") : null,
        u.by_chat.length ? h("div", { class: "kv card" }, u.by_chat.slice(0, 8).map((c) => h("div", { class: "kv-row" }, h("span", { class: "kv-key grow" }, c.title || "(untitled)"), h("span", { class: "kv-val" }, `${fmtNum(c.calls)} calls`), h("span", { class: "kv-val strong" }, fmtMoney(c.cost))))) : null,
        (u.ceilings || []).some((c) => c.limit != null) ? h("p", { class: "set-label" }, "Spend ceilings") : null,
        (u.ceilings || []).some((c) => c.limit != null) ? h("div", { class: "kv card" }, u.ceilings.filter((c) => c.limit != null).map((c) =>
          h("div", { class: "kv-row" },
            h("span", { class: "kv-key grow" }, { session: "This chat", day: "Today (all projects)", month: "This month (all projects)" }[c.scope]),
            h("span", { class: `kv-val${c.spent >= 0.8 * c.limit ? " strong" : ""}` }, `${fmtMoney(c.spent)} of ${fmtMoney(c.limit)}`)))) : null,
        h("p", { class: "set-foot" }, "Costs are computed locally from each response's token usage and the model catalog's prices. Ceilings are set under [spend] in ~/.bosun/config.toml."));
    },

    async memory() {
      const q = h("input", { class: "field", placeholder: "Search memories", "aria-label": "Search memories" });
      const list = h("div", { class: "kv card" });
      const load = async () => {
        const m = await api("memory/list", { query: q.value });
        if (!m) return;
        if (!m.enabled) return list.replaceChildren(h("div", { class: "kv-row" }, h("span", { class: "kv-val" }, "Long-term memory is off (memory.enabled in the config).")));
        list.replaceChildren(...(m.items.length ? m.items.map((it) =>
          h("div", { class: "kv-row" },
            badge(it.scope === "user" ? "you" : "project", it.scope === "user" ? "accent" : "muted"),
            h("span", { class: "kv-val grow" }, it.content),
            button([icon("trash")], async () => { if (await api("memory/delete", { id: it.id })) load(); }, "icon-btn", { "aria-label": "Forget this memory", title: "Forget" }))) : [h("div", { class: "kv-row" }, h("span", { class: "kv-val" }, q.value ? "No match." : "Nothing remembered yet."))]));
      };
      let t = 0;
      q.addEventListener("input", () => { clearTimeout(t); t = setTimeout(load, 250); });
      const add = h("input", { class: "field", placeholder: "Something bosun should remember", maxlength: 2000, "aria-label": "New memory" });
      let scope = "project";
      const scopeSeg = h("div", null);
      const drawScope = () => scopeSeg.replaceChildren(seg([["project", "This project"], ["user", "Everywhere"]], scope, (v) => { scope = v; drawScope(); }));
      drawScope();
      const save = async () => { if (add.value.trim() && (await api("memory/add", { text: add.value.trim(), scope }))) { add.value = ""; load(); } };
      add.addEventListener("keydown", (e) => { if (e.key === "Enter") save(); });
      load();
      return h("div", { class: "set-list" },
        h("p", { class: "set-hint" }, "bosun remembers durable facts and preferences from your chats and recalls them when relevant. Project memories stay with this project; “everywhere” ones apply in all."),
        h("div", { class: "set-actions" }, add, scopeSeg, button("Remember", save, "btn primary")),
        q, list);
    },
  };

  window.bosunViews = Object.freeze({ showView, openSettings, panelOpen, openPanelTab });
}
