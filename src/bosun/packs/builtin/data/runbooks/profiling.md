---
title: Profiling a table for data quality
triggers: profile, data quality, nulls, duplicates, outliers, anomalies, schema, explore, validate data
---
# Profiling a table for data quality

1. Grain: what one row is, and the key that should be unique. `SELECT COUNT(*), COUNT(DISTINCT key)`.
2. Volume over time: rows per day or month; gaps and sudden jumps point to pipeline failures or backfills.
3. Per column: null count, distinct count, min/max for numbers and dates, top values for categories.
   Impossible values: negative amounts or quantities, dates in the future or before the system existed,
   statuses outside the known set.
4. Keys: duplicates of the primary key (`GROUP BY key HAVING COUNT(*) > 1`), orphaned foreign keys
   (`LEFT JOIN ... WHERE parent.key IS NULL`).
5. Consistency: totals that should agree across tables (order lines vs. order totals), states that should
   be exclusive.
6. Report the findings most serious first, each with its count and the query that shows it.
