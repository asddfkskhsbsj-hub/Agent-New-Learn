// The page's layout. One of three things fills the main area:
//   chat       the conversation, full width (planning, discussion, review);
//   workspace  a domain pack's workbench (its work objects and their states), with the agent docked on
//              the right, collapsible, and told what is selected;
//   view       a page about the project (Projects, Artifacts, Library, Plugins).
// A project whose pack has a workspace opens in it; plain chat is one click away (and remembered).
// Views and workspaces register here; this module imports none of them.
import { api, app, emit, on } from "./api.js";
import { focusInput } from "./chat.js";
import { $, basename, button, h, icon } from "./dom.js";

const appEl = $("app"), view = $("view"), ws = $("workspace"), chat = $("chat");
const views = {}; // name -> async render(container)
const workspaces = {}; // name -> { title, icon, mount(container, ctx), unmount() }
let mode = "chat", current = null, mounted = null;

export function registerView(name, render) { views[name] = render; }
export function registerWorkspace(name, spec) { workspaces[name] = spec; }
export const currentView = () => (mode === "view" ? current : null);
export const narrow = () => matchMedia("(max-width: 820px)").matches;

const available = () => (app.state?.workspaces || []).filter((n) => workspaces[n]);
const layoutKey = () => `rein-layout:${app.state?.project || ""}`;

function setMode(next, name) {
  if (mounted && (next !== "workspace" || name !== mounted.name)) {
    workspaces[mounted.name]?.unmount?.();
    $("bar-slot").replaceChildren();
    mounted = null;
  }
  mode = next;
  current = name || null;
  appEl.dataset.mode = next;
  view.hidden = next !== "view";
  ws.hidden = next !== "workspace";
  // Beside a workspace the bar carries the workspace's own title and actions; the chat's title is the chat's.
  $("bar-slot").hidden = next !== "workspace";
  $("chat-title").hidden = next === "workspace";
  chat.hidden = next === "view";
  for (const b of document.querySelectorAll(".side-nav [data-view]")) b.classList.toggle("current", next === "view" && b.dataset.view === name);
  for (const b of document.querySelectorAll(".side-nav [data-workspace]")) b.classList.toggle("current", next === "workspace" && b.dataset.workspace === name);
  if (next === "view") document.body.dataset.view = name; else delete document.body.dataset.view;
  renderSwitch();
  closeDrawer();
  emit("layout", { mode: next, name });
}

export function showChat(remember = true) {
  if (remember && available().length) localStorage.setItem(layoutKey(), "chat");
  setMode("chat");
}

export async function showView(name) {
  setMode("view", name);
  view.replaceChildren(h("div", { class: "view-inner" }, h("div", { class: "loading" }, "Loading…")));
  await views[name](view);
}

// Open a workspace; `ctx` (optional) says what to show in it, such as { report: path }.
export function showWorkspace(name, ctx) {
  const spec = workspaces[name];
  if (!spec || !available().includes(name)) return showChat(false);
  localStorage.setItem(layoutKey(), "workspace");
  if (mounted?.name === name) { if (ctx) spec.show?.(ctx); return setMode("workspace", name); }
  setMode("workspace", name);
  mounted = { name };
  spec.mount(ws, { ...ctx, bar: $("bar-slot") });
}

// Where a project starts: its workspace, unless you chose the chat there last time.
export function home() {
  const [first] = available();
  if (first && localStorage.getItem(layoutKey()) !== "chat") showWorkspace(first);
  else showChat(false);
}

// Where the agent is: home, with the dock open if that is a workspace (attaching a file, asking about a row).
export function showAgent() {
  home();
  if (mode === "workspace") dock(true);
  else focusInput();
}

// ---------------------------------------------------------------------------- header: workspace / chat

function renderSwitch() {
  const box = $("layout-switch");
  const [first] = available();
  box.hidden = !first;
  if (!first) return;
  const spec = workspaces[first];
  // Icons only (the sidebar's top row): each says what it shows to assistive tech and on hover.
  const item = (on_, label, ic, go) => h("button", { type: "button", role: "radio", "aria-checked": String(on_), "aria-label": label, title: label, onclick: go }, icon(ic));
  box.replaceChildren(
    item(mode === "workspace", spec.title, spec.icon, () => showWorkspace(first)),
    item(mode === "chat", "Chat", "chat", () => showChat()));
  $("dock-toggle").hidden = mode !== "workspace";
}

// The agent beside a workspace: collapsible to give the work the whole width. Below 1100px it floats over
// the work, so there it starts closed and its state is remembered apart from the wide layout's.
const floating = () => matchMedia("(max-width: 1100px)").matches;
const dockKey = () => (floating() ? "rein-dock-narrow" : "rein-dock");
function dock(open, focus = true) {
  appEl.classList.toggle("dock-closed", !open);
  $("dock-toggle").setAttribute("aria-expanded", String(open));
  $("dock-toggle").title = open ? "Hide the agent (Ctrl+J)" : "Show the agent (Ctrl+J)";
  localStorage.setItem(dockKey(), open ? "open" : "closed");
  if (open && focus && mode === "workspace") focusInput();
}
function restoreDock() {
  const saved = localStorage.getItem(dockKey());
  dock(saved ? saved === "open" : !floating(), false);
}
$("dock-toggle").addEventListener("click", () => dock(appEl.classList.contains("dock-closed")));
matchMedia("(max-width: 1100px)").addEventListener("change", restoreDock);
restoreDock();

// ---------------------------------------------------------------------------- sidebar

