# Comic Sol Studio — performance report (native gateway)

Measured on the migration host (aarch64 Linux VPS) against the pinned
native `comic-sol` binary (`ENGINE_COMMIT` pin) with the offline fixture
suite. Numbers are wall-clock medians over repeated gateway calls; they
characterize the Python↔native NDJSON boundary, not provider latency.

## Method

`tools/benchmark_gateway.py` imports one canonical one-page handoff
project (1 page, 1 panel, 1 reference) and times gateway operations.
Reproduce:

```bash
COMIC_SOL_BIN=/path/to/comic-sol PYTHONPATH=. \
    python tools/benchmark_gateway.py --iterations 50
```

## Results (1-page / 1-panel fixture, 50 iterations)

| Operation | Median | Min | Max |
| --- | ---: | ---: | ---: |
| Gateway open (`studio.meta` + client spawn) | — | — | 50.7 ms |
| Import handoff archive | — | — | 34.8 ms |
| `project.snapshot` | 0.85 ms | 0.81 | 1.07 |
| `project.read_plan` | 2.28 ms | 2.06 | 2.79 |
| `project.planning_input` | 0.89 ms | 0.83 | 1.08 |
| `project.run_qa` | 2.60 ms | 2.35 | 3.05 |
| `handoff.prepare_generation` | — | — | 8.28 ms |
| `handoff.submit_raster` (repeat attempts) | 5.84 ms | — | — |
| `project.export` (archive) | — | — | 7.67 ms |

Peak RSS (`VmHWM`):

- Python process: ≈58.7 MB
- Native `comic-sol studio` child: ≈8.1 MB

Durable data root after import + export: ≈120 KB.

## Coverage notes

- **VERIFIED:** 1-page project lifecycle timings and RSS above.
- **PARTIAL:** `accepted_raster` was exercised but the fixture's single
  generation request is a reference job, for which canonical acceptance
  is not applicable; panel-job acceptance is covered by the test suite
  (`test_projects.py`, 45 tests) rather than timed here.
- **NOT TESTED:** 4-page, 10-page, and larger projects. The fixture
  corpus is one-page; multi-page fixtures were not built during this
  phase. The native engine's own four-page/twelve-panel stress test and
  Sunlight Courier replay passed in Phase 1 engine verification
  (GitHub Actions run 52717527026).
- CPU utilization was not sampled; operations are I/O- and
  validation-bound at these sizes.
