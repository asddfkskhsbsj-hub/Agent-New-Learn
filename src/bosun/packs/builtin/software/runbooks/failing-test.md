---
title: A failing test or a reported bug
triggers: failing test, test fails, broken, bug, regression, exception, traceback, error, crash, wrong result
---
# A failing test or a reported bug

1. Reproduce. Run the narrowest check that shows it (`run_checks` with `args` set to the test file or
   `-k name`). No reproduction, no fix: if it doesn't fail, find out which input, environment or order
   makes it fail.
2. Read the failure from the bottom up: the assertion or exception, then the first frame in project code.
   Compare the expected and actual values; one of them is wrong, and it may be the test.
3. Find when it broke if that is cheap: `git log -p -- <file>`, or `git bisect` with the test as the oracle.
4. Name the root cause in one sentence (the condition, the code that mishandles it, why). A fix for a
   symptom (a retry, a broad except, a special case for the test's input) is not a fix.
5. Fix it with the smallest change; add a test that fails before the fix.
6. Run the test, then the whole suite, lint and typecheck. Report the cause, the change and the evidence.
