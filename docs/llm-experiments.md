# LLM shadow evaluation framework

How LLM prompt/model variants are screened offline and shadow-tested before cutover (ADR-f8cc0455, ADR-60ce8b01). Env vars (`LLM_EXPERIMENT`, reasoning-effort and prompt-variant settings) are listed in [`configuration.md`](configuration.md).

`aggregator_common.experiment` provides a low-overhead A/B shadow harness that runs experimental LLM arms alongside the production call without blocking it. All shadow work runs on a background thread pool (2 workers, queue depth 50); if the queue is full the item is silently dropped. The production call is never delayed.

## Configuration (`LLM_EXPERIMENT`)

Set `LLM_EXPERIMENT` to a JSON object (see `.env.example` for the full experiment config). Top-level fields:

| Field | Type | Description |
|---|---|---|
| `name` | string | Experiment identifier, stamped on every row |
| `enabled` | bool | Set `false` to disable without removing the config |
| `until` | ISO-8601 UTC timestamp | Shadow calls stop after this date |
| `max_daily_cost_usd` | float | Daily cost cap for shadow arms (evaluated against `llm_calls` where `arm != "control"`) |
| `operations` | object | Per-operation config keyed by operation name |

Valid operation keys: `summarize_rank.rank`, `clusterer.classify`, `clusterer.merge`, `clusterer.consolidate_facts`, `brief.generate`. Each operation accepts `sample_rate` (0.0–1.0) and `arms` (list of `{name, model, params, prompt}`). A `null` value in `params` removes that key from the control kwargs. `messages`, `tools`, `tool_choice`, `response_format`, `timeout`, and `metadata` cannot be overridden in `params` — a config error disables the experiment. `prompt` is an optional top-level arm key (not a `params` key) specifying the prompt variant for that arm (e.g. `"v2"`); omitting it defaults to `"v1"`. Valid values are registered per-operation in `PROMPT_VARIANTS` in `experiment.py`; an unregistered value disables the experiment with one ERROR log. For `clusterer.classify`, valid prompt variants are `v1`, `v2`, and `v3` — `v3` uses an attach-by-default bias prompt that prefers assigning articles to existing threads.

Unset, empty, or `"enabled": false` → no sampling and no shadow work; the production call path behaves exactly as without the variable.

## Shadow contract

- **Non-interference** — shadow calls run after the production call completes, on a background thread pool. The production call's result is always the one persisted; shadow output is only written to `llm_shadow_results`.
- **Sampling** — deterministic by `sha256(f"{name}:{operation}:{ref_id}")` so the same article gets the same decision across process restarts. Items with `ref_id is None` are never sampled.
- **Budget guard** — daily shadow cost is cached from `llm_calls` every 60 s; once `max_daily_cost_usd` is reached all shadow items are skipped for the remainder of the day.
- **`until` guard** — no shadow sampling after the configured UTC timestamp, regardless of budget.
- **Control metadata tagging** — when an item is sampled, the production LLM call receives `metadata.experiment=<name>` and `metadata.arm="control"`; arm calls receive `metadata.arm=<arm_name>`. Items skipped at any decision step leave control metadata untagged.
- **`allowed_openai_params`** — when `reasoning_effort` is present in the effective arm kwargs, `build_arm_kwargs` automatically adds `allowed_openai_params=["reasoning_effort"]` to satisfy litellm's client-side validation.
- **Arm params when control uses reasoning** — shadow arms receive the transformed control kwargs (after `apply_reasoning_params`). When control has a `reasoning_effort` set, the control kwargs already use `max_completion_tokens` (not `max_tokens`) and have `temperature` removed. Future arm `params` blocks must therefore use `max_completion_tokens`, not `max_tokens`; an arm that needs `temperature` (e.g. `reasoning_effort: none` over a `low`-effort control) must set it explicitly in its `params`.

## `brief.generate` operation

Unlike the single-call operations (`summarize_rank.rank`, `clusterer.*`), `brief.generate` re-runs the **full brief agent tool loop** in read-only shadow sessions after the production brief has been committed and its session closed. `ref_id` = `str(brief.id)`. **Only `origin='auto'` (scheduled) briefs are shadowed** — manual briefs (admin CLI or MCP `refresh_brief`) are never passed to `experiment.decide`.

**Responses bridge.** `gpt-6-luna` on Chat Completions supports function tools only with `reasoning_effort="none"`. At `low` or `medium` effort the API requires the OpenAI Responses bridge: `model="openai/responses/gpt-6-luna"`. Parameter constraints for Responses bridge arms: `temperature` must be removed (set `null` in `params`) and `max_tokens` replaced by `max_completion_tokens`. The `luna-none` arm uses Chat Completions directly and only needs the `max_tokens` → `max_completion_tokens` swap. (Findings from spec A, phase 0.)

Recommended `brief.generate` config block:

```json
"brief.generate": {"sample_rate": 1.0, "arms": [
  {"name": "luna-none",   "model": "gpt-6-luna",                  "params": {"reasoning_effort": "none",                          "max_tokens": null, "max_completion_tokens": 8192}},
  {"name": "luna-low",    "model": "openai/responses/gpt-6-luna", "params": {"reasoning_effort": "low",    "temperature": null, "max_tokens": null, "max_completion_tokens": 8192}},
  {"name": "luna-medium", "model": "openai/responses/gpt-6-luna", "params": {"reasoning_effort": "medium", "temperature": null, "max_tokens": null, "max_completion_tokens": 8192}}
]}
```

**Deadline.** All arms share a 600 s budget starting when the shadow run begins (post-commit). Arms not started before the deadline get no row (counted as `skipped_deadline` in logs). The deadline is checked before each arm and before each turn inside `run_brief_loop`. SIGTERM also stops the runner between arms via `stop_event`.

**Row `output`.** Each row stores `{"payload": <BriefSubmitSchema as JSON>, "turns": int, "forced_submit": bool, "corrective_turn": bool}`. Payloads are never truncated (`truncate_raw=False`). Partial items are accepted — arms that completed before the deadline are written even when later arms are skipped, unlike the all-or-nothing rule for single-call operations.

## Storage

**`llm_calls` — new columns (migration `d6e7f8a9b0c1`)**

| Column | Type | Description |
|---|---|---|
| `experiment` | `text` (nullable) | Experiment name; `NULL` for non-experiment calls |
| `arm` | `text` (nullable) | `"control"` for production calls tagged with an active experiment; arm name for shadow arms |
| `reasoning_effort` | `text` (nullable) | `reasoning_effort` parameter passed to the model (e.g. `"low"`, `"medium"`, `"none"`) |
| `reasoning_tokens` | `integer` (nullable) | Reasoning tokens consumed, from LLM response usage |

Index `ix_llm_calls_experiment_arm` on `(experiment, arm, service, operation, ref_id)` for analysis joins.

**`llm_shadow_results` table (migration `d6e7f8a9b0c1`)**

Stores raw outcomes of both control and shadow arms for offline comparison.

| Column | Type | Description |
|---|---|---|
| `id` | bigint identity | PK |
| `created_at` | timestamptz | Auto-set by DB (`now()`) |
| `experiment` | text | Experiment name |
| `service` | text | Service component (e.g. `summarize_rank`) |
| `operation` | text | Operation key (e.g. `rank`) |
| `ref_id` | text | Article or thread ID the call was made for |
| `arm` | text | `"control"` or arm name |
| `model` | text | Model string used |
| `prompt_hash` | text | SHA-256 of the serialised messages list |
| `status` | text | `ok`, `parse_error`, `api_error`, `timeout`, or `refusal` |
| `attempts` | int | Retry count for this outcome |
| `params` | jsonb | Arm-specific params (empty object for control) |
| `output` | jsonb | Parsed structured output (nullable) |
| `raw_output` | text | Truncated raw LLM text (≤ 8 KB, nullable) |
| `error` | text | Error message (≤ 2 KB, nullable) |
| `request_ids` | jsonb | LLM provider request IDs (nullable) |

Unique constraint `uq_llm_shadow_results_item_arm` on `(experiment, service, operation, ref_id, arm)`; duplicate writes use `ON CONFLICT DO NOTHING`.

**Retention** — `llm_shadow_results` has **no janitor retention policy**. The table is emptied at cutover by `aggregator-admin ops llm-cutover-cleanup`; the table is kept for future experiments.

## Operator deploy note

Before deploying the shadow framework, raise the article retention period to cover the full experiment window so articles are not purged before analysis completes:

```
JANITOR_ARTICLE_RETENTION_DAYS=35
```

The default is 14 days; 35 covers a month-long experiment with a one-week buffer. Revert to 14 at cutover (run `aggregator-admin ops llm-cutover-cleanup` and restore `JANITOR_ARTICLE_RETENTION_DAYS=14`).

## Offline evals

`evals/` contains offline promptfoo eval tooling for benchmarking prompt and model variants against frozen, human-labelled datasets (ADR-f8cc0455). The two-stage rule: **screen offline first** (run `make eval-merge` or `make eval-rank`) **then shadow-test before cutover** (configure `LLM_EXPERIMENT`, ADR-9687cb01). Never promote a prompt variant straight to production without both stages. The `eval-*` Makefile targets cover the full operator loop — export → label → eval → report/view. See `evals/README.md` for details.

**Suites:**
- `evals/clusterer_merge/` — merge-decision accuracy against human labels; targets `eval-merge-*`.
- `evals/clusterer_classify/` — grouping evals: `clusterer.classify` replay scored against human gold labels (outcome classes `correct`, `wrong_split`, `false_attach`, `wrong_thread`, `parse_error`) plus a deterministic candidate-retrieval re-scoring eval; targets `eval-classify-*` and `eval-retrieval`. See `evals/README.md` (Grouping evals).
- `evals/summarize_rank/` — regression/stability eval for `summarize_rank.rank` prompt v2 vs v3 (entity extraction); no human labels required; targets `eval-rank-*`. Metrics: parse failure rate, mae, Spearman rho, flip rate across threshold, v3 entity coverage and median entity count. PASS/FAIL criteria are defined in `spec-499532a1`.
