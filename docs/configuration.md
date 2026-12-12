# Configuration reference

Every environment variable read by the services, grouped by service. Defaults and
cutover-target notes are authoritative here; `.env.example` holds example values.
For the conventions (`load_env()` first, `Settings` subclass, `<SERVICE>_` prefix)
see the **Config** section of [`../CLAUDE.md`](../CLAUDE.md).

## Loading order

At process startup, every service calls `aggregator_common.load_env()` (python-dotenv, `override=False`) **before** constructing `Settings` or calling `configure_logging`. `load_env()` uses `find_dotenv(usecwd=True)` to walk up the directory tree from the current working directory, so it finds the repo-root `.env` regardless of where the process was launched. Because `override=False`, a variable already present in `os.environ` always wins over the `.env` value. After `load_env()`, both pydantic-settings and any third-party library that reads `os.environ` directly (e.g. litellm) see the same config. Adding a new variable requires only editing `.env` — no code change needed.

`Settings` (pydantic-settings) also reads from environment variables and a `.env` file in the working directory (belt-and-suspenders, harmless):

**Per-service config convention:** Each service subclasses `aggregator_common.config.Settings` and adds its own fields using a `<SERVICE>_` prefix (e.g., `PROCESSOR_BATCH_SIZE`, `RETRIEVER_POLL_INTERVAL_SECONDS`). Shared fields live in the base class; service-specific fields never bleed into other services' namespaces.

## Common (all services)

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | *(required)* | PostgreSQL DSN |
| `CLAIM_LEASE_SECONDS` | `600` | Work-claim lease duration (seconds) |
| `LOG_LEVEL` | `INFO` | Log level for all services |

## LLM telemetry, experiments and reasoning (shared)

