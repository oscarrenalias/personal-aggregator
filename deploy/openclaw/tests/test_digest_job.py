import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Event

import pytest

import digest_job

CHAT = digest_job.Destination("owner", "default", "123")
CONVERSATION = "conv_" + "a" * 32
ZONE = "Europe/Helsinki"
OCCURRENCE = "2026-03-30T08:00:00+03:00"
KEY = (CHAT.key, ZONE, "2026-03-29")


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "digest.json"
    path.write_text(json.dumps({
        "mcp_url": "https://example.invalid/mcp",
        "receipt_db": str(tmp_path / "receipts.sqlite3"),
        "importance_cutoff": 62,
        "importance_cutoff_source": "ADR-59c43247",
        "telegram": {"agent_id": CHAT.agent, "account_id": CHAT.account, "private_chat_id": CHAT.chat_id},
    }))
    return path


def invoke(monkeypatch, *args):
    monkeypatch.setattr(digest_job.sys, "argv", ["digest_job.py", *map(str, args)])
    return digest_job.main()


def test_definition_is_one_disabled_daily_command(monkeypatch, config, capsys):
    assert invoke(monkeypatch, "definition", "--config", config) == 0
    job = json.loads(capsys.readouterr().out)
    assert job["enabled"] is False
    assert job["schedule"] == {"kind": "cron", "expr": "0 8 * * *", "tz": ZONE, "staggerMs": 0}
    assert job["delivery"] == {"mode": "none"}
    assert job["payload"]["argv"][2:] == ["run", "--config", str(config), "--daily", "--timezone", ZONE, "--live"]

    assert invoke(monkeypatch, "definition", "--config", config, "--local-date", "2026-03-30") == 0
    one_shot = json.loads(capsys.readouterr().out)
    assert one_shot["enabled"] is False
    assert one_shot["schedule"] == {"kind": "at", "at": "2026-03-30T05:00:00+00:00"}
    assert one_shot["payload"]["argv"][5:7] == ["--scheduled-for", OCCURRENCE]


@pytest.mark.parametrize(("clock", "mode", "report_date"), [
    ("2026-03-29T05:00:00+00:00", ["--scheduled-for", "2026-03-29T08:00:00+03:00"], "2026-03-28"),
    ("2026-04-02T05:00:00+00:00", ["--scheduled-for", OCCURRENCE], "2026-03-29"),
])
def test_occurrence_pins_request(monkeypatch, config, clock, mode, report_date):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.fromisoformat(clock).astimezone(tz)

    async def metrics(url, arguments):
        assert arguments == {
            "timezone": ZONE, "report_date": report_date,
            "importance_cutoff": 62, "importance_cutoff_source": "ADR-59c43247",
        }
        requests.append(arguments)
        return {}

    requests = []
    monkeypatch.setattr(digest_job, "datetime", FixedClock)
    monkeypatch.setattr(digest_job, "request_metrics", metrics)
    assert invoke(monkeypatch, "run", "--config", config, *mode, "--dry-run") == 0
    assert len(requests) == 1
    assert not (config.parent / "receipts.sqlite3").exists()


@pytest.mark.parametrize("valid", [True, False])
def test_delayed_daily_job_uses_gateway_due_slot(monkeypatch, config, capsys, valid):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.fromisoformat("2026-04-02T05:01:00+00:00").astimezone(tz)

    assert invoke(monkeypatch, "definition", "--config", config) == 0
    job = json.loads(capsys.readouterr().out)
    job.update(enabled=True, state={
        "runningAtMs": int(FixedClock.now(digest_job.UTC).timestamp() * 1000),
        "nextRunAtMs": int(datetime.fromisoformat(OCCURRENCE).timestamp() * 1000),
    })
    if not valid:
        del job["state"]["nextRunAtMs"]

    def gateway(method, params):
        if method == "cron.list":
            assert params == {
                "query": job["name"], "scheduleKind": "cron", "includeDeliveryPreviews": False,
            }
            return {"jobs": [job], "hasMore": False}
        assert valid
        assert method == "conversations.list"
        return dm_response()

    def render(report_date, *_args):
        assert valid
        assert report_date.isoformat() == KEY[2]
        return "fixture digest"

    def deliver(receipts, key, destination, conversation, digest):
        assert (key, destination, conversation, digest) == (KEY, CHAT, CONVERSATION, "fixture digest")
        return "fixture delivery"

    monkeypatch.setattr(digest_job, "datetime", FixedClock)
    monkeypatch.setattr(digest_job, "gateway_call", gateway)
    monkeypatch.setattr(digest_job, "render_report", render)
    monkeypatch.setattr(digest_job, "deliver", deliver)
    assert invoke(monkeypatch, "run", "--config", config, "--daily", "--timezone", ZONE, "--live") == int(not valid)
    error = capsys.readouterr().err
    if valid:
        assert OCCURRENCE in error
    else:
        assert "Retry with --scheduled-for" in error
        assert not (config.parent / "receipts.sqlite3").exists()


