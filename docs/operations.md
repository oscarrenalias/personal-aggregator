# Operations: production compose, releases and Pi deployment

Full Pi install/update instructions live in [`../deploy/README.md`](../deploy/README.md);
for reviewing production metrics use the `metrics-review` skill (`.claude/skills/metrics-review/`).

## Dev compose

- **Dev:** the root `docker-compose.yml` runs the **full stack built from source** (`docker compose up -d --build`): `postgres → migrate → retriever → processor → summarize-rank → clusterer → web → brief → janitor`. It keeps the `postgres_data` volume and the host `5432` port so data persists and host tooling (admin CLI, `uv run`) can reach it; the web container binds `127.0.0.1:8000` with `WEB_HOST=0.0.0.0`. This is the dev counterpart to `docker-compose.prod.yml` (which **pulls** released GHCR images instead of building). For fast iteration on a single service, run it on the **host** via `uv run` (e.g. `uv run --all-packages python -m aggregator_web`); takt workers always run on the host.

## Production compose (headless backend)

The full production stack (`postgres → migrate → retriever → processor → summarize-rank → clusterer → web → brief → janitor`) is managed via `Makefile` targets that wrap `docker-compose.prod.yml`:

| Command | Effect |
|---|---|
| `make build` | Builds all eight arm64 service images (calls `scripts/build-images.sh`) |
| `make up` | `docker compose -f docker-compose.prod.yml up -d` |
| `make down` | `docker compose -f docker-compose.prod.yml down` |
| `make logs` | `docker compose -f docker-compose.prod.yml logs -f` |
| `make version` | Print the current git-derived version |
| `make openapi` | Regenerate `docs/openapi.json` from code — run this after any API route change and commit the result |

**Postgres port exposure:** `POSTGRES_PUBLISH_ADDR` in `.env` controls which host interface the postgres service publishes `5432` on. Default is `127.0.0.1` (Pi-local only, never `0.0.0.0`). Set `POSTGRES_PUBLISH_ADDR=<pi-lan-ip>` (e.g. `192.168.68.52`) to enable the metrics-review Docker-container tunnel from a workstation. The DB uses default credentials — keep it LAN/Tailscale-only. This must be persisted in `/opt/personal-aggregator/.env`; `install.sh update` overwrites `docker-compose.prod.yml` but never touches `.env`.

**Version scheme:** `APP_VERSION` is set by CI using `uv version --short` after bumping the workspace version with `uv version --bump <type>`. The resulting value (e.g. `v0.1.0`) is passed as a Docker `--build-arg APP_VERSION`, then baked into the image as `ENV AGGREGATOR_VERSION` (a **dedicated** name, distinct from the deploy-time `APP_VERSION` image-tag selector so that `env_file: .env` — which carries the deploy `APP_VERSION=<tag>` pin — cannot shadow the build version at runtime). `aggregator_common.version()` reads `AGGREGATOR_VERSION`, defaulting to `dev` when absent. It is surfaced at runtime via the web service's `/healthz` endpoint and logged at each daemon's startup.

## Release pipeline

Versioning and image publishing run entirely in CI — do not bump the version manually.

**Versioning flow:**

- Every push to `main` that touches `packages/**`, `pyproject.toml`, Dockerfiles, `docker-compose.prod.yml`, or `scripts/**` triggers a `patch` bump automatically.
- A `minor` or `major` bump is triggered via **`workflow_dispatch`** with the `bump` input set to `minor` or `major`.
- CI runs `uv version --bump <type>`, commits the updated `pyproject.toml` back to `main` with the message `chore: bump version to vX.Y.Z [skip ci]`, then reads the new version with `uv version --short`.
- The root `pyproject.toml` `[project].version` field is therefore CI-managed. Do not edit it by hand.

**GHCR image paths:**

Images are pushed to `ghcr.io/oscarrenalias/personal-aggregator/aggregator-<service>` for each service (`retriever`, `processor`, `summarize-rank`, `clusterer`, `admin`, `web`, `brief`, `janitor`). Three tags are applied on every successful build:

| Tag | When to use |
|---|---|
| `:vX.Y.Z` | Pin to a specific release |
| `:latest` | Track the most recent release |
| `:main-<short-sha>` | Pin to a specific commit without a version tag |

**GitHub Release:**

After images are pushed, the `publish` job creates a GitHub Release named `vX.Y.Z` and attaches `docker-compose.prod.yml`, `deploy/aggregator.service`, `deploy/install.sh`, and `.env.example` as release assets — these are the files needed for a Pi install.

## Pi deployment

Full instructions live in [`deploy/README.md`](deploy/README.md). Summary:

**Install (first time):**

1. Download the release assets from the latest GitHub Release: `install.sh`, `docker-compose.prod.yml`, `aggregator.service`, `.env.example`.
2. Run `sudo ./install.sh install` — this creates `/opt/personal-aggregator/`, copies the compose file and `.env`, installs the `aggregator` systemd unit, and starts the service.
3. Edit `/opt/personal-aggregator/.env` to set `OPENAI_API_KEY` (or `ANTHROPIC_API_KEY`) and `DATABASE_URL`, then `sudo systemctl restart aggregator`. If using the podcast service, also set `GOOGLE_API_KEY` (required for Gemini TTS audio synthesis).

Use `--check` for a dry-run preview: `sudo ./install.sh --check install`.

**Update:**

```bash
sudo ./install.sh update
```

Pulls the latest images, restarts the stack, then runs `docker system prune -f` to reclaim the superseded images (≈2 GB per release; volumes are never pruned; a prune failure is logged and ignored). `install` does the same at the end. Run from the directory containing the release assets so the latest `docker-compose.prod.yml` is picked up.

**Rollback:**

Pin `APP_VERSION` in `/opt/personal-aggregator/.env` to the desired tag (e.g. `APP_VERSION=v0.1.3`), then run `sudo ./install.sh update`. Set `APP_VERSION=latest` to return to tracking the most recent release.

**Service management:**

The systemd unit (`aggregator.service`) manages the whole Compose stack. Standard `systemctl` commands apply: `enable`, `start`, `stop`, `status`, `restart`. Logs: `docker compose -f docker-compose.prod.yml logs -f` for container output, or `journalctl -u aggregator -f` for service lifecycle events.
