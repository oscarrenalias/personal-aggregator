---
name: "Grouping decision telemetry: log classifier decisions and attribute misses"
id: spec-91a10904
description: Log every clusterer grouping decision with its candidate pool and attribute merges to retrieval, cap or classifier misses in daily_metrics
dependencies: null
priority: high
complexity: null
status: planned
tags:
- clusterer
- metrics
- mcp
- evals
scope:
  in: null
  out: null
feature_root_id: B-6100f327
---
# Grouping decision telemetry: log classifier decisions and attribute misses

## Objective

Make the clusterer's per-article grouping decision measurable in production. Today about 60% of incoming articles start a new thread and about 40% attach to an existing one, but only the final label is stored. We cannot tell whether a wrong outcome came from candidate retrieval, the candidate cap, or the LLM classifier. This spec logs every grouping decision with the candidates that were considered. It attributes every later merge back to the decision that caused the split, and it adds a grouping section to the `daily_metrics` MCP tool. The decision log is also the source for the labelled classify eval dataset in a follow-up spec.

This spec only adds measurement. It MUST NOT change which candidates are presented, the classifier prompt, model or parameters, or any grouping outcome.

## Problems to Fix

- Production telemetry from 2026-12-05 to 2026-12-11 shows 3,769 LLM merge checks producing 100 merges, while the classifier made about 1,600 grouping decisions. Each merge repairs a split the classifier made, but nothing records why that split happened.
- The grouping path is: section-title blocklist (`classification.is_section_title_blocked`) → deterministic dedup (`dedup.check_duplicate`) → candidate retrieval (`candidates.get_candidates`, which scores every thread in the 48 h / 7 d window and keeps the top `CLUSTERER_MAX_CANDIDATE_THREADS`, with near-duplicate titles guaranteed a place) → LLM classifier on the top `CLUSTERER_MAX_CLASSIFIER_CANDIDATES` (`classification.classify_article`) → `upsert.process_classification`. Only the outcome is persisted (`thread_memberships.classification_label`, `reason`, `confidence`). The scored candidate list, the presented subset, the rank of the chosen thread, and the exact classifier input are all discarded.
- Without this data, the three failure modes cannot be separated: a retrieval miss (the right thread was not scored highly enough), a cap cut (it was scored but cut before the classifier), and a classifier split (it was presented and the LLM started a new thread anyway). False attaches can't be found either.

## Changes

### 1. Decision log table

Add an Alembic migration and model for `article_cluster_decisions`. Like `thread_merge_decisions`, it holds historical IDs with no foreign keys, so rows survive thread merges, thread deletion and article purges.

| Column | Type | Notes |
|---|---|---|
| `id` | bigint identity PK | |
| `decided_at` | timestamptz not null | indexed |
| `article_id` | bigint not null | indexed; one article can have several rows (one `llm_error` row per failed attempt, then one outcome row) |
| `source_id` | bigint null | the article's source at decision time |
| `path` | text not null | `blocked`, `dedup`, `llm`, `llm_error` (CHECK constraint) |
| `label` | text null | the classification label actually applied; null for `blocked` and `llm_error` |
| `llm_thread_id` | bigint null | the raw `thread_id` from the parsed LLM output (`output["raw_thread_id"]` in `classification._attempt`), stored even when it was not among the presented candidates and was therefore discarded; null when parsing failed or the LLM returned none |
| `result_thread_id` | bigint null | the thread the article was actually attached to or created; null for `blocked` and `llm_error`; indexed |
| `created_thread` | boolean not null | true when this decision created `result_thread_id` |
| `chosen_rank` | int null | `rank` (see §2) of `result_thread_id` when attaching to an existing thread; null for created threads and for `dedup` |
| `confidence` | double null | |
| `pool_size` | int null | number of threads scored by `get_candidates` before any truncation (`llm` / `llm_error` paths) |
| `presented_count` | int null | number of candidates sent to the classifier |
| `candidates` | jsonb null | the first `CLUSTERER_DECISION_LOG_POOL_SIZE` entries of the pool, plus any presented candidate ranked beyond that (so every presented candidate is always logged), ordered by `rank`. Each entry has `thread_id`, `rank`, `composite_score`, `presented` (bool), and `signals` (the existing `CandidateMatch.signals` keys, unrounded). |
| `classifier_input` | text null | the exact user message sent to the classifier (`llm` / `llm_error` paths only), so the follow-up eval spec can replay what the model saw |
| `prompt_variant` | text null | `CLUSTERER_CLASSIFY_PROMPT_VARIANT` in effect |
| `model` | text null | the resolved classify model |
| `error` | text null | `status` and error message from the failed control call (`CallOutcome.status` / `.error`), truncated to 2 KB; `llm_error` only |

