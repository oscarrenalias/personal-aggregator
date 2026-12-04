---
name: Rank v3 entity extraction production cutover
id: spec-0705550d
description: null
dependencies: null
priority: null
complexity: null
status: draft
tags: []
scope:
  in: null
  out: null
feature_root_id: null
---
# Rank v3 entity extraction production cutover

## Objective

Cut over production rank prompt v3, close the expired shadow experiment, and set the important threshold to 62 while retaining the merge similarity floor of 0.20.

## Evidence and decision

The rank-entities-v3-2026-12 experiment ran November 28–30, 2026. All 430 paired outputs were recorded as successful. Mean absolute score difference was 4.49; 40 of 430 pairs (9.3%) crossed the existing threshold of 66. Predeclared criteria were MAE <= 4, flip rate <= 5%, and at least five days of testing. The manual entity review, score correlation and clustering-effect checks have not been completed. On December 4 the user explicitly chose the v3 cutover and threshold 62 based on the prior agent's recommendation, despite these limitations. Calibration evidence for 62 was not provided in this session. See ADR-59c43247.

## Changes

* Preserve a production export of shadow results and merge verdicts before cleanup.
* Set SUMMARIZE_RANK_PROMPT_VARIANT=v3 and WEB_IMPORTANT_THRESHOLD=62; keep CLUSTERER_MERGE_SIMILARITY_FLOOR=0.20 and remove LLM_EXPERIMENT.
* Recreate affected services, verify configuration and health, and execute the documented cutover cleanup, retaining the shadow table.
* Record the decision in ADR-59c43247, superseding ADR-1cb48609 while retaining its classify and surfacing rules.

## Acceptance Criteria

* The rank service runs v3, the relevant clients use threshold 62, and the clusterer uses merge floor 0.20.
* Shadow writes stop, the shadow-results table remains available and old verdicts are cleared after export.
* After rollout, review important-article distribution and classify attach rates; old articles are not automatically backfilled.
