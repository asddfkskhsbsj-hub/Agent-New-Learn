---
title: Refactoring safely
triggers: refactor, restructure, clean up, extract, rename, simplify, duplicate code, split module
---
# Refactoring safely

1. Baseline: run the full checks. If anything fails, stop and report it; refactoring on red hides breakage.
2. Pin the behaviour: if the code to move has no tests, write characterization tests first (inputs and the
   outputs it gives today, including errors).
3. Work in small steps that each keep the checks green: extract, move, rename, inline. Run the affected
   tests after each step.
4. Don't change behaviour in the same change: no bug fixes, features, or changed messages or outputs. Note
   what you find and do it separately.
5. Grep for every caller before renaming or changing a signature, including dynamic uses (strings,
   reflection, config files, templates).
6. Finish with the full checks and a summary of what moved where.
