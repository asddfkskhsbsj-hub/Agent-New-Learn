// Talking to rein: the private token, POST /api/*, the toast and screen-reader line, and the page's
// event bus. Modules never import each other to notify: they `emit` and `on` here.
import { $, el } from "./dom.js";

// The link rein prints carries the token in its fragment (never sent to a server). A browser rein starts
// itself gets a one-time launch code instead (a program's command line is readable by every user of the
// machine), traded here for the token once. The token is kept in localStorage, which is per origin, port
// included; a cookie would go to every localhost port.
export let TOKEN = "";
export async function authenticate() {
  const m = location.hash.match(/(?:^#|&)(token|launch)=([A-Za-z0-9_-]+)/);
  if (m) history.replaceState(null, "", location.pathname + location.search);
  if (m?.[1] === "token") localStorage.setItem("rein-token", m[2]);
  else if (m) {
    try {
      const r = await fetch("/api/launch", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code: m[2] }) });
      if (r.ok) localStorage.setItem("rein-token", (await r.json()).token);
    } catch { /* (rein is gone: the page says how to open it) */ }
  }
  TOKEN = localStorage.getItem("rein-token") || "";
  return TOKEN;
}

// What every module reads: the active project's State (see rein.web.controller.WebController.state).
export const app = { state: null };

export function locked() {
  localStorage.removeItem("rein-token");
  const mark = document.querySelector(".mark.big")?.cloneNode(true);
  const box = el("main", "locked");
  box.append(
    ...(mark ? [mark] : []),
    el("p", "greeting", "Open the link rein printed"),
    el("p", null, "This page controls an agent on your computer, so it opens only from the private link shown where you ran rein web. Links from an earlier run stop working when rein restarts."),
  );
  document.body.replaceChildren(box);
}

let toastTimer = 0;
export function toast(text) {
  const t = $("toast");
  if (!t) return;
  t.textContent = text;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 3200);
}

export function announce(text) {
  const live = $("live");
  if (!live) return;
  live.textContent = "";
  requestAnimationFrame(() => (live.textContent = text));
}

// POST /api/<name>. Resolves to the JSON answer (or true), or false after telling the user why.
export async function api(name, body, quiet) {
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
    if (!quiet) toast("rein isn't reachable: is `rein web` still running?");
    return false;
  }
}

// ---------------------------------------------------------------------------- the event bus
// Events: "hello" (a tab's fresh start), "state", "incident", "subagent", "open-subagent", "activity"
// (a tool call or turn finished), "layout" (the shell changed what is shown), "selection" (a workspace's
// selection changed: the agent pane shows it and sends it with the next prompt).

const listeners = {};
export function on(type, fn) { (listeners[type] ||= []).push(fn); }
export function emit(type, data) {
  for (const fn of listeners[type] || []) {
    try { fn(data); } catch (err) { console.error(`rein: a ${type} listener failed`, err); }
  }
}
