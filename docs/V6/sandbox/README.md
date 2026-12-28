# V6 sandbox findings

The crawler design is feasible on these snapshots, with a recovery gap in the prototype. Run `.venv/bin/python -B docs/V6/sandbox/replay.py` from the repository root. The replay is offline and imports the existing Greenhouse extractor. Verification, SQLite checkpointing and set-based inventory reconciliation are experimental models. The final negative control prints a failure without raising so the full observations remain available.

## Public cases captured December 27, 2026

- [Mozilla Greenhouse](https://boards-api.greenhouse.io/v1/boards/mozilla/jobs) returned 129 distinct jobs matching its total. Broken titles, wrong scope, contradictory evidence and unexplained drops were injected into these records. The 50% drop threshold is an experiment assumption.
- [Python.org HTML](https://www.python.org/jobs/) listed 17 jobs and its [RSS feed](https://www.python.org/jobs/feed/rss/) listed 20. IDs 8135, 8136 and 8139 appeared only in RSS. Neither source alone established coverage. The replay explicitly marks both as unproven.
- [37signals](https://37signals.com/jobs/) stated it had no openings. [Spotify](https://www.lifeatspotify.com/jobs) displayed zero while loading. [Lever](https://api.lever.co/v0/postings/lever?mode=json) returned an empty array without board evidence. Only 37signals qualified as confirmed empty. The Spotify case covers initial HTML only.
- [Arbeitnow](https://www.arbeitnow.com/api/job-board-api?page=1) pages 1–3 produced 900 unique URLs. Snapshots retain titles, URLs, slugs and paging metadata. The initial single-domain rule rejected 600 regional links. Explicitly including the four regional domains for offline comparison gave PARTIAL because page 4 was pending. Independently validate regional destinations before permitting live requests.

## Recovery gap

Restoring after page 1 and replaying page 3 preserved all 900 IDs. Replaying the older page 2 then moved the checkpoint from page 4 back to page 3. Require an atomic check of run ID, blueprint version and expected current request before advancing the checkpoint. Ignore stale deliveries. Repeat with concurrent workers before deployment.

The existing crawler suite passed 25 tests on a disposable socket-only MySQL instance after the default local connection failed. See regression.txt. No application database or outbound mail was used. The prototype does not establish live discovery, browser rendering, repair, production transaction guarantees, notification delivery or cloud readiness.
