# Comic Sol Studio — deployment guide

Operator entry point for running Comic Sol Studio. This guide consolidates
the detailed references; it does not replace them.

> **Status:** no production deployment exists. Everything below is the
> operator contract for a local or single-host runtime, verified offline
> and in a local container build — not yet rehearsed against a live
> provider or production host.

## Choose a runtime

- **Local loopback (development/single user):** `python -m comic_sol_web`
  with `COMIC_SOL_WEB_DATA_ROOT`, `COMIC_SOL_BIN`, and the two secrets.
  Binds `127.0.0.1:8765` (`COMIC_SOL_WEB_PORT` overrides the port). See
  [deployment.md](deployment.md#local-start). Local mode must stay on
  loopback — its session bootstrap route is unauthenticated by design.
- **Container:** multi-stage `Dockerfile` + `docker-compose.yml`,
  non-root uid 10001, `/data` volume, `/healthz` probe. See
  [container-deployment.md](container-deployment.md).
- **Behind a reverse proxy:** TLS and header handling examples in
  `deploy/Caddyfile.example` and `deploy/nginx.conf.example`.

## Required environment

| Variable | Purpose |
| --- | --- |
| `COMIC_SOL_WEB_DATA_ROOT` | Absolute durable data root (projects, SQLite, staging). |
| `COMIC_SOL_BIN` | Path to the pinned native `comic-sol` binary (engine). |
| `COMIC_SOL_WEB_SESSION_SECRET` | Session signing secret (≥32 chars when set explicitly). |
| `COMIC_SOL_WEB_ENCRYPTION_SECRET` | Credential-ciphertext secret (≥32 chars when set explicitly). |
| `COMIC_SOL_WEB_HOST` / `COMIC_SOL_WEB_PORT` | Bind address / port (loopback default). |
| `COMIC_SOL_WEB_CONTAINER_BIND=1` | Explicit opt-in required to bind `0.0.0.0` in a container. |

In local mode, unset secrets are generated per process; set them
explicitly anywhere sessions or stored credentials must survive restarts.

## Health and shutdown

- `GET /healthz` → `{"status":"ok"}`; pure in-memory, no DB or engine
  touch. Use it for container and proxy health checks.
- Graceful shutdown: uvicorn handles SIGTERM; in-flight gateway calls are
  bounded by NDJSON timeouts in `native_client.py`.

## Backup and restore

The durable state is the data root: `application.sqlite3` plus project
files and the `staging/` area. Back up the whole volume consistently
(see [deployment.md](deployment.md#backup-and-restore) for the credential
key-custody rules — a restore without the matching encryption key cannot
decrypt stored provider credentials).

## Upgrade and rollback

- Upgrade = deploy the new image/package, keep the same data root and
  secrets; schema migrations apply at startup.
- Rollback = redeploy the previous artifact with the same data root;
  see [rollback.md](rollback.md) for recovery boundaries. No production
  rollback has been performed.

## Resource limits

Single-process runtime; size memory for the Python process (~70 MB peak
in benchmarks) plus the native child (~22 MB), and disk for the data
root. The container example sets CPU/memory limits and log rotation —
see [container-deployment.md](container-deployment.md#health-shutdown-and-resources).
