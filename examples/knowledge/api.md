# Ledgerly Public API

## Authentication
All requests use a bearer token issued per workspace. Tokens are scoped (`events:write`,
`invoices:read`) and expire after 90 days. Rotate tokens from the admin console.

## Rate limits
The ingest endpoint accepts 2,000 events per second per workspace, with bursts up to 5,000.
Requests over the limit receive HTTP 429 with a `Retry-After` header in seconds.

## Endpoints

### POST /v1/events
Submit up to 500 usage events per request. Each event needs an idempotency key; resubmitting the same
key within 30 days returns `200` without double counting.

### GET /v1/invoices/{id}
Returns invoice metadata and a pre-signed PDF URL valid for 15 minutes.

### GET /v1/accounts/{id}/usage
Returns rated usage for the current billing period, grouped by meter.
