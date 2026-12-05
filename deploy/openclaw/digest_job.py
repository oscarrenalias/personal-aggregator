"""Generate or run an OpenClaw daily metrics job."""

import argparse
import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from delivery_receipt import DeliveryReceipts
from digest import field, instant, render_digest

DEFAULT_ZONE = "Europe/Helsinki"
DEFAULT_CUTOFF = 62
DEFAULT_CUTOFF_SOURCE = "ADR-59c43247"
DIGEST_TIME = time(8)
TELEGRAM_ID = re.compile(r"[1-9][0-9]{0,15}")


class JobError(Exception):
    """Fixed diagnostic suitable for OpenClaw run history."""


class OpenClawNotLaunched(Exception):
    """The child could not be started, so dispatch was impossible."""


@dataclass(frozen=True)
class Destination:
    agent: str
    account: str
    chat_id: str

    @property
    def key(self):
        return f"telegram:{self.account}:{self.chat_id}"


def configured_destination(config):
    agent = field(config, "telegram", "agent_id")
    account = field(config, "telegram", "account_id")
    chat_id = field(config, "telegram", "private_chat_id")
    for value in (agent, account):
        if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value):
            raise JobError("Explicit Telegram agent and account configuration required")
    if not isinstance(chat_id, str) or not TELEGRAM_ID.fullmatch(chat_id) or int(chat_id) >= 2**52:
        raise JobError("Explicit positive Telegram private chat ID required")
    return Destination(agent, account, chat_id)


def gateway_call(method, params):
    command = ["openclaw", "gateway", "call", method, "--params", json.dumps(params),
               "--timeout", "20000", "--json"]
    try:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise OpenClawNotLaunched from exc
    with proc:
        try:
            stdout, _ = proc.communicate(timeout=25)
        except BaseException:
            proc.kill()
            raise
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, method)
    return json.loads(stdout)


def resolve_private_dm(destination):
    try:
        result = gateway_call("conversations.list", {
            "agentId": destination.agent, "channel": "telegram",
            "accountId": destination.account, "limit": 100,
        })
    except (OSError, OpenClawNotLaunched, ValueError, subprocess.SubprocessError) as exc:
        raise JobError("OpenClaw could not verify the configured private Telegram DM") from exc
    entries = field(result, "conversations")
    if not isinstance(entries, list):
        raise JobError("OpenClaw returned no verified Telegram conversations")
    matches = [
        entry["conversationRef"]
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("channel") == "telegram"
        and entry.get("accountId") == destination.account
        and entry.get("target") in (destination.chat_id, f"telegram:{destination.chat_id}")
        and entry.get("kind") == "direct"
        and entry.get("threadId") is None
        and isinstance(entry.get("conversationRef"), str)
        and re.fullmatch(r"conv_[a-f0-9]{32}", entry["conversationRef"])
    ]
    if len(matches) != 1:
        raise JobError("Configured private Telegram DM did not resolve uniquely in OpenClaw")
    return matches[0]


