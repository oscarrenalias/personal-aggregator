# Architecture reference

Per-service internals, the article state machine, claim/lease details and the
`aggregator-common` module layout. [`../CLAUDE.md`](../CLAUDE.md) has the short
orientation; this file holds the detail. JSON API endpoints are in
[`API.md`](API.md); env vars are in [`configuration.md`](configuration.md); the
LLM shadow framework is in [`llm-experiments.md`](llm-experiments.md).

## Pipeline

Nine services communicating **only through shared Postgres state** (no synchronous service-to-service calls). Articles move through a durable state machine; each service finds its pending work by claiming rows.

```
sources → retriever → processor → summarize-rank → clusterer → web UI
                                                              → brief
                                                              → aggregator-mcp (agent interface)
                                                              → aggregator-tui (terminal reader)
                                                              → janitor (data retention)
                                                              → podcast (audio episode generation)
```

## Services

- **retriever** — polls feeds, persists raw articles, marks them pending processing.
- **processor** — cleans/extracts article content, header image, search index; marks ready for ranking.
- **summarize-rank** — LLM summary, topics, importance score + reason. The single producer of article relevance (ADR-ec4f1b4b). Other services (clusterer, brief, podcast) also call LLMs, always via litellm with telemetry (ADR-9e36df3b).
- **clusterer** — groups `ready` articles into threads using entity/topic overlap and LLM classification; scores and tiers threads; runs after summarize-rank. Uses a Postgres advisory lock (`pg_try_advisory_lock`) to prevent concurrent instances from racing on the same batch. Thread-membership assignment is idempotent: `assign_article_to_thread` is a no-op if the article already has a `ThreadMembership` row. The LLM classifier receives up to `CLUSTERER_MAX_CLASSIFIER_CANDIDATES` candidate threads (ranked by overlap score) rather than a single best candidate, giving it broader context for accurate thread assignment. The `dismissed` column on `Thread` is orthogonal to the lifecycle status; the clusterer never writes it, so dismissal persists across recomputation and consolidation cycles. Thread consolidation (merge pass) is incremental by default (`CLUSTERER_INCREMENTAL_MERGE=true`): only thread pairs where at least one thread gained new articles since the last consolidation are re-evaluated, skipping stable pairs. Per-pair LLM merge decisions are memoized in the `thread_merge_verdicts` table (`CLUSTERER_MERGE_VERDICT_CACHE=true`) so repeated consolidation passes do not re-call the LLM for pairs whose membership has not changed. For full (non-incremental) consolidation passes the merge-candidate working set is capped to threads updated within `CLUSTERER_MERGE_CANDIDATE_WINDOW_DAYS` (default 7 days), keeping the O(n²) pair-scoring self-join bounded as the thread table grows on a long-running Pi deployment; explicit operator recluster bypasses this window. **Thread lifecycle aging** — every poll cycle the clusterer runs two bulk SQL UPDATEs (no LLM calls, under the advisory lock): (1) `active → dormant` for threads whose `last_updated < now() - CLUSTERER_DORMANT_AGE_DAYS`; (2) `dormant → archived` for threads whose `last_updated < now() - (CLUSTERER_DORMANT_AGE_DAYS + CLUSTERER_ARCHIVE_AGE_DAYS)`. The archive cutoff is the combined age so a thread must be idle for the full dormant+archive window before reaching archived. The active→dormant pass runs first so a thread idle beyond the combined threshold jumps to archived in a single cycle. **Reactivation** — when a new article is assigned to a dormant or archived thread (via `upsert._update_thread`) or when two threads are merged (via `management.merge_threads`), the kept/updated thread's status is reset to `active` and `last_updated` is bumped. Candidate selection (`candidates.py`) does not filter on status, so dormant threads within the slow-path window (`CLUSTERER_CANDIDATE_WINDOW_DAYS_SLOW=7`) remain reachable. Because the dormant threshold (7 days) equals the slow-path window, a thread just marked dormant is still a candidate for matching on the same cycle it aged; if a new article matches it, reactivation fires and it re-enters the active working set without spawning a duplicate thread. Merge and surfacing passes filter `Thread.status == 'active'`, so only active threads are scored — dormant and archived threads are excluded from the working set, directly reducing per-cycle LLM cost.

  **Grouping decision log** — every production grouping decision is recorded in `article_cluster_decisions` (model `ArticleClusterDecision`; no foreign keys, so IDs survive thread merges, thread deletion and article purges). `path` is one of `blocked` (section-title block list), `dedup` (duplicate short-circuit), `llm` (classifier outcome) or `llm_error` (classifier failure). `llm` and `llm_error` rows carry the scored candidate pool (`candidates` JSONB: `thread_id`, 1-based `rank`, `composite_score`, `presented`, unrounded `signals`), `pool_size`, `presented_count`, `classifier_input`, `prompt_variant`, `model`, and for `llm` the `label`, `chosen_rank`, `confidence`, `llm_thread_id`, `result_thread_id` and `created_thread`. `CLUSTERER_DECISION_LOG_POOL_SIZE` (default 20) bounds how many pool entries are logged, plus any presented entry ranked beyond it; it is log-only and never changes which candidates are presented. **Write rules:** (1) the row is written in the same transaction as the article's thread assignment, so a rollback leaves neither; (2) `blocked` rows are deduplicated — at most one per article, since a blocked article is re-seen every cycle; (3) a classifier failure writes one `llm_error` row per attempt (the article stays unassigned and is retried), with `error` set and no label or result thread; (4) shadow/experiment arms never write rows — only the production path is logged; (5) failure isolation: if building a row raises, it is logged and skipped so telemetry can never block clustering. `blocked`/`dedup` rows carry no candidate columns (enforced by CHECK constraints). The janitor purges rows older than `JANITOR_CLUSTER_DECISION_RETENTION_DAYS` (default 30) via `retention.purge_expired_cluster_decisions` (ADR-68d3ed6a).

  **Miss attribution** — computed at read time by `aggregator_mcp.grouping_metrics.read_miss_attribution`, not stored. Each committed merge in `thread_merge_decisions` (`outcome='merged'`, split by `method` `llm`/`title`) is joined to the *founding decision* of the absorbed thread: the earliest `article_cluster_decisions` row with `result_thread_id = absorb_id AND created_thread`. The class is: `unattributed` (no founding row, e.g. before rollout or purged), `dedup_or_blocked` (founding path was not `llm`), `classifier_split` (the kept thread was among the candidates *presented* to the classifier, which still chose to create a new thread), `cap_cut` (the kept thread was scored in the pool but not presented, cut by `CLUSTERER_MAX_CLASSIFIER_CANDIDATES`), or `retrieval_miss` (the kept thread was not in the logged pool at all). `read_suspected_unrepaired_splits` additionally pairs surviving `llm`-founded threads created within 48 h that share ≥2 normalised entities or have title-token Jaccard ≥0.5 (`aggregator_common.text_norm`), approximating splits the merge pass has not repaired yet.
