# Ledgerly On-Call Runbook

## Invoice run failed
1. Check the invoicer logs in Grafana (dashboard "Ledgerly / Invoicer").
2. If the failure is a tax-provider timeout, re-run only the affected accounts:
   `ledgerctl invoice rerun --period 2026-10 --accounts-from failed.csv`.
3. Never re-run the whole period: finalized invoices are immutable and a full re-run creates
   duplicate drafts that must be voided by hand.

## Dead-letter queue is growing
Line items land in `rating_dead_letter` after five failed tax lookups. Drain it with
`ledgerctl dlq replay --max 500` once the tax provider is healthy. Replays are idempotent.

## Kafka consumer lag
Consumer lag above 50,000 events on `usage_events` pages the on-call engineer. Usual causes are a slow
PostgreSQL write path or a deploy that reset consumer offsets. Scale the rater deployment to at most
12 replicas; the topic has 12 partitions, so more replicas sit idle.

## Escalation
Primary on-call owns the first 30 minutes. Escalate to the billing tech lead if customer invoices are
at risk of missing the 06:00 UTC email window.
