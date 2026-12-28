"""Print aggregate values from saved samples without starting any services."""
import json
from pathlib import Path
from statistics import median

def read(name):
    return json.loads((Path(__file__).parent / name / "results.json").read_text())

for key in ("runs", "input_rows", "staged_rows"):
    print(key, sum(r[key] for r in read("volume")))
for workers in [1, 4, 8]:
    print(workers, "workers")
    for dataset, metrics in [("throughput", ["runs_per_second", "staged_rows_per_second"]),
                             ("tail_latency", ["p50_ms", "p95_ms", "p99_ms"])]:
        rows = [r for r in read(dataset) if r["workers"] == workers]
        for key in metrics:
            values = [r[key] for r in rows]
            print(key, median(values), values)
races = read("lease_contention")
print("single winners", races["winners_by_round"].count(1), "of", len(races["winners_by_round"]))
print({k:v for k,v in read("checkpoint_recovery").items() if k != "samples_ms"})
for row in read("retry_amplification"):
    print(row)
