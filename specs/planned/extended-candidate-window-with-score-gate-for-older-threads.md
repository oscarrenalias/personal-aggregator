---
name: Extended candidate window with score gate for older threads
id: spec-1071605c
description: Fast-path candidate window extended to 120h; threads idle >48h admitted only with composite>=0.15 or near-duplicate title
dependencies: null
priority: high
complexity: null
status: planned
tags:
- clusterer
- metrics
scope:
  in: null
  out: null
feature_root_id: B-61f1de74
---
# Extended candidate window with score gate for older threads

## Objective

Reduce wrong splits caused by candidate retrieval. Today, a new article is only compared with threads that had an article within the last 48 hours, so a matching thread that has been quiet for 2–5 days is never shown to the classifier. This spec extends the fast-path candidate window to 120 hours, but admits a thread that has been quiet for 48–120 hours only when it scores well or its title nearly matches. Recent threads are scored as today.

## Problems to Fix

- From 2026-12-11 10:14 to 2026-12-12 21:18 UTC, 14 merges could be traced to the decision that created the absorbed thread (`article_cluster_decisions`, spec-91a10904). 10 were retrieval misses: the kept thread was not among the 20 logged candidates. In 9 of those 10, the kept thread had been quiet for more than 48 hours (28–152 h).
- A read-only replay of all 243 logged classifier decisions with the production scoring code reproduced the logged presented set exactly for 204 of 243 decisions (97% mean overlap). It measured:

| Rule | Misses recovered (of 9 measurable) | Presented slots taken by threads idle > 48 h | Decisions affected | Correct attaches pushed out |
|---|---|---|---|---|
| Plain 120 h window | 6 | 257 | 143 / 243 (59%) | 1 / 55 |
| 120 h window, idle > 48 h threads only if composite ≥ 0.15 or title Jaccard ≥ 0.7 | 6 | 65 | 45 / 243 (19%) | 1 / 55 |
| Same, composite ≥ 0.20 | 4 | 18 | 15 / 243 (6%) | 1 / 55 |

- A retrieval miss is repaired later by the merge pass, but a false attach is never repaired, and classify prompt v3 is biased towards attaching (ADR-1cb48609). So older threads should be shown only when the evidence is strong. The gated 0.15 variant recovers as many misses as the plain window with a quarter of the extra exposure.

## Changes

### 1. Configuration (`aggregator_clusterer/config.py`)

Add two settings:
- `CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED` (int, default 120): how far back the fast path looks for candidate threads. A validator requires it to be ≥ `CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST`, failing at startup otherwise.
- `CLUSTERER_EXTENDED_CANDIDATE_MIN_SCORE` (float, default 0.15, in [0, 1]): the minimum `composite_score` for a thread whose `time_delta_hours` exceeds `CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST`.

`CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST` (48) keeps its name and becomes the boundary between "recent" and "older" threads on the fast path.

### 2. Retrieval (`aggregator_clusterer/candidates.py`, `get_candidate_pool`)

On the fast path (the article is newer than the fast cutoff, or its timestamp is null), when `extended > fast`:
1. Load threads with `last_updated >= now − extended hours`, using the same single query, bulk membership load and bulk FTS as today.
2. Score every thread as today. `time_proximity = max(0, 1 − time_delta_hours / extended_hours)`, so the window used for normalisation is the extended one.
3. **Gate:** keep a thread when any of these holds:
   - `time_delta_hours ≤ fast_hours`;
   - `composite_score ≥ CLUSTERER_EXTENDED_CANDIDATE_MIN_SCORE`;
   - `title_jaccard ≥ CLUSTERER_TITLE_JACCARD_THRESHOLD`.

   Drop the rest.
4. `pool` is the gated list sorted by composite descending, and `selected = select_candidates(pool, title_threshold, CLUSTERER_MAX_CANDIDATE_THREADS)`, as today.

When `extended == fast`, the fast path must behave exactly as today, including normalisation by `fast_hours`. Setting `CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED=48` is the rollback.

The slow path (an article older than the fast cutoff, which uses the 7-day window) is unchanged.

Decision-log semantics: `pool_size` and `candidates` in `article_cluster_decisions` describe the gated pool. No schema change.

Extract the gate as a pure function, `gate_extended_candidates(pool, fast_hours, min_score, title_threshold) -> list[CandidateMatch]`, so it can be tested and reused by evals.

### 3. Monitoring (`aggregator_mcp/grouping_metrics.py`)

Add an `extended_window` block to `grouping_metrics` for the day and baseline windows, compared in the same way as the existing fields. "Older" means a logged `signals.time_delta_hours > 48`; 48 is a named module constant matching the clusterer default.
- `decisions_with_older_presented`: `llm` decisions with at least one presented candidate that is older.
- `attaches_to_older`: `llm` attach decisions whose chosen candidate (the logged entry whose `thread_id = result_thread_id`) is older.
- `attach_to_older_rate`: `attaches_to_older / attaches`, null when there are no attaches.