| Variable | Default | Description |
|---|---|---|
| `LLM_TELEMETRY_ENABLED` | `true` | Persist one `llm_calls` row per LLM completion for cost/usage monitoring |
| `LLM_TELEMETRY_CAPTURE_PROMPTS` | `false` | Also persist prompt preview/hash (privacy-sensitive; off by default) |
| `LANGFUSE_PUBLIC_KEY` | *(unset)* | Langfuse public key; Langfuse callback activates only when all three `LANGFUSE_*` vars are set |
| `LANGFUSE_SECRET_KEY` | *(unset)* | Langfuse secret key |
| `LANGFUSE_HOST` | *(unset)* | Langfuse host URL (defaults to Langfuse cloud when omitted) |
| `LLM_EXPERIMENT` | *(unset)* | JSON blob configuring the LLM shadow A/B experiment; parsed by `experiment.py` at startup — invalid JSON logs one ERROR and disables the experiment. See **LLM shadow evaluation framework** below. |
| `LLM_REASONING_EFFORT` | *(unset)* | Reasoning effort for `summarize_rank.rank`; valid values: `none`, `minimal`, `low`, `medium`, `high`; unset = no reasoning parameters applied (today's behaviour); cutover target: `low` |

## Web / API / TUI

| Variable | Default | Description |
|---|---|---|
| `WEB_HOST` | `127.0.0.1` | Host to bind the web server (never `0.0.0.0` in production) |
| `WEB_PORT` | `8000` | Port to bind the web server |
| `WEB_PAGE_SIZE` | `50` | Number of articles per page in feed lists |
| `WEB_IMPORTANT_THRESHOLD` | `70` | Minimum `importance_score` for filtering important articles; applies to the web UI Important smart view, API priority signals (`has_priority` on sources and categories), and MCP threshold; cutover target: `66` (recalibrated for gpt-6-luna per ADR-1cb48609) |
| `WEB_SHOW_UNREAD_COUNTS` | `false` | Show numeric unread counts in sidebar (`true`) or qualitative dot markers only (`false`) |
| `WEB_AUTO_READ_SECONDS` | `5` | Seconds of visible dwell before auto-marking an open article read; `0` disables the feature entirely |
| `API_CORS_ALLOW_ORIGINS` | `*` | Comma-separated allowed CORS origins for `/api/v1`; default `*` is acceptable only behind the network perimeter — restrict before any public exposure |
| `AGGREGATOR_API_URL` | `http://localhost:8000/api/v1` | Base URL for the aggregator JSON API used by `aggregator-tui`; overridden by `--api-url` CLI flag |

## summarize-rank

| Variable | Default | Description |
|---|---|---|
| `SUMMARIZE_RANK_PROMPT_VARIANT` | `v1` | Prompt variant for `summarize_rank.rank`; must be a registered variant (`v1`, `v2`, or `v3`); invalid values fail at startup; `v2` is the gpt-6-luna-calibrated prompt; `v3` extends `v2` with named-entity extraction — entities central to the story (people, organisations, places, products, named events), most important first, at most 6, excluding the publishing outlet and names mentioned only in passing; entities are persisted to `articles.entities`; **`v1` and `v2` never write `articles.entities`** — entities remain NULL until `v3` is active; shadow-evaluate with `rank-entities-v3-2026-12` before cutover (ADR-60ce8b01); cutover target: `v3` |

## brief

| Variable | Default | Description |
|---|---|---|
| `BRIEF_LLM_MODEL` | `gpt-4.1` | LLM model used for brief generation |
| `BRIEF_LLM_MAX_OUTPUT_TOKENS` | `4096` | Maximum output tokens for LLM calls |
| `BRIEF_LLM_TEMPERATURE` | `0.3` | LLM sampling temperature |
| `BRIEF_LLM_TIMEOUT_SECONDS` | `120` | LLM call timeout in seconds |
| `BRIEF_LLM_REASONING_EFFORT` | *(unset)* | Reasoning effort for `brief.generate`; valid values: `none`, `minimal`, `low`, `medium`, `high`; unset = no reasoning parameters applied; applies to every turn of the tool loop; cutover target: `low` |
| `BRIEF_PERIOD_HOURS` | `24` | Hours of article history to include in each brief |
| `BRIEF_TIMEZONE` | `UTC` | Timezone for scheduling brief generation |
| `BRIEF_GENERATION_HOUR` | `6` | Hour of day (in `BRIEF_TIMEZONE`) to generate the brief |
| `BRIEF_MAX_CANDIDATE_ARTICLES` | `80` | Maximum articles fed to the LLM as candidates |
| `BRIEF_MAX_TOPICS` | `6` | Maximum topic sections in the generated brief |
| `BRIEF_CONTINUITY_COUNT` | `3` | Number of previous briefs included for continuity context |
| `BRIEF_TOOL_MAX_CALLS` | `12` | Maximum LLM tool calls per brief generation run |
| `BRIEF_POLL_INTERVAL_SECONDS` | `60` | Seconds between scheduler poll cycles |
| `BRIEF_CLAIM_LEASE_SECONDS` | `600` | Work-claim lease duration for brief jobs in seconds |
| `BRIEF_PROMPT_VARIANT` | `v1` | Prompt variant for `brief.generate`; must be a registered variant (`v1` or `v2`); invalid values fail at startup; `v2` is the gpt-6-luna-calibrated brief prompt; cutover target: `v2` |

## clusterer

| Variable | Default | Description |
|---|---|---|
| `CLUSTERER_POLL_INTERVAL_SECONDS` | `60` | Seconds between clusterer poll cycles |
| `CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST` | `48` | Recent/older boundary for fast-path candidate selection: threads active within this many hours are candidates unconditionally; older ones (up to the extended window) must pass the score gate |
| `CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED` | `120` | Outer fast-path candidate window in hours; must be `>= CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST`. Time proximity is normalised by this window. **Rollback:** set to `48` (equal to FAST) to disable the extended window and restore the previous behaviour |
| `CLUSTERER_EXTENDED_CANDIDATE_MIN_SCORE` | `0.15` | Range `[0,1]`. Minimum composite score for a thread older than the FAST window to remain a candidate (a title Jaccard at or above `CLUSTERER_TITLE_JACCARD_THRESHOLD` also passes the gate) |
| `CLUSTERER_CANDIDATE_WINDOW_DAYS_SLOW` | `7` | Days of history for slow-path candidate selection |
| `CLUSTERER_MAX_CANDIDATE_THREADS` | `10` | Maximum candidate threads evaluated per article per run |
| `CLUSTERER_ENTITY_OVERLAP_THRESHOLD` | `0.2` | Minimum entity overlap ratio to consider articles related |
| `CLUSTERER_TOPIC_OVERLAP_THRESHOLD` | `0.2` | Minimum topic overlap ratio to consider articles related |
| `CLUSTERER_FTS_SIMILARITY_THRESHOLD` | `0.1` | Minimum FTS similarity score to consider articles related |
| `CLUSTERER_LLM_MODEL` | `gpt-4.1` | LLM model for cluster classification reasoning |
| `CLUSTERER_LLM_MAX_OUTPUT_TOKENS` | `512` | Maximum output tokens for LLM calls |
| `CLUSTERER_LLM_TEMPERATURE` | `0.0` | LLM sampling temperature (0 = deterministic) |
| `CLUSTERER_LLM_TIMEOUT_SECONDS` | `30` | LLM call timeout in seconds |
| `CLUSTERER_CLASSIFY_LLM_MODEL` | *(unset)* | LLM model for classify calls; unset falls back to `CLUSTERER_LLM_MODEL`; cutover target: `gpt-6-luna` |
| `CLUSTERER_CLASSIFY_LLM_REASONING_EFFORT` | *(unset)* | Reasoning effort for classify calls; valid values: `none`, `minimal`, `low`, `medium`, `high`; unset = no reasoning parameters applied; cutover target: `none` |
| `CLUSTERER_CLASSIFY_LLM_MAX_OUTPUT_TOKENS` | *(unset)* | Max output tokens for classify calls; unset falls back to `CLUSTERER_LLM_MAX_OUTPUT_TOKENS`; cutover target: `512` |
| `CLUSTERER_MERGE_LLM_MODEL` | *(unset)* | LLM model for merge calls; unset falls back to `CLUSTERER_LLM_MODEL`; cutover target: `gpt-6.1-terra` |
| `CLUSTERER_MERGE_LLM_REASONING_EFFORT` | *(unset)* | Reasoning effort for merge calls; valid values: `none`, `minimal`, `low`, `medium`, `high`; unset = no reasoning parameters applied; cutover target: `none` |
| `CLUSTERER_MERGE_LLM_MAX_OUTPUT_TOKENS` | `128` | Max output tokens for merge calls; cutover target: `128` |
| `CLUSTERER_FACTS_LLM_MODEL` | *(unset)* | LLM model for consolidate_facts calls; unset falls back to `CLUSTERER_LLM_MODEL`; cutover target: `gpt-6-luna` |
| `CLUSTERER_FACTS_LLM_REASONING_EFFORT` | *(unset)* | Reasoning effort for consolidate_facts calls; valid values: `none`, `minimal`, `low`, `medium`, `high`; unset = no reasoning parameters applied; cutover target: `low` |
| `CLUSTERER_FACTS_LLM_MAX_OUTPUT_TOKENS` | *(unset)* | Max output tokens for consolidate_facts calls; unset falls back to `CLUSTERER_LLM_MAX_OUTPUT_TOKENS`; cutover target: `2000` |
| `CLUSTERER_CLAIM_LEASE_SECONDS` | `600` | Work-claim lease duration for clusterer jobs in seconds |
| `CLUSTERER_DORMANT_AGE_DAYS` | `7` | Days since `last_updated` before a thread transitions active→dormant (aging pass runs every cycle) |
| `CLUSTERER_ARCHIVE_AGE_DAYS` | `30` | Additional days beyond `CLUSTERER_DORMANT_AGE_DAYS` before dormant→archived (total idle time = dormant + archive days) |
| `CLUSTERER_BATCH_SIZE` | `20` | Maximum articles processed per clustering cycle |
| `CLUSTERER_TITLE_JACCARD_THRESHOLD` | `0.7` | Minimum token Jaccard similarity for near-duplicate title detection |
| `CLUSTERER_SURFACE_MIN_GRADE` | `80` | Minimum grade (0–100) for a single-source thread to surface on its own (multi-source clusters surface via critical mass regardless) |
| `CLUSTERER_SURFACE_MIN_SOURCES` | `2` | Minimum distinct source count required to surface a thread |
| `CLUSTERER_SURFACE_MIN_MEMBERS` | `3` | Minimum article member count required to surface a thread |
| `CLUSTERER_MERGE_SIMILARITY_FLOOR` | `0.35` | Minimum composite similarity score required to consider merging two threads |
| `CLUSTERER_MAX_MERGE_CHECKS` | `20` | Maximum candidate thread pairs checked for merging per consolidation cycle |
| `CLUSTERER_INCREMENTAL_MERGE` | `true` | Only re-evaluate thread pairs that changed since the last consolidation pass; set `false` to always sweep all pairs |
| `CLUSTERER_MERGE_VERDICT_CACHE` | `true` | Cache per-pair LLM merge verdicts in the database to skip redundant LLM calls; set `false` to disable caching |
| `CLUSTERER_MERGE_CANDIDATE_WINDOW_DAYS` | `7` | Maximum age in days for threads included in the O(n²) merge-candidate self-join during full (non-incremental) consolidation passes; threads older than this are excluded, keeping the pair-scoring cost bounded as the thread table grows. Explicit operator recluster bypasses this window to always evaluate all pairs. |
| `CLUSTERER_MAX_KNOWN_FACTS` | `40` | Cap on total stored `known_facts` bullets per thread; threads exceeding this are condensed during the periodic consolidation pass (recent facts kept verbatim, older facts LLM-summarised). |
| `CLUSTERER_KNOWN_FACTS_KEEP_RECENT` | `20` | Number of most-recent `known_facts` bullets kept verbatim when condensing; older facts are LLM-summarised into at most `max_known_facts - keep_recent` bullets. |
| `CLUSTERER_MAX_FACTS_CONSOLIDATIONS` | `5` | Maximum number of threads whose `known_facts` are condensed per consolidation cycle, bounding per-cycle LLM cost on Pi deployments. |
| `CLUSTERER_FACTS_CONDENSED_TARGET_RATIO` | `0.6` | Hysteresis ratio: after condensation the total fact list targets this fraction of `CLUSTERER_MAX_KNOWN_FACTS` (e.g. 0.6 × 40 = 24), creating a gap before re-triggering. A hard truncate enforces this ceiling regardless of LLM output. Must be < 1.0. |
| `CLUSTERER_THREAD_VIEW_MAX_AGE_DAYS` | `7` | Maximum age in days for threads shown in the default thread view |
| `CLUSTERER_SECTION_TITLE_BLOCKLIST` | `["top stories","home",…]` | JSON array of RSS section/category titles too generic to use as thread titles |
| `CLUSTERER_CONSOLIDATION_MIN_INTERVAL_MINUTES` | `10` | Minimum minutes between consolidation passes; explicit recluster bypasses this floor |
| `CLUSTERER_MAX_CLASSIFIER_CANDIDATES` | `5` | Maximum candidate threads passed to the LLM classifier per article |
| `CLUSTERER_CLASSIFY_PROMPT_VARIANT` | `v1` | Prompt variant for `clusterer.classify`; must be a registered variant (`v1`, `v2`, or `v3`); invalid values fail at startup; `v2` is the gpt-6-luna-calibrated classify prompt; `v3` is the attach-by-default bias variant (prefers assigning articles to existing threads, per ADR-1cb48609); cutover target: `v3` |
| `CLUSTERER_MERGE_PROMPT_VARIANT` | `v1` | Prompt variant for `clusterer.merge`; must be a registered variant (`v1`, `v2`, or `v4b`); invalid values fail at startup; `v4b` = specific-subject prompt screened offline per ADR-f8cc0455 and validated via shadow; cutover target: `v4b` |
| `CLUSTERER_DECISION_LOG_POOL_SIZE` | `20` | Scored candidates recorded per `llm`/`llm_error` row in `article_cluster_decisions` (≥1); presented candidates beyond this rank are always logged. Log-only: does not change candidate selection |

## janitor

| Variable | Default | Description |
|---|---|---|
| `JANITOR_ARTICLE_RETENTION_DAYS` | `14` | Days to retain articles before purging (unsaved, not in a live thread); raise to `35` during an LLM shadow experiment to cover the full experiment window; revert to `14` at cutover |
| `JANITOR_THREAD_RETENTION_DAYS` | `30` | Days to retain archived threads before permanent deletion (replaces `CLUSTERER_THREAD_RETENTION_DAYS`) |
| `JANITOR_BRIEF_RETENTION_DAYS` | `30` | Days to retain completed briefs before pruning (replaces `BRIEF_RETENTION_DAYS`) |
| `JANITOR_LLM_TELEMETRY_RETENTION_DAYS` | `30` | Days to retain LLM call telemetry rows before purging |
| `JANITOR_CLUSTER_DECISION_RETENTION_DAYS` | `30` | Days to retain `article_cluster_decisions` grouping decision rows before purging (≥0); must cover the 8 calendar days a full `daily_metrics` grouping report needs |
| `JANITOR_PODCAST_RETENTION_DAYS` | `7` | Days to retain podcast episodes before purging (also removes MP3 files from disk) |
| `JANITOR_RUN_HOUR` | `4` | Hour of day (in `JANITOR_TIMEZONE`) to run the retention sweep |
| `JANITOR_TIMEZONE` | `UTC` | Timezone for scheduling the daily retention sweep |
| `JANITOR_POLL_INTERVAL_SECONDS` | `3600` | Seconds between scheduler poll cycles |

## podcast

| Variable | Default | Description |
|---|---|---|
| `PODCAST_GENERATION_HOUR` | `5` | Hour of day (in `PODCAST_TIMEZONE`) to generate the daily podcast episode |
| `PODCAST_TIMEZONE` | `Europe/Helsinki` | Timezone for scheduling podcast generation (default = EET/EEST, so hour 5 = 07:00 EET / 05:00 UTC) |
| `PODCAST_POLL_INTERVAL_SECONDS` | `60` | Seconds between scheduler poll cycles |
| `PODCAST_CLAIM_LEASE_SECONDS` | `900` | Work-claim lease duration for podcast jobs in seconds |
| `PODCAST_AUDIO_DIR` | `/data/podcasts` | Directory to write generated MP3 audio files (should match the `podcasts_data` volume mount) |
| `PODCAST_CANDIDATE_WINDOW_HOURS` | `36` | Hours of article history to include as story candidates |
| `PODCAST_LLM_MODEL` | `gpt-5.6-terra` | LLM model for podcast script generation |
| `PODCAST_LLM_MAX_TOKENS` | `4096` | Maximum output tokens for LLM script generation calls |
| `PODCAST_TTS_MODEL` | `gemini-3.8-flash-lite-tts` | TTS model for audio synthesis (Gemini TTS via Google AI; requires `GOOGLE_API_KEY`) |
| `PODCAST_TTS_VOICE` | `Kore` | Voice name for TTS synthesis |
| `PODCAST_TTS_MAX_CHARS_PER_CHUNK` | `1000` | Maximum characters per TTS API chunk |
| `PODCAST_TTS_STYLE_MAP` | `{"World Politics": "Serious…", "AI & Technology": "Curious…", "Motorsport": "Lively…"}` | JSON object mapping topic_category → TTS style string; used as a fallback when no valid LLM-selected tone is present; categories absent from the map send no speech_metadata |
| `PODCAST_TTS_TONE_MAP` | `{"grave": "Grave and restrained…", "serious": "Serious, measured…", "neutral": "Calm, clear…", "engaged": "Curious and engaged…", "upbeat": "Bright and upbeat…"}` | JSON object mapping LLM-selected tone (from `TTS_TONES`: `grave`, `serious`, `neutral`, `engaged`, `upbeat`) → TTS style string; takes precedence over `PODCAST_TTS_STYLE_MAP`; keys not in `TTS_TONES` are ignored with a startup WARNING |
| `PODCAST_TTS_REQUESTS_PER_MINUTE` | `10` | Maximum TTS API requests per minute for rate limiting |
| `PODCAST_CONTINUITY_COUNT` | `2` | Number of previous podcast episodes included for continuity context |
| `PODCAST_MAX_STORIES` | `6` | Maximum number of stories selected per episode; enforced as a hard cap after Phase 1 selection regardless of LLM output |
| `PODCAST_POLISH_ENABLED` | `true` | Run a cross-segment polish pass (Phase 2.5) after segment writing to vary repeated sentence openings and connective phrasing across segments; set `false` to skip the pass and reduce LLM cost |
