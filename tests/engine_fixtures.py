"""Engine-shaped test fixtures shared by the Studio suite.

These helpers drive the pinned native ``comic-sol`` binary and port the small
pure-Python fixture surface (layout rectangles and identity-pack derivation)
that the engine validates. Keep the values byte-compatible with the pinned
engine (``ENGINE_COMMIT``): they are canonical project inputs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
IDENTITY_PACK_PATH = "plan/character-identity-pack.json"
_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
_CANONICAL_VIEW = "canonical"


def comic_sol_binary() -> Path:
    """Return the native engine binary, honoring ``COMIC_SOL_BIN``."""
    configured = os.environ.get("COMIC_SOL_BIN", "").strip()
    if configured:
        candidate = Path(configured)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("comic-sol")
    if found:
        return Path(found)
    raise RuntimeError("the native comic-sol binary is not available")


def comic_sol(*args: str) -> dict[str, object]:
    """Run one ``comic-sol --json`` command and return its data payload."""
    completed = subprocess.run(
        [str(comic_sol_binary()), "--json", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        envelope = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"comic-sol {args[0] if args else ''} returned no JSON envelope: "
            f"{completed.stderr.strip()[:400]}"
        ) from error
    if envelope.get("ok") is not True:
        detail = envelope.get("error")
        raise AssertionError(f"comic-sol {' '.join(args)} failed: {detail}")
    return envelope.get("data") or {}


def mcp_tool_names() -> tuple[str, ...]:
    """Return the ``comic_*`` tool names served by ``comic-sol mcp``."""
    import tempfile
    import time

    with tempfile.TemporaryDirectory() as temporary:
        process = subprocess.Popen(
            [str(comic_sol_binary()), "mcp", "--root", str(Path(temporary).resolve())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-06-18"},
                    }
                )
                + "\n"
            )
            process.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
            )
            process.stdin.flush()
            process.stdin.close()
            names: list[str] = []
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and len(names) != 18:
                line = process.stdout.readline()
                if not line:
                    break
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    continue
                tools = frame.get("result", {}).get("tools")
                if isinstance(tools, list):
                    names = [str(tool.get("name")) for tool in tools if isinstance(tool, dict)]
                    break
            return tuple(names)
        finally:
            process.kill()
            process.wait(timeout=10)
            if process.stdout is not None:
                process.stdout.close()


def canonical_json_bytes(value: object) -> bytes:
    """Serialize compact, sorted UTF-8 JSON without a trailing newline."""
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def canonical_artifact_bytes(value: object) -> bytes:
    """Serialize sorted, two-space UTF-8 JSON with one trailing newline."""
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _strings(value: object) -> list[str]:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return []


def _fingerprint_digest(fingerprint: object) -> str:
    return hashlib.sha256(canonical_json_bytes(fingerprint)).hexdigest()


def derive_character_entry(character: dict[str, object]) -> dict[str, object]:
    """Derive one identity-pack entry from a character-bible record."""
    if not isinstance(character, dict):
        raise ValueError("character bible entries must be JSON objects")
    character_id = character.get("id")
    if not isinstance(character_id, str) or _ID_PATTERN.fullmatch(character_id) is None:
        raise ValueError(f"character id is not a valid ID: {character_id!r}")
    fingerprint = character.get("visual_fingerprint")
    if not isinstance(fingerprint, dict):
        raise ValueError(f"character {character_id} has no visual_fingerprint object")
    reference_path = character.get("reference_path")
    if not isinstance(reference_path, str) or not reference_path.strip():
        raise ValueError(f"character {character_id} has no reference_path")
    return {
        "avoid": _strings(fingerprint.get("avoid")),
        "id": character_id,
        "immutable_traits": {
            "face": fingerprint.get("face"),
            "hair": fingerprint.get("hair"),
            "invariants": _strings(fingerprint.get("invariants")),
            "silhouette": fingerprint.get("silhouette"),
        },
        "proportions": {
            "build": fingerprint.get("silhouette"),
            "notes": [],
        },
        "reference_views": [{"path": reference_path.replace("\\", "/"), "view": _CANONICAL_VIEW}],
        "source_fingerprint_sha256": _fingerprint_digest(fingerprint),
        "wardrobe": {
            "accessories": _strings(fingerprint.get("signature_props")),
            "base": fingerprint.get("wardrobe"),
            "palette": _strings(fingerprint.get("palette")),
        },
    }


def derive_identity_pack(character_bible: dict[str, object]) -> dict[str, object]:
    """Derive a complete identity pack from a character bible."""
    characters = character_bible.get("characters")
    if not isinstance(characters, list):
        raise ValueError("character bible characters must be a list")
    return {
        "characters": [derive_character_entry(item) for item in characters],
        "schema_version": "1.0",
    }


# --------------------------------------------------------------------------- #
# Layout registry (ported from the engine's deterministic layout definitions)
# --------------------------------------------------------------------------- #

_PAGE_WIDTH = 1600
_PAGE_HEIGHT = 2400
_MARGIN = 64
_GUTTER = 32


def _legacy_layouts() -> dict[str, tuple[tuple[int, int, int, int], ...]]:
    inner_width = _PAGE_WIDTH - 2 * _MARGIN
    inner_height = _PAGE_HEIGHT - 2 * _MARGIN
    half_width = (inner_width - _GUTTER) // 2
    half_height = (inner_height - _GUTTER) // 2
    third_height = (inner_height - 2 * _GUTTER) // 3
    hero_height = 1176
    support_height = inner_height - _GUTTER - hero_height
    return {
        "full-page": ((_MARGIN, _MARGIN, inner_width, inner_height),),
        "two-horizontal": (
            (_MARGIN, _MARGIN, inner_width, half_height),
            (_MARGIN, _MARGIN + half_height + _GUTTER, inner_width, half_height),
        ),
        "three-horizontal": tuple(
            (_MARGIN, _MARGIN + index * (third_height + _GUTTER), inner_width, third_height)
            for index in range(3)
        ),
        "hero-top-two-bottom": (
            (_MARGIN, _MARGIN, inner_width, hero_height),
            (_MARGIN, _MARGIN + hero_height + _GUTTER, half_width, support_height),
            (
                _MARGIN + half_width + _GUTTER,
                _MARGIN + hero_height + _GUTTER,
                half_width,
                support_height,
            ),
        ),
        "two-top-hero-bottom": (
            (_MARGIN, _MARGIN, half_width, support_height),
            (_MARGIN + half_width + _GUTTER, _MARGIN, half_width, support_height),
            (_MARGIN, _MARGIN + support_height + _GUTTER, inner_width, hero_height),
        ),
        "four-grid": (
            (64, 64, 720, 1120),
            (816, 64, 720, 1120),
            (64, 1216, 720, 1120),
            (816, 1216, 720, 1120),
        ),
    }


def layout_rects(name: str) -> list[dict[str, int]]:
    """Return fresh rectangle mappings from the shared layout registry."""
    try:
        rectangles = _legacy_layouts()[name]
    except KeyError as error:
        raise ValueError(f"unknown layout: {name}") from error
    return [
        {"x": x, "y": y, "width": width, "height": height} for x, y, width, height in rectangles
    ]


# --------------------------------------------------------------------------- #
# Canonical document fixtures
# --------------------------------------------------------------------------- #


def valid_manifest() -> dict[str, object]:
    template = json.loads((_FIXTURES / "native_manifest.json").read_text("utf-8"))
    template["project_id"] = "sunlight-courier"
    template["title"] = "Sunlight Courier"
    template["created_at"] = "2026-07-18T04:00:00Z"
    template["updated_at"] = "2026-07-18T04:01:00Z"
    template["input"]["source_sha256"] = "a" * 64
    template["settings"]["page_count"] = 1
    template["settings"]["panel_count"] = 1
    template["panels"] = ["p01-01"]
    return template


def valid_characters() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "characters": [
            {
                "id": "mira",
                "name": "Mira",
                "role": "courier",
                "age_band": "young-adult",
                "pronouns": "she/her",
                "visual_fingerprint": {
                    "silhouette": "short compact build",
                    "face": "round face",
                    "hair": "chin-length black bob",
                    "wardrobe": "cream jacket",
                    "palette": ["charcoal", "cream", "amber"],
                    "signature_props": ["courier bag"],
                    "invariants": ["amber scarf", "circular bag clasp"],
                    "avoid": ["logos", "generated text"],
                },
                "personality": ["resourceful"],
                "motivation": "finish delivery",
                "speech": "short practical sentences",
                "reference_path": "references/characters/mira.png",
            }
        ],
    }


def valid_story() -> dict[str, object]:
    scene = {
        "purpose": "launch the delivery",
        "location": "dispatch hall",
        "time": "artificial dusk",
        "characters": ["mira"],
        "continuity_anchor": "brass walls and amber strips",
    }
    first = {"id": "delivery-hall", **scene}
    second = {"id": "generator-shaft", **scene, "purpose": "resolve delivery"}
    return {
        "schema_version": "1.0",
        "title": "Sunlight Courier",
        "logline": "A courier delivers the last vial of sunlight.",
        "theme": "Hope is shared.",
        "tone": ["urgent", "tender"],
        "rating": "teen",
        "setting": "An underground city.",
        "beginning": "Mira receives the vial.",
        "turn": "A bridge collapses.",
        "climax": "Mira crosses the shaft.",
        "ending": "The city relights.",
        "scenes": [first, second],
    }


def valid_storyboard() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "pages": [
            {
                "number": 1,
                "layout": "full-page",
                "panels": [
                    {
                        "id": "p01-01",
                        "order": 1,
                        "scene_id": "delivery-hall",
                        "rect": layout_rects("full-page")[0],
                        "beat": "Mira catches the vial.",
                        "characters": ["mira"],
                        "shot": "wide establishing shot",
                        "composition": "Mira on right third with safe top-left",
                        "action": "Mira catches the vial.",
                        "expression": "focused surprise",
                        "lighting": "amber key light",
                        "continuity": ["mira:amber scarf"],
                        "negative": ["text", "speech bubbles", "watermark"],
                        "text": [
                            {
                                "id": "p01-01-t01",
                                "kind": "dialogue",
                                "speaker": "mira",
                                "content": "I have one delivery left.",
                                "anchor": "top-left",
                                "voice_source": "human",
                                "speaker_anchor": [0.7, 0.5],
                                "priority": 1,
                            }
                        ],
                    }
                ],
            }
        ],
    }


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_artifact_bytes(value))


def png_bytes(width: int, height: int, color: str = "navy") -> bytes:
    """Return a solid-color truecolor PNG without third-party imaging deps."""
    import struct
    import zlib

    if color.startswith("#") and len(color) == 7:
        rgb = tuple(int(color[index : index + 2], 16) for index in (1, 3, 5))
    else:
        rgb = {
            "navy": (0, 0, 128),
            "teal": (0, 128, 128),
            "purple": (128, 0, 128),
            "maroon": (128, 0, 0),
            "black": (0, 0, 0),
            "white": (255, 255, 255),
        }.get(color, (0, 0, 0))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    idat = zlib.compress(row * height)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def write_png(path: Path, width: int, height: int, color: str = "navy") -> Path:
    """Write a solid-color truecolor PNG without third-party imaging deps."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes(width, height, color))
    return path