@pytest.mark.parametrize(("response", "expected"), [
    ({"isError": True}, "Daily metrics unavailable • MCP request failed"),
    ({}, "Daily metrics unavailable • missing or mismatched day bounds"),
    ({"status": "partial"}, "Merge coverage partial (observed counts only)"),
    ({"status": "complete"}, "LLM merge confirmation rate 50.0%"),
])
def test_render_from_fixture_without_delivery(monkeypatch, config, tmp_path, capsys, response, expected):
    def unexpected(*args):
        pytest.fail("A fixture must not call the gateway or MCP")

    monkeypatch.setattr(digest_job, "gateway_call", unexpected)
    monkeypatch.setattr(digest_job, "request_metrics", unexpected)
    if "status" in response:
        response = {
            "bounds": {"day": {
                "timezone": ZONE, "start_date": "2026-03-29", "end_date_exclusive": "2026-03-30",
                "start_utc": "2026-03-28T22:00:00Z", "end_utc": "2026-03-29T21:00:00Z",
                "calendar_days": 1,
            }, "baseline": {
                "timezone": ZONE, "start_date": "2026-03-22", "end_date_exclusive": "2026-03-29",
                "start_utc": "2026-03-21T22:00:00Z", "end_utc": "2026-03-28T22:00:00Z",
                "calendar_days": 7,
            }},
            "article_metrics": {"day": {"retained_count": 3}},
            "merge_metrics": {"day": {
                "coverage": response, "confirmation_rate": 0.5,
                "counts": {"logical_production_llm_checks": 2, "committed_llm_merges": 1},
            }},
            "provider_telemetry": {"day": {"totals": {"provider_attempts": 4}}},
        }
    fixture = tmp_path / "response.json"
    fixture.write_text(json.dumps(response))
    assert invoke(monkeypatch, "run", "--config", config, "--scheduled-for", OCCURRENCE,
                  "--fixture", fixture) == 0
    output = capsys.readouterr().out
    assert expected in output
    if "bounds" in response:
        assert "Day UTC • 2026-03-28T22:00:00+00:00 to 2026-03-29T21:00:00+00:00" in output
        assert "Baseline UTC • 2026-03-21T22:00:00+00:00 to 2026-03-28T22:00:00+00:00" in output
        assert "Summarized retained articles 3" in output
        assert "Logical LLM merge checks 2" in output
        assert "Provider attempts 4" in output
    assert not (config.parent / "receipts.sqlite3").exists()


def dm_response(**route):
    return {"conversations": [{
        "channel": "telegram", "kind": "direct", "accountId": CHAT.account,
        "target": CHAT.chat_id, "conversationRef": CONVERSATION, **route,
    }]}


@pytest.mark.parametrize("route", [
    {"kind": "group"}, {"threadId": "42"}, {"accountId": "other"}, {"target": "1234"},
])
def test_mismatched_destination_cannot_send(monkeypatch, route):
    def list_only(method, params):
        assert method == "conversations.list"
        assert params == {"agentId": CHAT.agent, "channel": "telegram", "query": CHAT.chat_id, "limit": 100}
        return dm_response(**route)

    monkeypatch.setattr(digest_job, "gateway_call", list_only)
    with pytest.raises(digest_job.JobError, match="did not resolve uniquely"):
        digest_job.resolve_private_dm(CHAT)


def test_concurrent_send_and_confirmed_skip(monkeypatch, tmp_path):
    receipts = digest_job.DeliveryReceipts(tmp_path / "receipts.sqlite3")
    sent, acknowledge = Event(), Event()
    calls = []

    def send(method, params):
        calls.append((method, params))
        assert method == "conversations.send"
        assert params["conversationRef"] == CONVERSATION
        assert params["message"] == "fixture digest"
        sent.set()
        assert acknowledge.wait(5)
        return {"status": "sent", "conversationRef": CONVERSATION, "channel": "telegram", "messageId": "42"}

    monkeypatch.setattr(digest_job, "gateway_call", send)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(digest_job.deliver, receipts, KEY, CHAT, CONVERSATION, "fixture digest")
        try:
            assert sent.wait(5)
            with pytest.raises(digest_job.JobError, match="Ambiguous"):
                digest_job.deliver(receipts, KEY, CHAT, CONVERSATION, "fixture digest")
        finally:
            acknowledge.set()
        assert first.result(timeout=5) == "Telegram delivery confirmed."
    assert "Confirmed receipt found" in digest_job.deliver(receipts, KEY, CHAT, CONVERSATION, "fixture digest")
    assert len(calls) == 1


