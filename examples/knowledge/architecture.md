# Ledgerly Billing Service — Architecture

Ledgerly is the internal billing service that turns usage events into invoices.

## Components

### Ingest API
The ingest API accepts usage events over HTTPS at `POST /v1/events`. Each event carries an
`account_id`, a `meter` name, a `quantity` and an idempotency key. Events are written to the
`usage_events` Kafka topic with the account id as the partition key, which keeps every account's
events ordered.

### Rater
The rater consumes `usage_events`, looks up the account's price plan and writes rated line items to
PostgreSQL. Price plans are cached for 60 seconds. Rating is idempotent: a duplicate idempotency key
is detected through a unique index on `(account_id, idempotency_key)` and silently skipped.

### Invoicer
The invoicer runs nightly at 02:00 UTC. It closes the billing period for accounts whose period ended,
sums the rated line items, applies credits and taxes, and renders the invoice PDF. Invoices are
immutable once finalized; corrections are issued as credit notes.

## Data stores
- **PostgreSQL 16** holds accounts, price plans, rated line items and invoices.
- **Kafka** buffers raw usage events for 7 days.
- **S3** stores rendered invoice PDFs under `invoices/{year}/{month}/{invoice_id}.pdf`.

## Retry policy
Calls from the rater to the tax provider use exponential backoff starting at 200 ms, doubling up to
a maximum of 5 attempts, with full jitter. After the final attempt the line item is parked in the
`rating_dead_letter` table and an alert fires in the `#billing-oncall` channel.
