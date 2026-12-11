---
name: "Grouping evals: labelled classify replay and candidate retrieval evals"
id: spec-5a8640db
description: Labelled offline evals for the clusterer classify decision (promptfoo replay of logged inputs) and candidate retrieval (deterministic re-scoring), from article_cluster_decisions
dependencies: null
priority: high
complexity: null
status: planned
tags:
- clusterer
- evals
scope:
  in: null
  out: null
feature_root_id: B-8e47bfad
---
# Grouping evals: labelled classify replay and candidate retrieval evals

## Objective

Make the clusterer's per-article grouping decision testable offline, so prompt, model and candidate-retrieval changes are judged against human labels before they reach production (ADR-f8cc0455, ADR-60ce8b01). About 250 articles a day go through this decision, and about 60% start a new thread. The merge pass only repairs splits after the fact. Today there is no offline eval for the classifier and none for candidate retrieval.

This spec adds two evals over one shared, labelled dataset built from the `article_cluster_decisions` log (spec-91a10904):

1. **Classify replay** (promptfoo, LLM): replays the exact logged classifier input under prompt and model variants, and scores the result against human labels.
2. **Retrieval** (deterministic Python, no LLM): re-scores the logged candidate pool under alternative weights and caps, and measures whether the correct thread would have reached the classifier.

This spec only adds eval tooling plus two behaviour-preserving refactors in the clusterer, so the evals reuse production code. It MUST NOT change any production grouping outcome, prompt, model, weight, cap or threshold.

## Problems to Fix

- The only offline grouping eval is `evals/clusterer_merge/`, which measures the merge pass. Merge tuning was the focus for weeks, although the classifier makes the primary grouping decision.
- Classifier errors fall into three kinds that call for different fixes, and none of them is measurable offline today:
  - **wrong split:** the right thread was presented, but the classifier started a new thread;
  - **false attach:** the article was attached to a thread about a different story;
  - **wrong thread:** the article was attached, but to the wrong one of several candidates.
- Retrieval errors (the right thread was never presented) cannot be fixed by any prompt. There is no way to test whether different weights, caps or a lower title threshold would have presented the right thread.
- The decision log now stores `classifier_input` (the exact user message), `candidates` (the top `CLUSTERER_DECISION_LOG_POOL_SIZE` scored threads with their signals and `presented` flags), `prompt_variant` and `model`. This makes exact replay and offline re-scoring possible.

## Changes

### 1. Behaviour-preserving production refactors

The evals must import production logic, not copy it, the same way `evals/clusterer_merge/prompts.py` imports `_build_merge_messages`.

**`aggregator_clusterer/candidates.py`:**
- Expose the weights as a module-level mapping `CANDIDATE_WEIGHTS = {"entity": 0.30, "topic": 0.20, "fts": 0.20, "url": 0.10, "title": 0.15, "time": 0.05}`. The existing `_ENTITY_W`… constants may remain as aliases.
- Add `composite_from_signals(signals: dict, time_proximity: float, weights: Mapping[str, float] = CANDIDATE_WEIGHTS) -> float`, implementing the existing formula (including `min(fts_score, 1.0)` and the url bool). `get_candidate_pool` must compute `composite_score` through it.
- Add `select_candidates(pool: list[CandidateMatch], title_threshold: float, cap: int) -> list[CandidateMatch]`, the existing guaranteed-title-first selection. `get_candidate_pool` must compute `selected` through it.

**`aggregator_clusterer/classification.py`:**
- Extract the content-parsing half of `_attempt` into `parse_classification_content(content: str | None, presented_ids: set[int]) -> ParsedClassification`. It returns `status` (`ok` / `parse_error`), the `ClassificationResult` or `None`, the parsed-output dict (including `raw_thread_id`), and the error string.
- `_attempt` must call it, and its `CallOutcome` values must be unchanged for every input.
- Expose `build_classify_system_prompt(variant: str) -> str`. The existing `_build_system_prompt` stays as an alias.

All existing clusterer tests must pass unchanged.

### 2. Shared dataset: `evals/clusterer_classify/`

New directory, following the `clusterer_merge` layout:

