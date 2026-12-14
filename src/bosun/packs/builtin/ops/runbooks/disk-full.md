---
title: Disk full or filling up
triggers: no space left on device, disk full, ENOSPC, inodes, filesystem 100%, write failed
---
# Disk full or filling up

## Confirm
1. `probe disk`: which filesystem is full, by space or by inodes (both are listed). A filesystem with
   free space but 100% inodes fails the same way.
2. `probe overview`: is it the root filesystem, the data volume, or the one the project is on.

## Find what grew
3. Largest directories, one level at a time (read-only, approved as `du`):
   `du -xh --max-depth=1 /var 2>/dev/null | sort -h | tail -15`, then descend into the biggest.
4. Usual suspects: `/var/log` (unrotated or debug logs), container data (`docker system df`),
   journal (`journalctl --disk-usage`), core dumps, `/tmp`, database WAL/binlogs, build caches.
5. Space held by deleted files: a process still writing to a deleted log keeps the space.
   `lsof +L1` (approval) lists them; the space returns when that process restarts or reopens its log.
6. Is it still growing? Repeat `probe disk` a minute apart and compare.

## Mitigate (each needs approval; record each on the timeline)
- Compress or remove rotated logs (`*.gz`, `*.1`), never the file a process has open.
- `journalctl --vacuum-size=500M`; `docker image prune` (not `system prune -a` without asking).
- Truncate a runaway log in place (`: > file`) rather than deleting it.

## Follow up
- Log rotation and retention for the offender, an alert at 80% use, and the cause of the growth.
