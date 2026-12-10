# personal-aggregator

Personal RSS reader and news aggregator. Periodically retrieves articles from configured RSS/Atom feeds, cleans them, uses an LLM to summarize and rank them against the user's interests, and serves the result through a web UI. See `SPEC.md` for the full product spec.

## Where to find details

CLAUDE.md holds only rules, conventions and orientation. Reference detail lives in `docs/`; read the relevant file before working in that area.

| File | Read this when… |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | you change a service's internals (clusterer lifecycle/aging/merge, web Alpine stores / sidebar refresh / `VIEW_LABELS` / mobile CSS, brief, janitor, podcast phases, MCP tools, admin CLI), the article state machine, claim lease/backoff, or `aggregator-common` modules |
| [`docs/configuration.md`](docs/configuration.md) | you add, change or look up an env var, its default, or its cutover target |
| [`docs/API.md`](docs/API.md) | you touch `/api/v1` routes, response shapes, pagination, or build a client (TUI/mobile); includes the route → `queries`/`management` implementation map |
| [`docs/llm-experiments.md`](docs/llm-experiments.md) | you configure `LLM_EXPERIMENT`, add a prompt variant or shadow arm, read `llm_shadow_results`, or run offline evals |
| [`docs/operations.md`](docs/operations.md) | you work on prod compose / Makefile targets, versioning, CI release, GHCR tags, postgres port exposure, or Pi deployment |
| [`deploy/README.md`](deploy/README.md) | you need full Pi install/update/rollback instructions |
| `metrics-review` skill (`.claude/skills/metrics-review/`) | you need to review production health/metrics or run `llm-experiment-report` against prod |

**Documentation rule:** new reference detail (env vars, endpoints, per-service internals, tables, CLI flags) goes into the relevant `docs/` file. CLAUDE.md gets at most a one-line pointer, and only when agents need the fact on every task. Do not grow CLAUDE.md with per-feature detail.

## Architecture

Nine services communicating **only through shared Postgres state** (no synchronous service-to-service calls). Articles move through a durable state machine; each service finds its pending work by claiming rows.

```
sources → retriever → processor → summarize-rank → clusterer → web UI
                                                              → brief
                                                              → aggregator-mcp (agent interface)
                                                              → aggregator-tui (terminal reader)
                                                              → janitor (data retention)
                                                              → podcast (audio episode generation)
```

- **retriever** — polls feeds, persists raw articles, marks them pending processing.
- **processor** — cleans/extracts content, header image, search index; marks ready for ranking.
- **summarize-rank** — LLM summary, topics, importance score + reason; the single producer of article relevance (ADR-ec4f1b4b).
- **clusterer** — groups `ready` articles into threads, scores/tiers them, consolidates (merges) threads and ages them active → dormant → archived. Singleton via Postgres advisory lock.
- **web** — FastAPI + HTMX + Alpine.js PWA (ADR-2bc8a165); mounts `aggregator-api` at `/api/v1`.
- **aggregator-api** — JSON REST sub-app for mobile/TUI clients; endpoints in `docs/API.md`.
- **brief** — scheduled daily LLM brief, served on the Today view.
- **aggregator-mcp** — FastMCP server (MCP/Streamable HTTP) for agents: search/list/mutate, thread, source/category, ops and brief tools.
- **janitor** — daily data-retention daemon; the single owner of age-based purges (ADR-68d3ed6a).
- **aggregator-podcast** — daily spoken-word episode: LLM story selection + scripts, TTS to MP3.
- **aggregator-tui** — Textual terminal reader; pure HTTP client of `/api/v1`, no DB access.
- **admin** — Rich CLI for feed management and ops (`llm-stats`, `llm-experiment-report`, …).

Other services (clusterer, brief, podcast) also call LLMs, always via litellm with telemetry (ADR-9e36df3b).

The shared contract lives in `aggregator-common`: SQLAlchemy models, DB access, config, and the **article state machine**. Because services integrate only through the DB, the schema and allowed state transitions are the API — treat them as such.

**Work-claiming:** Every worker claims work with `SELECT … FOR UPDATE SKIP LOCKED`, setting `status` + `claimed_by` + `claimed_at`. A reaper returns rows whose claim is older than the lease timeout to their pending state, so a crashed worker never strands an article. Details: `docs/architecture.md` (ADR-a7f74539).

### Safety rules (do not break)