- **web** — FastAPI + HTMX + Alpine.js read/UI surface + reader operations (mark read, save, search). Mounts the `aggregator-api` sub-app at `/api/v1` for mobile and TUI clients (see **aggregator-api** below). Served as a PWA; exposed privately over Tailscale (binds `127.0.0.1` by default). Thread dismiss/restore is handled by `POST /threads/{thread_id}/dismiss` and `POST /threads/{thread_id}/restore`; both return an `HX-Trigger: refreshThreadList` header so HTMX reloads the thread list in-place. `GET /threads` accepts a `show_dismissed=true` query param to include dismissed threads in the listing (default: excluded). `GET /threads/{thread_id}` stamps `Thread.last_viewed_at = now(UTC)` via `mark_thread_viewed` on every successful page render, which drives the `has_updates` indicator in the thread list. **`GET /threads/{thread_id}` never emits `HX-Trigger: refreshThreadList`** — opening a thread does not trigger a full list refresh (which caused a visible flash); the updated-since-visit dot on the card is cleared client-side for just the opened entry instead. **Alpine `nav` store** — registered in `shell.html` on `alpine:init` via `window.Alpine.store('nav', { current: '<initial_nav_key>' })`; `initial_nav_key` is injected by the `GET /` route so the active highlight is correct on a fresh load or hard refresh before any click. Standalone page templates that do not extend `shell.html` (e.g. `threads/index.html`) must include their own identical inline seed with a hardcoded nav key — omitting it leaves the store unseeded and the sidebar highlight broken on direct navigation to that page. Stable key format per link type: `'smart/<view>'` for smart views (e.g. `'smart/all'`, `'smart/unread'`), `'today'` for the Today brief, `'threads'` for Threads, `'category/<name>'` for categories (set via `data-nav-key` + `$el.dataset.navKey` so URL-unsafe names work), and `'source/<id>'` for sources. **Sidebar refresh** — the sidebar `<nav id="sidebar">` listens on `hx-trigger="load, refreshSidebar from:body, every 60s"` and swaps `innerHTML` from `GET /sidebar`. The Alpine `$store.nav` and `$store.sidebar` stores are registered globally in `app.js` on `alpine:init` and therefore survive the `innerHTML` swap; no `Alpine.initTree` call is needed because the swapped fragment only contains Alpine bindings that reference these globally-registered stores. `refreshSidebar` is emitted as `HX-Trigger` on every article read/save mutation. **`VIEW_LABELS` and `view_title`** — `VIEW_LABELS` in `app.py` maps every smart-view nav key to its display name (e.g. `"smart/all" → "All"`) and is the single source of truth for smart-view labels. `_render_feed()` accepts an optional `view_title: str = ""` parameter that is forwarded to `_article_list.html`, which renders it as `<h2 class="feed-view-title">` when non-empty. Smart-view routes source `view_title` from `VIEW_LABELS[f"smart/{view}"]`; category routes use the looked-up `category.name`; source routes use `source.name`. **Mobile CSS** — the `@media (max-width: 639px)` block in `styles.css` is the sole location for mobile layout overrides; reading-text font-size overrides for `.summary-block`, `.detail-body`, and `.card-excerpt` live there and future mobile typography changes should be added in that block.
- **aggregator-api** — see [`API.md`](API.md) for the full endpoint list (including the server-side implementation map: which `queries`/`management` helper backs each route) and the passive-read rules.
- **brief** — scheduled LLM service that reads ranked articles, generates a structured daily brief (headline + topics + summaries), and persists it to Postgres. Runs once per day at a configurable hour; the web service serves the brief on the Today view.
- **aggregator-mcp** — FastMCP server exposing the aggregator over the MCP/Streamable HTTP interface for agent integration. Provides tools for searching, listing, and mutating articles; thread tools (`list_threads`, `get_thread`, `dismiss_thread`) — `list_threads` and `get_thread` both expose the `dismissed` and `has_updates` fields on each thread result, and `dismiss_thread(thread_id, dismissed=True/False)` dismisses or restores a thread; **`get_thread` intentionally does not stamp `last_viewed_at`** — agent reads are passive and must not reset the unread indicator that the web UI relies on; source and category management tools (add/enable/disable/remove — `remove_source` and `remove_category` are destructive); ops/diagnostic tools (`pipeline_status`, `list_stuck`, `list_failures`, `reap_stale_claims`, `retry_failed`, `rerank`, `recluster`); brief tools (`get_daily_brief`, `refresh_brief`); `daily_metrics` (day + 7-day baseline report; its `grouping_metrics` block reads `article_cluster_decisions` — availability, attach rates, pool health, confidence, near misses (`near_miss_score` arg, default 0.35), miss attribution, per-source breakdown, suspected unrepaired splits); resources including `article://{id}`, `feed://{view}`, `thread://{id}`, `brief://today`, `status://pipeline` for a quick health snapshot, and `status://llm` for per-service LLM usage stats; and prompts including `troubleshoot` for step-by-step pipeline diagnosis and `whats_developing` for surfacing in-progress story threads.
- **janitor** — scheduled data-retention daemon that runs once per day at `JANITOR_RUN_HOUR` (default 04:00 in `JANITOR_TIMEZONE`). Deletes expired articles (`JANITOR_ARTICLE_RETENTION_DAYS`; unsaved, not in a live thread), archived threads (`JANITOR_THREAD_RETENTION_DAYS`), completed briefs (`JANITOR_BRIEF_RETENTION_DAYS`), LLM telemetry rows (`JANITOR_LLM_TELEMETRY_RETENTION_DAYS`), grouping decision log rows (`JANITOR_CLUSTER_DECISION_RETENTION_DAYS`), and podcast episodes (`JANITOR_PODCAST_RETENTION_DAYS`; also removes associated MP3 files from disk). Uses a distinct Postgres advisory lock so it never races the clusterer. Replaces the per-service retention logic previously in clusterer and brief.
- **aggregator-podcast** — scheduled daemon that generates a daily spoken-word audio episode. Four-phase LLM pipeline: (1) story selection from ready threads based on newsworthiness and continuity context from recent episodes; (2) per-segment script writing for each selected thread — the segment writer picks a per-segment TTS tone from the `TTS_TONES` vocabulary (`grave`, `serious`, `neutral`, `engaged`, `upbeat`) which is resolved to a style string via `PODCAST_TTS_TONE_MAP` for audio synthesis; (2.5) cross-segment polish pass — an optional copy-editing LLM call that varies repeated sentence openings and connective phrasing across segments without touching any numbers, names, dates, or direct quotations (controlled by `PODCAST_POLISH_ENABLED`; digit-safety guard discards any rewrite that alters numerals); (3) intro, transitions, and outro generation. Audio synthesis via a configurable TTS model (`PODCAST_TTS_MODEL`/`PODCAST_TTS_VOICE`); MP3 files written to a shared `podcasts_data` volume (`PODCAST_AUDIO_DIR`). Episodes are tracked in the `podcast_episodes` table and served by the web UI and `aggregator-api` (`GET /api/v1/podcasts`, `GET /api/v1/podcasts/{id}`, `GET /api/v1/podcasts/latest`, `GET /api/v1/podcasts/by-date/{YYYY-MM-DD}`, `GET /api/v1/podcasts/{id}/audio`, `GET /api/v1/podcasts/{id}/script`). Runs once per day at `PODCAST_GENERATION_HOUR`; old episodes are pruned by the janitor after `JANITOR_PODCAST_RETENTION_DAYS`.
- **aggregator-tui** — Textual-based terminal UI reader. A pure HTTP client that consumes the `aggregator-api` JSON endpoints; it has **no direct database access**. Run with `uv run aggregator-tui [--api-url <url>]`; the API base URL defaults to `AGGREGATOR_API_URL` env var or `http://localhost:8000/api/v1`. Three-pane layout (nav sidebar / article list / reader pane) with responsive single-pane mode below 100 columns. Keyboard shortcuts: `j`/`k` move up/down the list; `g`/`G` jump to top/bottom; `Enter`/`o` open article or thread in the reader pane; `v` open article URL in the system browser; `Tab` cycle focus across panes; `Escape` return to the list (or exit search); `m` toggle read/unread; `n` mark read and advance to next; `s` toggle saved; `d` dismiss/restore the current thread (threads view only); `/` activate search; `?` show keybinding help overlay; `q` quit.
- **admin** — Rich CLI for feed management and operational tasks. `llm-stats [--days N]` shows per-service LLM cost, token, and error breakdown; `--include-shadow` adds a per-experiment/arm cost breakdown table; `--json` emits machine-readable output. `llm-experiment-report --experiment <name>` turns `llm_shadow_results` + `llm_calls` into reliability/cost metrics and per-arm verdicts for cutover decisions; flags: `--since <ISO-date>` (default: 30 days ago), `--until <ISO-date>` (default: now), `--json` (full metrics as JSON), `--samples <dir>` (write per-operation JSONL files for qualitative side-by-side review; when combined with `--json`, the "Samples written to …" status message is sent to stderr so stdout remains pure JSON), `--arm-threshold <int>` (importance-score cutoff used to compute per-arm flip and disagreement metrics; falls back to `ARM_IMPORTANT_THRESHOLD` env var, then to `WEB_IMPORTANT_THRESHOLD`, then to `70`). Example: `uv run aggregator-admin llm-experiment-report --experiment gpt41-retirement --json`. To review **production** health/metrics (pipeline, clustering, archival, LLM cost, and experiment reports) from a workstation that can't reach the Pi over LAN, use the **`metrics-review` skill** (`.claude/skills/metrics-review/`) — it documents the Docker-container tunnel, the read-only queries, the analysis heuristics/baselines, and the full `llm-experiment-report` workflow including verdict interpretation.

