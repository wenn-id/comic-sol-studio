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

## Multi-page projects (native starter fixtures)

Two-page projects were built with `comic-sol init --starter
dialogue-two-page` (4 panels, 4 reference jobs) and `--starter
action-focused` (6 panels, 3 reference jobs). The identity pack and
per-subject prompts were derived with the shared fixture helpers, then
`handoff prepare`/`handoff export` produced real `.comic-sol-handoff`
archives that were imported through `EngineGateway` exactly like the
one-page case. Every ready job in each phase was submitted a
size-matched PNG and accepted; phases ran reference → panel.

| Project | Reference jobs | Panel jobs | Panel submit median | Panel accept median | Peak RSS (Py + native) | Data root |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 2 pages / 4 panels | 4 | 4 | 172.4 ms | ~84 ms | 66.6 MB + 21.3 MB | ≈408 KB |
| 2 pages / 6 panels | 3 | 6 | 123.2 ms | ~45–97 ms | 67.1 MB + 21.8 MB | ≈411 KB |

Read paths on the completed multi-page projects stayed flat:
`snapshot` ≈1.1 ms, `read_plan` ≈4.1 ms, `run_qa` ≈28 ms median.

## Coverage notes

- **VERIFIED:** 1-page project lifecycle timings and RSS above; 2-page
  projects at two panel densities with the full reference→panel raster
  pipeline driven through the gateway.
- **PARTIAL:** `accepted_raster` on reference jobs returns
  `ProjectUnavailableError` by design (references have no canonical
  panel raster); panel-job acceptance is timed above.
- **NOT TESTED:** 4-page and 10-page projects. The engine CLI caps
  `--page-count` at 4 and ships no 4-page starter; no canonical
  4-page fixture exists offline. The native engine's own
  four-page/twelve-panel stress test and Sunlight Courier replay
  passed in Phase 1 engine verification
  (GitHub Actions run 52717527026).
- CPU utilization was not sampled; operations are I/O- and
  validation-bound at these sizes.