- **`aggregator-api` and MCP writes are unauthenticated.** They must stay behind the network perimeter (Tailscale / `127.0.0.1`) until an auth phase lands (ADR-b073f408). `API_CORS_ALLOW_ORIGINS=*` is acceptable only behind the perimeter.
- **`WEB_HOST` is never `0.0.0.0` in production** (default `127.0.0.1`). The dev compose web container is the only exception (bound to host `127.0.0.1:8000`). Postgres is published on `POSTGRES_PUBLISH_ADDR`, never `0.0.0.0`.
- **Thread reads by agents/API are passive.** `GET /api/v1/threads/{id}` and MCP `get_thread` must not stamp `last_viewed_at`; only `POST /api/v1/threads/{id}/viewed` and the web `GET /threads/{id}` page render do. The web thread page must not emit `HX-Trigger: refreshThreadList`.
- **Run `make openapi` after any API route change** and commit the regenerated `docs/openapi.json`.
- The clusterer never writes `Thread.dismissed`; dismissal is user-owned and survives recomputation.
- Paginated query helpers (`list_articles`, `list_threads`, `search_articles`) return `(results, next_cursor)`; cursors are opaque, pass them verbatim.
- Never promote an LLM prompt/model variant to production without an offline eval and a shadow test (ADR-f8cc0455, ADR-60ce8b01; see `docs/llm-experiments.md`).

## Stack

- **Python + uv** (workspace). Always run via `uv run`.
- **Postgres** for all persistence; full-text search via `tsvector` + GIN.
- **FastAPI** for the web service.
- Feed parsing: `feedparser`. Content extraction: `trafilatura`/readability. LLM: `litellm` abstraction layer (defaults to `gpt-4.1-mini`; any litellm-supported model works, configurable via `LLM_MODEL`).
- **Separate, independently deployable services** — each its own package, entrypoint, and Dockerfile.

## Monorepo layout

uv workspace, one package per service:

```
pyproject.toml                  # workspace root
packages/
  aggregator-common/            # shared: models, db, config, state machine
  aggregator-retriever/
  aggregator-processor/
  aggregator-summarize-rank/
  aggregator-clusterer/         # thread clustering and scoring daemon
  aggregator-web/               # FastAPI + HTMX + Alpine.js PWA web UI
  aggregator-api/               # JSON REST API sub-app mounted at /api/v1 inside aggregator-web
  aggregator-brief/             # scheduled daily brief generator
  aggregator-mcp/               # FastMCP server — MCP/Streamable HTTP agent interface
  aggregator-tui/               # Textual terminal UI reader — pure HTTP client, no DB access
  aggregator-janitor/           # scheduled data-retention daemon
  aggregator-podcast/           # scheduled daily audio episode generator
  aggregator-admin/
docker-compose.yml              # postgres only (app service definitions added per service spec)
```

Each service package depends on `aggregator-common`, installs only its own deps, exposes a console-script entrypoint (`aggregator-retriever`, etc.), and ships its own `Dockerfile`.

The `aggregator-common` module layout (models, state, claim, queries, management, retention, telemetry, experiment, migrations) is in `docs/architecture.md`. Migrations: run `uv run alembic upgrade head` from `packages/aggregator-common/`.

## Containers & tests

- **Runtime:** OrbStack provides the Docker engine. Note it does **not** create `/var/run/docker.sock`; its socket is `~/.orbstack/run/docker.sock`. The `docker` CLI finds it via the active context, but headless test runs must resolve it explicitly (see below).
- **Dev:** the root `docker-compose.yml` runs the **full stack built from source** (`docker compose up -d --build`): `postgres → migrate → retriever → processor → summarize-rank → clusterer → web → brief → janitor`. It keeps the `postgres_data` volume and the host `5432` port so data persists and host tooling (admin CLI, `uv run`) can reach it; the web container binds `127.0.0.1:8000` with `WEB_HOST=0.0.0.0`. This is the dev counterpart to `docker-compose.prod.yml` (which **pulls** released GHCR images instead of building). For fast iteration on a single service, run it on the **host** via `uv run` (e.g. `uv run --all-packages python -m aggregator_web`); takt workers always run on the host.
- **Tests:** `pytest` with **testcontainers** — each test session spins up an ephemeral Postgres on a random port. This isolates concurrent takt workers running in parallel worktrees; never assume a shared/fixed test database. The test harness resolves the Docker socket in this order: `DOCKER_HOST` env → `/var/run/docker.sock` → `~/.orbstack/run/docker.sock`, setting `DOCKER_HOST` for testcontainers when it falls through. This makes `pytest`/`takt merge` work for every worker without per-worker env setup.
- **Deploy:** per-service Dockerfiles + compose. No devcontainers.