def test_crash_after_dispatch_keeps_receipt_ambiguous(monkeypatch, tmp_path):
    path = tmp_path / "receipts.sqlite3"
    sent = []

    def send_then_crash(method, params):
        assert method == "conversations.send"
        sent.append(params)
        raise SystemExit(1)

    monkeypatch.setattr(digest_job, "gateway_call", send_then_crash)
    with pytest.raises(SystemExit):
        digest_job.deliver(digest_job.DeliveryReceipts(path), KEY, CHAT, CONVERSATION, "fixture digest")
    restarted = digest_job.DeliveryReceipts(path)
    assert restarted.status(KEY) == "ambiguous"
    with pytest.raises(digest_job.JobError, match="requires review"):
        digest_job.deliver(restarted, KEY, CHAT, CONVERSATION, "fixture digest")
    assert len(sent) == 1


def test_proven_unsent_retry_uses_new_gateway_operation(monkeypatch, tmp_path):
    receipts = digest_job.DeliveryReceipts(tmp_path / "receipts.sqlite3")
    operations = {}

    def send(method, params):
        assert method == "conversations.send"
        operation = params["operationId"]
        with closing(receipts.connect()) as db:
            status, detail = db.execute("SELECT status, detail FROM receipts").fetchone()
        assert status == "ambiguous"
        assert operation in detail
        assert operation not in operations
        operations[operation] = params["message"]
        if len(operations) == 1:
            return {"status": "unknown", "conversationRef": CONVERSATION, "channel": "telegram"}
        return {"status": "sent", "conversationRef": CONVERSATION, "channel": "telegram", "messageId": "42"}

    monkeypatch.setattr(digest_job, "gateway_call", send)
    with pytest.raises(digest_job.JobError, match="unconfirmed"):
        digest_job.deliver(receipts, KEY, CHAT, CONVERSATION, "original digest")
    with pytest.raises(digest_job.JobError, match="requires review"):
        digest_job.deliver(receipts, KEY, CHAT, CONVERSATION, "refreshed digest")
    receipts.finish(KEY, "unsent", "Fixture proves Gateway never dispatched")
    restarted = digest_job.DeliveryReceipts(receipts.path)
    assert digest_job.deliver(restarted, KEY, CHAT, CONVERSATION, "refreshed digest") == "Telegram delivery confirmed."
    assert list(operations.values()) == ["original digest", "refreshed digest"]
    assert restarted.status(KEY) == "confirmed"


def test_invalid_config_blocks_route_and_send(monkeypatch, config, capsys):
    data = json.loads(config.read_text())
    data["telegram"]["private_chat_id"] = "-10012345"
    config.write_text(json.dumps(data))

    def unexpected(*args):
        pytest.fail("Invalid destination must fail before external calls")

    monkeypatch.setattr(digest_job, "gateway_call", unexpected)
    monkeypatch.setattr(digest_job, "request_metrics", unexpected)
    assert invoke(monkeypatch, "run", "--config", config, "--scheduled-for", OCCURRENCE, "--live") == 1
    assert "positive Telegram private chat ID required" in capsys.readouterr().err
    assert not (config.parent / "receipts.sqlite3").exists()


def test_pinned_live_retry_skips_confirmed_gap_delivery(monkeypatch, config, capsys):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.fromisoformat("2026-04-02T05:00:00+00:00").astimezone(tz)

    calls = []

    async def metrics(url, arguments):
        calls.append(("daily_metrics", arguments))
        assert arguments["report_date"] == "2026-03-29"
        raise digest_job.JobError("Fixture MCP timeout")

    def gateway(method, params):
        calls.append((method, params))
        if method == "conversations.list":
            return dm_response()
        assert method == "conversations.send"
        assert params["conversationRef"] == CONVERSATION
        assert "Daily metrics unavailable • MCP request failed" in params["message"]
        return {"status": "sent", "conversationRef": CONVERSATION, "channel": "telegram", "messageId": "42"}

    monkeypatch.setattr(digest_job, "datetime", FixedClock)
    monkeypatch.setattr(digest_job, "request_metrics", metrics)
    monkeypatch.setattr(digest_job, "gateway_call", gateway)
    args = ("run", "--config", config, "--scheduled-for", OCCURRENCE, "--timezone", ZONE, "--live")
    assert invoke(monkeypatch, *args) == 0
    assert invoke(monkeypatch, *args) == 0
    output = capsys.readouterr()
    assert "Telegram delivery confirmed." in output.out
    assert "Confirmed receipt found. Delivery skipped." in output.out
    assert OCCURRENCE in output.err
    assert [method for method, _ in calls] == ["conversations.list", "daily_metrics", "conversations.send"]
    assert digest_job.DeliveryReceipts(config.parent / "receipts.sqlite3").status(KEY) == "confirmed"