def planner_project(test_case: unittest.TestCase) -> tuple[Path, Path]:
    """Create a STORYBOARDED one-page planner project; return (root, project)."""
    temporary = tempfile.TemporaryDirectory()
    test_case.addCleanup(temporary.cleanup)
    # Resolve platform aliases (macOS /var -> /private/var): the native
    # engine refuses project paths with symlinked components (CS-SEC-001).
    root = Path(temporary.name).resolve()
    output_root = root / "output"
    output_root.mkdir()
    source = root / "source.txt"
    source.write_text("A courier carries the last light.", encoding="utf-8")
    request = root / "request.json"
    request.write_text(json.dumps({"mode": "short_prompt", "language": "en"}), encoding="utf-8")
    comic_sol(
        "init",
        "--output-root",
        str(output_root),
        "--title",
        "Sunlight Courier",
        "--source",
        str(source),
        "--page-count",
        "1",
        "--request-json",
        str(request),
    )
    children = [path for path in output_root.iterdir() if path.is_dir()]
    if len(children) != 1:
        raise AssertionError("comic-sol init did not create exactly one project")
    project = children[0]

    manifest = valid_manifest()
    manifest["project_id"] = project.name
    manifest["status"] = "STORYBOARDED"
    manifest_input = manifest["input"]
    if not isinstance(manifest_input, dict):
        raise AssertionError("manifest input section is missing")
    manifest_input["source_sha256"] = hashlib.sha256(
        (project / "source/input.txt").read_bytes()
    ).hexdigest()
    _write_json(project / "project.json", manifest)
    _write_json(project / "plan/story-plan.json", valid_story())
    _write_json(project / "plan/character-bible.json", valid_characters())
    _write_json(project / "plan/storyboard.json", valid_storyboard())
    _write_json(project / IDENTITY_PACK_PATH, derive_identity_pack(valid_characters()))
    (project / "prompts/references").mkdir(parents=True, exist_ok=True)
    (project / "prompts/references/mira.txt").write_text(
        "Mira identity reference, neutral pose, plain background.",
        encoding="utf-8",
    )
    (project / "prompts/panels").mkdir(parents=True, exist_ok=True)
    (project / "prompts/panels/p01-01.txt").write_text(
        "Mira catches the last vial of sunlight in the dispatch hall.",
        encoding="utf-8",
    )
    return root, project


