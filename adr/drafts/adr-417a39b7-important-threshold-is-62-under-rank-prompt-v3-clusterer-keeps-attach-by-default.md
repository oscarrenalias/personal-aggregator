---
id: ADR-417a39b7
title: "Important threshold is 62 under rank prompt v3; clusterer keeps attach-by-default"
status: draft
created_at: 2026-12-04T21:50:02.810018+00:00
authors: ['Renalias, Oscar']
description: 
tags: [llm, clustering]
related_specs: [spec-60f62de8]
related_beads: 
supersedes: 
---
# Important threshold is 62 under rank prompt v3; clusterer keeps attach-by-default

## Summary

In the context of switching summarize-rank to prompt `v3` (which adds entity extraction), facing `v3` scoring articles near the threshold about 2 points lower than `v2`, we decided that `WEB_IMPORTANT_THRESHOLD` becomes 62 together with `SUMMARIZE_RANK_PROMPT_VARIANT=v3`, to keep the important view the same size, accepting a threshold that is again not a band boundary of the prompt.

## Context

This ADR supersedes ADR-1cb48609. Its classify decision is restated unchanged; only the threshold changes.

ADR-1cb48609 set the threshold to 66 for gpt-6-luna with rank prompt `v2`, where 66 gave the target important share. Rank prompt `v3` (spec-499532a1, amended) adds an entity-extraction step so the clusterer's entity overlap works. It was screened offline (evals/summarize_rank, 150 articles, dataset `articles-2026-11-28`) and shadow-tested in production (`rank-entities-v3-2026-12`, 2026-11-28 → 2026-11-30, 430 articles, 0 errors, 0 parse failures).

Overall score agreement with `v2` was within run-to-run noise (mean absolute difference 4.5 against a `v2`-vs-`v2` noise floor of 4.1; Spearman 0.94), but the threshold flips were one-sided. At 66, 30 articles fell below the threshold and 10 rose above it; the mean difference for `v2` scores 56–75 was −2.3. The share ≥66 dropped from 25.6% (`v2`) to 20.9% (`v3`). Under `v3` the share ≥62 is 25.6%, and flips between `v2`@66 and `v3`@62 are balanced (20 up, 20 down). Scores cluster on round values, so 63–65 give the same share as 66. The share ≥80 is 1.6% (`v2`) and 1.2% (`v3`), a difference of 2 articles.

## Decision Drivers

* Importance must mean the same share of articles across prompt and model changes (carried over from ADR-1cb48609).
* Entity extraction is required for clustering; the rank call is the only LLM step that reads every article.
* Thresholds are cheaper to move than prompts are to re-tune.

## Considered Options

### Option A — Threshold 62 with `v3`

* Good: the important share matches `v2`@66 exactly on the shadow sample (25.6%), with balanced flips.
* Good: a config change only; reversible together with the prompt variant.
* Bad: 62 is not a band boundary in the prompt, so its meaning is purely empirical.

### Option B — Keep 66 with `v3`

* Good: no threshold change or documentation churn.
* Bad: the important view shrinks by about a fifth (25.6% → 20.9%), a visible change for the reader.

### Option C — Re-tune the `v3` prompt to restore `v2` scores

* Good: keeps 66.
* Bad: another offline eval and shadow round to chase a 2-point offset; the likely cause (inserting a step before scoring) cannot be removed without dropping entity extraction from the call.

## Decision

Under gpt-6-luna:

* `clusterer.classify` uses the attach-by-default rule: split into a new thread only when the main subject differs; a new development is never by itself a reason to split; if unsure, attach (unchanged from ADR-1cb48609);
* `WEB_IMPORTANT_THRESHOLD=62` is set together with `SUMMARIZE_RANK_PROMPT_VARIANT=v3`. With rank prompt `v2` the threshold remains 66; the two settings MUST be changed together, including on rollback;
* `CLUSTERER_SURFACE_MIN_GRADE` stays 80.

Thresholds are specific to the model and prompt: any future change to the ranking model or rank prompt MUST re-derive the threshold from shadow evaluation (ADR-60ce8b01).

## Consequences

### Positive

* The important view keeps its size through the entity-extraction change.
* Entities become available to clustering without a visible change in what counts as important.

### Negative

* Rolling back to `v2` also requires restoring 66; forgetting one inflates or shrinks the important view.
* Docs and the `.env.example` cutover notes must state 62 and why.
