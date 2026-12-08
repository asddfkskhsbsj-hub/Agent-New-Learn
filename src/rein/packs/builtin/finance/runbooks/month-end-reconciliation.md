---
title: Month-end reconciliation
triggers: reconcile, reconciliation, bank statement, ledger, mismatch, difference, month end
---
# Month-end reconciliation

1. Identify both sources and their periods (statement dates vs. posting dates) and currencies.
2. Normalise: dates to one format, amounts to signed decimals in minor units, descriptions trimmed.
3. Match in passes, recording which rule matched each pair:
   exact (date, amount, reference) → amount and reference within ±3 days → amount only, unique in window.
4. List the unmatched items on each side, grouped: timing differences (in transit at period end),
   duplicates, reversals, fees and interest, missing entries.
5. Prove it: opening balance + matched + explained differences = closing balance on both sides.
6. Report the totals per group and the items needing action, with their source rows.
