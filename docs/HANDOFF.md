# Comic Sol Studio — migration handoff

Branch: `native/rust-blood-integration`
Engine pin: `ENGINE_COMMIT` at repo root (native `native/rust-blood`,
verified commit `407bf3aef08b34c2cb6c2fc866b8982658558de1`).

## Status snapshot

- Production code migrated to the native `comic-sol studio` NDJSON
  gateway; no Python engine imports remain.
- Full offline suite: **609 tests pass** (`python -m unittest discover
  -s tests` with `COMIC_SOL_BIN` pointing at the native binary).
- `ruff check` and `mypy` clean.
- Commits: `a48b672` (gateway migration), `c085060` (test-suite
  migration), `e0c54a2` (deployment/hardening), `d3ebb39` (ruff
  format), `82c47a9` + `23de088` (CI fixes: Blood PATH step split,
  mypy test typing, Windows MAX_PATH `CARGO_TARGET_DIR`).
- Draft PR: https://github.com/wenn-id/comic-sol-studio/pull/13
  (never merge to main).
- Browser verification: real Google Chrome via Playwright against
  `python -m comic_sol_web` — app boot, `/api/auth/local-session`
  bootstrap, project creation through the start-view form, server-side
  persistence (`GET /api/projects/current`), and reload restore all
  PASS. Screenshots/evidence in `/tmp/browser-evidence/` (ephemeral).

## Key files

- `comic_sol_web/native_client.py` — NDJSON subprocess client +
  `RasterProcessor` (raster.validate/normalize).
- `comic_sol_web/engine_gateway.py` — 26-op gateway boundary with
  revision fencing and reconcile-on-error.
- `comic_sol_web/generation/providers/http.py` — provider raster
  validation via the native processor (lazy default for unconfigured
  callers; stale configured roots are bypassed).
- `tests/engine_fixtures.py` — CLI-driven fixtures, `png_bytes`,
  `mcp_tool_names`.
- `tools/benchmark_gateway.py` — gateway latency/RSS benchmark.
- `Dockerfile`, `docker-compose.yml`, `deploy/`, `docs/container-deployment.md`
  — container deployment prep (locally verified on arm64).

## Verification commands

```bash
cd /tmp/comic-sol-studio
COMIC_SOL_BIN=/home/ubuntu/comicsol-native/rust/status/target/release/comic-sol \
    PYTHONPATH=. /tmp/studio-venv/bin/python -m unittest discover -s tests
/tmp/studio-venv/bin/python -m ruff check comic_sol_web tests
/tmp/studio-venv/bin/python -m mypy comic_sol_web
COMIC_SOL_BIN=... PYTHONPATH=. /tmp/studio-venv/bin/python tools/benchmark_gateway.py
```

## Known issues / blockers

1. **x86_64 QEMU qualification BLOCKED** — `rustc 1.101.0` SIGSEGVs under
   qemu-x86_64 (8.2.2 and 10.0.13, all CPU models) on this aarch64 host;
   no KVM for full-system emulation. Rely on GitHub Actions
   `native.yml` for x86_64 evidence.
2. `_project_locks` grows per project (minor, noted).
3. Golden-path test is request-driven (`_pump` swallows step errors);
   a persistent step failure surfaces as `state=running` — observed
   once, not reproduced; worth a diagnostic log if it recurs.
4. amd64 container image path (`--require-hashes` install) untested
   locally.
5. No live-provider verification (no credentials used, by design).
6. `python -m comic_sol_web` honors `COMIC_SOL_WEB_PORT` (added for
   verification); `/` is 404 by design — the SPA entry point is
   `/static/index.html`.

## Next steps

- Push branch; open integration PR only after CI is green (do NOT
  merge to main).
- Execute release trust chain in engine repo before any release claim.
- Authorize + run one live-provider smoke before production claims.
- Regenerate/verify `web-linux-x86_64` lock usage in amd64 image CI.
