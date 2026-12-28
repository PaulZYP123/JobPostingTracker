# V6_Serverful

Restored from [private Google Cloud Storage](https://console.cloud.google.com/storage/browser/jobalerts-vm-7429-version-backups/V6_Serverful?project=jobalerts-vm-7429) on 2026-12-28 at 01:54 UTC. Object generation 1798422691464993 contains 310,423,975 bytes. Public access prevention and bucket versioning are enabled.

The primary source is b329c83, the last committed V6 VM implementation. The separate startup-source tree is a6a239b, checked out when the old scheduler started at 18:57:25 UTC on December 27. The exact uncommitted files loaded at startup are unknown. This application backup excludes credentials, subscriber records, live databases and VM disks.

## Restore

Run from a fresh directory as an unprivileged Linux x86-64 user. The host needs Python 3.12 with venv, PostgreSQL 16 server and client binaries, Redis server and Chromium system libraries. The archive includes Python wheels, Node, an npm cache, Chromium headless shell, systemd references and installation instructions.

```bash
gcloud storage cp 'gs://jobalerts-vm-7429-version-backups/V6_Serverful/V6_Serverful.tar.gz#1798422691464993' .
echo '3e241b818f854d431ac332418df4580fa883cac17b477b585503a779a5a24948  V6_Serverful.tar.gz' | sha256sum -c - &&
tar -xzf V6_Serverful.tar.gz &&
cd V6_Serverful &&
env -i HOME="$HOME" PATH="/usr/local/bin:/usr/bin:/bin" bash verify-restore.sh
```

## Evidence

The downloaded archive matched SHA-256 and all 2,864 file checks. Both scheduler health checks passed with background scheduling disabled. Each revision passed 10 scheduler tests against isolated PostgreSQL. The V6 tree passed 138 additional tests and 7 frontend tests, and the production frontend build succeeded. No live sends or production database restores were performed.

## Performance baseline

The archive includes query definitions and CSV files for the last VM process from 2026-12-27 18:57:25 to 2026-12-28 01:23:00 UTC. The e2-medium VM used PostgreSQL 16 on db-f1-micro. There were 28 crawls across four slots, 24 partial and four failed, and 15 digest tasks with no new jobs. Compare duration by outcome and inventory coverage. These measurements do not establish successful email delivery latency.