The shared contract lives in `aggregator-common`: SQLAlchemy models, DB access, config, and the **article state machine**. Because services integrate only through the DB, the schema and allowed state transitions are the API — treat them as such.

### Work-claiming pattern

Every worker claims work with `SELECT … FOR UPDATE SKIP LOCKED`, setting `status` + `claimed_by` + `claimed_at`. A reaper returns rows whose claim is older than the lease timeout to their pending state, so a crashed worker never strands an article.

## `aggregator-common` module layout

```
src/aggregator_common/
  models.py        # SQLAlchemy ORM: Article, Source, InterestProfile, ArticleClusterDecision (grouping decision log; migration a1c4e7d90b23)
  state.py         # ArticleStatus enum + allowed transition table
  claim.py         # claim_batch / complete / fail / reap_stale_claims
  db.py            # engine + session factory
  config.py        # pydantic-settings Settings (reads DATABASE_URL from env/.env)
  env.py           # load_env() — loads .env into os.environ at startup
  logging_setup.py # configure_logging() — shared log setup for all services
  queries.py       # shared read + mutation helpers (list/search/get articles, mark read/saved, threads); list_threads derives has_updates = last_viewed_at is None or last_updated > last_viewed_at in a single batch — no N+1. Paginated functions (list_articles, list_threads, search_articles) return a (results, next_cursor) tuple — callers must unpack both values. list_threads cursor encoding is sort-mode-aware: importance sort encodes (top_grade, last_updated, id); recent sort encodes (last_updated, id) — always treat cursors as opaque and pass them verbatim.
  management.py    # write helpers: mark_thread_viewed (stamps last_viewed_at), set_thread_dismissed, create/update/merge threads, source/category mutations
  retention.py     # purge_expired_articles / purge_expired_threads / purge_expired_briefs / purge_expired_llm_calls / purge_expired_cluster_decisions — called by janitor
  text_norm.py     # normalize_entity / normalize_title_tokens — shared text normalisation used by dedup and grouping metrics
  llm_telemetry.py # setup_llm_telemetry() — LiteLLM custom logger persisting LlmCall rows; optional Langfuse callback activates when all three LANGFUSE_* env vars are set
  experiment.py    # LLM shadow A/B framework — init/shutdown, decide (6-step gate), build_arm_kwargs, submit_shadow, write_item; configured via LLM_EXPERIMENT JSON; never interferes with the production call path
  migrations/      # Alembic environment; versions/ holds migration scripts
```

