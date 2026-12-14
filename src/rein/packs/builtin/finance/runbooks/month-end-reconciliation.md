---
title: Month-end reconciliation
triggers: reconcile, reconciliation, bank statement, ledger, mismatch, difference, month end
---
# Month-end reconciliation

1. Identify both sources, their period (statement dates vs. posting dates), currencies and sign
   conventions. If one records the other's view negated (a ledger's cash account against the bank), set
   `left_negate` or `right_negate`.
2. Run `reconcile` with the period. If it can't find a column, or rejects dates or amounts, set the
   column names, `date_format`, `decimal_separator` or `currency_decimals` (a code ISO 4217 doesn't list)
   and run it again; never edit the source files.
3. Read the result in this order:
   - Rows it could not read: the result is incomplete until they are fixed at the source.
   - Status `no_activity`: neither file has a row in the period, so nothing was compared. An empty export
     or a wrong period looks just like a month without activity: ask which it is, and never call it
     reconciled. A note also names a side that is empty while the other is not.
   - Needs review: `ambiguous` (more than one candidate: the user picks), `partial` (one reference,
     different totals: short payment, discount or fee), `duplicate` (the same reference and amount
     on more rows than dates can pair: a duplicate payment, or a reference used again; the user decides which
     rows belong together), `currency_mismatch`.
   - Unmatched: timing differences (in transit at period end), charges (fees, interest), entries missing
     on one side.
4. The tie-out per currency proves every row is accounted for: left total - right total = unmatched left -
   unmatched right. It is not a balance check: for a bank reconciliation, also compare the statement's
   closing balance with the ledger account's, and say if you couldn't.
5. Report the counts per rule, each open item with its file and row and what would resolve it, and the
   path of the saved report. The user can match open rows by hand in the web UI (the reconciliation
   view: tick the rows, give the reason); you can't, so don't say an item is resolved until a run shows
   it matched (rule `manual`). A decision that no longer fits its rows is listed in the notes.
