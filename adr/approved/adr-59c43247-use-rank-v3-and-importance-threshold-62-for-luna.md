---
id: ADR-59c43247
title: Use rank v3 and importance threshold 62 for Luna
status: approved
created_at: '2026-12-04T21:58:41.844857+00:00'
authors:
- Oscar Renalias
description: null
accepted_at: '2026-12-04T22:00:23.584049+00:00'
superseded_at: null
superseded_by: null
supersedes:
- ADR-1cb48609
tags:
- llm
- clustering
related_specs:
- spec-499532a1
related_beads: []
review_after: null
---

# Use rank v3 and importance threshold 62 for Luna

## Summary

Use Luna rank prompt v3 and an importance threshold of 62 to extract entities for story clustering, accepting score distribution changes and incomplete evaluation.

## Context

ADR-1cb48609 selected rank v2 and threshold 66. Rank v3 adds named entity extraction to improve clustering candidate overlap. The rank-entities-v3-2026-12 shadow test ran from November 28 to November 30, 2026: 430 paired outputs succeeded; mean absolute score difference was 4.49 and the important cutoff at 66 flipped for 40 pairs (9.3%). These exceed the predeclared limits of 4 and 5%; the run was shorter than the planned five days, and manual entity quality and clustering effect checks were not completed. The user expressly chose to cut over and set 62 based on the prior agent's recommendation; independent calibration evidence for 62 is not available in this record.

## Decision Drivers

* Enable entity signals for grouping related coverage.
* Preserve the previously chosen attach bias and avoid claiming unmeasured quality improvements.

## Considered Options

### Option A — Adopt rank v3 and threshold 62

* Good: newly ranked articles supply named entities to clustering.
* Bad: available evidence does not establish that the revised threshold preserves the previous important-article share or that grouping quality improves.

### Option B — Keep rank v2 and threshold 66

* Good: preserves the previous established ranking configuration.
* Bad: v2 does not populate article entities, limiting the entity-overlap signal.

## Decision

For production under gpt-6-luna, use SUMMARIZE_RANK_PROMPT_VARIANT=v3 and WEB_IMPORTANT_THRESHOLD=62. Retain the attach-by-default classify rule and CLUSTERER_SURFACE_MIN_GRADE=80 from ADR-1cb48609. Future ranking-model changes must re-evaluate the importance threshold. The merge similarity floor is an independent operational setting, currently 0.20.

## Consequences

### Positive

* New ranked articles can contribute named entities to clustering.

### Negative

* The rollout proceeds without satisfying all predeclared experiment criteria; monitor importance distribution and clustering quality.
* Existing articles are not automatically reranked or backfilled with entities.
