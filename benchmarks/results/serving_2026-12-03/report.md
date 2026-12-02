# Serving Replay Report

- run: `serving-20261203-040114`
- workload: `tiny-agentic-smoke` sha256 `b0e01f5ba2bdd426edb1581038c54295058736a72942f434adcff049482f04cb`
- protocol: `formal`
- CPU-only mechanism comparison: True
- endpoint: command
- cache state: fresh
- metadata headers: True

## Arm: scheduled

| repeat | n | ok | error | timeout | TTFT(arrival) p50/p99 ms | TTFT(service) p50 ms | ITL p50/p99 ms | E2E(arrival) p99 ms | SLO | goodput req/s | throughput req/s |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 4 | 4 | 0 | 0 | 115.99/142.73 | 114.45 | 32.93/45.18 | 407.15 | 100.0% | 8.37 | 8.37 |
| 2 | 4 | 4 | 0 | 0 | 352.67/424.74 | 346.62 | 67.01/148.26 | 911.76 | 0.0% | 0.00 | 4.21 |
| 3 | 4 | 4 | 0 | 0 | 205.33/245.86 | 204.53 | 51.07/85.03 | 659.07 | 0.0% | 0.00 | 5.68 |

- median run: `serving-20261203-040114-scheduled-3`
- median TTFT(arrival) p50: 205.33 ms; TTFT(service) p50: 204.53 ms

## Arm: serial

| repeat | n | ok | error | timeout | TTFT(arrival) p50/p99 ms | TTFT(service) p50 ms | ITL p50/p99 ms | E2E(arrival) p99 ms | SLO | goodput req/s | throughput req/s |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 4 | 4 | 0 | 0 | 522.09/796.70 | 105.58 | 25.57/70.00 | 1077.70 | 50.0% | 1.61 | 3.23 |
| 2 | 4 | 4 | 0 | 0 | 654.09/901.68 | 96.79 | 26.31/67.10 | 1060.49 | 50.0% | 1.65 | 3.29 |
| 3 | 4 | 4 | 0 | 0 | 370.12/666.88 | 72.48 | 21.69/35.64 | 816.82 | 75.0% | 3.09 | 4.12 |

- median run: `serving-20261203-040114-serial-1`
- median TTFT(arrival) p50: 522.09 ms; TTFT(service) p50: 105.58 ms

## Disclosures

- CPU-only, same-host mechanism comparison; no GPU/kernel/quantization claims.
- `TTFT(arrival)` = queue delay + service TTFT and is the only SLO basis; `TTFT(service)` is reported separately.
- p99 is reference-only when n<100: True.
- priming: False; usage available: True.
