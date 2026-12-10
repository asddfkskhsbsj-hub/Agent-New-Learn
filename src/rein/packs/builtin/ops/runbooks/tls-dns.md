---
title: DNS resolution or TLS certificate failures
triggers: dns, could not resolve, NXDOMAIN, name resolution, certificate expired, x509, ssl handshake, tls, self signed
---
# DNS resolution or TLS certificate failures

## DNS
1. `probe dns` the failing name from the affected host, and a known-good name: is resolution broken
   in general or for this name only?
2. Only this name: a deleted or changed record, a typo in config, a split-horizon (internal vs. public)
   difference. Only this host: its resolver configuration (`cat /etc/resolv.conf`), a local cache.
3. Intermittent: one of several resolvers failing; compare repeated `probe dns` results.

## TLS
4. `probe http` the URL: the error names the problem (expired, unknown issuer, name mismatch).
5. Expiry and chain, read-only:
   `echo | openssl s_client -connect host:443 -servername host 2>/dev/null | openssl x509 -noout -dates -issuer -subject`
   (approval: it opens a connection).
6. A certificate renewed on disk but still served old: the server wasn't reloaded.

## Mitigate (approval; record on the timeline)
- Reload the server after a renewal; restore the record; point the resolver at a working server.

## Follow up
- Expiry alerts 30 days ahead, automated renewal with a reload hook, DNS changes reviewed like code.
