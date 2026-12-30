# Comic Sol Studio — production readiness assessment

Assessment of the `native/rust-blood-integration` branch after the
native engine migration. Statuses: **VERIFIED**, **PARTIAL**,
**BLOCKED**, **NOT TESTED**.

## Engine boundary

- **VERIFIED:** `EngineGateway` speaks NDJSON to `comic-sol studio
  --root` (26 operations), with revision fencing, per-project locks,
  reconcile-on-error, structured error mapping, and subprocess
  restart/timeout handling (`native_client.py`, `engine_gateway.py`).
- **VERIFIED:** No `comic_sol_product`, PIL, or `_load_engine_module`
  imports remain in `comic_sol_web/`; `ruff` and `mypy` are clean.
- **VERIFIED:** Offline suite — 609 tests pass against the native
  binary (`python -m unittest discover -s tests`).
- **VERIFIED:** Provider raster validation/normalization runs through
  `raster.validate`/`raster.normalize`; Pillow is no longer a runtime
  dependency of the web distribution.

## Application behavior

- **VERIFIED:** Full offline golden path — prompt → plan → fake-provider
  generation → panel QA → lettering/composition → page QA → finalize →
  PDF download → restart survival (`test_live_golden_path.py`).
- **VERIFIED:** Import/export of `.comic-sol-handoff` archives,
  idempotent creation, stale-revision fencing, owner isolation, and
  workflow pause/resume semantics via the existing API contracts.
- **VERIFIED:** Browser-level smoke in real Google Chrome (Playwright,
  system Chrome, loopback-only): SPA boot at `/static/index.html`,
  local-session bootstrap, project creation via the start-view form,
  server-side persistence, and reload restore. UI code is unchanged;
  deeper flows remain covered at HTTP level by `TestClient` suites.
- **NOT TESTED:** Live paid provider calls (OpenAI/xAI/etc.) — no
  credentials were used, per task constraints.

## Security and robustness

- **VERIFIED:** Path containment, staging-root isolation, bounded
  frames/rasters, CSRF/auth boundaries, and secret handling are covered
  by `test_web_security.py`, `test_app.py`, and provider fail-closed
  tests.
- **VERIFIED (fix):** NativeClient reader threads are now bound to
  their own queue so a restarted gateway process cannot leak stale
  frames into a new generation; `RasterProcessor._stage` recreates a
  missing staging root; provider raster validation tolerates a stale
  configured data root.
- **PARTIAL:** `_project_locks` in `EngineGateway` grows one entry per
  project for the process lifetime (small, bounded by project count);
  acceptable for the single-user runtime, noted for future work.

## Platform qualification

- **VERIFIED:** arm64 Linux — full build, 39 Rust tests, packaging,
  SBOM, installer smoke, Sunlight Courier replay (Phase 1).
- **VERIFIED:** x86_64 / Windows / macOS ARM64 — GitHub Actions
  `native.yml` at engine commit `407bf3ae` (run 52717527026).
- **BLOCKED:** Independent x86_64 re-qualification under QEMU user-mode
  on this aarch64 VPS. `rustc 1.101.0` segfaults during early init
  under qemu-x86_64 8.2.2 and 10.0.13 (all CPU models; not a binfmt or
  rseq issue). No KVM is available for full-system emulation. CI
  evidence stands; WSL2 qualification remains an external requirement.

## Deployment

- **VERIFIED (local):** Multi-stage `Dockerfile` builds and runs
  non-root (uid 10001); `/healthz` returns 200; the native binary runs
  inside the container; static UI and API respond on loopback publish.
- **PARTIAL:** `docker-compose.yml`, reverse-proxy examples, backup/
  restore, and upgrade/rollback are documented and locally consistent
  but not rehearsed against a live provider or production host.
- **NOT TESTED:** amd64 image build (local build was arm64; the
  `TARGETARCH=amd64` path installs from the hash-locked requirements —
  untested end-to-end here, to be confirmed by CI).

## Release readiness

- **REVIEWED:** The engine release blueprint
  (`comicsol/.github/workflows/release-native.yml`) requires a signed
  annotated tag on protected `main`, pinned Blood toolchains with
  SHA-256 checksums, CycloneDX SBOMs per platform, unified
  `SHA256SUMS` signed via Cosign keyless OIDC, build-provenance
  attestation, and an immutable draft release. Studio's only workflow
  (`tests.yml`) runs with `permissions: contents: read` — no signing,
  no publish path, matching the no-release rule for this integration.
- **VERIFIED (engine side, Phase 1):** repeatable packaging
  (`package` twice, identical `SHA256SUMS`), CycloneDX 1.6 SBOM,
  RustSec `cargo audit`, and CodeQL all passed on `native/rust-blood`.
- **NOT TESTED / NOT DONE:** No release tags, signing, or production
  deployment were performed or attempted, per task rules. The release
  trust chain remains unexecuted end-to-end (it requires the protected
  `main` + signed-tag gates that only maintainers can satisfy).
- **PARTIAL:** Python remains in Studio for the web/API/provider
  orchestration layer by design; the engine itself is Python-free.
  Remaining Python dependencies are listed in `pyproject.toml` and the
  hash-locked `requirements/locks/web-*.txt` files.

## Honest bottom line

The migration is functionally complete and verified offline on the
integration branch. It is **not production-ready** until: (a) x86_64
qualification is confirmed by CI on the final commits, (b) the release
trust chain is executed, (c) a live-provider smoke is authorized and
run, and (d) WSL2 qualification (external) completes.
