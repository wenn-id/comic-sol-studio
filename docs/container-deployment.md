# Comic Sol Studio — container deployment

This guide covers running Comic Sol Studio as a Linux container. It is
deployment preparation only: nothing here has been deployed to production,
and no public ingress should be configured without a separate, reviewed
change.

## Contents

- `Dockerfile` — multi-stage image (builder + non-root runtime).
- `docker-compose.yml` — single-service stack with a persistent volume,
  loopback-only port publish, resource limits, and log rotation.
- `deploy/Caddyfile.example`, `deploy/nginx.conf.example` — reverse-proxy
  snippets that terminate TLS in front of the loopback publish.
- `.dockerignore` — keeps tests, docs, and build outputs out of the image.

## Engine binary prerequisite

The image does **not** compile the native engine. Before building, place
the pinned `comic-sol` executable at `engine/comic-sol` in the build
context:

```bash
mkdir -p engine
cp /path/to/comic-sol engine/comic-sol
chmod 0555 engine/comic-sol
docker build -t comic-sol-studio:local .
```

The binary must match the `ENGINE_COMMIT` pin recorded in the repository
root. Production images should consume the signed release artifact once
the release trust chain is executed (see the engine repository's
`docs/releases/native-release-trust-chain.md`); until then, supply a
locally verified binary and record its SHA-256.

## Build and run

```bash
docker compose build
docker compose up -d
curl -fsS "http://${COMIC_SOL_BIND_HOST:-127.0.0.1}:8765/healthz"
```

The image runs as uid `10001` (`comic-sol`), stores all durable state
under `/data` (a named volume in compose), and binds `0.0.0.0` **inside
the container only** via the explicit `COMIC_SOL_WEB_CONTAINER_BIND=1`
opt-in. Compose publishes `127.0.0.1:8765:8765`, so the only network
path is through the host loopback — put a TLS-terminating reverse proxy
in front before any non-local use.

## Environment variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `COMIC_SOL_WEB_DATA_ROOT` | set in image (`/data`) | Durable data root (SQLite, projects, staging, exports). |
| `COMIC_SOL_WEB_SESSION_SECRET` | optional | Persist sessions across restarts. If set, `COMIC_SOL_WEB_ENCRYPTION_SECRET` is also required; both must be ≥32 chars. |
| `COMIC_SOL_WEB_ENCRYPTION_SECRET` | optional | See above. |
| `COMIC_SOL_WEB_HOST` | set in image (`0.0.0.0`) | Bind address; non-loopback requires `COMIC_SOL_WEB_CONTAINER_BIND=1`. |
| `COMIC_SOL_WEB_CONTAINER_BIND` | set in compose (`1`) | Explicit opt-in allowing `0.0.0.0` in local mode. |
| `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | optional | Hosted provider credentials, forwarded only when set. |
| `COMIC_SOL_BIN` | set in image | Path to the native engine binary. |

Without persisted secrets, every restart generates fresh session and
encryption keys: users are logged out and any at-rest credential
ciphertext becomes unreadable. Set both secrets for anything beyond
throwaway local use, and store them in a secrets manager — never in the
image or the repository.

## Health, shutdown, and resources

- `HEALTHCHECK` polls `/healthz` (in-memory, provider-free).
- Uvicorn handles `SIGTERM` for graceful shutdown; compose
  `restart: unless-stopped` brings the service back. In-flight requests
  are bounded by the proxy `proxy_read_timeout`/`flush_interval` values.
- Compose sets a 2 GiB / 2 CPU limit and 512 MiB reservation. The native
  engine child is a single process per data root; peak RSS measured on
  the 1-page benchmark fixture was ≈8 MiB for the child and ≈59 MiB for
  the Python process (see `docs/performance-report.md`).

## Persistent storage and backup

`/data` contains `application.sqlite3`, `projects/`, `staging/`,
`project-exports/`, and provider-cached assets. Back up the whole volume
while the container is stopped (or accept crash-consistent copies for
non-critical data):

```bash
docker compose stop studio
docker run --rm -v comic-sol-studio_comic-sol-data:/data -v "$PWD/backups:/backup" \
    alpine tar czf /backup/comic-sol-data-$(date +%Y%m%d-%H%M%S).tgz -C /data .
docker compose start studio
```

Restore by extracting into a fresh volume and starting the service.

## Upgrade and rollback

1. Record the running image digest: `docker image inspect comic-sol-studio:local`.
2. Build the new image, `docker compose up -d` — the entrypoint applies
   database migrations on first use.
3. Rollback: check out the previous commit, rebuild, `docker compose up -d`.
   Project schema migrations are forward-only; keep a backup before
   upgrading across schema versions (see `docs/rollback.md`).

## Reverse proxy

Examples live in `deploy/`. Terminate TLS at the proxy, forward to
`127.0.0.1:8765`, and keep the publish loopback-only. Studio sets its own
security headers; do not disable them at the proxy.

## Known limits

- Single-process, single-user runtime: no horizontal scaling.
- Local mode issues bootstrap sessions; it is not a multi-tenant
  deployment and must not be exposed without the proxy + secrets above.
- The x86_64 qualification of the native engine under QEMU user-mode
  emulation is environment-blocked on this ARM64 host (see
  `docs/HANDOFF.md`); x86_64 CI remains the authoritative evidence.