Add CHECK constraints consistent with the path rules above, for example `path IN ('blocked','dedup')` implies `candidates IS NULL`.

### 2. Clusterer writes

**Pool, rank and presented (definitions used everywhere in this spec):**
- `pool` is the full list of `CandidateMatch` objects scored by `get_candidates`, sorted by `composite_score` descending. This is the list as it stands after the sort at `candidates.py:184`, before the guaranteed-title reordering and the `CLUSTERER_MAX_CANDIDATE_THREADS` cap at lines 190–194.
- `rank` is the 1-based index of a thread in `pool`.
- `presented` is the set of thread IDs in `selected[:CLUSTERER_MAX_CLASSIFIER_CANDIDATES]`, where `selected` is the existing return value of `get_candidates`: guaranteed title matches first, then the rest. This is exactly what the worker and `classify_article` pass to the LLM today (worker slice at `worker.py:487`, then `classify_article` slice at `classification.py:466`).
- `pool_size` = `len(pool)`; `presented_count` = `len(presented)`.

**Retrieval:** add `get_candidate_pool(session, article, settings) -> tuple[list[CandidateMatch], list[CandidateMatch]]`, returning `(pool, selected)` from a single retrieval. `selected` must be identical to what `get_candidates` returns today. `get_candidates` becomes a thin wrapper that returns `selected`, so other callers are unchanged. Do not run a second retrieval query.

**Classifier result:** extend `ClassificationResult` (or return a sibling object alongside it) so the worker receives:
- the exact `user_message`;
- the presented thread IDs;
- `raw_thread_id` from the parsed output;
- on failure, the control `CallOutcome.status` and `.error`;
- the resolved model and prompt variant.

Today `classify_article` drops all of these, and `_error_result()` keeps only `reason="classification_error"`. Production behaviour, return values used by `process_classification`, and shadow submission must not change.

**Recording rules** (all decision rows are written through one function, `worker._record_decision(session, **fields)`, the seam used by AC3):
- Write rows in `worker._run_one_cycle` in the same `work_session` transaction as the resulting membership. A `dedup` or `llm` row then exists if and only if its membership committed. If the work transaction rolls back, neither exists. The article stays unassigned and is retried on a later cycle, as today.
- `llm_error`: when `classify_article` returns an error result, write the row before the existing `work_session.commit()` on the error path. The article stays unassigned, and each failed attempt gets its own row.
- `blocked`: write a row only if no `blocked` row already exists for that `article_id`. Blocked articles are re-fetched every cycle by `list_unassigned_ready_articles`, so without this check they would log a row every poll.
- A vanished article (`worker.py:467-471`) gets no row.
- `dedup`: record the matched thread as `result_thread_id`, with `created_thread=false`, and leave the candidate fields null.
- `llm`: `result_thread_id` is the thread the membership was attached to after `process_classification`, read the same way the worker already reads the touched thread. `created_thread` is true when that thread was created by this decision. That covers new-thread labels, a non-presented `raw_thread_id` that the parser discarded, and the upsert fallback at `upsert.py:61` when a presented thread was deleted before the upsert.
- `decided_at` = `now(UTC)` when the row is built, after the outcome is known.
- Shadow-experiment arm outputs are never logged; only the production (control) decision is.
- Failure isolation: building the row's field values in Python (for example, serialising candidates) is wrapped in `try/except`. On failure, log at ERROR level and skip the row; grouping continues. The insert and flush are not wrapped: a database error there rolls back the work transaction, like any other error in that block today.

