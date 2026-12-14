---
title: Reviewing a change
triggers: review, pull request, PR, diff, code review, merge, changes
---
# Reviewing a change

Read-only throughout. Gather: `git diff` (and `--staged`), `git log --oneline -n 20`, the full files around
each hunk (read_file), the tests that cover them.

Look for, in this order:
1. Correctness: inverted or off-by-one conditions, unhandled None/empty/zero, wrong units, integer and float
   edge cases, an API used against its contract, state left inconsistent on an error path.
2. Security: injection (SQL, shell, path, template), credentials in code or logs, a missing authorization
   check (can a user reach another user's object by its id?), unsafe deserialization, open redirects.
3. Data and concurrency: lost updates, missing transactions, races on shared state, non-idempotent retries,
   migrations that lock tables or can't be rolled back.
4. Failure handling: exceptions swallowed, network calls without timeouts, errors that lose their cause,
   logs that can't locate the problem.
5. Tests: does a test fail without the change? Are the edge cases above covered?
6. Maintainability: names, duplication, a module reaching into another's internals.

Report each finding as: severity, file:line, the triggering case, the consequence, a concrete fix. Then
what you checked and found sound. Don't list nits a formatter would fix.
