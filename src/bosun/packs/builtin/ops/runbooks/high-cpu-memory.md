---
title: High CPU, memory pressure or OOM kills
triggers: high cpu, load average, slow host, memory leak, out of memory, oom-killer, oom-kill, swap, thrashing
---
# High CPU, memory pressure or OOM kills

## Confirm
1. `probe overview`: load against the CPU count (load above the CPU count means queueing), memory and
   swap in use.
2. `probe processes`: who uses the CPU; `probe memory` for available memory and swap.

## Find why
3. OOM kills leave a trace: `probe journal` (no target, since covering the event) and look for
   `Out of memory: Killed process`, which names the process and its memory at the time.
4. One process growing steadily over hours is a leak; a sudden jump follows a request pattern, a batch
   job or a deploy. Compare with the deploy and cron times.
5. High load with low CPU use means processes waiting on I/O: check `probe disk`, network storage,
   and processes in state D: `probe processes` with `state = "D"` (the host's table; a `ps` run with bash
   in the command sandbox sees only the sandbox's own processes).
6. Many short-lived processes (a crash-looping child, a fork bomb from a bad script) show as high load
   with no single busy process: `probe processes` twice, seconds apart.

## Mitigate (approval; record on the timeline)
- Restart the leaking service to buy time (note its memory before), stop a runaway batch job, add a
  replica. Don't kill processes you can't identify.

## Follow up
- Memory limits and alerts, a heap profile of the leaking service, capacity for the batch schedule.