## Foundation implementation notes

### Database schema (Alembic)

- Initial migration revision ID: **`a1b2c3d4e5f6`** (`packages/aggregator-common/src/aggregator_common/migrations/versions/a1b2c3d4e5f6_initial_schema.py`)
- Run migrations from the `packages/aggregator-common/` directory: `uv run alembic upgrade head`
- `DATABASE_URL` is injected at runtime by Alembic's `env.py` via `Settings`; `alembic.ini` leaves `sqlalchemy.url` blank.
- Alembic's `env.py` calls `load_env()` before constructing `Settings`, so the root `.env` is auto-loaded — no need to export `DATABASE_URL` separately.

### Tables

Three tables: `sources`, `articles`, `interest_profile`.

`interest_profile` is a singleton row enforced by a boolean PK (`id` always `true`) plus a CHECK constraint. It holds the free-text user interest profile used by the summarize-rank service.

### Article state machine

Six statuses and nine allowed transitions:

```
                  ┌──────────────────────────────────┐
                  │           reaper                  │
pending_processing ──processor success──► pending_ranking ──summarize-rank success──► ready
      │                                       │                                         │
      │ processor fail                        │ summarize-rank fail                    │ web re-rank
      ▼                                       ▼                                         ▼
failed_processing ◄──reaper retry──     failed_ranking ◄──reaper retry──      pending_ranking
      │ processor skip                        │ summarize-rank skip
      ▼                                       ▼
   skipped                                 skipped
```

Transitions are enforced in `state.py` via `_ALLOWED_TRANSITIONS` (a frozen set of `(from, to)` pairs). `claim.py` always calls `can_transition()` before writing a new status.

### Claim lease and retry backoff

- **Lease timeout:** `claim_lease_seconds` — default **600 s** (10 min). Configurable via env var / `.env`.
- **Retry backoff:** exponential — `backoff * 2^(retry_count-1)` seconds. Both `backoff` (base delay in seconds) and `max_retries` are caller-supplied parameters to `claim.fail()`; each service sets its own policy.
- **Reaper:** `reap_stale_claims()` clears `claimed_by`/`claimed_at` on any row whose `claimed_at` is older than `lease_seconds`. The row stays in its current pending status and becomes re-claimable on the next worker poll.

## Spec order

Build in dependency order, one spec per component:

1. **foundation** — Postgres schema, article state machine + transitions, claiming/reaper, repo skeleton, config.
2. **retriever**
3. **processor**
4. **summarize-rank**
5. **web / API**