```
evals/clusterer_classify/
  export.sql             # read-only export of llm-path decisions (run via prod-db.sh)
  build_dataset.py       # export output → stratified, frozen dataset JSONL
  label_sheet.py         # dataset + labels ↔ xlsx labelling sheet
  labels/classify-labels.csv
  datasets/              # frozen; never edited after creation
  prompts.py             # promptfoo prompt functions
  render_tests.py        # dataset + labels → promptfoo test cases
  assert_classify.py     # promptfoo Python assertion
  report.py              # promptfoo results → classify score table
  retrieval_eval.py      # deterministic retrieval re-scoring eval
  retrieval-configs.yaml # named retrieval configurations; `production` first
  promptfooconfig.yaml
  smoke.promptfooconfig.yaml
  fixtures/              # synthetic decisions + labels for smoke and unit tests
```

**`export.sql`** selects `article_cluster_decisions` rows with `path = 'llm'` and `decided_at >= now() - interval '30 days'`. It outputs one JSON object per line with:
- the decision columns `id`, `decided_at`, `article_id`, `source_id`, `label`, `llm_thread_id`, `result_thread_id`, `created_thread`, `chosen_rank`, `confidence`, `pool_size`, `presented_count`, `candidates`, `classifier_input`, `prompt_variant` and `model`;
- `source_name`, joined from `sources`;
- for each logged candidate: `current_title` (`threads.representative_title`, or null if the thread no longer exists) and `first_seen`;
- `absorbed_into`: if `result_thread_id` was created by this decision and later absorbed by a committed merge, the `keep_id` of that `thread_merge_decisions` row (`outcome = 'merged'`, `absorb_id = result_thread_id`), with the keep thread's `first_seen` and current title, otherwise null.

It must be a single read-only query (CTEs and `SELECT` only, with no `SET` or session statements: `prod-db.sh` enforces read-only). Article title and summary are taken from `classifier_input`, not from `articles`, so purged articles remain usable.

`absorbed_into` follows merge chains. If the keep thread was itself later absorbed, it resolves to the final surviving thread. It also reports `absorbed_into_direct`, the first `keep_id`, which is what silver labels use, because that thread existed at decision time.

**`build_dataset.py --out <file> [--per-stratum N=60] [--seed S=0]`** reads the export from stdin and writes a frozen JSONL dataset keyed by `decision_id`. Each record holds:
- the fields above;
- `presented_ids`;
- `article_title` and `article_summary`, parsed from the `## Article` block of `classifier_input`:
  - the title is the text after `Title: ` on its line;
  - the summary is everything from `Summary: ` up to, but not including, the line starting `Topics: `, so it may span several lines;
  - the placeholders `(no title)` and `(no summary)` become null;
- `strata`, a list of tags.

The strata are:

| Stratum | Rule | Kept |
|---|---|---|
| `merge_split` | `absorbed_into` is not null | all |
| `near_miss` | `created_thread` and the max `composite_score` among presented candidates ≥ 0.35 | up to N |
| `low_confidence` | `confidence < 0.6` | up to N |
| `attach` | not `created_thread` | up to N |
| `random` | uniform sample over all decisions | N |

A decision can carry several strata. Sampling is deterministic for a given seed and input. It refuses to overwrite an existing file.

**Labels** (`labels/classify-labels.csv`) have columns `decision_id,gold,tags,notes,labeled_by,labeled_at`. `gold` is either `new` (no thread that existed at decision time covers the same story) or a `;`-separated list of acceptable thread IDs (several when two candidates are the same story). `labeled_by` is `human` or `merge`.

**Merge-derived silver labels:** `build_dataset.py --labels <csv>` appends a `labeled_by=merge` row with `gold = <absorbed_into_direct>` for each `merge_split` record. It does this only when the keep thread existed at decision time (it appears in the logged `candidates`, or its `first_seen` < `decided_at`), and only when the decision has no label yet. It never overwrites a `human` row.

**`label_sheet.py export --dataset --labels --out [--limit N] [--seed S]` / `import --sheet --labels`**, as in `clusterer_merge/label_sheet.py`:
- `export` writes an xlsx with one row per unlabelled decision (or per decision with only a `merge` label, which humans should confirm). It shows:
  - the article title, summary and source;
  - every logged candidate as `rank. [P] thread_id: title`, where `[P]` marks presented candidates. The title comes from `classifier_input` for presented candidates, and `current_title` otherwise.
  - an empty `your_gold` column.

  It must not show the production label, chosen thread, confidence or `absorbed_into`, to avoid biasing the labeller.
