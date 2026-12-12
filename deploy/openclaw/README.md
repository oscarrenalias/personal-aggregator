# Daily production metrics in OpenClaw

OpenClaw runs the report as a native scheduled agent turn. The operator owns
the MCP connection, schedule, and Telegram delivery.

## Connect the reporting agent

In the OpenClaw Control UI under **Settings → MCP**, add the Personal
Aggregator server using **Streamable HTTP** and the private MCP endpoint
reachable from the Gateway (default path `/mcp`). Make `daily_metrics`
available to the reporting agent. For a dedicated report connection, set its
tool include filter to `daily_metrics`.
[OpenClaw MCP setup](https://docs.openclaw.ai/tools/mcp)

## Preview with MCP only

In a Control UI chat with the reporting agent, ask it to call only the
aggregator's `daily_metrics` tool with the following arguments. Replace the
example date with a completed Helsinki calendar date. Ask for the tool result
in the Control UI, with no scheduler or messaging tool calls.

```json
{
  "timezone": "Europe/Helsinki",
  "report_date": "2026-12-04",
  "importance_cutoff": 62,
  "importance_cutoff_source": "ADR-59c43247"
}
```

Read `grouping_metrics` first (see below), then check that `bounds.day` matches the requested local date and
`bounds.baseline` covers the preceding seven local dates. Check the merge
coverage and telemetry availability for both windows before interpreting the
numbers.

## Set up the daily agent turn

1. In OpenClaw **Automations**, create a recurring agent turn with its own
   session. Select the reporting agent and use the prompt below. Set the cron
   expression to `0 8 * * *` and the timezone to `Europe/Helsinki` for the
   default schedule of 08:00 local time. Before saving, open **Advanced** and
   turn off **Turn on after creating** to save the job paused. If creating it
   through the CLI, use `--disabled`.
   [OpenClaw automation management](https://docs.openclaw.ai/automation/cron-jobs/managing-jobs#managing-jobs)
2. Under **Send results**, choose delivery to a chat and select **Telegram**.
   Set the bot account ID explicitly (`default` if that is the account's ID)
   and enter the exact positive numeric chat ID of the owner's already paired,
   verified private DM. Leave the topic unset. Check the account and recipient
   in the automation's delivery settings before enabling it.
   [Telegram setup](https://docs.openclaw.ai/channels/telegram/setup)
   [OpenClaw automation delivery](https://docs.openclaw.ai/automation/cron-jobs/delivery)
3. Keep the schedule disabled until the MCP preview succeeds. When ready to
   verify delivery, the operator can run the configured turn once and inspect
   the private DM and OpenClaw run history before enabling recurrence. To
   revisit a specific report, pass its original local date as `report_date`.
   Check run history and the private DM before resending an uncertain delivery.

### Suggested agent prompt

> Call the Personal Aggregator `daily_metrics` MCP tool with
> `timezone="Europe/Helsinki"`, `importance_cutoff=62`, and
> `importance_cutoff_source="ADR-59c43247"`. For the recurring report, omit
> `report_date` to use the latest completed Helsinki day.
>
> Return a short aggregate digest as your final reply for OpenClaw to deliver.
> Lead with grouping, from `grouping_metrics`: the report date and timezone,
> the overall attach rate (day versus baseline), the `extended_window`
> block (watch `attach_to_older_rate` against baseline), the `miss_attribution`
> counts by class for LLM and title merges, new-thread near misses, and the
> suspected unrepaired split count. State its `availability` and treat
> anything other than `complete` as observed only. Then include retained
> article volume, entity and importance shares, observed logical merge checks,
> committed LLM merges and the confirmation rate when available. Include
> recorded provider attempts, errors, known USD costs and unpriced calls, with
> production and shadow figures labeled separately. Highlight relevant
> operation or model breakdowns and compare with the preceding seven-day
> baseline where available. Label day and baseline coverage, and identify
> current pipeline health as a separate snapshot. If the tool call fails,
> return a short unavailable notice. Report missing values as unavailable and
> partial counts as observed only. Use only the MCP tool and leave delivery to
> the automation.

If the production importance cutoff changes, update the prompt with both the
verified cutoff and its source.

## Interpret the rollups

### Grouping first

`grouping_metrics` (day and baseline) is read from the clusterer's
`article_cluster_decisions` log and answers whether articles are being grouped
correctly. Check `availability` first: `complete` means every assignment has a
logged decision, `partial` means some assignments predate the log or were not
logged (`unlogged_assignments`), and `unavailable` means none were. Then read
`attach_rate` (dedup, llm, overall), `pool_health`, `llm_error_rate`,
`near_misses` (new threads created although a presented candidate scored at
least `near_miss_score`, default 0.35), `per_source`, and
`suspected_unrepaired_splits`.

`extended_window` reports the extended candidate window (see
`CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED`): `decisions_with_older_presented`
counts decisions where a thread older than the fast window reached the
classifier, and `attach_to_older_rate` is the share of attaches that went to
such an older thread. A rate that jumps with no matching drop in
`retrieval_miss` merges suggests the gate is too loose.

`miss_attribution` explains each committed merge, meaning a story the
clusterer first split into two threads. It is keyed by merge method (`llm`,
`title`), and each merge is attributed to the decision that created the
absorbed thread:

- `classifier_split`: the kept thread was shown to the classifier, which still
  started a new thread. This points to the classify prompt or model.
- `cap_cut`: the kept thread was scored but not presented because of the
  classifier candidate cap (`CLUSTERER_MAX_CLASSIFIER_CANDIDATES`). Consider
  raising the cap.
- `retrieval_miss`: the kept thread was not in the logged candidate pool at
  all. This points to candidate selection (windows, entity or topic overlap).
- `dedup_or_blocked`: the absorbed thread was founded by a dedup or blocked
  decision, not the classifier.
- `unattributed`: no founding decision is logged, for example before rollout or
  after retention purged it. Do not read it as a classifier fault.

`suspected_unrepaired_splits` counts surviving threads created within 48 hours
that share entities or title wording and that the merge pass has not repaired.
Pass `near_miss_score` to `daily_metrics` to tune the near-miss threshold. The
janitor keeps decision rows for 30 days by default
(`JANITOR_CLUSTER_DECISION_RETENTION_DAYS`), and `CLUSTERER_DECISION_LOG_POOL_SIZE`
(default 20) bounds how many scored candidates each row records.

### Other rollups

- The day and baseline use local calendar dates with inclusive start and
  exclusive end UTC bounds. Daylight-saving transitions can produce a 23- or
  25-hour day. Baseline additive values are daily means. Baseline rates use
  summed numerators and denominators across the seven days.
- Article and entity metrics count currently retained rows by latest
  successful `summarized_at`. Entity share uses all retained rows. Importance
  share uses retained rows with a score and includes scores equal to the sourced
  cutoff. A zero denominator makes the corresponding rate unavailable.
- Merge observation starts after the schema migrations and clusterer rollout.
  The clusterer records coverage while holding its advisory lock, at a default
  poll cadence of 60 seconds. Each window is complete when coverage spans the
  entire window, partial when only some of it is covered, or unavailable when
  none of it is covered. Partial counts describe observed decisions only. A
  fully covered window can report zero checks. The confirmation rate requires
  complete coverage and divides committed LLM merges by logical production
  LLM checks, including negative and failed checks. Title merges, cache skips,
  and shadow calls are excluded from that rate. Alternate floors filter
  observed candidate scores and outcomes. Earlier merge choices change which
  candidates would exist in a historical replay.
- Provider telemetry counts recorded attempts with unverified coverage.
  Known costs sum priced calls, and unpriced calls are counted separately.
  Production includes experiment controls. Provider attempts and logical merge
  checks measure different events. Current pipeline health is sampled when the
  tool runs.
- The janitor retains merge decisions and coverage for 30 days by default
  (`JANITOR_MERGE_OBSERVATION_RETENTION_DAYS`). A full report requires coverage
  across eight calendar days. Delayed reports need enough retention to cover
  the older window. Article and provider telemetry retention also affect
  historical totals.

## Weekly grouping review

Use `list_threads` with `sort="recent"` and `limit=30`, then use `get_thread`
to inspect the members of sampled threads. Record the review date, thread IDs,
and relevant member headlines or URLs when one story is split across threads
or unrelated stories are grouped together. Use a fixed human-labelled offline
evaluation set and the existing shadow evaluation workflow when comparing
merge prompts or models.
