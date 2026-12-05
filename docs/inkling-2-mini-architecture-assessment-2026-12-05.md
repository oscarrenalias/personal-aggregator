# Inkling 2-mini Architecture Assessment

- **Date:** 2026-12-05 21:57 +02:00
- **Scope:** Static review of the personal-aggregator codebase (models, queries, services, deployment, tests). Not a runtime audit — no services were launched and no tests were run. Runtime claims should be treated as unverified.
- **Explicit non-finding:** no backup/restore story for Postgres. Data loss is an accepted, deliberate decision — the database is disposable and re-derivable from source feeds, and historical data is not required. See ADR-b1d679c8 (approved).
- **Author:** preliminary assessment, prepared from source review only.

## Summary

This is a well-thought-out, unusually disciplined project for a personal system: a clean state machine, a correct claim/lease pattern, meaningful ADRs, a shadow-testing LLM framework, and a CI-gated release pipeline. Its main weaknesses are not "what" it builds but "how it's operated" — observability, import-time side effects, god-modules, and unfinished hardening around auth. It is not a mess; it's a solid personal system with a few genuine structural warts that will matter more as it grows.

## Strengths (worth preserving)

- **Durable, inspectable state machine.** Six statuses, nine explicit transitions, enforced in `state.py`/`claim.py`. This is the right backbone, and `SKIP LOCKED` + lease + reaper (`claim.py`) is the correct pattern for a single-host deployment.
- **Idempotency discipline.** Thread assignment is a no-op if an article already has a membership; merge verdicts are memoized (`thread_merge_verdicts`); shadow sampling is deterministic per `sha256(experiment:operation:ref_id)`. Re-runs don't double-charge or double-create.
- **Single owner of shared behavior.** Web, API, MCP, and TUI all go through `queries.py`/`management.py` rather than duplicating SQL — with one notable gap (see P1.2). The TUI is a pure HTTP client with no DB access, which keeps the surface area small.
- **LLM safety culture.** All LLM calls go through litellm with telemetry (`llm_calls`), prompt variants, an offline evals-first rule, then shadow tests before cutover (ADR-f8cc0455, ADR-9687cb01), plus an A/B shadow framework with budget caps and an `until` guard. This is genuinely good design.
- **Deployment hygiene.** CI-managed version bump, GHCR images, `docker-compose.prod.yml` pulling released images, behind a systemd unit, `migrate` as a one-shot container, Postgres bound to `127.0.0.1` by default. OpenAPI spec checked in CI.
- **Test isolation.** Per-package pytest + testcontainers with ephemeral Postgres, so parallel workers can't collide. Good for a monorepo.

## Weaknesses, prioritized

### P1 — Structural / correctness

**1. Engine and Settings are created at import time.**
`aggregator-common/db.py` constructs `engine = _make_engine(_settings)` at module import, using `Settings()` which requires `DATABASE_URL`. Consequences:

- Any module that imports `aggregator_common.db` (almost everything) needs a valid `DATABASE_URL` just to be importable — tests must set a placeholder env var *before* any import (see `conftest.py`), and `aggregator_api.app` does `settings = ApiSettings()` / `_settings = ApiSettings()` at module scope too.
- Config is frozen at import; reconfiguring (e.g. to point the admin CLI at a different DB) requires subprocess or monkeypatching, and there's no clean way to inject a session factory.
- `aggregator-web` and `aggregator-api` each duplicate `settings` construction.

*Recommendation:* Switch to lazy engine construction — a `get_engine()` accessor with a cached engine keyed off `DATABASE_URL`, sessions/engines injected via FastAPI dependencies and `dependency_overrides` in tests. This removes the import-time failure mode and the conftest workaround, and is a contained, mechanical change.

**2. Latent bug: `remove_source` deletes articles without cleaning thread memberships.**
`management.remove_source()` does `delete(Article).where(Article.source_id == ...)` — but `thread_memberships.article_id` has no `ON DELETE CASCADE` (see `models.py:276`). Any source with a threaded article (the common case) would raise `IntegrityError` and roll back. The janitor handles this correctly (manual membership cleanup in `retention.py`); `remove_source` does not.

*Recommendation:* Either delete memberships first (like the janitor), or add `ON DELETE CASCADE` on `thread_memberships.article_id` via a migration. This is a real bug in a destructive admin path and should be fixed with tests.

**3. `today_refresh` has a check-then-insert race for pending briefs.**
`app.py`: web reads "any pending/generating brief" and inserts a new one only if absent — not atomic with the insert. Two concurrent requests can both pass the check and insert two pending briefs; the claim loop would then process one and leave the other stuck (or the web UI would spin in "generating").

*Recommendation:* Add a partial unique index on `briefs(status IN ('pending','generating'))` (or use an upsert-with-conflict), so the invariant is enforced by the DB rather than by an interleaved read.

**4. No authentication anywhere, and it's load-bearing.**
Web, API, and MCP are all unauthenticated; write endpoints (mark read/save, dismiss, `recluster`) are open to anyone on the network. This is deliberately deferred (documented, ADR-b073f408), but right now it is an *unbounded* gap: the API is mounted inside the same port as the UI, CORS is `*`, and write endpoints are live.