def bounded_tail_regions(project: Path, page_number: int) -> list[dict[str, object]]:
    """Build exact test-only tail regions from current storyboard and geometry."""
    storyboard = json.loads((Path(project) / "plan/storyboard.json").read_text("utf-8"))
    page = next(page for page in storyboard["pages"] if page.get("number") == page_number)
    regions: list[dict[str, object]] = []
    for panel in page["panels"]:
        geometry = json.loads(
            (Path(project) / f"panels/{panel['id']}/lettering.json").read_text("utf-8")
        )
        placed = {item["id"]: item for item in geometry["items"]}
        for item in panel["text"]:
            if item.get("kind") != "dialogue":
                continue
            tail = placed[item["id"]]["tail"]
            regions.append(
                {
                    "panel_id": panel["id"],
                    "text_id": item["id"],
                    "speaker": item["speaker"],
                    "voice_source": item["voice_source"],
                    "speaker_anchor": item["speaker_anchor"],
                    "tip": tail["tip"],
                    "result": "pass",
                }
            )
    return regions


def valid_page_reviewer_checks(project: Path, page_number: int):
    return [
        {
            "id": "face-action-obstruction",
            "result": "pass",
            "severity": "error",
            "evidence": "Reviewer inspected every panel region for face and action obstruction.",
            "method": "bounded-visual-review",
            "reviewer": "fixture-reviewer",
            "regions": [{"scope": "all-panels"}],
        },
        {
            "id": "bubble-tail-direction",
            "result": "pass",
            "severity": "error",
            "evidence": "Reviewer inspected every bubble tail against its intended speaker.",
            "method": "bounded-visual-review",
            "reviewer": "fixture-reviewer",
            "regions": bounded_tail_regions(project, page_number),
        },
        {
            "id": "accidental-text-watermark",
            "result": "pass",
            "severity": "error",
            "evidence": "Reviewer inspected the full page for accidental text and watermarks.",
            "method": "bounded-visual-review",
            "reviewer": "fixture-reviewer",
            "regions": [{"scope": "page"}],
        },
    ]