### 4. Documentation

- `docs/configuration.md` and `.env.example`: both new variables, with their defaults and the rollback note.
- `docs/architecture.md`: the clusterer candidate-selection section, covering the extended window, the gate and the normalisation.
- `deploy/openclaw/README.md`: mention `extended_window` in the grouping part of the suggested digest prompt (watch `attach_to_older_rate`).

## Requirements

### ADDED: clustering-overlap / Score-gated extended candidate window

On the fast path, candidate retrieval SHALL consider threads updated within `CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED`. A thread whose last update is older than `CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST` SHALL be kept only when its composite score is at least `CLUSTERER_EXTENDED_CANDIDATE_MIN_SCORE` or its title Jaccard reaches the near-duplicate threshold. When the extended window equals the fast window, retrieval MUST behave exactly as before.

#### Scenario: A strongly matching quiet thread is presented

- **WHEN** a new article's best-matching thread was last updated 72 hours ago and scores 0.30, with defaults (fast 48, extended 120, min score 0.15)
- **THEN** the thread is in the pool and presented to the classifier

#### Scenario: A weakly matching quiet thread is excluded

- **WHEN** a thread last updated 72 hours ago scores 0.10 and its title Jaccard with the article is below 0.7
- **THEN** the thread is not in the pool, and the logged `pool_size` does not count it

#### Scenario: Rollback restores the previous behaviour

- **WHEN** `CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED=48`
- **THEN** the pool and selected candidates are identical to the pre-change implementation for the same fixture, including composite scores

## Files to Modify

| File | Change |
|---|---|
| `packages/aggregator-clusterer/src/aggregator_clusterer/config.py` | Two settings and a validator |
| `packages/aggregator-clusterer/src/aggregator_clusterer/candidates.py` | Extended window, normalisation, `gate_extended_candidates` |
| `packages/aggregator-clusterer/tests/test_candidates.py` (or new `test_extended_window.py`) | Tests below |
| `packages/aggregator-mcp/src/aggregator_mcp/grouping_metrics.py` and tests | `extended_window` block |
| `docs/configuration.md`, `.env.example`, `docs/architecture.md`, `deploy/openclaw/README.md` | Documentation |

## Acceptance Criteria

1. Config tests: the defaults are 120 and 0.15; `extended < fast` fails validation; a min score outside [0, 1] fails validation.
2. `gate_extended_candidates` unit tests cover keeping a recent low-scoring thread, keeping an older high-scoring thread, keeping an older near-identical-title thread with a low score, dropping an older low-scoring thread, and the boundaries (exactly 48 h, exactly 0.15).
3. Retrieval tests use the testcontainers DB with fixture threads quiet for 10 h, 72 h and 150 h. They cover:
   - the 150 h thread is never in the pool;
   - a 72 h thread is included or excluded by score;
   - `time_proximity` is normalised by 120 h;
   - the slow path is unchanged.
4. The rollback test (Requirements scenario 3) compares against the expected output for a fixture computed with `extended=48`, asserting exact composite scores and selection order.
5. A worker-level test shows an older gated-in thread being logged in `article_cluster_decisions.candidates` with its true `time_delta_hours`, and `pool_size` equal to the gated pool length.
6. `grouping_metrics` fixture tests cover `decisions_with_older_presented`, `attaches_to_older`, `attach_to_older_rate`, and the null rate with zero attaches.
7. All existing clusterer, MCP and evals tests pass unchanged, except those that fix the fast window at 48 h. Those must set `CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED=48` explicitly rather than change their assertions.
8. The documentation in §4 is present.

## Out of Scope

- Changes to the classifier, its prompt, the classifier cap, the weights, the slow path or the merge pass.
- Logging the candidates removed by the gate.
- Adding the gate to the retrieval eval configs (`evals/clusterer_classify/retrieval-configs.yaml`). The logged pool cannot contain threads beyond the old window, so the replay in this spec's evidence was done with a one-off script.

## Pending Decisions

- **Resolved: min score 0.15, not 0.20.** 0.15 recovered 6 of 9 misses against 4 for 0.20, at 65 against 18 older-thread slots. Classify prompt v3's tendency to attach is the risk, and `attach_to_older_rate` plus the 15–16 Dec labels monitor it. Raising the floor is a config change.
- **Resolved: normalise time proximity by the extended window.** This matches the replay that produced the evidence. Its effect on ranking among recent threads is small: time has a 5% weight, and 1 of 55 correct attaches was displaced in the replay.