- `import` validates `your_gold` (`new`, `skip`, or `;`-separated integers that appear in that decision's logged candidates or equal its `absorbed_into_direct`). It writes `human` rows, replacing any existing row for the same decision, and writes nothing if any value is invalid. Blank values and `skip` are ignored.

### 3. Classify replay eval (promptfoo)

- **`prompts.py`:** `classify_v1`, `classify_v2` and `classify_v3` each return `[{"role": "system", "content": build_classify_system_prompt(v)}, {"role": "user", "content": classifier_input}]`. The user message is the logged `classifier_input`, byte for byte.
- **`promptfooconfig.yaml`:**
  - providers through `shared/litellm_provider.py`: `luna-none`, mirroring production classify (`gpt-6-luna`, which is the model in prod `llm_calls`; `reasoning_effort: none`; `max_completion_tokens: 512`; temperature 0, which equals the `CLUSTERER_LLM_TEMPERATURE` default), and `terra-none` (`gpt-6.1-terra`, the same parameters);
  - prompts `v1`, `v2` and `v3`.
- **`render_tests.py`:**
  - joins dataset and labels, with `human` labels only by default; `--include-silver` adds `merge` labels;
  - supports `--only-stratum` / `--exclude-stratum`;
  - puts `decision_id`, `gold`, `presented_ids`, `strata`, `labeled_by` and the production outcome (`created_thread`, `result_thread_id`) in test metadata.
- **`assert_classify.py`** parses the output with `parse_classification_content(output, presented_ids)`. Any exception raised by the parser (for example, a non-integer `thread_id`) counts as `parse_error`; the assertion must not crash. The effective outcome is the parsed `thread_id` (`None` means a new thread). It returns pass/fail plus a `named_scores`/metadata outcome class:

| Class | Gold | Effective outcome |
|---|---|---|
| `correct` | `new` | new thread |
| `correct` | thread set G | a thread in G |
| `wrong_split` | G, with G ∩ presented non-empty | new thread |
| `false_attach` | `new` | any thread |
| `wrong_thread` | G | a thread not in G |
| `parse_error` | any | parse status not `ok` |

  When G ∩ presented is empty (gold not presented), the correct answer is a new thread. The case is also tagged `gold_not_presented`.

- **`report.py <results.json>`** prints one row per prompt × provider with:
  - `n`, `accuracy`, and the counts and rates of `wrong_split`, `false_attach`, `wrong_thread` and `parse_error`;
  - `prod_agree`: the share of cases where the effective outcome equals the logged production outcome;
  - `gold_not_presented` count.

  It also prints a per-stratum accuracy table. Rows are sorted by accuracy. It warns when silver labels are included. Rates are null when their denominator is zero.

### 4. Retrieval eval (deterministic)

**`retrieval_eval.py --dataset <f> --labels <f> [--configs retrieval-configs.yaml] [--human-only]`** evaluates every labelled decision whose gold is a thread set. Silver labels are included by default and reported separately. For each named config (`weights`, `max_candidate_threads`, `max_classifier_candidates`, `title_jaccard_threshold`) it:

1. Scores each logged candidate:
   - **`production` config:** uses the logged `composite_score` unchanged.
   - **every other config:** derives `time_proximity = (composite_score − composite_from_signals(signals, 0.0, CANDIDATE_WEIGHTS)) / CANDIDATE_WEIGHTS["time"]`, clamped to [0, 1], then rescores with `composite_from_signals(signals, time_proximity, config.weights)`.
2. Sorts candidates by score descending, breaking ties by logged `rank` ascending.
3. Applies `select_candidates`, then takes the first `max_classifier_candidates` as presented.
4. Records whether gold was **presented**, **selected** (in the `select_candidates` output) or **in the logged pool**. It also records the gold rank:
   - for selected gold, its 1-based position in the `select_candidates` output (the best one when G has several threads);
   - otherwise, its position in the re-sorted logged pool.

Output is a table per config with:
- `n`, `recall@presented`, `recall@selected`, `recall@logged_pool`, median gold rank;
- `not_in_logged_pool`: gold beyond the logged pool, a miss under every config, reported so the limit is visible;
- `replay_mismatches`: for the `production` config only, decisions whose recomputed presented set differs from the logged `presented` flags. It should be 0, and a non-zero value is printed as a warning with the IDs.

Each table is split by `labeled_by`. `--json` emits machine-readable output.

`retrieval-configs.yaml` ships with `production` (current weights and settings), `cap10` (classifier cap 10), and `title_heavy` (title weight 0.30, entity 0.20, topic 0.15, fts 0.20, url 0.10, time 0.05).

### 5. Make targets

The global `DATASET`/`LABELS`/`SHEET` defaults point at `clusterer_merge`, so add separate variables, as `RANK_DATASET` does:
- `CLASSIFY_DATASET ?=` the newest `evals/clusterer_classify/datasets/*.jsonl`;
- `CLASSIFY_LABELS ?= evals/clusterer_classify/labels/classify-labels.csv`;
- `CLASSIFY_SHEET ?= evals/results/classify-label-sheet.xlsx`.

The shared `REPEAT`, `NOCACHE`, `MAXCONCURRENCY`, `LIMIT`, `SEED`, `INCLUDE_SILVER` (→ `--include-silver`) and `ONLY_STRATA`/`EXCLUDE_STRATA` are passed through as in `eval-merge`. Targets:
- `eval-classify-export`: `prod-db.sh` → `build_dataset.py` → `datasets/decisions-<date>.jsonl`, also appending silver labels;
- `eval-classify-sheet`, `eval-classify-import`;
- `eval-classify`, `eval-classify-report`, `eval-classify-smoke` (stub provider, fixtures, no network);
- `eval-retrieval`.

**Stub provider:** classify v2/v3 contain "same story", so `evals/shared/stub_provider.py` must detect classify before its merge branch. A prompt is classify when the user message contains `## Candidate threads`. For classify it returns `{"label": "same_thread_new_fact", "thread_id": <first thread_id=N in the user message>, "confidence": 0.9, "new_facts": [], "reason": "stub"}`, or `{"label": "new_thread", "thread_id": null, "confidence": 0.9, "new_facts": [], "reason": "stub"}` when the message has no `thread_id=`. Merge and rank stub outputs must not change.

### 6. Documentation

- `evals/README.md`: a new "Grouping evals" section covering:
  - the operator loop (export → label → eval → report, retrieval);
  - the label format and silver labels;
  - outcome classes;
  - the limits: replay cannot test changes to the user-message format or to candidate counts beyond the logged input, and retrieval re-scoring cannot promote threads beyond the logged pool.
- `docs/llm-experiments.md`: list `evals/clusterer_classify/` in Offline evals.
- No CLAUDE.md changes.

## Requirements

### ADDED: offline-evals / Classify replay eval

The offline eval tooling SHALL replay logged clusterer classifier inputs byte for byte under each configured prompt and model variant. It SHALL parse responses with the production parser, and score them against human gold labels as `correct`, `wrong_split`, `false_attach`, `wrong_thread` or `parse_error`.

#### Scenario: The classifier starts a new thread although the gold thread was presented

- **WHEN** a labelled decision has gold thread 42, thread 42 is among the presented candidates, and the variant's response is `new_thread`
- **THEN** the test fails with outcome class `wrong_split`, and the report counts it in that variant's `wrong_split` rate

#### Scenario: Silver labels are excluded by default

- **WHEN** the labels file holds a `merge` row and a `human` row for different decisions, and `render_tests.py` runs without `--include-silver`
- **THEN** only the `human`-labelled decision becomes a test case

### ADDED: offline-evals / Candidate retrieval eval

The retrieval eval SHALL re-score logged candidate pools under named configurations, using the production composite and selection functions. It SHALL report recall of the gold thread at the presented, selected and logged-pool levels, and the `production` configuration MUST reproduce the logged presented sets.

#### Scenario: A larger classifier cap recovers a cap cut

- **WHEN** a labelled decision's gold thread has logged rank 7, and the configs are `production` (classifier cap 5) and `cap10`
- **THEN** the gold counts as not presented but selected under `production`, and as presented under `cap10`

#### Scenario: Production replay matches the log

- **WHEN** `retrieval_eval.py` runs the `production` config over fixture decisions logged by the current code
- **THEN** `replay_mismatches` is 0

## Files to Modify

| File | Change |
|---|---|
| `packages/aggregator-clusterer/src/aggregator_clusterer/candidates.py` | `CANDIDATE_WEIGHTS`, `composite_from_signals`, `select_candidates`; `get_candidate_pool` uses them |
| `packages/aggregator-clusterer/src/aggregator_clusterer/classification.py` | `parse_classification_content`, `build_classify_system_prompt`; `_attempt` uses them |
| `packages/aggregator-clusterer/tests/` | Unit tests for the extracted functions; `test_classify_export_sql.py` |
| `evals/clusterer_classify/*` (new) | See §2–§4 |
| `evals/shared/stub_provider.py` | Classify stub response |
| `evals/tests/test_classify_*.py`, `evals/tests/test_retrieval_eval.py` (new) | Deterministic tests; no LLM, no DB |
| `Makefile` | Targets in §5 |
| `evals/README.md`, `docs/llm-experiments.md` | §6 |

## Acceptance Criteria

1. Existing clusterer tests pass unchanged. A new test asserts that `composite_from_signals` reproduces `composite_score` for every candidate `get_candidate_pool` returns on a fixture, and that `select_candidates(pool, threshold, cap)` equals the `selected` it returns.
2. A parametrised test asserts `_attempt` returns identical `CallOutcome` fields before and after the refactor for these contents: valid attach, valid new thread, a non-presented thread ID, empty content, invalid JSON, an invalid label, and out-of-range confidence.
3. `prompts.py` tests assert that the user message equals `classifier_input` exactly, and that each system prompt equals the production `build_classify_system_prompt(v)`.
4. `build_dataset.py` tests cover:
   - stratum assignment and the per-stratum cap;
   - deterministic sampling for a fixed seed;
   - title and summary parsing from `classifier_input`, including a summary that spans several lines and the `(no title)` and `(no summary)` placeholders;
   - `absorbed_into` and `absorbed_into_direct` across a chained merge;
   - refusing to overwrite a file;
   - silver label generation, including skipping when the keep thread postdates the decision, and never overwriting a `human` row.
5. `export.sql` is checked twice:
   - a DB-free static test in `evals/tests/` (as `test_export_sql.py` does for merge) asserts there are no write or session keywords and that every §2 key is present;
   - `packages/aggregator-clusterer/tests/test_classify_export_sql.py` executes the file against the testcontainers Postgres, inside a transaction with `SET TRANSACTION READ ONLY`, with fixture decisions that include an absorbed thread and a deleted candidate thread. It asserts the §2 fields and `absorbed_into`.

   `evals/tests` stays DB-free.
6. `label_sheet.py` tests cover the round trip, rejection of invalid gold values with nothing written, the hidden production fields, and the `skip` handling.
7. `assert_classify.py` tests cover every outcome class in §3, including `gold_not_presented` with a correct new thread and with a false attach, and a non-integer `thread_id` counted as `parse_error`.
   `stub_provider` tests cover:
   - the classify output with and without candidates;
   - the v2 and v3 classify system prompts being routed to the classify branch;
   - merge and rank stub outputs being unchanged.
8. `report.py` tests cover rates, `prod_agree`, the per-stratum table, null rates on empty denominators, and the silver warning.
9. `retrieval_eval.py` tests cover the two Requirements scenarios, two candidates whose composites tie or differ by one ulp (with no spurious `replay_mismatches` under `production`), `not_in_logged_pool`, a guaranteed title match surviving a low composite, a config with changed weights reordering the pool, the `labeled_by` split, and `--json` output.
10. A DB-free, network-free test in `evals/tests` runs `retrieval_eval.py` as a subprocess on the fixture dataset and labels, and checks the table and `--json` output. The tester bead runs `make eval-classify-smoke` with the stub provider and records the printed report as evidence; this needs Node and promptfoo, which the test gate lacks.
11. The documentation in §6 is present.

## Out of Scope

- Running the eval on production data, labelling, or promoting any variant. That happens after about a week of decision-log data following the v0.1.93 deploy, and any promotion goes through a shadow test (ADR-60ce8b01).
- New classify prompt variants. This spec measures the existing v1/v2/v3 only.
- Replaying with re-rendered user messages (different candidate counts or formats), which would need thread snapshots at decision time. The retrieval eval's recall at ranks 6–10 bounds the gain from a larger classifier cap.
- Reconstructing decisions made before decision logging existed.
- Any change to the decision log, the merge pass or `daily_metrics`.

## Pending Decisions

- **Resolved: derive time proximity instead of logging it.** The weights have not changed since the decision log shipped, so the derivation is exact, and `replay_mismatches` detects drift. If the weights change in production, a later spec should log the weights or `time_proximity` with each decision.
- **Resolved: silver labels from merges.** A committed merge is an LLM judgment, not ground truth, so silver labels are excluded from classify scoring by default. They are included in retrieval by default, where they provide early signal; humans confirm them through the labelling sheet.
- **Resolved: one dataset for both evals.** Both evals use the same decisions and labels, so a single labelling pass serves both.
