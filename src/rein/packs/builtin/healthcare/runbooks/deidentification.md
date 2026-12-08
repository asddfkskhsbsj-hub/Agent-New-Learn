---
title: De-identify a dataset before sharing
triggers: de-identify, deidentify, anonymize, PHI, PII, share data, export patients, HIPAA safe harbor
---
# De-identify a dataset before sharing

Check each field against the Safe Harbor identifier categories:
names; geography smaller than a state (except the first three ZIP digits where allowed); dates other than
the year (birth, admission, discharge, death) and ages over 89; phone and fax numbers; emails; SSNs;
medical record, health plan, account, certificate or license numbers; vehicle and device identifiers;
URLs and IP addresses; biometrics; full-face photos; any other unique code.

1. List the columns and classify each: identifier, quasi-identifier (ZIP, dates, rare diagnoses), or safe.
2. Sample values from free-text columns: they often contain names and dates despite the column name.
3. Propose a treatment per column: drop, generalise (year only, 3-digit ZIP), or pseudonymise with a key
   kept apart from the data.
4. Check for small groups after generalisation (fewer than ~11 records sharing the same quasi-identifiers).
5. Report the plan and the residual risk; apply it only after approval, and never print raw identifiers.
