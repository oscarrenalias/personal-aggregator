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

## Requirement: Durable grouping decisions
<!-- source: spec-91a10904 -->

The clusterer SHALL record one decision row for every grouping attempt, committed in the same transaction as the resulting thread membership. The row SHALL include the scored candidate pool, the presented subset, and the exact classifier input used. Logging MUST NOT change which candidates are presented or the resulting grouping.

### Scenario: An article starts a new thread after the LLM classifier ran

- **WHEN** the classifier returns `new_thread` for an article with five presented candidates out of a scored pool of 30
- **THEN** one decision row records `path='llm'`, `created_thread=true`, `pool_size=30`, `presented_count=5`, the top logged candidates with their signals and `presented` flags, and the classifier input
- **AND** the article's membership and the decision row are committed together

### Scenario: Classification fails and is retried

- **WHEN** the classifier call fails and the article stays unassigned, and a later cycle classifies it successfully
- **THEN** two decision rows exist for the article: one `llm_error` with no result thread, and one `llm` with the committed outcome

## Requirement: Grouping miss attribution
<!-- source: spec-91a10904 -->

The `daily_metrics` tool SHALL attribute every committed merge in the window to the decision that created the absorbed thread, as `classifier_split`, `cap_cut`, `retrieval_miss`, `dedup_or_blocked` or `unattributed`.

### Scenario: The classifier saw the right thread but started a new one

- **WHEN** thread B was created by an `llm` decision that presented thread A, and A later absorbs B in a committed merge
- **THEN** the merge counts as `classifier_split` in the window of the merge decision

### Scenario: Decisions predate the rollout

- **WHEN** an absorbed thread was created before decision logging existed
- **THEN** the merge counts as `unattributed`, and grouping availability is reported as partial when the window contains assignments without decision rows