*Recommendation:* Make the auth phase a scheduled item, not a lingering todo — either Cloudflare Access or a Tailscale ACL/allowlist per service, plus tightening `API_CORS_ALLOW_ORIGINS` for the TUI origin rather than `*`. In the interim, treat `/api/v1` write endpoints and `recluster` as "perimeter-only" in the docs (it's already noted in API response descriptions — good — but the TUI and MCP happily write without any gating).

**5. No observability or alerting.**
Plain-text logging to stdout, no JSON logs, no metrics, no per-service health signal beyond `/healthz` on web. Daemons run in containers with `restart: unless-stopped` but nothing surfaces "summarize-rank has been erroring since Tuesday" except by reading logs. The `pipeline_status`/`list_stuck` ops tools exist but are only reachable via MCP/admin CLI.

*Recommendation:* (a) JSON-structured logging; (b) a per-service heartbeat (last-cycle-completed timestamp in a table or `/metrics` endpoint); (c) a low-effort alert (e.g. a `GET /ops/status` on the web app or a daily e-mail/ntfy ping) summarizing stuck-claim and error counts.

### P2 — Scalability / maintainability

**6. God-modules / complexity hotspots.**

- `app.py` (926 lines) — one file, ~25 routes, no route modules.
- `queries.py` (1149 lines) and `management.py` (583) — shared but huge; hard to test and review; everything imports `aggregator_common` so any change to one result dataclass risks breaking web/API/MCP/TUI together.
- `podcast/generate.py` (893), `llm_experiment.py` (1398), `clusterer/worker.py` (608).

*Recommendation:* Split `queries.py` by domain (articles/threads/briefs/podcasts); split `app.py` into route modules (`routes/feeds.py`, `routes/articles.py`, `routes/threads.py`, …). This is a refactor, not a rewrite — and worth doing before the next service is added.

**7. Import-time settings duplication and threshold drift.**
`WebSettings` and `ApiSettings` both declare `web_important_threshold` (default `70`), and `ApiSettings` uses its own copy rather than reusing the web one. `WEB_IMPORTANT_THRESHOLD` is documented as having a "cutover target: 66" — two fields that can silently disagree.

*Recommendation:* Single source of truth for thresholds. `ApiSettings` should inherit/reuse the base field rather than redeclaring it.

**8. Unbounded list limits in the API.**
`limit: int = 50` with no maximum. A misbehaving or buggy client (or a rogue script) can ask for 100,000 rows. MCP caps via `mcp_max_limit`; the API doesn't.

*Recommendation:* Clamp `limit` at a ceiling (e.g. 200) in a shared dependency.

**9. No structured handling of external failure at the API boundary.**
Errors are surfaced as `400`/`404` with string details; there is no consistent error envelope (e.g. `{error: {code, message}}`). Web routes raise `HTTPException` directly; mutation failures in `management.py` raise `ConflictError`/`NotFoundError` that some routes translate and some (e.g. the web `/threads/recluster` path) don't.

*Recommendation:* A single `AggregatorError` → HTTP mapping in the API and a similar one in the web app; one error schema documented in the OpenAPI spec.

### P3 — Operability / robustness

**10. No lint/typecheck in CI despite config existing.**
`[tool.ruff]` and `[tool.mypy] strict = true` are in `pyproject.toml`, but CI runs only `pytest` and the OpenAPI staleness check.

*Recommendation:* Add `ruff check` and `mypy` to the CI `test` job (or a separate job). Given the strict mypy config exists, this is probably close to green.

**11. Over-broad exception handling.**
86 `except Exception` sites; many are deliberate (feed fetching resilience, TUI event-loop catches), but several swallow real errors silently (e.g. `normalize.py`, `parse.py`) and mean failures surface as empty articles rather than logged misses.

*Recommendation:* Narrow the clauses to the exception types that are actually expected; add logging to the silent ones. Keep the broad handlers only at the top-level loop boundaries.

**12. Dev/prod drift in healthchecks.**
`docker-compose.prod.yml` has a web healthcheck (curl `/healthz`) but the daemons (retriever, processor, summarize-rank, clusterer, brief, janitor, podcast) have no healthcheck and no `depends_on` liveness beyond `depends_on: postgres`/`migrate`. A stuck daemon is indistinguishable from a healthy one.

*Recommendation:* A heartbeat file/column (as in P1.5) and/or healthcheck on the web app that reports per-service freshness.

**13. Repo hygiene.** Stray large artifacts at the repo root (`podcast_2026-09-23.mp3` ~9 MB, `podcast_output/`, `podcast_script.json`) and several untracked scripts/drafts visible in `git status`. Not a runtime issue, but these bloat the checkout and suggest the `.gitignore` for podcast output is incomplete.

*Recommendation:* Gitignore `podcast_*.mp3`, `podcast_output/`, `podcast_script.json` and remove the tracked ones (if any).

## What I'd do first (suggested order)

1. **Fix the two P1 latent bugs** (`remove_source` membership FK, brief race) — small, high-value, testable.
2. **Lazy engine/settings construction** (P1.1) — unblocks the test pain and config injection; mechanical.
3. **Add the CI lint/typecheck gates** (P3.10) — nearly free.
4. **Fix the `ApiSettings` threshold duplication** (P2.7) — trivial.
5. **Defer the bigger P2 refactors** (god-modules, observability) into a scheduled spec — they're real but not urgent at personal scale.

## What I deliberately did *not* flag

- The service-per-process layout (one container per role) is honest and matches the stated goal of independent deployment.
- Plain-text logging, plain `.env`-based config, and no auth are reasonable trade-offs at personal scale — they're documented and bounded. They become a real problem only when the perimeter is questioned.
- The custom base64 keyset cursors in `queries.py` are clever but fragile (they encode sort mode implicitly); they work today but deserve a short comment (already partially documented) and a keep-it-opaque note in the API docs — worth doing when the god-modules are split.

## Overall verdict

A strong personal system with unusually good internal discipline (state machine, idempotency, shadow LLM testing, ADRs, CI). The main risks are operational (no observability, import-time side effects) and two latent bugs in destructive paths — both fixable in a few hours. The next tier of work is a maintainability refactor (god-modules) plus the auth phase — neither is urgent today but both should have an explicit date or an owner.
