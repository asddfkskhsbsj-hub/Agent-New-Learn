---
title: Defining and checking a metric
triggers: metric, KPI, revenue, growth, conversion, retention, churn, dashboard, number looks wrong, report
---
# Defining and checking a metric

1. Write the definition down: numerator, denominator, period and timezone, the filters (statuses, test
   accounts, refunds), and the grain it is computed at.
2. Build the query from the grain up. After each join, compare row counts with the driving table: more
   rows means fan-out and double counting.
3. Cross-check with an independent path: the sum of a breakdown equals the total; a count from the source
   table equals the count from the model; last period's value matches the published one.
4. When a published number disagrees, trace it back layer by layer (dashboard, model, staging, source)
   and find the first layer where the numbers diverge.
5. Report the figure with its definition, the query, the cross-check and anything it doesn't cover.
