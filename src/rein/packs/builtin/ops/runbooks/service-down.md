---
title: Service down, failing or restarting
triggers: service down, crash, restart loop, failed unit, connection refused, 502, 503, not responding
---
# Service down, failing or restarting

## Confirm
1. `probe failed_units` and `probe service` (target = the unit): state, since when, exit code, the last
   log lines. `activating (auto-restart)` with a short uptime means a restart loop.
2. Is it listening? `probe ports`; from outside its host, `probe tcp host:port` or `probe http URL`.

## Find why
3. `probe journal` for the unit with `since` covering the first failure, then `log_search` on the
   service's own log directory with `level=error`: the first error after start is usually the cause,
   the later ones its consequences.
4. Common causes, in rough order: a bad config or deploy just before the failure; a dependency down
   (database, cache, DNS: `probe dns`, `probe tcp`); out of memory (`probe memory`; the journal says
   `oom-kill`); port already in use; disk full (`probe disk`); expired certificate; permissions after
   a change of user or path.
5. Find the most recent change: deploy time vs. first failure (journal), `git log` of its config repo.

## Mitigate (approval; record on the timeline)
- If a deploy or config change preceded it: roll back first, investigate after.
- Restart one instance only after the cause is understood or to restore service with the user's OK.

## Follow up
- Health checks that catch it earlier, start-up validation of the config, the dependency's timeout.