### 3. Retention

Add `JANITOR_CLUSTER_DECISION_RETENTION_DAYS` (default 30, `ge=0`) to `JanitorSettings`. Add `retention.purge_expired_cluster_decisions(session, retention_days) -> int`, which deletes rows with `decided_at` older than the cutoff. Call it from the janitor sweep and include its count in the existing summary log line. The janitor remains the only owner of time-based retention (ADR-68d3ed6a).

### 4. Clusterer config

Add `CLUSTERER_DECISION_LOG_POOL_SIZE` (default 20, `ge=1`): the number of scored candidates stored per decision. It never affects which candidates are presented.

### 5. `daily_metrics` grouping section

Add a `grouping_metrics` block for the `day` and `baseline` windows, with day-vs-baseline comparisons computed the same way as the existing sections. That means additive counts against the baseline daily mean, and rates from aggregate numerators and denominators. Place it before `merge_metrics` in the returned dict and document it first in the runbook. All rates must be null when their denominator is zero.

- **Volume and availability:** `assigned` = memberships with `assigned_at` in the window. (`management.merge_threads` re-points memberships to the kept thread and keeps their `assigned_at`, so assignments are counted in the window in which they happened.) Also report decision rows in the window by path. `unlogged_assignments` = memberships with `assigned_at` in the window for which no decision row with the same `article_id` and `path IN ('dedup','llm')` exists, wherever its `decided_at` falls. `availability` is `complete` when `unlogged_assignments = 0`, `unavailable` when every assignment is unlogged (or there are none and no decision rows), and `partial` otherwise.
- **Decision path:** row counts per `path`, plus distinct `article_id` counts per path. The LLM error rate is `llm_error` rows / (`llm` + `llm_error`) rows, i.e. per attempt.
- **Outcome:** counts per `label`, and the attach rate (non-created / all non-blocked, non-error decisions), split by path.
- **Pool health:** count of `llm` decisions with `pool_size = 0`; median and p90 `pool_size`; a histogram of `chosen_rank` for attach decisions (buckets 1, 2, 3, 4, 5, and >5).
- **Confidence:** counts of attach and of new-thread decisions with `confidence < 0.6`.
- **Near misses:** count of `llm` decisions with `created_thread=true` where the maximum `composite_score` among presented candidates is at or above `near_miss_score`. The first presented candidate can be a low-scoring guaranteed title match, so use the maximum, not the first. This is a new optional tool parameter, default 0.35, in [0, 1]. Echo the value in the output.
- **Miss attribution:** for every `thread_merge_decisions` row with `outcome='merged'` in the window, find the decision that created the absorbed thread (`result_thread_id = absorb_id AND created_thread`). Classify it as:
  - `classifier_split`: `keep_id` was presented to the classifier;
  - `cap_cut`: `keep_id` is in the logged pool but was not presented;
  - `retrieval_miss`: `keep_id` is not in the logged pool;
  - `dedup_or_blocked`: the founding decision was not on an LLM path;
  - `unattributed`: no founding decision row exists.

  Report counts split by merge `method` (`llm`, `title`).
- **Suspected unrepaired splits:** consider threads created by an `llm` decision in the window (`created_thread=true`) that still exist in `threads`. An absorbed thread is deleted by `merge_threads`, so existence alone excludes merged pairs. Find pairs whose founding decisions are within 48 h of each other and where either: (a) the founding articles share at least 2 entities after `text_norm.normalize_entity`; or (b) the founding articles' titles (`clean_title`, falling back to `feed_title`) have token Jaccard ≥ 0.5 using the shared title normaliser (see §5a). Skip a pair when a founding article has been purged. Entities come from rank prompt v3, which has been live in production since 2026-12-05 (ADR-59c43247; observed entity coverage 97–100%). Fixture tests must cover both criteria independently. Report the count and up to 10 examples, each with both thread IDs, current representative titles, source names and the shared entities. Keep the computation bounded to the window's founded threads, and only fill examples for the `day` window.
- **Per source:** for each source, the number of decisions, threads created, attach rate, and threads created in the window that still have one member at report time.

