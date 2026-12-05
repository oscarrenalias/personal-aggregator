# Daily metrics digest

Run the command on the OpenClaw Gateway host with Python 3.12 or later and the
repository's MCP SDK version (currently `mcp==1.27.2`). The job targets
OpenClaw 2026.10.4 command automations and the `cron.list`,
`conversations.list`, and `conversations.send` Gateway methods.

Copy `digest-config.example.json` to an operator-managed path. Set the private
aggregator MCP endpoint, a database path under a persistent local directory
writable by the Gateway user, and the exact OpenClaw agent, Telegram account,
and positive numeric chat ID for the verified owner DM. Use `default` explicitly
for an account with that ID. The Gateway must list this same route as a direct
Telegram conversation without a topic. Complete OpenClaw's Telegram pairing
and verify the chat ID with the owner before configuring it here.

OpenClaw checks the configured route using its conversation directory.
[OpenClaw Telegram setup](https://docs.openclaw.ai/channels/telegram/setup)
and [conversation tools](https://docs.openclaw.ai/tools/code-mode/output)
describe those interfaces.

## Preview

```sh
python deploy/openclaw/digest_job.py run \
  --scheduled-for 2026-12-05T08:00:00+02:00 --fixture /path/to/daily-metrics.json
python deploy/openclaw/digest_job.py run --config /path/to/digest-config.json \
  --scheduled-for 2026-12-05T08:00:00+02:00 --dry-run
```

A fixture is the decoded `daily_metrics` report object. Use
`{"isError": true}` for an MCP failure fixture. The second command reads MCP
and renders the previous local day. Both previews operate without opening the
receipt database or invoking Telegram.

## Job definition

```sh
python deploy/openclaw/digest_job.py definition \
  --config /path/to/digest-config.json
```

Use the emitted object as the params for `openclaw gateway call cron.add --params`.
Register one disabled recurring definition. It runs daily at 08:00 in the
configured timezone, which defaults to Europe/Helsinki. The command reads the
original due slot (`state.nextRunAtMs`) from its active Gateway job and
reports the preceding local calendar day, even if execution starts after a
later 08:00. It records the pinned occurrence in the command output. If it
cannot identify a unique active job and a due slot, it stops before delivery.
Generate the definition on the Gateway host using the interpreter and paths
that the Gateway can access. The command owns Telegram delivery and disables
OpenClaw job announcements and failure alerts.
[OpenClaw automation schedules](https://docs.openclaw.ai/automation/cron-jobs/schedules)
and [command payloads](https://docs.openclaw.ai/automation/cron-jobs/payloads)
describe the job format.

The operator owns the live MCP check, verified Telegram delivery, and the
separate decision to enable the recurring job.

## Rollout and metric interpretation

Deploy the schema migrations before relying on merge coverage: the rollout does
not backfill historical merge decisions or clusterer coverage. The clusterer
records a coverage interval each poll cycle (default cadence: 60 seconds) while
it owns its advisory lock. Coverage is complete only when intervals cover every
instant in the requested window. Any uncovered interval makes the window
partial if some coverage exists, or unavailable if none exists; there is no
small-gap grace threshold. Counts in a partial window are observed counts only,
and the confirmation rate is unavailable. A covered window with no checks is a
zero count with an unavailable rate.

Merge decisions and coverage default to 30 days of retention, owned by the
janitor (`JANITOR_MERGE_OBSERVATION_RETENTION_DAYS`). Keep this longer than the
eight-day report horizon (day plus seven-day baseline) if reports may be delayed.
Provider telemetry has its own janitor retention setting and is reported as
recorded attempts with coverage unverified. Article and entity metrics use
currently retained rows, counted by latest successful `summarized_at`; normal
article retention can therefore change historical totals. None of these
metrics reconstructs history after its source rows expire.

The report pins a completed local calendar day in the configured IANA timezone
and returns half-open UTC bounds (`start_utc` inclusive, `end_utc` exclusive) for
the day and preceding seven days. The daylight-saving offset can make a local
day 23 or 25 hours. For the default cutoff, the digest supplies inclusive
importance score 62 and provenance `ADR-59c43247`; if the production cutoff
changes, update both config fields to the verified value and source. Article
importance share divides rows meeting the cutoff by retained rows with a score;
entity share divides retained rows with non-empty entities by all retained
rows. Merge confirmation rate divides committed production LLM merges by all
logical production LLM checks, including negative and failed checks, only with
complete coverage. Provider costs include only priced calls; unpriced call
counts are shown, and telemetry completeness is unverified. Baseline additive
values are daily means; rates use summed numerators divided by summed
denominators. A zero denominator makes the rate unavailable. Current pipeline
health is a point-in-time sample, not a daily total. Alternate-floor counts are
filters over observed candidate scores and outcomes; they do not predict a
historical replay because earlier merge choices change later candidates.

## Configure and verify the private delivery

On the Gateway host, install the repository's pinned MCP SDK in Python 3.12+.
Copy the example config and edit the MCP endpoint, cutoff and source if needed,
and Telegram routing values:

```sh
install -d -m 700 /var/lib/openclaw
cp deploy/openclaw/digest-config.example.json /etc/openclaw/daily-metrics.json
chmod 600 /etc/openclaw/daily-metrics.json
```

Set `receipt_db` to an absolute path on persistent local storage writable by
the Gateway user. The example uses `/var/lib/openclaw/`; ensure the directory
and database remain available to every digest process. Fill `telegram.agent_id`,
`telegram.account_id` (use `default` explicitly when appropriate), and
`telegram.private_chat_id` with the already paired owner's positive numeric
chat ID. Query the Gateway with the configured agent and chat ID. Substitute
the configured values for `owner` and `123456789` in this example.

```sh
openclaw gateway call conversations.list --json \
  --params '{"agentId":"owner","channel":"telegram","query":"123456789","limit":100}'
```

Confirm exactly one returned route has the configured `accountId` and exact
`target` (the chat ID or `telegram:<chat-id>`), with `channel: telegram`,
`kind: direct`, and no `threadId`. The job checks the same fields before
delivery.

First render without sending or touching receipts. The scheduled instant pins
the occurrence; the report date is the previous local calendar day:

```sh
python deploy/openclaw/digest_job.py run --config /etc/openclaw/daily-metrics.json \
  --scheduled-for 2026-12-05T08:00:00+02:00 --dry-run
```

For live verification, ask the connected OpenClaw agent to call its
`daily_metrics` MCP tool with the same timezone, report date, cutoff and
cutoff source, for example:

```json
{"timezone":"Europe/Helsinki","report_date":"2026-12-04","importance_cutoff":62,"importance_cutoff_source":"ADR-59c43247"}
```

Compare the returned `bounds.day` and `bounds.baseline` against the dry-run
lines `Day UTC` and `Baseline UTC`. Treat equivalent UTC offsets such as `Z`
and `+00:00` as the same instant. Resolve any missing or mismatched bounds
before the Telegram check.

Run the following in `psql` once for each window. Set `start_utc` and
`end_utc` to that window's values from the verified MCP response and use the
same `importance_cutoff` as the live request and digest config. These values
illustrate the daily window above. Compare seven-day additive totals after
dividing by seven. Compare rates using the full-window sums of their numerators
and denominators.

```sql
\set start_utc '2026-12-03T22:00:00Z'
\set end_utc '2026-12-04T22:00:00Z'
\set importance_cutoff 62
BEGIN TRANSACTION READ ONLY;
SELECT count(*) AS retained_articles,
       count(*) FILTER (WHERE CASE WHEN jsonb_typeof(entities) = 'array'
                                   THEN jsonb_array_length(entities) > 0 END) AS populated_entities,
       count(importance_score) AS graded,
       count(*) FILTER (WHERE importance_score >= :'importance_cutoff'::integer) AS meeting_cutoff
FROM articles
WHERE summarized_at >= :'start_utc'::timestamptz
  AND summarized_at <  :'end_utc'::timestamptz;

SELECT method, outcome, count(*)
FROM thread_merge_decisions
WHERE decided_at >= :'start_utc'::timestamptz
  AND decided_at <  :'end_utc'::timestamptz
GROUP BY method, outcome ORDER BY method, outcome;

SELECT CASE WHEN arm IS NULL OR arm = 'control' THEN 'production'
            ELSE 'shadow' END AS traffic,
       service, operation, model, count(*) AS attempts,
       count(*) FILTER (WHERE status = 'error') AS errors,
       count(*) FILTER (WHERE cost_usd IS NULL) AS unpriced,
       sum(cost_usd) AS known_cost_usd
FROM llm_calls
WHERE created_at >= :'start_utc'::timestamptz
  AND created_at <  :'end_utc'::timestamptz
GROUP BY traffic, service, operation, model ORDER BY traffic, service, operation, model;
ROLLBACK;
```

Compare merge counts only when the corresponding report coverage is complete;
the SQL result alone does not establish coverage. Compare cost components only
with the report's matching production/shadow and operation/model grouping.
Provider rows may have expired independently, so their absence does not prove
zero calls.

## Telegram test, schedule, and ambiguous receipts

After the live MCP comparison, run one live test for a due scheduled occurrence
and verify it lands in the intended private DM:

```sh
python deploy/openclaw/digest_job.py run --config /etc/openclaw/daily-metrics.json \
  --scheduled-for 2026-12-05T08:00:00+02:00 --live
```

Inspect the matching receipt before proceeding. Its key is the Telegram
destination, timezone, and report date; a confirmed receipt includes the message
ID and prevents a duplicate. The SQLite status can be inspected with:

```sh
sqlite3 /var/lib/openclaw/daily-metrics-receipts.sqlite3 \
  'SELECT destination, timezone, report_date, status, updated_at, detail, message_id FROM receipts;'
```

Only after verifying that test and its receipt, register and separately enable
the production schedule. Generate the disabled daily definition, review it,
then pass its JSON as params to OpenClaw `cron.add`:

```sh
python deploy/openclaw/digest_job.py definition \
  --config /etc/openclaw/daily-metrics.json
```

Enable the registered job with `openclaw automations enable <job-id>` after
reviewing it. For a missed or proven unsent occurrence, use `run --live` with
`--scheduled-for` set to the original offset-aware 08:00 instant and
`--timezone` set to the original IANA timezone. Use the same config and receipt
store as above. Use the explicit instant for retries even after the next 08:00.
If you need a disabled one-shot definition for a specific local date, add `--local-date
YYYY-MM-DD` to `definition`.

If a receipt is `ambiguous`, do not rerun or clear it first. Check OpenClaw run
history for the matching occurrence and use the Gateway operation ID in the
receipt detail to identify the attempt. Wait for the original process to exit
and inspect the intended private chat and any queued delivery. If the message
arrived, mark that receipt confirmed with the observed message ID. If you
establish that dispatch never occurred and no delivery is pending, mark it
unsent. An unsent retry uses a fresh Gateway operation ID so the Gateway can
accept a newly rendered digest. Retry using the original `--scheduled-for` and
timezone. The job marks a receipt unsent automatically only when it cannot
launch the OpenClaw process. Uncertain acknowledgments leave it ambiguous.

## Weekly grouping review

Once a week, ask OpenClaw to call `list_threads` with
`sort="recent"`, `limit=30`, sample recent threads across the returned set,
and call `get_thread` for each selected thread ID to inspect all members. Record
the date, thread IDs, member headlines/URLs, and two kinds of examples when
found: one story split across multiple threads, and unrelated stories grouped
into one thread. Keep this as a qualitative review of surfaced recent
groupings; it is not a complete audit of all articles. When comparing merge
prompts or models, use a fixed human-labelled offline evaluation set and the
existing shadow/offline evaluation workflow. Production alternate-floor
filters are not a prompt comparison or a replay.

## Receipts

Use the same receipt database, Telegram account and chat, timezone, and
`--scheduled-for` value when rerunning an occurrence. Keep the database on
persistent local storage shared by all digest processes on the Gateway host.

The `receipts` table records the destination, timezone, report date, status,
update time, reason, and Telegram message ID when confirmed. A confirmed receipt
skips delivery. An ambiguous receipt needs operator review against OpenClaw's
run history and the private chat, including any queued delivery. A reserved
receipt is ambiguous from the moment dispatch becomes possible, including
while a send is still in progress. Retry a proven unsent occurrence using its
original arguments. An unsuccessful OpenClaw process launch marks it unsent.
