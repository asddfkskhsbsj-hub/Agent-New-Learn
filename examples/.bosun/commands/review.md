---
description: Review the current git diff for bugs, risks and missing tests
---
Review the uncommitted changes in this repository (`git diff` and `git diff --staged`).

Focus on correctness first: logic errors, unhandled edge cases, broken error handling, concurrency or
resource leaks, and security problems. Then note missing or weak tests. Skip style nits unless they hide a bug.

For each finding give the location as `path:line`, what is wrong, a concrete failure scenario, and the fix.
Order findings by severity. If the diff looks correct, say so and explain what you checked.

Extra focus from the user (may be empty): $ARGUMENTS