async def request_metrics(url, arguments):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with asyncio.timeout(30):
        async with streamable_http_client(url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("daily_metrics", arguments=arguments)
                if result.isError:
                    raise JobError("MCP daily_metrics request failed")
                report = result.structuredContent
                # FastMCP's bare dict return type can arrive as one JSON text block.
                if report is None and len(result.content) == 1 and result.content[0].type == "text":
                    report = json.loads(result.content[0].text)
                if not isinstance(report, dict):
                    raise JobError("MCP daily_metrics result unavailable")
                return report


def load_object(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON object required")
    return value


def render_report(report_date, zone, cutoff, source, url, fixture):
    arguments = {
        "timezone": zone.key,
        "report_date": report_date.isoformat(),
        "importance_cutoff": cutoff,
        "importance_cutoff_source": source,
    }
    try:
        report = load_object(fixture) if fixture is not None else asyncio.run(request_metrics(url, arguments))
        if fixture is not None and report.get("isError") is True:
            raise JobError("Fixture represents an MCP request failure")
    except Exception as exc:
        return render_digest(report_date, zone, cutoff, source, request_error=exc)
    return render_digest(report_date, zone, cutoff, source, report)


def deliver(receipts, key, destination, conversation, digest):
    reservation = receipts.reserve(key)
    if reservation == "confirmed":
        return "Confirmed receipt found. Delivery skipped."
    if reservation == "ambiguous":
        raise JobError("Ambiguous delivery receipt requires review. Delivery skipped.")

    operation_id = sha256(json.dumps(key).encode()).hexdigest()
    try:
        result = gateway_call("conversations.send", {
            "agentId": destination.agent, "operationId": f"daily-metrics-{operation_id}",
            "conversationRef": conversation, "message": digest,
        })
    except OpenClawNotLaunched as exc:
        receipts.finish(key, "unsent", "OpenClaw process launch failed")
        raise JobError("OpenClaw could not launch. Retry with the same scheduled occurrence.") from exc
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        receipts.finish(key, "ambiguous", "OpenClaw acknowledgment unavailable")
        raise JobError("Telegram acknowledgment unavailable. Review the ambiguous receipt.") from exc

    message_id = field(result, "messageId")
    if (
        field(result, "status") != "sent" or field(result, "conversationRef") != conversation
        or field(result, "channel") != "telegram"
        or not isinstance(message_id, str) or not TELEGRAM_ID.fullmatch(message_id)
    ):
        receipts.finish(key, "ambiguous", "OpenClaw did not confirm the intended Telegram message")
        raise JobError("Telegram delivery unconfirmed. Review the ambiguous receipt.")
    try:
        receipts.finish(key, "confirmed", "OpenClaw confirmed delivery", message_id)
    except (sqlite3.Error, RuntimeError) as exc:
        raise JobError("Telegram acknowledged delivery but receipt confirmation failed. Review the receipt.") from exc
    return "Telegram delivery confirmed."


def run_job(args):
    config = load_object(args.config) if args.config else {}
    zone = ZoneInfo(config.get("timezone", DEFAULT_ZONE))
    if args.timezone is not None and args.timezone != zone.key:
        raise JobError("Configured timezone differs from the scheduled occurrence timezone")
    cutoff = config.get("importance_cutoff", DEFAULT_CUTOFF)
    source = config.get("importance_cutoff_source", DEFAULT_CUTOFF_SOURCE)
    cutoff_fields = {"importance_cutoff", "importance_cutoff_source"}
    configured_cutoff_fields = cutoff_fields.intersection(config)
    if (args.live or configured_cutoff_fields) and configured_cutoff_fields != cutoff_fields:
        raise JobError("Configure both the importance cutoff and its source")
    if type(cutoff) is not int or not 0 <= cutoff <= 100 or not isinstance(source, str) or not source.strip():
        raise JobError("Invalid importance cutoff or source")
    now = datetime.now(UTC)
    if args.daily:
        local_now = now.astimezone(zone)
        scheduled_day = local_now.date()
        if local_now.time() < DIGEST_TIME:
            scheduled_day -= timedelta(days=1)
        occurrence = datetime.combine(scheduled_day, DIGEST_TIME, zone)
    else:
        occurrence = instant(args.scheduled_for)
    if occurrence is None or (args.live and occurrence > now):
        raise JobError("An offset-aware scheduled occurrence is required and must be due for live delivery")
    report_date = occurrence.astimezone(zone).date() - timedelta(days=1)
    url = config.get("mcp_url")
    if args.fixture is None:
        if not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
            raise JobError("Configure the aggregator MCP endpoint")
    if not args.live:
        print(render_report(report_date, zone, cutoff, source.strip(), url, args.fixture))
        return

    print(
        f"Scheduled occurrence {occurrence.astimezone(zone).isoformat()} ({zone.key})",
        file=sys.stderr,
        flush=True,
    )
    destination = configured_destination(config)
    receipt_path = Path(config["receipt_db"])
    if not receipt_path.is_absolute():
        raise JobError("Configure an absolute receipt database path on persistent local storage")
    receipts = DeliveryReceipts(receipt_path)
    key = (destination.key, zone.key, report_date.isoformat())
    status = receipts.status(key)
    if status == "confirmed":
        print("Confirmed receipt found. Delivery skipped.")
        return
    if status == "ambiguous":
        raise JobError("Ambiguous delivery receipt requires review. Delivery skipped.")

    conversation = resolve_private_dm(destination)
    digest = render_report(report_date, zone, cutoff, source.strip(), url, None)
    print(deliver(receipts, key, destination, conversation, digest))


def job_definition(args):
    zone = ZoneInfo(load_object(args.config).get("timezone", DEFAULT_ZONE))
    name = "Personal Aggregator daily metrics"
    schedule = {
        "kind": "cron",
        "expr": f"{DIGEST_TIME.minute} {DIGEST_TIME.hour} * * *",
        "tz": zone.key,
        "staggerMs": 0,
    }
    occurrence_args = ["--daily"]
    if args.local_date is not None:
        scheduled_day = date.fromisoformat(args.local_date)
        occurrence = datetime.combine(scheduled_day, DIGEST_TIME, zone)
        name = f"{name} {scheduled_day.isoformat()}"
        schedule = {"kind": "at", "at": occurrence.astimezone(UTC).isoformat()}
        occurrence_args = ["--scheduled-for", occurrence.isoformat()]
    return {
        "name": name,
        "enabled": False,
        "schedule": schedule,
        "sessionTarget": "isolated",
        "wakeMode": "now",
        "deleteAfterRun": False,
        "payload": {
            "kind": "command",
            "argv": [sys.executable, str(Path(__file__).resolve()), "run",
                     "--config", str(args.config.resolve()), *occurrence_args,
                     "--timezone", zone.key, "--live"],
            "timeoutSeconds": 90,
        },
        "delivery": {"mode": "none"},
        "failureAlert": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--config", type=Path)
    occurrence = run.add_mutually_exclusive_group(required=True)
    occurrence.add_argument("--daily", action="store_true", help="Use the latest due 08:00 local occurrence")
    occurrence.add_argument("--scheduled-for", help="Pin the original offset-aware occurrence for a retry")
    run.add_argument("--timezone", help="Timezone pinned by the job definition")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--dry-run", action="store_true", help="Render without sending or opening receipts (default)")
    mode.add_argument("--fixture", type=Path, help="Render a saved response without external calls")
    definition = commands.add_parser("definition")
    definition.add_argument("--config", required=True, type=Path)
    definition.add_argument("--local-date", help="Generate a one-shot definition for this local date")
    args = parser.parse_args()
    try:
        if args.command == "definition":
            print(json.dumps(job_definition(args), indent=2))
        else:
            run_job(args)
    except JobError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, TypeError, ValueError, KeyError, OverflowError, sqlite3.Error, ZoneInfoNotFoundError):
        print("Digest job could not read its configuration or receipt storage.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
