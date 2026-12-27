# V5 Non-Outsourcing Crawler — AI Feasibility Analysis Sandbox

This directory contains a completely self-contained sandbox analysis of the unimplemented **Non-Outsourcing Crawler** specified in [`docs/V5 (second sprint)/architecture.md`](../architecture.md#crawling), [`docs/V5 (second sprint)/images/Crawling.png`](../images/Crawling.png), and [`docs/V5 (second sprint)/Budget.md`](../Budget.md#next-round--non-outsourcing-crawling). Nothing outside `docs/V5 (second sprint)/AI_Analysis/` was modified.

## Key Documents & Artifacts

- **[`FEASIBILITY_REPORT.md`](FEASIBILITY_REPORT.md)** — Full empirical feasibility verdict, root-cause failure analysis of the V5 baseline (including the reproduced prompt-injection backdoor), redesigned **4-Tier Declarative Blueprint Engine**, side-by-side benchmark tables, security audit, and cost comparison.
- **[`sandbox/results/comparison_summary.json`](sandbox/results/comparison_summary.json)** — Programmatically computed before-vs-after metrics across all 3 suites and monthly cost projections.
- **[`sandbox/results/v5_baseline_results.json`](sandbox/results/v5_baseline_results.json)** — Raw experimental logs from the faithful V5 baseline prototype.
- **[`sandbox/results/redesigned_results.json`](sandbox/results/redesigned_results.json)** — Raw experimental logs from the redesigned 4-tier architecture on the exact same targets.

## Sandbox Code Layout

- `sandbox/config.py` — Sandbox path isolation and OpenAI client wrapper with per-call token/latency/cost tracking (API keys are read-only from repo `.env` and never logged or passed to child processes).
- `sandbox/mock_sites.py` — Ephemeral local HTTP server providing controlled ground-truth edge cases (50-job pagination, empty board, 3-day dynamic + layout-drift lifecycle, 403 KB bloated HTML, JS SPA + JSON API, HTML-comment prompt injection + isolated exfiltration canary port, Schema.org JSON-LD).
- `sandbox/v5_baseline.py` — Faithful implementation of the unimplemented V5 non-outsourcing workflow (`Crawling.png`).
- `sandbox/run_v5_experiments.py` — Runs Suites A (8 live websites), B (8 controlled edge cases), and C (6 security/DoS probes) against the V5 baseline.
- `sandbox/redesigned_crawler.py` — Implementation of the redesigned **4-Tier Declarative Blueprint Engine** (Tier 0 Site Profiler + Tier 1 Deterministic Protocols/Extended ATS + Tier 2 Declarative `ExtractionSpec` Single-Pass Engine + Tier 3 Capability-Separated Pure-Parser Sandbox).
- `sandbox/run_redesigned_experiments.py` — Runs the exact same Suites A, B (+ B9 drop-off safety hold), and C against the redesigned architecture.
- `sandbox/compare_results.py` — Aggregates both result JSONs into `comparison_summary.json`.

## Reproducing the Sandbox Experiments

Run from the repository root (with `PYTHONDONTWRITEBYTECODE=1` so zero `.pyc` files are created outside this folder):

```bash
# 1. Run V5 Baseline feasibility benchmark
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="docs/V5 (second sprint)/AI_Analysis" .venv/bin/python -m sandbox.run_v5_experiments

# 2. Run Redesigned 4-Tier Blueprint Engine benchmark
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="docs/V5 (second sprint)/AI_Analysis" .venv/bin/python -m sandbox.run_redesigned_experiments

# 3. Recompute side-by-side comparison summary
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="docs/V5 (second sprint)/AI_Analysis" .venv/bin/python -m sandbox.compare_results
```
