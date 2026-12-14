---
title: Changing a pipeline or running a backfill
triggers: pipeline, ETL, ELT, backfill, reprocess, migration, dbt, airflow, job failed, late data, idempotent
---
# Changing a pipeline or running a backfill

1. Find the failing or changed step and its inputs and outputs. Reproduce on a small range first.
2. Make the step idempotent: write by partition with replace or merge on a key, never a blind append, so a
   re-run gives the same result.
3. Plan the backfill: the exact range, its order (upstream first), the expected row counts, and how long
   it takes. Get the user's approval for anything that writes.
4. Verify per partition: row counts and a few totals before and after, no duplicate keys, downstream
   models rebuilt.
5. Report what ran, on which range, and the verification results.