function renderWorkspaceNav() {
  const nav = $("workspace-nav");
  const names = available();
  nav.hidden = !names.length;
  nav.replaceChildren(...names.map((n) =>
    h("button", { class: `side-item${mode === "workspace" && current === n ? " current" : ""}`, type: "button", "data-workspace": n, onclick: () => showWorkspace(n) },
      icon(workspaces[n].icon), h("span", null, workspaces[n].title))));
}

function toggleSide() {
  if (narrow()) { appEl.classList.toggle("drawer"); $("scrim").hidden = !appEl.classList.contains("drawer"); return; }
  appEl.classList.toggle("collapsed");
  localStorage.setItem("rein-side", appEl.classList.contains("collapsed") ? "closed" : "open");
}
export function closeDrawer() { appEl.classList.remove("drawer"); $("scrim").hidden = true; }
if (localStorage.getItem("rein-side") === "closed") appEl.classList.add("collapsed");
$("side-toggle").addEventListener("click", toggleSide);
$("side-open").addEventListener("click", toggleSide);
$("scrim").addEventListener("click", closeDrawer);
$("new-chat").addEventListener("click", async () => {
  if (await api("session/new")) { if (mode === "view") home(); closeDrawer(); focusInput(); }
});
for (const b of document.querySelectorAll(".side-nav [data-view]")) b.addEventListener("click", () => showView(b.dataset.view));
// A chat picked from Recents opens where the agent is shown: beside the workspace, or full width.
on("chat-opened", () => { if (mode === "view") home(); closeDrawer(); });

// ---------------------------------------------------------------------------- project switcher

const menu = $("project-menu");
function closeMenu() {
  menu.hidden = true;
  $("project-btn").setAttribute("aria-expanded", "false");
}
async function openProject(path) {
  if (await api("project/open", { path })) { closeMenu(); closeDrawer(); return true; }
  return false;
}
export { openProject };

function openMenu() {
  const r = $("project-btn").getBoundingClientRect();
  menu.style.left = `${r.left}px`;
  menu.style.top = `${r.bottom + 6}px`;
  menu.style.width = `${Math.max(r.width, 260)}px`;
  const items = (app.state?.projects || []).map((p) =>
    h("button", {
      class: `menu-item${p.active ? " on" : ""}`, type: "button", role: "menuitem", title: p.path, disabled: !p.exists && !p.active,
      onclick: () => (p.active ? closeMenu() : openProject(p.path)),
    },
    h("span", { class: "project-ico small" }, p.name.slice(0, 1).toUpperCase()),
    h("span", { class: "menu-text" }, h("span", null, p.name), h("span", { class: "menu-sub" }, p.exists ? p.path : "folder not found")),
    p.busy ? h("span", { class: "dot busy", title: "A turn is running" }) : null,
    p.active ? icon("check", "menu-check") : null));
  const field = h("input", { class: "menu-input", placeholder: "/path/to/folder", spellcheck: "false", "aria-label": "Folder to add" });
  const add = () => (field.value.trim() ? openProject(field.value.trim()) : field.focus());
  field.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); add(); } });
  menu.replaceChildren(
    ...items,
    h("div", { class: "menu-sep" }),
    h("div", { class: "menu-add" }, field, button("Add", add, "btn primary small")),
    h("button", { class: "menu-item quiet", type: "button", role: "menuitem", onclick: () => { closeMenu(); showView("projects"); } }, icon("folder"), h("span", null, "Manage projects")));
  menu.hidden = false;
  $("project-btn").setAttribute("aria-expanded", "true");
}
$("project-btn").addEventListener("click", () => (menu.hidden ? openMenu() : closeMenu()));
document.addEventListener("pointerdown", (e) => {
  if (!menu.hidden && !menu.contains(e.target) && !$("project-btn").contains(e.target)) closeMenu();
});

function renderProjectButton(st) {
  const active = (st.projects || []).find((p) => p.active);
  const name = active ? active.name : basename(st.project);
  $("project-name").textContent = name;
  $("project-pack").textContent = st.pack ? st.pack.title : "No domain pack";
  $("project-ico").textContent = name.slice(0, 1).toUpperCase();
  $("project-btn").title = st.project;
}

// ---------------------------------------------------------------------------- following the state

let project = null, wsKey = "";
on("hello", (ev) => {
  // A Hello comes on connect, on a project switch, and on a rebuilt runtime (a new pack): the layout
  // follows the project, and a workspace that no longer exists closes.
  // A view stays open when only the pack changed (you chose it on the Plugins page).
  const key = (ev.state.workspaces || []).join(",");
  const switched = ev.state.project !== project;
  const reshaped = key !== wsKey;
  project = ev.state.project;
  wsKey = key;
  renderWorkspaceNav();
  if (switched || (reshaped && mode !== "view")) home();
  else if (mode === "workspace" && !available().includes(current)) home();
  else renderSwitch();
});
on("state", (st) => { renderProjectButton(st); renderWorkspaceNav(); });
on("open-workspace", ({ name, ...ctx }) => showWorkspace(name, ctx));
on("show-home", home);

// ---------------------------------------------------------------------------- keys

// Capture phase: when Esc closes a menu or the drawer, nothing else acts on it (the chat's Esc stops
// a turn).
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!menu.hidden) { closeMenu(); e.stopPropagation(); }
  else if (appEl.classList.contains("drawer")) { closeDrawer(); e.stopPropagation(); }
}, true);
document.addEventListener("keydown", (e) => {
  const mod = e.ctrlKey || e.metaKey;
  if (e.key === "." && mod) { e.preventDefault(); toggleSide(); }
  else if (e.key.toLowerCase() === "j" && mod && mode === "workspace") { e.preventDefault(); dock(appEl.classList.contains("dock-closed")); }
  else if (e.key === "/" && !mod && document.activeElement === document.body) { e.preventDefault(); focusInput(); }
});