Production compose, Makefile targets, versioning and Pi deployment: `docs/operations.md`. Versions are CI-managed; never bump `pyproject.toml` `[project].version` by hand.

## takt orchestration

This is a takt repo. Work is broken into **beads** executed by worker agents in git worktrees. **Read the `takt` skill before any takt action.** Non-negotiable rules:

- Always prefix takt/python with `uv run`.
- Manage specs only via `uv run takt spec` (see the `skill-spec-management` skill; search with `takt spec search`) — never `mv` spec files or hand-edit their frontmatter.
- Specs live in `specs/drafts/ → planned/ → done/`. A spec is the planning input: `uv run takt plan --write <spec>` turns it into beads.
- Use `uv run takt merge <id>`, never `git merge`. Let the scheduler resolve merge-conflict beads — do not resolve them manually.
- Never manually mark a developer bead `done`; it must go through the scheduler to trigger followup test/docs/review beads.

## Architecture Decision Records (ADRs)

Project-wide decisions live in `adr/` and are managed only via `uv run takt adr` (see the `skill-adr-management` skill) — never `mv` ADR files or hand-edit their frontmatter. Lifecycle: `adr/drafts/ → approved/`, later `superseded/` or `rejected/`.

- **Approved ADRs are binding.** Before writing a spec or making a change that touches architecture, the LLM stack, data retention, security/exposure, deployment, or the web UI stack, search for related decisions: `uv run takt adr search "<topic>" --status approved`. Don't grep `adr/`.
- **Don't contradict an approved ADR silently.** If a change conflicts with one, stop and raise it with the user; if the decision should change, write a new ADR and approve it with `--supersedes <old-id>`. Never edit an approved ADR's decision in place.
- **ADR vs spec:** a spec says what to build for one feature; an ADR records a decision that outlives the feature (technology choice, cross-service principle, project-wide constraint, calibrated threshold). If text you're about to add to CLAUDE.md or a spec starts "we decided to…", it probably belongs in an ADR.
- **Creating one:** `uv run takt adr new "<title>" --tag <t> --related-spec <spec-id>`, then fill in every body section (Summary, Context, Considered Options with specific Good/Bad bullets, Decision, Consequences) and run `uv run takt adr validate`. Leave it as a draft and run `takt adr approve` only when the user says to (it commits automatically).
- **Reference ADRs by ID** (e.g. `ADR-9e36df3b`) in specs and CLAUDE.md rather than restating the rationale.

## Config

At process startup, every service calls `aggregator_common.load_env()` (python-dotenv, `override=False`) **before** constructing `Settings` or calling `configure_logging`. `load_env()` uses `find_dotenv(usecwd=True)` to walk up the directory tree from the current working directory, so it finds the repo-root `.env` regardless of where the process was launched. Because `override=False`, a variable already present in `os.environ` always wins over the `.env` value. After `load_env()`, both pydantic-settings and any third-party library that reads `os.environ` directly (e.g. litellm) see the same config. Adding a new variable requires only editing `.env` — no code change needed.

**Per-service config convention:** Each service subclasses `aggregator_common.config.Settings` and adds its own fields using a `<SERVICE>_` prefix (e.g., `PROCESSOR_BATCH_SIZE`, `RETRIEVER_POLL_INTERVAL_SECONDS`). Shared fields live in the base class; service-specific fields never bleed into other services' namespaces.

Every env var with its default and cutover target is listed in `docs/configuration.md`; add new variables there (and to `.env.example`), not here.

## Logging

Centralized, env-driven logging configured via `aggregator_common.logging_setup.configure_logging(settings, *, stream)`:

- **Level** comes from `settings.log_level` (the `LOG_LEVEL` env var; default `INFO`). Accepts any standard name (DEBUG/INFO/WARNING/ERROR/CRITICAL), case-insensitive.
- **Format:** plain text — `%(asctime)s %(levelname)s %(name)s %(message)s`. No JSON, no file handlers (container runtime captures stdout/stderr).
- **Idempotent:** calling it twice replaces the previously installed handler rather than stacking a duplicate.
- **Stream convention:**
  - Daemon services (retriever, processor, summarize-rank, web): `stream=sys.stdout` — `docker logs` captures stdout by default.
  - Admin CLI: `stream=sys.stderr` — keeps stdout clean for Rich tables and `--json` output.
- **Convention:** every new service entrypoint must call `load_env()` first (before `Settings()` and before `configure_logging`), then call `configure_logging(settings, stream=sys.stdout)` (or `sys.stderr` for admin-style CLIs) after constructing `Settings`.
