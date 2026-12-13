// rein web's entry point. Module order is dependency order: the chat first (it owns the event stream),
// then the layout, then what registers with it. Each module wires its own listeners on import.
import { authenticate } from "./api.js";
import { start } from "./chat.js";
import "./shell.js";
import "./views.js";
import "./panel.js";
import "./settings.js";
import "./workspaces/reconciliation.js";
import "./workspaces/incident.js";

await authenticate();
start();
