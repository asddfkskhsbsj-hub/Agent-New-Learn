---
title: Kubernetes pod in CrashLoopBackOff or not ready
triggers: CrashLoopBackOff, ImagePullBackOff, ErrImagePull, OOMKilled, Pending, not ready, readiness probe failed, evicted
---
# Kubernetes pod in CrashLoopBackOff or not ready

## Confirm
1. `probe k8s_pods` (namespace): status, restarts, age, node.
2. `probe k8s_describe` (pod): the Events at the bottom and the Last State of each container
   (reason, exit code, finished at).

## Read the reason
- `OOMKilled` / exit 137: memory limit too low or a leak. Compare usage with the limit.
- Exit 1 and a quick restart: the application fails at start: `probe k8s_logs` with `previous=true` shows
  the crashed container's last output (the current one may not have logged yet).
- `ImagePullBackOff`: wrong tag, missing registry credentials, registry down.
- `Pending`: no node fits (resources, taints, node selector) or a volume can't attach: see Events.
- Readiness or liveness probe failed: the endpoint, port or timeout doesn't match the application's
  start time; a liveness probe that is too strict causes restart loops by itself.
3. `probe k8s_events` for the namespace: scheduling, volume and node problems around the same time.
4. What changed: the deployment's image and config (`kubectl rollout history`, approval).

## Mitigate (approval; record on the timeline)
- `kubectl rollout undo` to the last good revision when a rollout caused it.
- Raise a memory limit only with evidence (OOMKilled) and say what it costs.

## Follow up
- Startup probes for slow starters, resource requests from real usage, alerts on restart counts.
