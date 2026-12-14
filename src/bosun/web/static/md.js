"use strict";
// Markdown to DOM for bosun web, and the streamed text block. Everything is built from text nodes and
// elements, never from HTML strings. Shared by the page (app.js) and its browser tests.
window.bosunMarkdown = (() => {
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };

  const RE = {
    fence: /^ {0,3}(`{3,}|~{3,})(.*)$/,
    hr: /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/,
    head: /^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/,
    quote: /^ {0,3}>[ ]?/,
    item: /^( *)([-*+]|\d{1,9}[.)])(?:[ \t]+|$)/,
    sep: /^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/,
  };
  const indentOf = (l) => l.length - l.trimStart().length;
  const isBlank = (l) => !l.trim();
  const opener = (l) => { const m = l.match(RE.fence); return m && !(m[1][0] === "`" && m[2].includes("`")) ? m : null; };
  const startsBlock = (l) => !!opener(l) || RE.hr.test(l) || RE.head.test(l) || RE.quote.test(l) || RE.item.test(l);

  function md(src, tight) {
    const frag = document.createDocumentFragment();
    const lines = src.replace(/\r\n?/g, "\n").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      let m;
      if (isBlank(line)) { i++; continue; }
      if ((m = opener(line))) {
        const ch = m[1][0], close = new RegExp(`^ {0,3}${ch === "`" ? "`" : "~"}{${m[1].length},}[ \\t]*$`);
        const body = [];
        for (i++; i < lines.length && !close.test(lines[i]); i++) body.push(lines[i]);
        i++;
        frag.append(codeBlock(body.join("\n"), m[2].trim().split(/\s+/)[0]));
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
    const say = (t) => { copy.textContent = t; setTimeout(() => (copy.textContent = "Copy"), 1400); };
    copy.addEventListener("click", () => {
      // read at click time: a block still streaming has grown since it was created
      const text = c.textContent;
      if (!navigator.clipboard) return say("Select to copy");
      navigator.clipboard.writeText(text).then(() => say("Copied"), () => say("Select to copy"));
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


  // The code fence open after `line`, given the one open before it (null: none). CommonMark's rule, as
  // in mdstream.py: three or more backticks or tildes open a fence (a backtick opener's info string
  // can't contain a backtick); only a bare run of the same character, at least as long, closes it.
  function fenceAfter(fence, line) {
    const s = line.trim();
    if (!fence) {
      const m = s.match(/^(`{3,}|~{3,})(.*)$/);
      return m && !(m[1][0] === "`" && m[2].includes("`")) ? m[1] : null;
    }
    return s.length >= fence.length && s === fence[0].repeat(s.length) ? null : fence;
  }

  // A streamed text block. Finished Markdown blocks (cut at a blank line outside a fence) are rendered
  // once. The unfinished tail is re-rendered on demand, except inside an open code fence: there it is a
  // plain code box whose finished lines are only ever appended, so a long block costs time in
  // proportion to what arrives, not to its size. Each delta is scanned once. finish() renders it whole.
  class Prose {
    constructor(parent, onChange) {
      this.el = el("div", "prose streaming");
      this.tail = el("div");
      this.tail.style.display = "contents";
      this.el.append(this.tail);
      parent.append(this.el);
      this.onChange = onChange || ((p) => p.render());
      this.parts = []; // every delta, for finish()
      this.text = ""; // the unfinished tail's source
      this.line = ""; // the line still arriving
      this.cut = 0; // end of the last blank line outside a fence, in `text`
      this.fence = null; // the open fence's delimiter
      this.fenceAt = 0; // where its opening line starts, in `text`
      this.lang = "";
      this.code = []; // finished code lines not shown yet
      this.live = null; // { partial }: the open code box's text node for the line still arriving
    }

    append(t) {
      const base = this.text.length;
      this.text += t;
      this.parts.push(t);
      let start = 0;
      for (let nl; (nl = t.indexOf("\n", start)) !== -1; start = nl + 1) {
        const line = this.line + t.slice(start, nl);
        this.line = "";
        const was = this.fence;
        this.fence = fenceAfter(was, line);
        const end = base + nl + 1;
        if (!was && this.fence) {
          Object.assign(this, { fenceAt: end - line.length - 1, code: [], live: null });
          this.lang = line.trim().slice(this.fence.length).trim().split(/\s+/)[0];
        } else if (was && this.fence) this.code.push(`${line}\n`);
        else if (!this.fence && !line.trim()) this.cut = end;
      }
      this.line += t.slice(start);
      this.onChange(this);
    }

    render() {
      if (this.cut) {
        this.tail.before(md(this.text.slice(0, this.cut)));
        this.text = this.text.slice(this.cut);
        this.fenceAt -= this.cut;
        this.cut = 0;
        this.live = null;
      }
      if (!this.fence) {
        this.live = null;
        this.code = [];
        this.tail.replaceChildren(md(this.text));
        return;
      }
      if (!this.live) {
        const box = codeBlock("", this.lang);
        const partial = document.createTextNode("");
        box.querySelector("code").append(partial);
        this.tail.replaceChildren(md(this.text.slice(0, this.fenceAt)), box);
        this.live = { partial };
      }
      if (this.code.length) {
        // A new node per render: appendData would copy everything shown so far, every time.
        this.live.partial.before(this.code.join(""));
        this.code = [];
      }
      this.live.partial.data = this.line;
    }

    finish() {
      this.el.classList.remove("streaming");
      this.el.replaceChildren(md(this.parts.join("")));
    }
  }

  return Object.freeze({ md, Prose, fenceAfter, codeBlock, safeUrl, link });
})();
