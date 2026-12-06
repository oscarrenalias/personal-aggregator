# aggregator-monitoring

## Requirement: Durable merge outcomes
<!-- source: spec-9c75fcf7 -->

The clusterer SHALL record the decision and candidate score actually used for each production LLM merge check. A successful outcome SHALL represent a committed merge and remain measurable if either thread is later removed, until the janitor expires the event.

### Scenario: An absorbed thread is later absent

- **WHEN** a merge succeeds and either source thread can no longer be loaded
- **THEN** the committed outcome still counts once in its original reporting window
- **AND** the LLM-confirmed merge rate divides committed LLM merges by all logical production LLM checks in the covered window, including failed checks but excluding title merges, cache skips, and shadow calls

## Requirement: Read-only daily metrics
<!-- source: spec-9c75fcf7 -->

The MCP server SHALL return windowed metrics for a completed local day and its preceding seven-day baseline, with explicit coverage for unavailable data.

### Scenario: The report spans the instrumentation rollout

- **WHEN** some of the reporting days predate merge event collection
- **THEN** available telemetry still appears and missing merge outcomes are flagged as unavailable or partial
- **AND** the report uses the actual local calendar boundaries, including on daylight-saving transition days

## Requirement: Private Telegram digest
<!-- source: spec-9c75fcf7 -->

The runbook SHALL document how the operator configures a native OpenClaw agent turn to use `daily_metrics` as its metrics source and deliver its reply to the configured private Telegram DM.

### Scenario: Metrics are unavailable

- **WHEN** the MCP request fails or metrics for the requested window are unavailable
- **THEN** the suggested prompt directs the agent to report the gap explicitly and to label partial counts as observed
