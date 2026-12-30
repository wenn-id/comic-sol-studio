"""Resource-aware benchmark for the native Studio gateway boundary.

Drives one imported handoff project through the measurable gateway
operations and reports wall-clock latency plus peak RSS for both the
Python process and the pinned ``comic-sol studio`` child. Offline and
credential-free; uses the shared engine fixtures for canonical projects.

Usage:
    COMIC_SOL_BIN=/path/to/comic-sol PYTHONPATH=. \
        python tools/benchmark_gateway.py [--iterations N]
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import statistics
import tempfile
import time
import unittest
from uuid import uuid4
from pathlib import Path

from comic_sol_web.database import Database
from comic_sol_web.engine_gateway import PROJECT_MIGRATIONS, EngineGateway
from comic_sol_web.migrations import apply_migrations
from tests.engine_fixtures import comic_sol, planner_project, png_bytes

_CAPABILITIES = {"dimensions": True, "localized_edit": False, "reference_images": False}


def _peak_rss_kb(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


def _time(fn, iterations: int) -> dict[str, float]:
    samples: list[float] = []
    for _ in range(iterations):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000.0)
    return {
        "min_ms": round(min(samples), 2),
        "median_ms": round(statistics.median(samples), 2),
        "max_ms": round(max(samples), 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=50)
    args = parser.parse_args()

    case = unittest.TestCase()
    temporary = tempfile.TemporaryDirectory()
    data_root = Path(temporary.name) / "web-data"
    data_root.mkdir(parents=True)

    started = time.perf_counter()
    database = Database(data_root / "application.sqlite3")
    apply_migrations(database, PROJECT_MIGRATIONS)
    gateway = EngineGateway(database, data_root)
    gateway_open_ms = (time.perf_counter() - started) * 1000.0

    # Build one canonical planner project and export a handoff archive.
    _root, project = planner_project(case)
    comic_sol("handoff", "prepare", str(project))
    archive = Path(temporary.name) / "bench.comic-sol-handoff"
    comic_sol("handoff", "export", str(project), "--output", str(archive))

    started = time.perf_counter()
    imported = gateway.import_project("bench-owner", archive, str(uuid4()))
    import_ms = (time.perf_counter() - started) * 1000.0
    project_id = imported.project_id
    revision = imported.revision

    results: dict[str, object] = {
        "gateway_open_ms": round(gateway_open_ms, 2),
        "import_archive_ms": round(import_ms, 2),
        "iterations": args.iterations,
        "project": {"page_count": 1, "panel_count": 1},
    }

    results["snapshot"] = _time(
        lambda: gateway.snapshot(project_id, revision), args.iterations
    )
    results["read_plan"] = _time(
        lambda: gateway.read_plan(project_id, revision), args.iterations
    )
    results["planning_input"] = _time(
        lambda: gateway.planning_input(project_id, revision), args.iterations
    )
    results["run_qa"] = _time(lambda: gateway.run_qa(project_id, revision), args.iterations)

    # Raster submission path: prepare generation requests, stage a PNG in
    # the pinned staging root, submit it, then accept the staged raster.
    started = time.perf_counter()
    requests = gateway.prepare_generation(project_id, revision)
    prepare_generation_ms = (time.perf_counter() - started) * 1000.0
    results["prepare_generation_ms"] = round(prepare_generation_ms, 2)
    results["generation_requests"] = len(requests)

    raster_path = gateway.staging_root / f"bench-{secrets.token_hex(8)}.png"
    raster_path.write_bytes(png_bytes(64, 64))
    submit_ms: dict[str, float] | None = None
    accept_ms: dict[str, float] | None = None
    if requests:
        job_id = requests[0].job_id

        def submit() -> None:
            gateway.submit_raster(
                project_id, revision, job_id, raster_path, "image/png", _CAPABILITIES
            )

        samples = []
        for _ in range(3):
            start = time.perf_counter()
            try:
                submit()
            except Exception:
                pass
            samples.append((time.perf_counter() - start) * 1000.0)
        submit_ms = {
            "median_ms": round(statistics.median(samples), 2),
            "note": "repeat submits are rejected after first accept; median of attempts",
        }
        try:
            fresh = gateway.snapshot(project_id).revision
            start = time.perf_counter()
            gateway.accepted_raster(project_id, fresh, job_id)
            accept_ms = {"single_ms": round((time.perf_counter() - start) * 1000.0, 2)}
        except Exception as error:  # noqa: BLE001 - report, do not hide
            accept_ms = {"error": type(error).__name__}
    results["raster_submit"] = submit_ms or "no generation requests"
    results["accepted_raster"] = accept_ms or "not run"
    raster_path.unlink(missing_ok=True)

    # Export an archive (no finalize required).
    started = time.perf_counter()
    exported = gateway.export(project_id, revision, ("archive",))
    export_ms = (time.perf_counter() - started) * 1000.0
    results["export_archive_ms"] = round(export_ms, 2)
    results["export_files"] = sorted(path.name for path in exported.values())

    process = gateway.client._process
    native_pid = process.pid if process is not None else 0
    results["peak_rss"] = {
        "python_kb": _peak_rss_kb(os.getpid()),
        "native_child_kb": _peak_rss_kb(native_pid),
    }
    results["data_root_bytes"] = sum(
        path.stat().st_size for path in data_root.rglob("*") if path.is_file()
    )

    gateway.close()
    case.doCleanups()
    temporary.cleanup()
    print(json.dumps(results, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
