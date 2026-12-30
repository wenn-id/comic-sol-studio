"""Multi-page benchmark for the native Studio gateway boundary.

Builds a real multi-page project with ``comic-sol init --starter``
(``dialogue-two-page`` or ``action-focused``), completes the identity
pack and per-subject prompts with the shared fixture helpers, exports a
``.comic-sol-handoff`` archive, imports it through ``EngineGateway``,
and drives every ready generation job through ``submit_raster`` across
the reference and panel phases. Offline and credential-free.

Usage:
    COMIC_SOL_BIN=/path/to/comic-sol PYTHONPATH=. \
        python tools/benchmark_starter_project.py \
        [--starter dialogue-two-page] [--iterations 30]
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
import unittest
from pathlib import Path
from uuid import uuid4

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from comic_sol_web.database import Database
from comic_sol_web.engine_gateway import PROJECT_MIGRATIONS, EngineGateway
from comic_sol_web.migrations import apply_migrations
from tests.engine_fixtures import comic_sol, comic_sol_binary, derive_identity_pack, png_bytes

_CAPABILITIES = {"dimensions": True, "localized_edit": False, "reference_images": False}
_STARTERS = ("dialogue-two-page", "action-focused")


def _peak_rss_kb(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


def _complete_starter_project(project: Path) -> dict[str, int]:
    """Add the identity pack and prompt files ``handoff prepare`` requires."""
    characters = json.loads((project / "plan/character-bible.json").read_text("utf-8"))
    story = json.loads((project / "plan/story-plan.json").read_text("utf-8"))
    board = json.loads((project / "plan/storyboard.json").read_text("utf-8"))
    pack = derive_identity_pack(characters)
    (project / "plan/character-identity-pack.json").write_text(
        json.dumps(pack, indent=2) + "\n", encoding="utf-8"
    )
    for character in characters["characters"]:
        (project / "prompts/references" / f"{character['id']}.txt").write_text(
            f"Reference turnaround for {character.get('name', character['id'])}: "
            "neutral pose, plain background.",
            encoding="utf-8",
        )
    for scene in story.get("scenes", []):
        (project / "prompts/references" / f"{scene['id']}.txt").write_text(
            f"Environment reference for {scene.get('name', scene['id'])}: "
            "wide establishing view, no characters.",
            encoding="utf-8",
        )
    panel_count = 0
    for page in board["pages"]:
        for panel in page["panels"]:
            panel_count += 1
            (project / "prompts/panels" / f"{panel['id']}.txt").write_text(
                f"Panel {panel['id']}: {panel.get('action', '')}", encoding="utf-8"
            )
    return {
        "panels": panel_count,
        "references": len(characters["characters"]) + len(story.get("scenes", [])),
    }


def _build_archive(starter: str, workdir: Path) -> tuple[Path, dict[str, int]]:
    output_root = workdir / "output"
    output_root.mkdir()
    comic_sol(
        "init",
        "--output-root",
        str(output_root),
        "--title",
        f"Bench {starter}",
        "--starter",
        starter,
    )
    children = [path for path in output_root.iterdir() if path.is_dir()]
    if len(children) != 1:
        raise AssertionError("comic-sol init did not create exactly one project")
    project = children[0]
    counts = _complete_starter_project(project)
    comic_sol("handoff", "prepare", str(project))
    archive = workdir / f"{starter}.comic-sol-handoff"
    comic_sol("handoff", "export", str(project), "--output", str(archive))
    return archive, counts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--starter", choices=_STARTERS, default="dialogue-two-page")
    parser.add_argument("--iterations", type=int, default=30)
    args = parser.parse_args()

    binary = comic_sol_binary()
    if not binary.is_file():
        raise SystemExit("set COMIC_SOL_BIN to the native comic-sol binary")

    case = unittest.TestCase()
    temporary = tempfile.TemporaryDirectory()
    workdir = Path(temporary.name)
    archive, counts = _build_archive(args.starter, workdir)

    data_root = workdir / "web-data"
    data_root.mkdir()
    database = Database(data_root / "application.sqlite3")
    apply_migrations(database, PROJECT_MIGRATIONS)

    started = time.perf_counter()
    gateway = EngineGateway(database, data_root)
    gateway_open_ms = (time.perf_counter() - started) * 1000.0

    started = time.perf_counter()
    imported = gateway.import_project("bench-owner", archive, str(uuid4()))
    import_ms = (time.perf_counter() - started) * 1000.0
    project_id = imported.project_id

    results: dict[str, object] = {
        "starter": args.starter,
        "counts": counts,
        "archive_bytes": archive.stat().st_size,
        "gateway_open_ms": round(gateway_open_ms, 2),
        "import_ms": round(import_ms, 2),
    }
    phases: list[dict[str, object]] = []

    raster = gateway.staging_root / "bench-raster.png"
    for phase in range(8):
        snapshot = gateway.snapshot(project_id)
        started = time.perf_counter()
        requests = gateway.prepare_generation(project_id, snapshot.revision)
        prepare_ms = (time.perf_counter() - started) * 1000.0
        if not requests:
            break
        submits: list[float] = []
        accepts: list[dict[str, object]] = []
        for request in requests:
            raster.write_bytes(png_bytes(max(512, request.width), max(512, request.height)))
            snapshot = gateway.snapshot(project_id)
            started = time.perf_counter()
            gateway.submit_raster(
                project_id,
                snapshot.revision,
                request.job_id,
                raster,
                "image/png",
                _CAPABILITIES,
            )
            submits.append((time.perf_counter() - started) * 1000.0)
            snapshot = gateway.snapshot(project_id)
            started = time.perf_counter()
            try:
                gateway.accepted_raster(project_id, snapshot.revision, request.job_id)
            except Exception as error:  # noqa: BLE001 - report, do not hide
                accepts.append({"error": type(error).__name__})
            else:
                accepts.append({"ms": round((time.perf_counter() - started) * 1000.0, 2)})
        phases.append(
            {
                "phase": phase,
                "job_count": len(requests),
                "prepare_ms": round(prepare_ms, 2),
                "submit_median_ms": round(statistics.median(submits), 2),
                "submit_max_ms": round(max(submits), 2),
                "accept": accepts,
            }
        )
    results["phases"] = phases

    snapshot = gateway.snapshot(project_id)
    revision = snapshot.revision
    timings: dict[str, object] = {}
    for name, fn in [
        ("snapshot", lambda: gateway.snapshot(project_id, revision)),
        ("read_plan", lambda: gateway.read_plan(project_id, revision)),
        ("run_qa", lambda: gateway.run_qa(project_id, revision)),
    ]:
        samples = []
        for _ in range(args.iterations):
            started = time.perf_counter()
            fn()
            samples.append((time.perf_counter() - started) * 1000.0)
        timings[name] = {
            "median_ms": round(statistics.median(samples), 2),
            "max_ms": round(max(samples), 2),
        }
    results.update(timings)

    started = time.perf_counter()
    exported = gateway.export(project_id, revision, ("archive",))
    results["export_ms"] = round((time.perf_counter() - started) * 1000.0, 2)
    results["export_files"] = len(exported)

    process = gateway.client._process
    results["peak_rss_kb"] = {
        "python": _peak_rss_kb(os.getpid()),
        "native_child": _peak_rss_kb(process.pid if process else 0),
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