The tool stays read-only and keeps the existing REPEATABLE READ, READ ONLY snapshot.

### 5a. Shared title normaliser

The only title normaliser today is the private `aggregator_clusterer.dedup._normalize_title`, and `aggregator-mcp` depends only on `aggregator-common`. Move it, with unchanged behaviour, to `aggregator_common.text_norm.normalize_title_tokens`, and import it from there in `dedup.py`, `candidates.py` and `consolidate.py`. Existing dedup, candidate and consolidation tests must keep passing unchanged.

### 6. Documentation

- `docs/architecture.md`: describe the decision log, its write rules, and how miss attribution is computed, in the clusterer and `aggregator-common` sections.
- `docs/configuration.md`: add both new environment variables.
- `deploy/openclaw/README.md`: update the suggested agent prompt so the digest leads with grouping (attach rate, miss attribution, near misses, suspected splits), and add a short interpretation note on the attribution classes.
- `.env.example`: add both variables, commented with their defaults.
- Do not add per-feature detail to CLAUDE.md.

## Requirements

### ADDED: aggregator-monitoring / Durable grouping decisions

The clusterer SHALL record one decision row for every grouping attempt, committed in the same transaction as the resulting thread membership. The row SHALL include the scored candidate pool, the presented subset, and the exact classifier input used. Logging MUST NOT change which candidates are presented or the resulting grouping.

#### Scenario: An article starts a new thread after the LLM classifier ran

- **WHEN** the classifier returns `new_thread` for an article with five presented candidates out of a scored pool of 30
- **THEN** one decision row records `path='llm'`, `created_thread=true`, `pool_size=30`, `presented_count=5`, the top logged candidates with their signals and `presented` flags, and the classifier input
- **AND** the article's membership and the decision row are committed together

#### Scenario: Classification fails and is retried

- **WHEN** the classifier call fails and the article stays unassigned, and a later cycle classifies it successfully
- **THEN** two decision rows exist for the article: one `llm_error` with no result thread, and one `llm` with the committed outcome

### ADDED: aggregator-monitoring / Grouping miss attribution

The `daily_metrics` tool SHALL attribute every committed merge in the window to the decision that created the absorbed thread, as `classifier_split`, `cap_cut`, `retrieval_miss`, `dedup_or_blocked` or `unattributed`.

#### Scenario: The classifier saw the right thread but started a new one

- **WHEN** thread B was created by an `llm` decision that presented thread A, and A later absorbs B in a committed merge
- **THEN** the merge counts as `classifier_split` in the window of the merge decision

#### Scenario: Decisions predate the rollout

- **WHEN** an absorbed thread was created before decision logging existed
- **THEN** the merge counts as `unattributed`, and grouping availability is reported as partial when the window contains assignments without decision rows

## Files to Modify

