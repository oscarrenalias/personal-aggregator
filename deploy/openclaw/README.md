# Daily metrics digest

Run the command on the OpenClaw Gateway host with Python 3.12 or later and the
repository's MCP SDK version (currently `mcp==1.27.2`). Use an OpenClaw version
that supports command automations and the `conversations.list` and
`conversations.send` Gateway methods.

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
  --config /path/to/digest-config.json --local-date 2026-12-05
```

Use the emitted object as the params for `openclaw gateway call cron.add --params`.
Generate one disabled definition per daily 08:00 occurrence you plan to provision.
Each definition uses an OpenClaw one-shot command and passes its scheduled
instant and timezone explicitly to the digest. A late start or manual retry
therefore keeps the same report date. Generate definitions on the Gateway host
using the interpreter and paths that the Gateway can access. The command owns
Telegram delivery and disables OpenClaw job announcements and failure alerts.
[OpenClaw automation schedules](https://docs.openclaw.ai/automation/cron-jobs/schedules)
and [command payloads](https://docs.openclaw.ai/automation/cron-jobs/payloads)
describe the job format.

The operator owns the live MCP check, verified Telegram delivery, and the
separate decision to enable each production occurrence.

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
