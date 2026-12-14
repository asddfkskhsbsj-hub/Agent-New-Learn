---
title: Upgrading a dependency
triggers: upgrade, update dependency, bump, version, deprecation, vulnerability, CVE, lockfile
---
# Upgrading a dependency

1. Baseline: run the full checks on the current version.
2. Read the changelog between the two versions for breaking changes, removed APIs and changed defaults.
   Grep the project for every API it uses from the package.
3. Change one dependency at a time, in the manifest and the lockfile together, with the project's package
   manager (it asks for approval: it downloads code and may run install scripts).
4. Fix what breaks; prefer the library's documented replacement over a workaround.
5. Run the full checks. Report the version change, what in the changelog matters here, what you changed
   because of it, and the check results.
