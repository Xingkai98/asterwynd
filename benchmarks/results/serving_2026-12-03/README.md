# Serving replay evidence — 2026-12-03

CPU-only protocol evidence for `agentic-serving-bench` (issue #341). This is **not** an engine-benefit claim: n=4 requests, one tiny random model, one host, and high repeat variance. It proves the fresh-endpoint replay protocol, the arrival-based vs service-based split, and that raw per-repeat data is preserved.

## Provenance

- Command (run from the worktree root on 2026-12-03, 4 vCPU / no GPU):

  ```bash
  python -m agent.main benchmark-serving \
    --workload benchmarks/serving-workloads/smoke.json \
    --endpoint-command "env PYTHONPATH=<nanoserve-repo-root> python -m nanoserve.server --tiny --port {port} --max-model-len 2048" \
    --repeats 3 --baseline serial --runs-dir /tmp/serving-formal-final
  ```

- `PYTHONPATH` must point at a NanoServe source checkout so `python -m nanoserve.server` is importable; replace `<nanoserve-repo-root>` with that path.
- Workload: `benchmarks/serving-workloads/smoke.json` (`tiny-agentic-smoke`), 4 requests x 8 output tokens, `max_in_flight=4`, SLO `ttft=500ms / tpot=50ms / e2el=5000ms`; sha256 `b0e01f5ba2bdd426edb1581038c54295058736a72942f434adcff049482f04cb`.
- Endpoint: NanoServe `--tiny`, a fresh process group per repeat; all 6 repeats reported `freshness=fresh`, `protocol_status=formal`, priming=false, usage available.
- Raw artifacts copied verbatim from `/tmp/serving-formal-final/serving-20261203-040114/`:
  - `report.json` / `report.md` — run-level report (all repeats + medians);
  - `<arm>/repeat-<n>/requests.jsonl` — raw per-request timings/ITL/usage/status;
  - `<arm>/repeat-<n>/summary.json` — per-repeat metrics.

## Median-run numbers (arrival-based SLO basis)

| arm | arrival TTFT p50 | service TTFT p50 | ITL p50 | SLO attainment | goodput req/s | throughput req/s |
|---|---|---|---|---|---|---|
| scheduled (median rep3) | 205.3 ms | 204.5 ms | 51.1 ms | 0% | 0.00 | 5.68 |
| serial (median rep1) | 522.1 ms | 105.6 ms | 25.6 ms | 50% | 1.61 | 3.23 |

Scheduled arrival TTFT p50 across repeats: 116.0 / 352.7 / 205.3 ms; serial: 522.1 / 654.1 / 370.1 ms.

## Reading the numbers

- The serial arm has **lower service TTFT** (105.6 ms vs 204.5 ms) but its queue delay raises **arrival TTFT** to 522.1 ms. That is exactly why the SLO uses `queue_delay + service TTFT` instead of send-based service TTFT.
- Variance is large (scheduled SLO 100% / 0% / 0%; serial 50% / 50% / 75%) because n=4 and the host was shared. p99 values in `report.json` are reference-only.
- Do not compare these numbers across hardware, providers, models, or GPU runs; do not cite them as a serving-engine improvement.

Full contract and metric definitions: [docs/agentic-serving.md](../../../docs/agentic-serving.md). Interview framing: [docs/interview-script/agentic-serving.md](../../../docs/interview-script/agentic-serving.md).
