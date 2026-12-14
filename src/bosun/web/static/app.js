"use strict";
// bosun web client. Everything the model or a tool produced is inserted as text (textContent or created
// nodes), never as HTML; the server's CSP allows scripts from this origin only.
{
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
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
    bookmark: "M6 3.5h8v13l-4-2.8-4 2.8z",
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
  };
  const icon = (name, cls) => {
    const s = document.createElementNS(SVG, "svg");
    s.setAttribute("viewBox", "0 0 20 20");
    s.setAttribute("aria-hidden", "true");
    if (cls) s.setAttribute("class", cls);
    const p = document.createElementNS(SVG, "path");
    p.setAttribute("d", ICONS[name] || ICONS.spark);
    s.append(p);
    return s;
  };
  const MODES = {
    default: ["shield", "Ask before edits"],
    "accept-edits": ["edit", "Accept edits"],
    plan: ["plan", "Plan mode"],
    bypass: ["warn", "Bypass permissions"],
  };
  const VERBS = ["Working", "Thinking", "Pondering", "Considering", "Reasoning"];
  const fmtSecs = (s) => (s >= 60 ? `${Math.floor(s / 60)}m ${Math.floor(s % 60)}s` : `${Math.max(0, Math.round(s))}s`);
  const fmtTokens = (n) => (n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}k` : String(n));

  const { md, Prose, codeBlock, safeUrl, link } = window.bosunMarkdown;

  const dirty = new Set();
  let frame = 0;
  function schedule(p) {
    dirty.add(p);
    if (S.replaying) return;
    frame ||= requestAnimationFrame(() => {
      frame = 0;
      for (const d of dirty) d.render();
      dirty.clear();
      follow();
    });
  }

  // ------------------------------------------------------------------ state

  const S = {
    state: null,
    turn: null, // { el, prose, group, working, sources, started }
    tools: new Map(), // id -> { node, group, name, label, done, err, t0 }
    asks: new Map(), // id -> card
    pending: null, // newest unanswered approval id
    replaying: false,
    root: null, // where events add to: the thread, or a page of earlier turns being built
    before: 0, // message index the shown transcript starts at (0: nothing earlier)
    stick: true,
    activity: "",
    history: [],
    hpos: -1,
  };
  const thread = $("thread"), scroller = $("scroll"), main = document.querySelector(".main"), input = $("input");
  S.root = thread;

  // The link bosun prints carries the token in its fragment (never sent to a server). It is kept in
  // localStorage, which is per origin, port included; a cookie would go to every localhost port.
  const TOKEN = (() => {
    const m = location.hash.match(/(?:^#|&)token=([A-Za-z0-9_-]+)/);
    if (m) {
      localStorage.setItem("bosun-token", m[1]);
      history.replaceState(null, "", location.pathname + location.search);
    }
    return localStorage.getItem("bosun-token") || "";
  })();

  function locked() {
    localStorage.removeItem("bosun-token");
    const box = el("main", "locked");
    const mark = $("welcome").querySelector(".mark").cloneNode(true);
    box.append(
      mark,
      el("p", "greeting", "Open the link bosun printed"),
      el("p", null, "This page controls an agent on your computer, so it opens only from the private link shown where you ran bosun web. Links from an earlier run stop working when bosun restarts."),
    );
    document.body.replaceChildren(box);
  }

  function follow() {
    if (S.stick) scroller.scrollTop = scroller.scrollHeight;
    $("jump").hidden = S.stick || scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 40;
  }

  function ensureTurn() {
    if (!S.turn) {
      const t = el("section", "turn");
      S.root.append(t);
      S.turn = { el: t, prose: null, group: null, working: null, sources: new Map(), started: Date.now() };
      setEmpty(false);
    }
    return S.turn;
  }

  function closeProse() {
    if (S.turn?.prose) { dirty.delete(S.turn.prose); S.turn.prose.finish(); S.turn.prose = null; }
  }
  function closeGroup() {
    if (S.turn?.group) { S.turn.group.node.open = false; S.turn.group = null; }
  }

  function setEmpty(empty) {
    main.classList.toggle("empty", empty);
    $("welcome").hidden = !empty;
    if (!S.pending) input.placeholder = empty ? "Describe a task, or type / for commands" : "Reply to bosun…";
    $("starters").hidden = !empty || !$("starters").childElementCount;
    $("playbooks").hidden = !empty || !$("playbooks").childElementCount;
  }

  // append before the working indicator, so it always stays last
  function put(node) {
    const t = ensureTurn();
    if (t.working) t.working.before(node);
    else t.el.append(node);
    return node;
  }

  // ------------------------------------------------------------------ activity groups and tools

  const KIND = {
    bash: ["terminal", "Ran", "command", "commands"],
    read_file: ["file", "Read", "file", "files"],
    write_file: ["edit", "Edited", "file", "files"],
    edit_file: ["edit", "Edited", "file", "files"],
    glob: ["search", "Searched for", "pattern", "patterns"],
    grep: ["search", "Searched for", "pattern", "patterns"],
    sql_query: ["db", "Ran", "query", "queries"],
    sql_schema: ["db", "Inspected", "schema", "schemas"],
    knowledge_search: ["book", "Searched the knowledge base", "", ""],
    memory_save: ["memory", "Updated memory", "", ""],
    memory_search: ["memory", "Searched memory", "", ""],
    memory_delete: ["memory", "Updated memory", "", ""],
    task: ["agent", "Ran", "sub-agent", "sub-agents"],
    todo_write: ["list", "Updated the task list", "", ""],
    exit_plan_mode: ["plan", "Presented a plan", "", ""],
    web_search: ["globe", "Searched the web", "", ""],
    web_fetch: ["globe", "Fetched", "page", "pages"],
    probe: ["pulse", "Ran", "probe", "probes"],
    log_search: ["search", "Searched the logs", "", ""],
    incident: ["alert", "Updated the incident board", "", ""],
    runbook: ["book", "Read", "runbook", "runbooks"],
    reconcile: ["list", "Reconciled", "pair of files", "pairs of files"],
    run_checks: ["terminal", "Ran", "check", "checks"],
  };
  const kindOf = (name) => KIND[name] || (name.startsWith("mcp__") ? ["plug", `Used ${name.split("__")[1]}`, "", ""] : ["spark", `Used ${name}`, "", ""]);

  function newGroup() {
    closeProse();
    const node = el("details", "fold group");
    const sum = el("summary");
    const body = el("div", "fold-body");
    sum.append(icon("chev", "chev"), el("span", "spin"), el("span", "label"));
    node.append(sum, body);
    put(node);
    const g = { node, sum, body, tools: [] };
    S.turn.group = g;
    return g;
  }

  function groupSummary(g) {
    const running = g.tools.find((t) => !t.done);
    const label = g.sum.querySelector(".label");
    const lead = g.sum.firstElementChild.nextElementSibling;
    if (running) {
      if (!lead.classList.contains("spin")) lead.replaceWith(el("span", "spin"));
      label.textContent = running.label;
      return;
    }
    const counts = new Map();
    for (const t of g.tools) {
      const [, verb, one, many] = kindOf(t.name);
      const key = `${verb}|${one}|${many}`;
      counts.set(key, (counts.get(key) || 0) + 1);
    }
    const parts = [...counts].map(([k, n]) => {
      const [verb, one, many] = k.split("|");
      return one ? `${verb} ${n} ${n === 1 ? one : many}` : verb;
    });
    let text = parts.slice(0, 3).map((p, k) => (k ? p[0].toLowerCase() + p.slice(1) : p)).join(", ");
    if (parts.length > 3) text += `, and ${parts.length - 3} more`;
    const failed = g.tools.filter((t) => t.err).length;
    if (g.tools.length === 1) text = g.tools[0].label;
    const ic = g.tools.length === 1 ? kindOf(g.tools[0].name)[0] : failed ? "warn" : "check";
    lead.replaceWith(icon(ic, "state"));
    label.textContent = text + (failed ? ` · ${failed} failed` : "");
    g.node.classList.toggle("err", failed > 0);
  }

  function toolReady(ev) {
    const g = S.turn?.group || newGroup();
    const node = el("details", "fold tool");
    const sum = el("summary");
    const [ic] = kindOf(ev.name);
    const { name, arg } = splitLabel(ev.label, ev.name);
    sum.append(icon("chev", "chev"), icon(ic, "state"), el("span", "name", name), el("span", "arg", arg));
    const body = el("div", "fold-body");
    const input = describeInput(ev);
    if (input) body.append(el("div", "out", input));
    node.append(sum, body);
    g.body.append(node);
    const t = { node, sum, body, group: g, name: ev.name, label: ev.label, done: false, err: false, t0: Date.now() };
    g.tools.push(t);
    S.tools.set(ev.id, t);
    single(g);
    groupSummary(g);
    S.activity = `Running ${name}`;
  }

  // A group of one shows that tool's details directly instead of a nested row.
  function single(g) {
    g.node.classList.toggle("single", g.tools.length === 1);
    for (const t of g.tools) {
      t.sum.hidden = g.tools.length === 1;
      if (g.tools.length === 1) t.node.open = true;
      else if (t.node.open && g.tools.length === 2 && t === g.tools[0]) t.node.open = false;
    }
  }

  function splitLabel(label, fallback) {
    const k = label.indexOf("(");
    if (k < 0) return { name: label || fallback, arg: "" };
    return { name: label.slice(0, k), arg: label.slice(k + 1, label.endsWith(")") ? -1 : undefined) };
  }

  function describeInput(ev) {
    const inp = ev.input || {};
    if (ev.name === "bash" && inp.command) return `$ ${inp.command}`;
    if (["read_file", "write_file", "edit_file"].includes(ev.name)) return null;
    if (ev.name === "todo_write" || ev.name === "exit_plan_mode") return null;
    const entries = Object.entries(inp).filter(([, v]) => v !== null && v !== undefined && v !== "");
    if (!entries.length) return null;
    const flat = (v) => (typeof v === "string" ? v : JSON.stringify(v));
    // One short argument is already the row's label (glob **/*.py): nothing to add.
    const { arg } = splitLabel(ev.label || "", ev.name);
    const shown = arg.replace(/…$/, "").trim();
    if (entries.length === 1 && shown && flat(entries[0][1]).replace(/\s+/g, " ").startsWith(shown)) return null;
    const s = entries.map(([k, v]) => `${k}: ${flat(v)}`).join("\n");
    return s.length > 2400 ? s.slice(0, 2400) + "\n…" : s;
  }

  function toolFinished(ev) {
    const t = S.tools.get(ev.id);
    if (!t) return;
    t.done = true;
    t.err = ev.is_error;
    t.node.classList.toggle("err", ev.is_error);
    const took = ev.seconds >= 0.5 ? el("span", "took", fmtSecs(ev.seconds)) : null;
    t.sum.querySelector(".state").replaceWith(icon(ev.is_error ? "x" : kindOf(t.name)[0], "state"));
    if (took) t.sum.append(took);
    t.body.querySelector(".progress")?.remove();
    const removed = Object.keys(ev.redacted || {}).length > 0;
    // The redaction note says what the summary's "· redacted ..." suffix says, by kind.
    const summary = removed ? (ev.summary || "").replace(/ · redacted .*$/, "") : ev.summary;
    // A structured view states the verdict in its own header; the plain summary would repeat it.
    const structured = ["checks", "reconciliation"].includes(ev.display?.kind);
    if (summary && !structured) t.body.append(el("div", "summary", summary));
    if (removed) t.body.append(redactionNote(ev.redacted, !ev.replay));
    if (ev.display?.kind === "diff" && ev.display.diff) t.body.append(diffView(ev.display.diff));
    else if (ev.display?.kind === "reconciliation") t.body.append(reconView(ev.display));
    else if (ev.display?.kind === "checks") t.body.append(checkView(ev.display));
    else if (ev.preview) t.body.append(el("div", "out", ev.preview));
    groupSummary(t.group);
    const lens = domainResult(ev.display);
    if (lens) {
      S.domain = { ...lens, tool: t };
      if (S.state) renderStatus(S.state);
    }
  }

  // ------------------------------------------------------------------ redaction note

  // Kinds that look for identifiers in free text: what they can't find (a name nothing marks) is the risk.
  const FREE_TEXT_KINDS = ["name", "address", "date", "zip", "age"];

  // What redaction removed from one result, by kind, and where the result went. `live`: the call ran just
  // now (a reloaded chat's model may have changed since, so its destination isn't stated).
  function redactionNote(counts, live) {
    const box = el("div", "redaction");
    const kinds = el("div", "redaction-kinds");
    kinds.append(icon("shield"), el("span", "redaction-label", "Redacted"));
    for (const [kind, n] of Object.entries(counts)) kinds.append(badge(`${kind} ${n}`, "muted"));
    box.append(kinds);
    const dest = live ? S.state?.destination : null;
    if (dest) {
      const freeText = (S.state.redaction || []).some((k) => FREE_TEXT_KINDS.includes(k));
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

  // ------------------------------------------------------------------ a check's result

  const CHECK_STATUS = { passed: ["Passed", "ok"], failed: ["Failed", "danger"], timed_out: ["Timed out", "danger"] };

  // run_checks' result (display kind "checks", parsed from the text the model got, see bosun.tools.checks):
  // the verdict and what ran, the tools' own counts, every failure the digest found, then the output's end.
  function checkView(d) {
    const box = el("div", "check");
    const [label, tone] = CHECK_STATUS[d.status] || [d.status, ""];
    const head = el("div", "check-head");
    head.append(badge(label, tone), el("code", "check-command", d.command), el("span", "check-time", d.seconds < 10 ? `${d.seconds.toFixed(1)}s` : fmtSecs(d.seconds)));
    if (d.status === "failed" && d.exit_code != null) head.append(el("span", "check-time", `exit ${d.exit_code}`));
    box.append(head);
    for (const line of d.summary || []) box.append(el("div", "check-summary", line));
    const failures = d.failures || [];
    if (failures.length) {
      box.append(reconSection("Failures and error locations", failures.length, [
        el("div", "out check-out", failures.join("\n")),
        d.failures_capped ? el("p", "recon-note", "The first ones; the end of the output, or the full log, has the rest.") : null,
      ], true));
    }
    if (d.log) box.append(el("p", "recon-note", d.log));
    if (d.tail != null) box.append(reconSection("End of the output", "", [el("div", "out check-out", d.tail || "(no output)")], !failures.length));
    return box;
  }

  // ------------------------------------------------------------------ reconciliation report

  const RECON_STATUS = {
    reconciled: ["Reconciled", "ok"],
    differences: ["Differences", "warn"],
    no_activity: ["Nothing compared", "warn"],
    incomplete: ["Incomplete: rows not read", "danger"],
  };
  const REVIEW_KIND = { ambiguous: "Ambiguous", partial: "Partial", duplicate: "Duplicate", currency_mismatch: "Currency" };

  function badge(text, tone) {
    return el("span", `badge${tone ? ` ${tone}` : ""}`, text);
  }

  function gridTable(head, rows, numeric) {
    const wrap = el("div", "table recon-table");
    const table = el("table");
    const thead = el("thead");
    const tr = el("tr");
    head.forEach((h, i) => tr.append(el("th", numeric.includes(i) ? "num" : null, h)));
    thead.append(tr);
    const tbody = el("tbody");
    for (const r of rows) {
      const row = el("tr");
      r.forEach((c, i) => {
        const td = el("td", numeric.includes(i) ? "num" : null);
        if (c instanceof Node) td.append(c);
        else td.textContent = c == null ? "–" : String(c);
        row.append(td);
      });
      tbody.append(row);
    }
    table.append(thead, tbody);
    wrap.append(table);
    return wrap;
  }

  function reconSection(title, count, nodes, open) {
    const d = el("details", "recon-section");
    d.open = open;
    const s = el("summary");
    s.append(icon("chev", "chev"), el("span", "recon-title", title), el("span", "recon-count", String(count)));
    d.append(s, ...nodes.filter(Boolean));
    return d;
  }

  const rowList = (entries) => (entries || []).map((e) => e.row).join(", ");
  const PAGE = 200; // rows per page of a long reconciliation list (the chat gets the first page)

  // An amount string ("-1,234.5" is never one: the report writes "-1234.50") in minor units, exactly.
  function minor(amount, places) {
    const neg = amount.startsWith("-");
    const [whole, frac = ""] = amount.replace(/^[-+]/, "").split(".");
    const units = BigInt(whole || "0") * 10n ** BigInt(places) + BigInt((frac + "0".repeat(places)).slice(0, places) || "0");
    return neg ? -units : units;
  }
  function fromMinor(units, places) {
    const neg = units < 0n;
    const s = (neg ? -units : units).toString().padStart(places + 1, "0");
    const out = places ? `${s.slice(0, -places)}.${s.slice(-places)}` : s;
    return neg ? `-${out}` : out;
  }

  // The bar under the unmatched rows: what is chosen on each side, the difference, the reason, and Match,
  // which is enabled only when the server would accept it (both sides, one currency, a zero difference).
  function resolveBar(d, picked, sideName, replace) {
    const places = Object.fromEntries((d.totals || []).map((t) => [t.currency || "", t.decimals ?? 2]));
    const node = el("div", "recon-resolve");
    const state = el("p", "recon-resolve-state");
    const note = el("input", "field recon-reason");
    note.placeholder = "Why these rows match (recorded with the decision)";
    note.maxLength = 500;
    note.setAttribute("aria-label", "Reason for the match");
    const go = el("button", "btn primary small", "Match");
    go.type = "button";
    node.append(state, note, go);
    const sides = () => {
      const rows = [...picked.values()];
      const currencies = new Set(rows.map((e) => e.currency || ""));
      const cur = currencies.size === 1 ? [...currencies][0] : null;
      const sum = (side) => rows.filter((e) => e.side === side).reduce((a, e) => a + minor(e.amount, places[e.currency || ""] ?? 2), 0n);
      return { rows, cur, sum };
    };
    function update() {
      const { rows, cur, sum } = sides();
      node.hidden = rows.length === 0;
      const p = cur == null ? 2 : places[cur] ?? 2;
      const parts = ["left", "right"].map((s) => {
        const n = rows.filter((e) => e.side === s).length;
        return `${sideName(s)}: ${n} row${n === 1 ? "" : "s"}${n && cur != null ? `, ${fromMinor(sum(s), p)}` : ""}`;
      });
      const counts = ["left", "right"].map((s) => rows.filter((e) => e.side === s).length);
      let why = "";
      if (cur == null && rows.length) why = "Choose rows in one currency.";
      else if (counts.includes(0)) why = "Choose rows on both sides.";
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
    const cell = el("span", "recon-decided");
    cell.append(document.createTextNode("manual"), el("span", "recon-note", decision.note));
    cell.title = `Decided ${decision.decided_at}`;
    if (report) {
      const undo = el("button", "btn outline small recon-undo", "Undo");
      undo.type = "button";
      undo.setAttribute("aria-label", `Undo the match: ${decision.note}`);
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
  const money = (amount, currency) => `${amount}${currency ? ` ${currency}` : ""}`;

  // A reconciliation's result (display kind "reconciliation", see bosun.tools.reconcile): status and
  // tie-out first, then what needs a decision, then what didn't match, then the evidence of each match.
  function reconView(d) {
    const box = el("div", "recon");
    const src = d.sources || {};
    const left = src.left?.name || "left";
    const right = src.right?.name || "right";
    const sideName = (side) => (side === "left" ? left : right);
    const c = d.counts || {};
    const [label, tone] = RECON_STATUS[d.status] || [d.status, ""];
    const head = el("div", "recon-head");
    head.append(badge(label, tone), el("span", "recon-sources", `${left} ↔ ${right}`));
    box.append(head);
    // The tie-out per currency: the difference of the totals is the difference of what didn't match.
    for (const t of d.totals || []) {
      // Balanced means the unmatched rows explain the whole difference; the report states it as a fact.
      const explained = el("span", "recon-explained", t.balanced ? t.difference : "?");
      const tie = t.balanced ? badge("ties out", "ok") : badge("does not tie out", "danger");
      tie.title = "Every row compared is matched or listed as open. This is not a check of account balances: compare the statement's closing balance with the ledger's as well.";
      explained.append(tie);
      const table = gridTable(
        [t.currency || "", left, right, "Difference"],
        [["Total", t.left, t.right, t.difference], ["Unmatched", t.unmatched_left, t.unmatched_right, explained]],
        [1, 2, 3]);
      table.classList.add("recon-tieout");
      box.append(table);
    }
    const rules = Object.entries(c.by_rule || {});
    if (rules.length) {
      const line = el("div", "recon-rules");
      line.append(el("span", "recon-label", "Matched by"));
      for (const [rule, n] of rules) line.append(badge(`${rule} ${n}`, "muted"));
      box.append(line);
    }
    const saved = Boolean(d.report_path && d.report_path.startsWith(".bosun/"));
    // A list longer than a page (the chat gets the first 200 rows): every row stays reachable, a page at a
    // time, from the saved report. makeTable builds the table for a page's rows.
    const paged = (key, makeTable) => {
      const total = d.truncated?.[key];
      const first = makeTable(d[key] || []);
      if (!total) return [first];
      if (!saved) {
        const n = (d[key] || []).length;
        return [first, el("p", "recon-note", `Showing the first ${n} of ${total}: the report wasn't saved, so the rest can't be shown.`)];
      }
      const holder = el("div", "recon-paged");
      holder.append(first);
      const nav = el("div", "recon-pager");
      nav.setAttribute("role", "group");
      nav.setAttribute("aria-label", "Pages");
      const where = el("span", "recon-note");
      where.setAttribute("aria-live", "polite");
      let offset = 0;
      let length = total; // (the latest a page reported: the report can change meanwhile)
      let asked = 0; // the newest request: an older answer that arrives later is dropped
      const size = PAGE;
      const go = async (to) => {
        const mine = ++asked;
        for (const b of nav.querySelectorAll("button")) b.disabled = true;
        const r = await api("reconciliation/page", { report: d.report_path, list: key, offset: to, limit: size });
        if (mine !== asked) return;
        if (r && r.rows) {
          offset = r.offset;
          holder.firstChild.replaceWith(makeTable(r.rows));
          update(r.total, r.rows.length);
        } else update(length, holder.querySelectorAll("tbody tr").length);
      };
      const step = (label, target) => {
        const b = el("button", "btn ghost small", label);
        b.type = "button";
        b.addEventListener("click", () => go(target()));
        return b;
      };
      const firstB = step("First", () => 0);
      const prevB = step("Previous", () => Math.max(0, offset - size));
      const nextB = step("Next", () => offset + size);
      const lastB = step("Last", () => Math.floor((length - 1) / size) * size);
      const update = (n, shown) => {
        length = n;
        where.textContent = `Rows ${(offset + 1).toLocaleString()}–${(offset + shown).toLocaleString()} of ${n.toLocaleString()}`;
        firstB.disabled = prevB.disabled = offset === 0;
        nextB.disabled = lastB.disabled = offset + shown >= n;
      };
      nav.append(where, firstB, prevB, nextB, lastB);
      update(total, (d[key] || []).length);
      return [holder, nav];
    };
    const rejected = d.rejected || [];
    if (rejected.length) {
      box.append(reconSection("Rows not read", c.rejected ?? rejected.length, paged("rejected", (rows) =>
        gridTable(["File", "Row", "Why"], rows.map((r) => [sideName(r.side), r.row, r.reason]), [1])), true));
    }
    const review = d.review || [];
    if (review.length) {
      box.append(reconSection("Needs review", c.review ?? review.length, paged("review", (rows) =>
        gridTable(["Kind", `${left} rows`, `${right} rows`, "Why"],
          rows.map((r) => [badge(REVIEW_KIND[r.kind] || r.kind, "warn"), rowList(r.left), rowList(r.right), r.detail]), [1, 2])), true));
    }
    const unmatched = d.unmatched || [];
    if (unmatched.length) {
      // Rows the rules left open can be matched by hand: tick them on both sides, give the reason.
      const resolvable = Boolean(d.report_path && d.report_path.startsWith(".bosun/") && unmatched.some((e) => e.key));
      const picked = new Map();
      const bar = resolvable ? resolveBar(d, picked, sideName, (next) => box.replaceWith(reconView(next))) : null;
      const pick = (e) => {
        if (!e.key) return "";
        const box_ = el("input");
        box_.type = "checkbox";
        box_.checked = picked.has(e.key);  // (a choice made on another page is kept)
        box_.setAttribute("aria-label", `Choose ${sideName(e.side)} row ${e.row}`);
        box_.addEventListener("change", () => { box_.checked ? picked.set(e.key, e) : picked.delete(e.key); bar.update(); });
        return box_;
      };
      box.append(reconSection("Unmatched", (c.unmatched_left ?? 0) + (c.unmatched_right ?? 0), [
        ...paged("unmatched", (rows) =>
          gridTable([...(resolvable ? [""] : []), "File", "Row", "Date", "Reference", "Amount", ""],
            rows.map((e) => [...(resolvable ? [pick(e)] : []), sideName(e.side), e.row, e.date, e.reference || null,
              money(e.amount, e.currency), e.category === "charge" ? badge("fee or interest", "muted") : ""]),
            resolvable ? [2, 5] : [1, 4])),
        bar?.node], true));
    }
    const matches = d.matches || [];
    if (matches.length) {
      box.append(reconSection("Matched", c.matched_groups ?? matches.length, paged("matches", (rows) =>
        gridTable(["Rule", `${left} rows`, `${right} rows`, "Amount", "References", "Days apart"],
          rows.map((m) => [m.decision ? decided(m.decision, saved ? d.report_path : null, (next) => box.replaceWith(reconView(next))) : m.rule, rowList(m.left), rowList(m.right),
            money(m.amount, m.currency), (m.references || []).join(", "), m.days_apart]), [1, 2, 3, 5])), false));
    }
    for (const n of d.notes || []) box.append(el("p", "recon-note", n));
    if (d.report_path) box.append(el("p", "recon-path", d.report_path));
    return box;
  }

  function diffView(diff) {
    const box = el("div", "out diff");
    for (const ln of diff.split("\n")) {
      if (ln.startsWith("---") || ln.startsWith("+++")) continue;
      box.append(el("span", ln.startsWith("+") ? "a" : ln.startsWith("-") ? "d" : ln.startsWith("@@") ? "h" : "", ln || " "));
    }
    return box;
  }

  function fold(cls, summaryText, iconName, bodyNode, open) {
    const node = el("details", `fold ${cls}`);
    const sum = el("summary");
    sum.append(icon("chev", "chev"), icon(iconName, "state"), el("span", null, summaryText));
    const body = el("div", "fold-body");
    body.append(bodyNode);
    node.append(sum, body);
    node.open = !!open;
    return node;
  }

  // ------------------------------------------------------------------ working indicator

  function showWorking() {
    const t = ensureTurn();
    if (t.working) return;
    const w = el("div", "working");
    const mark = $("welcome").querySelector(".mark").cloneNode(true);
    mark.setAttribute("class", "mark");
    w.append(mark, el("span", "what"), el("span", "t"));
    t.el.append(w);
    t.working = w;
    S.verb = VERBS[Math.floor(Math.random() * VERBS.length)];
    tick();
  }
  function hideWorking() {
    S.turn?.working?.remove();
    if (S.turn) S.turn.working = null;
  }
  function tick() {
    const w = S.turn?.working;
    if (!w) return;
    const secs = (Date.now() - S.turn.started) / 1000;
    w.querySelector(".what").textContent = `${S.activity || S.verb}…`;
    w.querySelector(".t").textContent = `${fmtSecs(secs)} · esc to stop`;
  }
  setInterval(tick, 1000);

  // ------------------------------------------------------------------ approvals

  function approval(ev) {
    closeProse();
    hideWorking();
    const card = el("div", `ask${ev.kind === "plan" ? " plan" : ev.warning ? " warn" : ""}`);
    const head = el("div", "ask-head");
    // The tool's title says where it would run; that is a badge here, not part of the sentence.
    let title = ev.kind === "plan" ? "Ready to start on this plan?" : ev.title || ev.label;
    const where = / \((in|outside) the sandbox\)$/.exec(title);
    if (where) title = title.slice(0, where.index);
    const kind = ev.kind === "plan" ? "Plan" : ["bash", "run_checks"].includes(ev.tool) ? "Command" : ev.diff ? "File change" : "Tool call";
    const titles = el("div", "ask-titles");
    titles.append(el("span", "ask-kind", kind), el("span", "ask-title", title));
    head.append(icon(ev.kind === "plan" ? "plan" : "shield"), titles);
    if (where) head.append(el("span", `badge ${where[1] === "in" ? "ok" : "warn"}`, where[1] === "in" ? "Sandboxed" : "Outside the sandbox"));
    const body = el("div", "ask-body");
    if (ev.kind === "plan") {
      const p = el("div", "prose");
      p.append(md(ev.detail || ""));
      body.append(p);
    } else if (ev.diff) body.append(diffView(ev.diff));
    else if (ev.detail) body.append(el("div", "out", ev.tool === "bash" ? `$ ${ev.detail}` : ev.detail));
    else body.append(el("div", "out", ev.label));
    if (ev.warning) body.append(el("p", "ask-warn", ev.warning));
    const actions = el("div", "ask-actions");
    const btn = (cls, text, choice) => {
      const b = el("button", `btn ${cls}`, text);
      b.type = "button";
      b.addEventListener("click", () => answer(ev.id, choice));
      actions.append(b);
      return b;
    };
    if (ev.kind === "plan") {
      btn("primary", "Start, accepting edits", "plan-auto");
      btn("outline", "Start, asking for each edit", "plan-manual");
      btn("ghost", "Keep planning", "deny");
    } else {
      btn("primary", "Allow", "allow");
      if (ev.always) btn("outline", ev.always.replace(/`/g, ""), "always");
      btn("ghost", "Deny", "deny");
    }
    actions.append(el("span", "ask-hint", ev.kind === "plan" ? "Or type what should change, and press Enter." : "Or reply below to deny it."));
    card.append(head, body, actions);
    put(card);
    S.asks.set(ev.id, card);
    S.pending = ev.id;
    input.placeholder = ev.kind === "plan" ? "What should change in the plan?" : "Tell bosun what to do instead…";
    if (!S.replaying) announce(`bosun needs your approval: ${ev.title}`);
  }

  function approvalDone(ev) {
    S.asks.get(ev.id)?.remove(); // the tool's own row shows what happened next
    S.asks.delete(ev.id);
    if (S.pending === ev.id) {
      S.pending = null;
      setEmpty(!thread.childElementCount);
    }
    if (S.state?.busy && !S.replaying) showWorking();
  }

  async function answer(id, choice, feedback) {
    const ok = await api("approve", { id, choice, feedback: feedback || null });
    if (ok && feedback) input.value = "";
  }

  // ------------------------------------------------------------------ events

  const H = {
    Hello(ev) {
      S.replaying = true;
      thread.replaceChildren();
      Object.assign(S, { turn: null, pending: null });
      S.tools.clear();
      S.asks.clear();
      dirty.clear();
      fillModels(ev.models || []);
      S.templates = ev.templates || [];
      S.domain = null;
      H.State(ev.state);
      for (const e of ev.events) handle(e);
      S.replaying = false;
      for (const d of dirty) d.render();
      dirty.clear();
      if (ev.state.busy) showWorking();
      S.before = ev.before || 0;
      showEarlierRow();
      setEmpty(!thread.childElementCount);
      S.stick = true;
      requestAnimationFrame(follow);
      emit("hello", ev);
    },
    State(st) {
      S.state = st;
      main.classList.toggle("busy", st.busy);
      document.title = st.title && st.title !== "New chat" ? `${st.title} · bosun` : "bosun";
      $("chat-title").textContent = st.title === "New chat" ? "" : st.title;
      const [mi, ml] = MODES[st.mode] || MODES.default;
      const mode = $("mode");
      mode.dataset.mode = st.mode;
      mode.replaceChildren(icon(mi), el("span", null, ml));
      const btn = $("model-btn");
      btn.replaceChildren(el("span", null, st.model.replace(/^claude-/, "")), el("span", "soft", st.effort));
      btn.title = `${st.model} (${st.provider}) · effort ${st.effort}`;
      $("model-input").value = st.model;
      renderEffort(st);
      renderSessions(st);
      renderStarters(st);
      renderStatus(st);
      renderWelcome(st);
      if (!st.busy) { hideWorking(); S.activity = ""; }
      updateSend();
      emit("state", st);
    },
    User(ev) {
      closeProse();
      closeGroup();
      if (S.turn?.working) hideWorking();
      S.turn = null;
      const t = ensureTurn();
      t.el.append(el("div", "user", ev.text));
      if (ev.notes?.length) {
        const notes = el("div", "notes");
        for (const n of ev.notes) notes.append(el("span", `note ${n.level === "warn" ? "warn" : ""}`, n.text));
        t.el.append(notes);
      }
      S.activity = "";
      if (!S.replaying) { showWorking(); S.stick = true; }
    },
    TurnStarted() { S.activity = ""; },
    TextDelta(ev) {
      const t = ensureTurn();
      if (!t.prose) {
        closeGroup();
        t.prose = new Prose(t.el, schedule);
        if (t.working) t.el.append(t.working);
      }
      t.prose.append(ev.text);
      S.activity = "Writing";
    },
    TextEnd() { closeProse(); },
    ThinkingStarted() { S.activity = "Thinking"; },
    ThinkingEnded(ev) {
      S.activity = "";
      const text = (ev.text || "").trim();
      if (!text) return;
      closeProse();
      closeGroup();
      // Claude's progress updates are short: the first line is the summary, the rest folds away.
      // Raw reasoning (OpenAI-compatible models) is long: it folds behind its duration.
      const first = text.split("\n").find((l) => l.trim()).replace(/[*_`#>]/g, "").trim();
      const label = ev.kind === "thinking"
        ? (first.length > 96 ? `${first.slice(0, 95)}…` : first)
        : ev.seconds ? `Reasoned for ${fmtSecs(ev.seconds)}` : "Reasoning";
      put(fold("thinking", label, "spark", el("div", null, text)));
    },
    ToolCallStreaming(ev) { S.activity = `Preparing ${ev.name}`; },
    ToolCallReady(ev) { closeProse(); toolReady(ev); },
    ToolProgress(ev) {
      const t = S.tools.get(ev.id);
      if (!t) return;
      let p = t.body.querySelector(".progress");
      if (!p) t.body.append((p = el("div", "sub progress")));
      p.textContent = ev.text;
    },
    ToolCallFinished(ev) { toolFinished(ev); S.activity = ""; },
    SubagentEvent(ev) {
      const parent = S.tools.get(ev.parent_id);
      const inner = ev.event;
      if (!parent || !inner) return;
      if (inner.type === "ToolCallReady") parent.body.append(el("div", "sub", `${ev.description}: ${inner.label}`));
      else if ((inner.type === "ToolCallFinished" && inner.is_error) || (inner.type === "Notice" && inner.level === "error")) {
        const line = el("div", "sub", `✕ ${inner.summary || inner.text}`);
        line.style.color = "var(--del-ink)";
        parent.body.append(line);
      }
    },
    ServerToolUse(ev) {
      closeProse();
      const g = S.turn?.group || newGroup();
      const node = el("details", "fold tool");
      const sum = el("summary");
      sum.append(icon("chev", "chev"), icon("globe", "state"), el("span", "name", ev.name), el("span", "arg", ev.detail));
      node.append(sum, el("div", "fold-body"));
      g.body.append(node);
      g.tools.push({ node, sum, body: node.lastChild, group: g, name: ev.name, label: `${ev.name}(${ev.detail})`, done: true, err: false });
      single(g);
      groupSummary(g);
    },
    Citation(ev) { ensureTurn().sources.set(ev.source, ev.title); },
    Usage(ev) {
      if (!S.state) return;
      S.state.context = ev.context_tokens / Math.max(1, ev.context_budget);
      S.state.cost = ev.session_cost_usd;
      H.State(S.state);
    },
    Notice(ev) {
      const n = el("div", `notice ${ev.level}`, ev.text);
      if (S.turn) put(n);
      else { S.root.append(n); setEmpty(false); }
    },
    StreamReset(ev) {
      const t = S.turn;
      if (t?.prose) { dirty.delete(t.prose); t.prose.el.remove(); t.prose = null; }
      put(el("div", "notice", `Retrying (${ev.reason})`));
    },
    CompactionStarted() { S.activity = "Compacting the conversation"; showWorking(); },
    CompactionFinished(ev) {
      S.activity = "";
      if (ev.ok) put(el("div", "divider", `Conversation compacted · ${fmtTokens(ev.tokens_before)} tokens → ${fmtTokens(Math.round(ev.summary_chars / 4))}`));
    },
    Compacted() { closeProse(); closeGroup(); S.turn = null; S.root.append(el("div", "divider", "Conversation compacted")); },
    TodosUpdated(ev) { renderTasks(ev.todos || []); },
    ModeChanged(ev) {
      if (S.state) { S.state.mode = ev.mode; H.State(S.state); }
    },
    MemoryRecalled(ev) {
      const list = el("div");
      for (const it of ev.items || []) list.append(el("div", "sub", it));
      put(fold("memo", `Recalled ${ev.count} ${ev.count === 1 ? "memory" : "memories"}`, "memory", list));
    },
    Refusal(ev) {
      closeProse();
      put(el("div", "notice error", `The model declined this request${ev.category ? ` (${ev.category})` : ""}.${ev.explanation ? " " + ev.explanation : ""}`));
    },
    Interrupted() {
      closeProse();
      put(el("div", "notice warning", "Interrupted · tell bosun what to do instead"));
    },
    Approval: approval,
    ApprovalDone: approvalDone,
    IncidentUpdated(ev) {
      if (S.state) S.state.incident = ev.incident && { id: ev.incident.id, title: ev.incident.title, severity: ev.incident.severity, status: ev.incident.status };
      emit("incident", ev.incident);
    },
    SubagentStarted(ev) {
      const t = S.tools.get(ev.parent_id);
      if (t && !t.body.querySelector(".sub-open")) {
        const b = el("button", "link-btn sub-open");
        b.type = "button";
        b.append(icon("open"), el("span", null, "Open the sub-agent's transcript"));
        b.addEventListener("click", () => emit("open-subagent", ev.session_id));
        t.body.prepend(b);
      }
      if (!S.replaying) emit("subagent", ev);
    },
    TurnEnded(ev) {
      const t = S.turn;
      closeProse();
      closeGroup();
      hideWorking();
      if (!t) return;
      if (t.sources.size) {
        const ol = el("ol");
        for (const [src, title] of t.sources) {
          const li = el("li"), href = safeUrl(src);
          if (href) { const a = link(href); a.textContent = title || src; li.append(a); } else li.textContent = title || src;
          ol.append(li);
        }
        t.el.append(fold("sources", `Sources · ${t.sources.size}`, "book", ol));
      }
      if (!ev.replay) announce("bosun finished its reply");
      if (!ev.replay && (ev.seconds >= 30 || ev.tool_calls >= 8)) {
        const cost = S.state?.priced ? ` · $${ev.cost_usd.toFixed(3)}` : "";
        t.el.append(el("div", "footnote", `Worked for ${fmtSecs(ev.seconds)} · ${ev.tool_calls} tool calls${cost}`));
      }
      S.activity = "";
    },
  };

  function handle(ev) {
    const fn = H[ev.type];
    if (fn) fn(ev);
    if (!S.replaying) follow();
    if (!S.replaying && (ev.type === "ToolCallFinished" || ev.type === "TurnEnded")) emit("activity", ev);
  }

  // views.js listens: "hello", "state", "incident", "subagent", "open-subagent", "activity"
  const listeners = {};
  function emit(type, data) {
    for (const fn of listeners[type] || []) {
      try { fn(data); } catch (err) { console.error("bosun: listener failed", err); }
    }
  }

  // Renders stored events (a sub-agent's transcript) into `container` with the chat's own handlers.
  function replayInto(container, events) {
    const saved = { root: S.root, turn: S.turn, pending: S.pending };
    Object.assign(S, { root: container, turn: null, replaying: true });
    try {
      for (const e of events) handle(e);
      closeProse();
    } finally {
      Object.assign(S, saved, { replaying: false });
    }
  }

  // ------------------------------------------------------------------ earlier turns

  // The transcript arrives a page of turns at a time, newest first. A page is rendered by the same
  // handlers into a detached box, then put above what is shown, keeping the reader's place.
  function showEarlierRow() {
    let row = $("earlier");
    if (!S.before) return row?.remove();
    if (!row) {
      row = el("button", "earlier", "Show earlier messages");
      row.id = "earlier";
      row.type = "button";
      row.addEventListener("click", loadEarlier);
    }
    thread.prepend(row);
  }

  async function loadEarlier() {
    const row = $("earlier");
    if (!row || row.disabled) return;
    row.disabled = true;
    const session = S.state.session;
    const data = await api("history", { session, before: S.before });
    row.disabled = false;
    if (!data || !Array.isArray(data.events) || session !== S.state?.session) return;
    const page = document.createDocumentFragment();
    const saved = { root: S.root, turn: S.turn };
    Object.assign(S, { root: page, turn: null, replaying: true });
    try {
      for (const e of data.events) handle(e);
      closeProse();
    } finally {
      Object.assign(S, saved, { replaying: false });
    }
    const height = scroller.scrollHeight;
    row.after(page);
    scroller.scrollTop += scroller.scrollHeight - height; // stay on what you were reading
    S.before = data.before;
    showEarlierRow();
  }

  // ------------------------------------------------------------------ chrome

  // ------------------------------------------------------------------ the domain lens

  // What a pack is about shows where you work: its icon and name in the header, the latest domain result of
  // the chat next to them, where its model runs when it keeps data local, and its playbooks on an empty
  // chat. Everything comes from the pack's own spec, so your packs get the same.
  const PACK_ICON = { ops: "pulse", finance: "list", healthcare: "shield", data: "db", software: "terminal" };
  const packIcon = (p) => PACK_ICON[p?.name] || "box";
  const capital = (s) => s.charAt(0).toUpperCase() + s.slice(1);

  function domainResult(d) {
    if (d?.kind === "checks") {
      const ok = d.status === "passed";
      return { tone: ok ? "ok" : "bad", icon: ok ? "check" : "x", text: `${d.check} ${ok ? "passed" : d.status === "timed_out" ? "timed out" : "failed"}` };
    }
    if (d?.kind === "reconciliation") {
      const c = d.counts || {};
      if (d.status === "reconciled") return { tone: "ok", icon: "check", text: "Reconciled" };
      const open = (c.unmatched_left || 0) + (c.unmatched_right || 0);
      const parts = [open ? `${open} unmatched` : "", c.review ? `${c.review} to review` : ""].filter(Boolean);
      return { tone: d.status === "incomplete" ? "bad" : "warn", icon: "list", text: parts.join(" · ") || (RECON_STATUS[d.status] || [d.status])[0] };
    }
    return null;
  }

  // "Analyse and de-identify clinical data with a local model: bosun refuses ..." -> its first clause.
  function lead(text) {
    const m = /^(.{12,}?)[,.:;](\s|$)/.exec(text || "");
    return `${(m ? m[1] : text || "").trim()}.`;
  }

  function renderPlaybooks(st) {
    const box = $("playbooks");
    const list = st.pack ? (S.templates || []).filter((t) => t.origin === "pack") : [];
    const key = `${st.pack?.name || ""}:${list.map((t) => t.name).join(",")}`;
    if (box.dataset.key !== key) {
      box.dataset.key = key;
      box.replaceChildren(...list.slice(0, 6).map((t) => {
        const b = el("button", "playbook", `/${t.name}`);
        b.type = "button";
        b.title = t.description;
        b.addEventListener("click", () => { input.value = `/${t.name} `; autosize(); input.focus(); });
        return b;
      }));
    }
    box.hidden = !box.childElementCount || !main.classList.contains("empty");
  }

  // The header's status: the pack, its latest domain result, where its model runs, where commands run (the
  // sandbox) and what the chat has used (context, spend).
  function renderStatus(st) {
    const items = [];
    if (st.pack) {
      const p = el("button", "stat domain");
      p.type = "button";
      p.title = `${st.pack.title} pack: open Plugins to change it`;
      p.append(icon(packIcon(st.pack)), el("span", "wide", capital(st.pack.name)));
      p.addEventListener("click", () => window.bosunViews?.showView("plugins"));
      items.push(p);
    }
    if (S.domain) {
      const d = el("button", `stat ${S.domain.tone}`);
      d.type = "button";
      d.title = "Show the result in the chat";
      d.append(icon(S.domain.icon), el("span", null, S.domain.text));
      const t = S.domain.tool;
      d.addEventListener("click", () => {
        t.group.node.open = true;
        t.node.open = true;
        t.node.scrollIntoView({ block: "center", behavior: "smooth" });
      });
      items.push(d);
    }
    const dest = st.destination;
    if (dest?.pack_local) {
      const label = dest.where === "machine" ? "On this machine" : dest.where === "listed" ? "Your server" : "Remote model";
      const r = el("span", `stat ${dest.where === "remote" ? "warn" : "ok"}`);
      r.append(icon(dest.where === "remote" ? "globe" : "shield"), el("span", "wide", label));
      r.title = `This pack keeps its data local; the model runs at ${dest.host}`;
      items.push(r);
    }
    if (st.sandbox) {
      const s = el("span", `stat ${st.sandbox.active ? "ok" : "warn"}`);
      s.append(icon("shield"), el("span", "wide", st.sandbox.active ? "Sandboxed" : "No sandbox"));
      s.title = `Sandbox: ${st.sandbox.summary}`;
      items.push(s);
    }
    const pct = Math.round(st.context * 100);
    const capped = st.priced && st.ceiling != null;
    const hot = pct >= 80 || (capped && st.cost >= 0.8 * st.ceiling);
    const use = el("button", `stat${hot ? " hot" : ""}`);
    use.type = "button";
    use.title = "Context and cost: open the Context panel";
    use.append(el("span", st.priced ? "wide" : null, `${pct}% context`));
    if (st.priced) {
      use.append(el("span", "soft wide", "·"), el("span", null, capped ? `$${st.cost.toFixed(2)} of $${st.ceiling.toFixed(2)}` : `$${st.cost.toFixed(2)}`));
    }
    use.addEventListener("click", () => window.bosunViews?.openPanelTab("context"));
    items.push(use);
    $("status").replaceChildren(...items);
  }

  const MODE_LINE = {
    default: "You approve its edits and commands as it works.",
    "accept-edits": "File edits apply without asking; commands still ask.",
    plan: "Plan mode: bosun looks around and proposes a plan before it changes anything.",
    bypass: "Bypass mode: nothing asks for approval.",
  };
  function renderWelcome(st) {
    const name = (st.project || "").split(/[\\/]/).filter(Boolean).pop() || "this project";
    const pack = st.pack;
    const sub = $("welcome-sub");
    $("welcome").querySelector(".mark").toggleAttribute("hidden", !!pack);
    const tile = $("pack-tile");
    tile.hidden = !pack;
    if (pack) tile.replaceChildren(icon(packIcon(pack)));
    $("greeting").textContent = pack ? pack.title : "What’s the task?";
    // One line: the lead of the pack's description (the header's chips say the rest; the whole text is in
    // the tooltip and on the Plugins page).
    sub.title = pack ? pack.description : "";
    if (pack) sub.replaceChildren(lead(pack.description));
    else sub.replaceChildren("bosun works in ", el("strong", null, name), ". ", MODE_LINE[st.mode] || "");
    renderPlaybooks(st);
  }

  function renderSessions(st) {
    const nav = $("sessions");
    nav.replaceChildren();
    if (!st.sessions.length) nav.append(el("p", "empty", "Your chats in this project will show up here."));
    for (const s of st.sessions) {
      const b = el("button", `side-item${s.id === st.session ? " current" : ""}`);
      b.type = "button";
      b.append(el("span", null, s.title));
      b.title = `${s.title}\n${s.messages} messages · ${new Date(s.updated * 1000).toLocaleString()}`;
      if (s.id === st.session) b.setAttribute("aria-current", "page");
      b.addEventListener("click", async () => {
        if (s.id !== S.state.session && (await api("session/open", { id: s.id }))) closeDrawer();
      });
      nav.append(b);
    }
  }

  function renderEffort(st) {
    const seg = $("effort");
    if (seg.childElementCount !== st.efforts.length) {
      seg.replaceChildren(...st.efforts.map((e) => {
        const b = el("button", null, e);
        b.type = "button";
        b.setAttribute("role", "radio");
        b.addEventListener("click", () => api("effort", { effort: e }));
        return b;
      }));
    }
    for (const b of seg.children) b.setAttribute("aria-checked", String(b.textContent === st.effort));
  }

  function renderStarters(st) {
    const box = $("starters");
    const list = (st.pack && st.pack.starters) || [];
    const key = st.pack ? st.pack.name : "";
    if (box.dataset.pack !== key) {
      box.dataset.pack = key;
      box.replaceChildren();
    }
    box.hidden = !list.length || !main.classList.contains("empty");
    if (!list.length || box.childElementCount) return;
    box.replaceChildren(...list.slice(0, 2).map((t) => {
      const b = el("button", "starter", t);
      b.type = "button";
      b.addEventListener("click", () => { input.value = t; autosize(); input.focus(); });
      return b;
    }));
  }

  const BUILTIN_COMMANDS = [
    { name: "new", description: "Start a new chat", origin: "bosun" },
    { name: "compact", description: "Summarize the conversation to free context [focus]", origin: "bosun" },
    { name: "model", description: "Switch the model [id]", origin: "bosun" },
    { name: "effort", description: "Set the effort [low … max]", origin: "bosun" },
    { name: "mode", description: "Set the permission mode [default, accept-edits, plan, bypass]", origin: "bosun" },
  ];
  const slash = { items: [], index: 0, q: null };
  function updateSlash() {
    const box = $("slash");
    const m = input.value.match(/^\/([\w-]*)$/);
    if (!m) { box.hidden = true; slash.items = []; slash.q = null; return; }
    const q = m[1].toLowerCase();
    if (q !== slash.q) { slash.q = q; slash.index = 0; } // a new query starts at its best match
    // an exact name first (/mode must not pick /model), then the rest in order
    slash.items = [...(S.templates || []), ...BUILTIN_COMMANDS]
      .filter((c) => c.name.startsWith(q))
      .sort((a, b) => (b.name === q) - (a.name === q))
      .slice(0, 8);
    slash.index = Math.min(slash.index, Math.max(0, slash.items.length - 1));
    box.hidden = !slash.items.length;
    box.replaceChildren(...slash.items.map((c, i) => {
      const row = el("button", `slash-item${i === slash.index ? " on" : ""}`);
      row.type = "button";
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(i === slash.index));
      row.append(el("span", "slash-name", `/${c.name}`), el("span", "slash-desc", c.description), el("span", "slash-origin", c.origin));
      row.addEventListener("mousedown", (e) => { e.preventDefault(); pickSlash(i); });
      return row;
    }));
  }
  function pickSlash(i) {
    const c = slash.items[i];
    if (!c) return;
    input.value = `/${c.name} `;
    $("slash").hidden = true;
    slash.items = [];
    autosize();
    input.focus();
  }

  function fillModels(models) {
    $("model-list").replaceChildren(...models.map((m) => { const o = el("option"); o.value = m; return o; }));
  }

  function renderTasks(todos) {
    const box = $("tasks");
    box.hidden = !todos.length;
    if (!todos.length) return;
    const done = todos.filter((t) => t.status === "completed").length;
    const current = todos.find((t) => t.status === "in_progress");
    $("tasks-ring").style.setProperty("--p", String(done / todos.length));
    $("tasks-label").textContent = current ? current.active_form || current.content : done === todos.length ? `All ${todos.length} tasks done` : `${done} of ${todos.length} tasks done`;
    $("tasks-list").replaceChildren(...todos.map((t) => el("li", t.status || "pending", t.content || "")));
  }

  function announce(text) {
    $("live").textContent = "";
    requestAnimationFrame(() => ($("live").textContent = text));
  }

  let toastTimer = 0;
  function toast(text) {
    const t = $("toast");
    t.textContent = text;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (t.hidden = true), 3200);
  }

  async function api(name, body, quiet) {
    try {
      const r = await fetch(`/api/${name}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${TOKEN}` },
        body: JSON.stringify(body || {}),
      });
      if (r.status === 401) { locked(); return false; }
      if (!r.ok) {
        const data = await r.json().catch(() => ({}));
        toast(data.error || `Request failed (${r.status})`);
        return false;
      }
      return (await r.json().catch(() => null)) || true;
    } catch {
      if (!quiet) toast("bosun isn't reachable: is `bosun web` still running?");
      return false;
    }
  }

  // ------------------------------------------------------------------ composer

  function autosize() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, window.innerHeight * 0.4)}px`;
    updateSend();
  }
  function updateSend() {
    $("send").disabled = !S.state?.busy && !input.value.trim();
    $("send").setAttribute("aria-label", S.state?.busy ? "Stop" : "Send");
  }

  async function submit() {
    const text = input.value;
    if (S.pending && text.trim()) return answer(S.pending, "deny", text.trim());
    if (S.state?.busy) {
      if (!text.trim()) return api("interrupt");
      return toast("bosun is still working: press Esc to stop it first");
    }
    if (!text.trim()) return;
    input.value = "";
    autosize();
    sessionStorage.removeItem("bosun-draft");
    S.history.push(text);
    S.hpos = -1;
    if (!(await api("prompt", { text }))) { input.value = text; autosize(); }
  }

  $("composer").addEventListener("submit", (e) => { e.preventDefault(); submit(); });
  input.addEventListener("input", () => { autosize(); updateSlash(); sessionStorage.setItem("bosun-draft", input.value); });
  input.addEventListener("blur", () => setTimeout(() => ($("slash").hidden = true), 120));
  input.addEventListener("keydown", (e) => {
    if (slash.items.length && !$("slash").hidden) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        slash.index = (slash.index + (e.key === "ArrowDown" ? 1 : slash.items.length - 1)) % slash.items.length;
        updateSlash();
        return;
      }
      const typed = slash.items[slash.index] && input.value === `/${slash.items[slash.index].name}`;
      if (e.key === "Enter" && typed && !e.shiftKey && !e.isComposing) {
        $("slash").hidden = true; // the whole command is typed: Enter sends it (falls through to submit)
        slash.items = [];
      } else if ((e.key === "Enter" || e.key === "Tab") && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        pickSlash(slash.index);
        return;
      }
    }
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      submit();
    } else if (e.key === "Tab" && e.shiftKey) {
      e.preventDefault();
      cycleMode();
    } else if (e.key === "ArrowUp" && !input.value && S.history.length) {
      e.preventDefault();
      S.hpos = S.hpos < 0 ? S.history.length - 1 : Math.max(0, S.hpos - 1);
      input.value = S.history[S.hpos];
      autosize();
    }
  });

  function cycleMode() {
    const order = ["default", "accept-edits", "plan"];
    const k = order.indexOf(S.state?.mode);
    api("mode", { mode: order[(k + 1) % order.length] });
  }
  $("mode").addEventListener("click", cycleMode);

  // ------------------------------------------------------------------ model popover

  const pop = $("model-pop");
  function openPop() {
    const b = $("model-btn").getBoundingClientRect(), m = main.getBoundingClientRect();
    pop.hidden = false;
    pop.style.left = `${Math.max(12, Math.min(b.right - m.left - pop.offsetWidth, m.width - pop.offsetWidth - 12))}px`;
    pop.style.top = `${b.top - m.top - pop.offsetHeight - 8}px`;
    $("model-btn").setAttribute("aria-expanded", "true");
    $("model-input").focus();
    $("model-input").select();
  }
  function closePop() {
    pop.hidden = true;
    $("model-btn").setAttribute("aria-expanded", "false");
  }
  $("model-btn").addEventListener("click", () => (pop.hidden ? openPop() : closePop()));
  $("model-input").addEventListener("keydown", async (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      const v = e.target.value.trim();
      if (v && v !== S.state.model && (await api("model", { model: v }))) closePop();
    }
  });
  document.addEventListener("pointerdown", (e) => {
    if (!pop.hidden && !pop.contains(e.target) && !$("model-btn").contains(e.target)) closePop();
  });

  // ------------------------------------------------------------------ sidebar

  const app = $("app");
  const narrow = () => matchMedia("(max-width: 820px)").matches;
  function toggleSide() {
    if (narrow()) { app.classList.toggle("drawer"); $("scrim").hidden = !app.classList.contains("drawer"); return; }
    app.classList.toggle("collapsed");
    localStorage.setItem("bosun-side", app.classList.contains("collapsed") ? "closed" : "open");
  }
  function closeDrawer() { app.classList.remove("drawer"); $("scrim").hidden = true; }
  if (localStorage.getItem("bosun-side") === "closed") app.classList.add("collapsed");
  $("side-toggle").addEventListener("click", toggleSide);
  $("side-open").addEventListener("click", toggleSide);
  $("scrim").addEventListener("click", closeDrawer);
  $("new-chat").addEventListener("click", async () => { if (await api("session/new")) { closeDrawer(); input.focus(); } });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (!$("slash").hidden) { $("slash").hidden = true; slash.items = []; return; }
      if (document.querySelector("dialog[open]")) return; // the dialog closes itself
      if (!pop.hidden) return closePop();
      if (app.classList.contains("drawer")) return closeDrawer();
      if (e.isComposing) return;
      if (S.pending) { e.preventDefault(); answer(S.pending, "deny"); }
      else if (S.state?.busy) { e.preventDefault(); api("interrupt"); }
    } else if (e.key === "." && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      toggleSide();
    } else if (e.key === "/" && document.activeElement === document.body) {
      e.preventDefault();
      input.focus();
    }
  });

  scroller.addEventListener("scroll", () => {
    S.stick = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop < 80;
    $("jump").hidden = S.stick;
  }, { passive: true });
  $("jump").addEventListener("click", () => { S.stick = true; scroller.scrollTo({ top: scroller.scrollHeight, behavior: "smooth" }); });

  // ------------------------------------------------------------------ connection

  function connect() {
    const es = new EventSource(`/api/events?token=${encodeURIComponent(TOKEN)}`);
    es.onopen = () => ($("conn").hidden = true);
    es.onmessage = (m) => {
      try { handle(JSON.parse(m.data)); } catch (err) { console.error("bosun: bad event", err); }
    };
    es.onerror = () => {
      $("conn").hidden = false;
      if (es.readyState !== EventSource.CLOSED) return; // the browser retries by itself
      // Refused outright: a stale token (ping gets the 401 and locks), or bosun stopped (keep trying).
      setTimeout(async () => {
        if (await api("ping", {}, true)) connect();
        else if (document.getElementById("thread")) setTimeout(connect, 3000);
      }, 1500);
    };
  }

  window.bosunApp = Object.freeze({
    api,
    el,
    icon,
    toast,
    md,
    codeBlock,
    reconView,
    fmtSecs,
    fmtTokens,
    replayInto,
    state: () => S.state,
    on(type, fn) { (listeners[type] ||= []).push(fn); },
    insert(text) {
      input.value = input.value ? `${input.value.replace(/\s*$/, "")} ${text} ` : `${text} `;
      autosize();
      input.focus();
    },
    showChat() { emit("show-chat"); },
    closeDrawer,
    narrow,
  });

  input.value = sessionStorage.getItem("bosun-draft") || "";
  autosize();
  setEmpty(true);
  if (TOKEN) {
    connect();
    input.focus();
  } else locked();
}
