---
title: A flaky or order-dependent test
triggers: flaky, intermittent, sometimes fails, passes locally, fails in CI, random, timing, order dependent
---
# A flaky or order-dependent test

1. Reproduce the flake: run the test repeatedly (a loop, or the runner's repeat option) and alone vs. in
   the full suite. Note the failure rate.
2. Classify the cause: time (sleeps, clocks, timeouts), ordering (shared state, globals, a database or files
   left behind), concurrency (races, unawaited tasks), the environment (network, locale, timezone, paths),
   randomness (unseeded data, assumptions about set or dict order).
3. Fix the cause: wait on a condition instead of sleeping, isolate state per test, seed randomness, inject
   the clock. Don't add retries or raise a timeout to hide it.
4. Prove it: run the test many times and the whole suite; report the failure rate before and after.
