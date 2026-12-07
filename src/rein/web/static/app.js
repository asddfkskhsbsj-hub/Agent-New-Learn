"use strict";
// rein web client. Everything the model or a tool produced is inserted as text (textContent or created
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

  // ------------------------------------------------------------------ markdown (safe DOM)

  const RE = {
    fence: /^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`]*)/,
    hr: /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/,
    head: /^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/,
    quote: /^ {0,3}>[ ]?/,
    item: /^( *)([-*+]|\d{1,9}[.)])(?:[ \t]+|$)/,
    sep: /^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/,
  };
  const indentOf = (l) => l.length - l.trimStart().length;
  const isBlank = (l) => !l.trim();
  const startsBlock = (l) => RE.fence.test(l) || RE.hr.test(l) || RE.head.test(l) || RE.quote.test(l) || RE.item.test(l);

  function md(src, tight) {
    const frag = document.createDocumentFragment();
    const lines = src.replace(/\r\n?/g, "\n").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      let m;
      if (isBlank(line)) { i++; continue; }
      if ((m = line.match(RE.fence))) {
        const ch = m[1][0], close = new RegExp(`^ {0,3}${ch === "`" ? "`" : "~"}{${m[1].length},}[ \\t]*$`);
        const body = [];
        for (i++; i < lines.length && !close.test(lines[i]); i++) body.push(lines[i]);
        i++;
        frag.append(codeBlock(body.join("\n"), m[2] || ""));
      } else if ((m = line.match(RE.head))) {
        frag.append(inline(m[2], el(`h${m[1].length}`)));
        i++;
      } else if (RE.hr.test(line)) {
        frag.append(el("hr"));
        i++;
      } else if (line.includes("|") && i + 1 < lines.length && RE.sep.test(lines[i + 1]) && lines[i + 1].includes("-")) {
        i = table(lines, i, frag);
      } else if (RE.quote.test(line)) {
        const body = [];
        while (i < lines.length && !isBlank(lines[i]) && (RE.quote.test(lines[i]) || !startsBlock(lines[i]))) {
          body.push(lines[i].replace(RE.quote, ""));
          i++;
        }
        const q = el("blockquote");
        q.append(md(body.join("\n")));
        frag.append(q);
      } else if (RE.item.test(line)) {
        i = list(lines, i, frag);
      } else {
        const body = [line];
        for (i++; i < lines.length && !isBlank(lines[i]) && !startsBlock(lines[i]); i++) body.push(lines[i]);
        if (tight) frag.append(inline(body.join("\n"), document.createDocumentFragment()));
        else frag.append(inline(body.join("\n"), el("p")));
      }
    }
    return frag;
  }

  function list(lines, i, frag) {
    const first = lines[i].match(RE.item);
    const base = first[1].length, ordered = /\d/.test(first[2]);
    const out = el(ordered ? "ol" : "ul");
    if (ordered && parseInt(first[2], 10) !== 1) out.start = parseInt(first[2], 10);
    const items = [];
    let loose = false;
    while (i < lines.length) {
      const m = lines[i].match(RE.item);
      if (!m || m[1].length < base || m[1].length > base + 3 || /\d/.test(m[2]) !== ordered) break;
      const offset = Math.min(m[0].length, base + 4);
      const body = [lines[i].slice(m[0].length)];
      let j = i + 1;
      for (; j < lines.length; j++) {
        const l = lines[j];
        if (isBlank(l)) {
          const next = lines.slice(j + 1).find((x) => !isBlank(x));
          if (next === undefined || indentOf(next) <= base) break;
          body.push("");
          continue;
        }
        if (indentOf(l) > base) body.push(l.slice(Math.min(indentOf(l), offset)));
        else if (!startsBlock(l) && !isBlank(lines[j - 1])) body.push(l); // lazy continuation
        else break;
      }
      items.push(body);
      i = j;
      if (i < lines.length && isBlank(lines[i])) {
        const k = lines.slice(i).findIndex((x) => !isBlank(x));
        const next = k < 0 ? undefined : lines[i + k];
        const nm = next && next.match(RE.item);
        if (nm && nm[1].length >= base && nm[1].length <= base + 3 && /\d/.test(nm[2]) === ordered) {
          loose = true;
          i += k;
        }
      }
    }
    for (const body of items) {
      if (body.slice(0, -1).some(isBlank)) loose = true;
      const li = el("li");
      li.append(md(body.join("\n"), !loose));
      out.append(li);
    }
    frag.append(out);
    return i;
  }

  function table(lines, i, frag) {
    const cells = (l) => l.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
    const head = cells(lines[i]);
    const align = cells(lines[i + 1]).map((c) => (c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : ""));
    const wrap = el("div", "table"), t = el("table"), thead = el("thead"), tr = el("tr"), tbody = el("tbody");
    head.forEach((c, k) => { const th = inline(c, el("th")); if (align[k]) th.style.textAlign = align[k]; tr.append(th); });
    thead.append(tr);
    for (i += 2; i < lines.length && lines[i].includes("|") && !isBlank(lines[i]); i++) {
      const row = el("tr"), vals = cells(lines[i]);
      head.forEach((_, k) => { const td = inline(vals[k] || "", el("td")); if (align[k]) td.style.textAlign = align[k]; row.append(td); });
      tbody.append(row);
    }
    t.append(thead, tbody);
    wrap.append(t);
    frag.append(wrap);
    return i;
  }

  function codeBlock(code, lang) {
    const box = el("div", "code"), head = el("div", "code-head"), pre = el("pre"), c = el("code", null, code);
    const copy = el("button", "copy", "Copy");
    copy.type = "button";
    copy.addEventListener("click", () => {
      navigator.clipboard?.writeText(code).then(
        () => { copy.textContent = "Copied"; setTimeout(() => (copy.textContent = "Copy"), 1400); },
        () => toast("Couldn't copy: select the text instead"),
      );
    });
    head.append(el("span", null, lang || "text"), copy);
    pre.append(c);
    box.append(head, pre);
    return box;
  }

  const INLINE = /\\([\\`*_{}[\]()#+\-.!|~>])|(`+)([^`]|[\s\S]*?[^`])\2(?!`)|!?\[([^\]\n]+)\]\(<?([^)\s>]+)>?(?:[ \t]+"[^"\n]*")?\)|(https?:\/\/[^\s<>()]*[^\s<>().,;:!?'"\]*_])|(\*\*|__)(?=\S)([\s\S]*?\S)\7|~~(?=\S)([\s\S]*?\S)~~|(\*|_)(?=[^\s*_])([\s\S]*?[^\s\\])\10|( {2,}|\\)\n/g;

  function safeUrl(u) {
    try {
      const url = new URL(u);
      return ["http:", "https:", "mailto:"].includes(url.protocol) ? url.href : null;
    } catch {
      return null;
    }
  }

  function link(href, text) {
    const a = el("a");
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return typeof text === "string" ? inline(text, a, true) : a;
  }

  function inline(text, into, noLinks) {
    const re = new RegExp(INLINE.source, "g");
    let last = 0, m;
    const push = (s) => s && into.append(document.createTextNode(s));
    while ((m = re.exec(text))) {
      const word = /\w/;
      if (m[10] === "_" && (word.test(text[m.index - 1] || "") || word.test(text[re.lastIndex] || ""))) {
        re.lastIndex = m.index + 1; // snake_case, not emphasis
        continue;
      }
      if (m[7] === "__" && word.test(text[m.index - 1] || "")) { re.lastIndex = m.index + 2; continue; }
      push(text.slice(last, m.index));
      last = re.lastIndex;
      if (m[1] !== undefined) push(m[1]);
      else if (m[2] !== undefined) into.append(el("code", null, m[3].replace(/^ (.*) $/, "$1")));
      else if (m[4] !== undefined) {
        const href = !noLinks && !m[0].startsWith("!") && safeUrl(m[5]);
        if (href) into.append(link(href, m[4]));
        else push(m[0].startsWith("!") ? `[image: ${m[4]}]` : m[4]);
      } else if (m[6] !== undefined) {
        const href = !noLinks && safeUrl(m[6]);
        if (href) { const a = link(href); a.textContent = m[6]; into.append(a); } else push(m[6]);
      } else if (m[7] !== undefined) into.append(inline(m[8], el("strong"), noLinks));
      else if (m[9] !== undefined) into.append(inline(m[9], el("del"), noLinks));
      else if (m[10] !== undefined) into.append(inline(m[11], el("em"), noLinks));
      else into.append(el("br"));
    }
    push(text.slice(last));
    return into;
  }

  // A streamed text block: finished Markdown blocks (cut at a blank line outside a fence) are rendered
  // once; only the unfinished tail is re-rendered, at most once per frame. finish() renders it whole.
  class Prose {
    constructor(parent) {
      this.el = el("div", "prose streaming");
      this.tail = el("div");
      this.tail.style.display = "contents";
      this.el.append(this.tail);
      parent.append(this.el);
      Object.assign(this, { text: "", done: 0, scan: 0, fence: false, cut: 0 });
    }
    append(t) {
      this.text += t;
      for (let nl; (nl = this.text.indexOf("\n", this.scan)) !== -1; ) {
        const line = this.text.slice(this.scan, nl).trim();
        if (/^(`{3,}|~{3,})/.test(line)) this.fence = !this.fence;
        this.scan = nl + 1;
        if (!line && !this.fence) this.cut = this.scan;
      }
      schedule(this);
    }
    render() {
      if (this.cut > this.done) {
        this.tail.before(md(this.text.slice(this.done, this.cut)));
        this.done = this.cut;
      }
      this.tail.replaceChildren(md(this.text.slice(this.done)));
    }
    finish() {
      dirty.delete(this);
      this.el.classList.remove("streaming");
      this.el.replaceChildren(md(this.text));
    }
  }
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
    stick: true,
    activity: "",
    history: [],
    hpos: -1,
  };
  const thread = $("thread"), scroller = $("scroll"), main = document.querySelector(".main"), input = $("input");

  // The link rein prints carries the token in its fragment (never sent to a server). It is kept in
  // localStorage, which is per origin, port included; a cookie would go to every localhost port.
  const TOKEN = (() => {
    const m = location.hash.match(/(?:^#|&)token=([A-Za-z0-9_-]+)/);
    if (m) {
      localStorage.setItem("rein-token", m[1]);
      history.replaceState(null, "", location.pathname + location.search);
    }
    return localStorage.getItem("rein-token") || "";
  })();

  function locked() {
    localStorage.removeItem("rein-token");
    const box = el("main", "locked");
    const mark = $("welcome").querySelector(".mark").cloneNode(true);
    box.append(
      mark,
      el("p", "greeting", "Open the link rein printed"),
      el("p", null, "This page controls an agent on your computer, so it opens only from the private link shown where you ran rein web. Links from an earlier run stop working when rein restarts."),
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
      thread.append(t);
      S.turn = { el: t, prose: null, group: null, working: null, sources: new Map(), started: Date.now() };
      setEmpty(false);
    }
    return S.turn;
  }

  function closeProse() {
    if (S.turn?.prose) { S.turn.prose.finish(); S.turn.prose = null; }
  }
  function closeGroup() {
    if (S.turn?.group) { S.turn.group.node.open = false; S.turn.group = null; }
  }

  function setEmpty(empty) {
    main.classList.toggle("empty", empty);
    $("welcome").hidden = !empty;
    if (!S.pending) input.placeholder = empty ? "How can I help you today?" : "Reply to rein…";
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
    const s = JSON.stringify(inp, null, 2);
    return s && s !== "{}" ? (s.length > 2400 ? s.slice(0, 2400) + "\n…" : s) : null;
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
    if (ev.summary) t.body.append(el("div", "summary", ev.summary));
    if (ev.display?.kind === "diff" && ev.display.diff) t.body.append(diffView(ev.display.diff));
    else if (ev.preview) t.body.append(el("div", "out", ev.preview));
    groupSummary(t.group);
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
    const card = el("div", "ask");
    const head = el("div", "ask-head");
    head.append(icon(ev.kind === "plan" ? "plan" : "shield"), el("span", null, ev.kind === "plan" ? "Ready to start on this plan?" : ev.title));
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
    const hint = el("p", "ask-hint", ev.kind === "plan" ? "Or type what should change, and press Enter." : "Or type what rein should do instead, and press Enter to deny with it.");
    card.append(head, body, actions, hint);
    put(card);
    S.asks.set(ev.id, card);
    S.pending = ev.id;
    input.placeholder = ev.kind === "plan" ? "What should change in the plan?" : "Tell rein what to do instead…";
    if (!S.replaying) announce(`rein needs your approval: ${ev.title}`);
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
      H.State(ev.state);
      for (const e of ev.events) handle(e);
      S.replaying = false;
      for (const d of dirty) d.render();
      dirty.clear();
      if (ev.state.busy) showWorking();
      setEmpty(!thread.childElementCount);
      S.stick = true;
      requestAnimationFrame(follow);
    },
    State(st) {
      S.state = st;
      main.classList.toggle("busy", st.busy);
      document.title = st.title && st.title !== "New chat" ? `${st.title} · rein` : "rein";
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
      const name = st.project.split(/[\\/]/).filter(Boolean).pop() || st.project;
      $("project-name").textContent = name;
      $("project").title = st.project;
      const meta = $("meta");
      const pct = Math.round(st.context * 100);
      const ctx = el("span", pct >= 80 ? "hot" : "", `${pct}% context`);
      meta.replaceChildren(ctx);
      if (st.priced) meta.append(el("span", null, `$${st.cost.toFixed(2)}`));
      if (!st.busy) { hideWorking(); S.activity = ""; }
      updateSend();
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
        t.prose = new Prose(t.el);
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
      else { thread.append(n); setEmpty(false); }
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
    Compacted() { closeProse(); closeGroup(); S.turn = null; thread.append(el("div", "divider", "Conversation compacted")); },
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
      put(el("div", "notice warning", "Interrupted · tell rein what to do instead"));
    },
    Approval: approval,
    ApprovalDone: approvalDone,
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
      if (!ev.replay) announce("rein finished its reply");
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
  }

  // ------------------------------------------------------------------ chrome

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
    $("tasks-label").textContent = current ? current.content : done === todos.length ? `All ${todos.length} tasks done` : `${done} of ${todos.length} tasks done`;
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
      return true;
    } catch {
      if (!quiet) toast("rein isn't reachable: is `rein web` still running?");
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
      return toast("rein is still working: press Esc to stop it first");
    }
    if (!text.trim()) return;
    input.value = "";
    autosize();
    sessionStorage.removeItem("rein-draft");
    S.history.push(text);
    S.hpos = -1;
    if (!(await api("prompt", { text }))) { input.value = text; autosize(); }
  }

  $("composer").addEventListener("submit", (e) => { e.preventDefault(); submit(); });
  input.addEventListener("input", () => { autosize(); sessionStorage.setItem("rein-draft", input.value); });
  input.addEventListener("keydown", (e) => {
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
    localStorage.setItem("rein-side", app.classList.contains("collapsed") ? "closed" : "open");
  }
  function closeDrawer() { app.classList.remove("drawer"); $("scrim").hidden = true; }
  if (localStorage.getItem("rein-side") === "closed") app.classList.add("collapsed");
  $("side-toggle").addEventListener("click", toggleSide);
  $("side-open").addEventListener("click", toggleSide);
  $("scrim").addEventListener("click", closeDrawer);
  $("new-chat").addEventListener("click", async () => { if (await api("session/new")) { closeDrawer(); input.focus(); } });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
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
      try { handle(JSON.parse(m.data)); } catch (err) { console.error("rein: bad event", err); }
    };
    es.onerror = () => {
      $("conn").hidden = false;
      if (es.readyState !== EventSource.CLOSED) return; // the browser retries by itself
      // Refused outright: a stale token (ping gets the 401 and locks), or rein stopped (keep trying).
      setTimeout(async () => {
        if (await api("ping", {}, true)) connect();
        else if (document.getElementById("thread")) setTimeout(connect, 3000);
      }, 1500);
    };
  }

  input.value = sessionStorage.getItem("rein-draft") || "";
  autosize();
  setEmpty(true);
  if (TOKEN) {
    connect();
    input.focus();
  } else locked();
}
