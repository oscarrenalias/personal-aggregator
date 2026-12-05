---
name: Daily production metrics via MCP and OpenClaw Telegram
id: spec-9c75fcf7
description: null
dependencies: null
priority: null
complexity: null
status: planned
tags: []
scope:
  in: null
  out: null
feature_root_id: B-63c125ba
---
# Daily production metrics via MCP and OpenClaw Telegram

## Objective

Give OpenClaw one read-only MCP tool for a daily Personal Aggregator health, cost, and grouping report. Document how the operator can schedule a native OpenClaw agent turn to deliver a short digest to the owner's verified private Telegram DM. Keep a weekly review focused on whether related coverage appears together in the recent thread view.

## Context

Production uses rank prompt v3, an importance cutoff of 62, and a merge floor of 0.20 as of this draft. The merge prompt is v4b on Terra. The existing MCP tools expose pipeline status, recent threads, and LLM totals by service and model. They cannot provide an exact count of committed LLM-confirmed merges or the similarity scores of the pairs checked. `llm_calls` records provider calls. Thread deltas record merges on the surviving thread, whose deltas can disappear if that thread is later absorbed or deleted. Neither source can independently answer how a different floor would have filtered confirmed merges.

## Changes

- Add a Postgres migration for durable merge decision events indexed by time. Record the time, the two thread IDs, decision method (`llm` or `title`), outcome, and, for LLM checks, the original unrounded candidate score used for admission, floor, prompt variant, and model. Capture configuration at decision time to support comparisons across restarts or settings changes. Avoid cascading references to live threads. The clusterer writes events and the janitor owns their configurable retention, defaulting to 30 days.
- Record one logical outcome per evaluated pair per committed pass. Carry a typed result from the production LLM check so transport failures, malformed responses, and a valid `same_story=false` can be reported separately. Preserve the existing fail-open and verdict-cache policy. Keep cache skips separate and exclude shadow calls from production decisions. Commit a successful outcome in the same transaction as the merge. Use `llm_calls` separately for provider attempts, errors and recorded costs, including calls from a pass whose changes rolled back.
- Persist observation coverage independently of decision rows, including after rollout and during healthy idle periods. Define the expected heartbeat cadence and gap threshold so the reporting tool can distinguish a covered zero from a pre-rollout, expired, or incomplete window. Include coverage for the day and baseline and mark gaps explicitly.
- Add `daily_metrics` to the existing aggregator MCP server. Return the last completed calendar day and a baseline over the preceding seven completed days. Default to `Europe/Helsinki`, validate any timezone override and use explicit half-open UTC bounds computed from local calendar dates. Return stable structured fields, window boundaries and measurement availability. Keep queries bounded to the requested windows.
- Count retained articles by latest successful `summarized_at`, including reranks. Label the count and entity coverage as based on retained rows. Compute the share above an explicitly sourced cutoff, or mark the share unavailable. Distinguish logical merge checks, confirmed outcomes, and provider attempts. Break out production and shadow spend by operation and model, including experiment-tagged controls in production and reporting the number of unpriced calls. Compare daily totals against the baseline daily mean, and compute baseline rates from aggregate numerators and denominators. A rate with no eligible denominator is unavailable. Distinguish current pipeline health from windowed metrics. Never infer unavailable worker settings from MCP defaults.
- For alternate floors, show how many already checked candidates and successful merges scored below each proposed floor. Label this as a filter over observed checks, since earlier merge decisions change later candidates.
- Deliver a [native OpenClaw setup runbook](../../deploy/openclaw/README.md) with a suggested prompt for an aggregate digest from `daily_metrics`, an MCP-only preview, and instructions for an explicit verified private Telegram DM. Recommend 08:00 Europe/Helsinki. The operator owns configuring OpenClaw, verifying delivery, enabling the schedule, and resolving uncertain deliveries using native run history and the private DM.
- Document a weekly qualitative review using existing MCP reads of recent threads and their members. Sample for split stories or unrelated coverage grouped together. Use labeled evaluations for prompt comparisons, since configuration, inputs, and volume can change together in production.

## Requirements

### ADDED: aggregator-monitoring / Durable merge outcomes

The clusterer SHALL record the decision and candidate score actually used for each production LLM merge check. A successful outcome SHALL represent a committed merge and remain measurable if either thread is later removed, until the janitor expires the event.

#### Scenario: An absorbed thread is later absent

- **WHEN** a merge succeeds and either source thread can no longer be loaded
- **THEN** the committed outcome still counts once in its original reporting window
- **AND** the LLM-confirmed merge rate divides committed LLM merges by all logical production LLM checks in the covered window, including failed checks but excluding title merges, cache skips, and shadow calls

### ADDED: aggregator-monitoring / Read-only daily metrics

The MCP server SHALL return windowed metrics for a completed local day and its preceding seven-day baseline, with explicit coverage for unavailable data.

#### Scenario: The report spans the instrumentation rollout

- **WHEN** some of the reporting days predate merge event collection
- **THEN** available telemetry still appears and missing merge outcomes are flagged as unavailable or partial
- **AND** the report uses the actual local calendar boundaries, including on daylight-saving transition days

### ADDED: aggregator-monitoring / Private Telegram digest

The runbook SHALL document how the operator configures a native OpenClaw agent turn to use `daily_metrics` as its metrics source and deliver its reply to the configured private Telegram DM.

#### Scenario: Metrics are unavailable

- **WHEN** the MCP request fails or metrics for the requested window are unavailable
- **THEN** the suggested prompt directs the agent to report the gap explicitly and to label partial counts as observed

## Verification

- Test committed merges, negative and failed checks, title merges, and survival after thread deletion. Verify costs by operation and model against a controlled database fixture.
- Test local-day boundaries, unavailable historical outcomes and days with zero eligible articles. Verify the alternate-floor counts use recorded scores and do not claim a historical replay.
- Document a dry run through the OpenClaw Control UI that calls only `daily_metrics` and checks the report dates and coverage. The operator can verify private Telegram delivery separately before enabling recurrence.

## Scope

This work adds observability and instructions for native OpenClaw delivery. Live OpenClaw configuration, scheduling, and sending are operator-owned. Merge behavior, ranking settings, and production access boundaries stay as established. Historical outcome counts use recorded decision events.

Related decisions include ADR-05d319a8 (shared Postgres), ADR-68d3ed6a (janitor retention), ADR-9e36df3b (LLM telemetry), and ADR-f8cc0455 (labeled offline evaluation).
