# What happens when a worker disappears?

[Recovery test](../distributed.py) · [Recovery timings](results.json)

Each of 50 runs commits 25 URLs and a continuation, then loses its second lease through forced expiry. A replacement reads the checkpoint and claims the second batch. The old worker attempts to commit a sentinel URL. The replacement commits the remaining 25 URLs. The test verifies the exact final URL set and completed status.

All 50 replacements finished and all 50 stale writes were rejected. Recovery timing starts after forced expiry and includes the checkpoint read, reclaim, stale write attempt and replacement commit. It excludes failure detection, lease expiry time, worker startup and queue redelivery. Use it to describe database recovery work only.
