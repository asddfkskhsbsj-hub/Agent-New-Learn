---
title: Rising HTTP 5xx errors or latency
triggers: 500, 502, 503, 504, bad gateway, gateway timeout, upstream, latency, slow responses, timeout
---
# Rising HTTP 5xx errors or latency

## Confirm and scope
1. `probe http` the failing endpoint and a healthy one: status, latency, which server answers.
2. Which code? 502: the proxy reached a backend that failed or closed the connection. 503: no healthy
   backend, or overload shedding. 504: the backend was too slow. 500: the application itself.
3. All endpoints or one? All hosts or one? Since when? A step change points to a deploy or a
   dependency; a slow rise points to load, a leak or growing data.

## Find the failing layer
4. Proxy or load balancer logs: `log_search` with `pattern="upstream|timed out|refused|reset"` shows
   which backend and why.
5. Backend health: `probe service`/`probe k8s_pods` (restarts, readiness), `probe processes` and
   `probe memory` (saturation), then the application's error log with `log_search level=error`.
6. Dependencies: database, cache, queues, third-party APIs. `probe tcp` and `probe dns` from the
   backend's host; look for pool exhaustion ("too many connections", "pool timeout") in the logs.

## Mitigate (approval; record on the timeline)
- Roll back a recent deploy; scale out if saturated; shed or rate-limit an abusive client; fail over a
  dependency. Verify with `probe http` that the error rate drops.

## Follow up
- Alert on the error ratio, timeouts aligned across layers, capacity headroom.