| File | Change |
|---|---|
| `packages/aggregator-common/src/aggregator_common/migrations/versions/<new>_article_cluster_decisions.py` | New table, indexes, constraints |
| `packages/aggregator-common/src/aggregator_common/models.py` | `ArticleClusterDecision` model |
| `packages/aggregator-common/src/aggregator_common/retention.py` | `purge_expired_cluster_decisions` |
| `packages/aggregator-clusterer/src/aggregator_clusterer/candidates.py` | `get_candidate_pool`; `get_candidates` wraps it |
| `packages/aggregator-common/src/aggregator_common/text_norm.py`, `aggregator_clusterer/{dedup,candidates,consolidate}.py` | Move `_normalize_title` to `normalize_title_tokens` |
| `packages/aggregator-clusterer/src/aggregator_clusterer/classification.py` | Return `user_message`, presented IDs, `raw_thread_id`, model, prompt variant, and on failure the status and error |
| `packages/aggregator-clusterer/src/aggregator_clusterer/worker.py` | Write decision rows on every path |
| `packages/aggregator-clusterer/src/aggregator_clusterer/config.py` | `CLUSTERER_DECISION_LOG_POOL_SIZE` |
| `packages/aggregator-janitor/src/aggregator_janitor/{config,janitor}.py` | Retention setting and call |
| `packages/aggregator-mcp/src/aggregator_mcp/grouping_metrics.py` (new), `daily_metrics.py`, `server.py` | Grouping section, `near_miss_score` parameter |
| `docs/architecture.md`, `docs/configuration.md`, `deploy/openclaw/README.md`, `.env.example` | Documentation |
| Tests in `packages/aggregator-clusterer/tests/`, `packages/aggregator-mcp/tests/`, `packages/aggregator-janitor/tests/` | See acceptance criteria |

## Acceptance Criteria

1. A migration creates `article_cluster_decisions` with the columns, indexes and CHECK constraints above. `alembic upgrade head` and `downgrade -1` both succeed.
2. Clusterer tests assert the full row contents for each case:
   - `blocked`;
   - `dedup`;
   - `llm` attach, including `chosen_rank` and `presented` flags;
   - `llm` new thread;
   - `llm_error` (with `error` populated) followed by a successful retry;
   - the LLM returning a non-presented thread ID (the row has `llm_thread_id` set and `created_thread=true`);
   - a presented thread deleted between retrieval and upsert (use a stubbed classifier that deletes the thread before returning). This takes the `upsert.py:61` fallback, giving `created_thread=true` and `llm_thread_id` set to the deleted ID.
3. With `worker._record_decision` patched to do nothing, the IDs presented to a stubbed classifier and the resulting membership are identical to an unpatched run on the same fixture. A separate test asserts `get_candidates` returns exactly `get_candidate_pool(...)[1]`.
4. A rolled-back work transaction leaves neither a membership nor a decision row, and the article is still unassigned.
5. Running two cycles over a blocked article produces exactly one `blocked` row.
6. A guaranteed title match ranked beyond `CLUSTERER_DECISION_LOG_POOL_SIZE` still appears in `candidates` with its true `rank` and `presented=true`.
7. The janitor purges decision rows older than `JANITOR_CLUSTER_DECISION_RETENTION_DAYS` and logs the count. Covered by a test.
8. `daily_metrics` returns `grouping_metrics` for day and baseline, with every field in Changes §5 and the comparisons. Fixture tests cover:
   - each miss-attribution class;
   - a suspected split via shared entities;
   - a suspected split via title Jaccard;
   - an absorbed (deleted) thread being excluded;
   - the near-miss parameter, where a low-scoring title match comes first;
   - null rates on empty denominators;
   - `complete`, `partial` and `unavailable` availability.
9. After moving `normalize_title_tokens`, the existing dedup, candidate and consolidation tests pass without modification.
10. The documentation updates in §6 are present, and both environment variables are documented with their defaults.

## Out of Scope

- Labelled eval datasets, a labelling CLI, and promptfoo suites for classify and retrieval. These are the follow-up spec, which reads `classifier_input` and `candidates` from this table.
- Any change to classifier prompts, models, candidate weights, windows, caps or dedup thresholds.
- Any merge-pass tuning.

## Pending Decisions

- **Resolved: storing `classifier_input`.** At about 250 LLM decisions a day, 3–6 KB each, and 30-day retention, this is about 25–45 MB. That's acceptable on the Pi, and it's what makes exact replay possible for evals.
- **Resolved: logged pool size.** 20 scored candidates is enough to measure recall beyond the current cap of 5 or 10 without storing every thread in the window.
- **Resolved: near-miss default.** 0.35 is where this week's merge confirmation rate rises above about 7% (measured on merge candidates). It's a tool parameter, so the operator can change it without a deploy.
