import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from math import nextafter
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy import text

ZONE = "Europe/Helsinki"
START = datetime(2026, 3, 28, 22, tzinfo=UTC)
END = datetime(2026, 3, 29, 21, tzinfo=UTC)
BASELINE_START = START - timedelta(days=7)


@pytest.fixture
def call_metrics(mcp_server, db_session_factory, monkeypatch):
    from aggregator_common import db
    from aggregator_mcp import server

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime(2026, 12, 1, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(db, "SessionFactory", db_session_factory)
    monkeypatch.setattr(server, "datetime", FixedClock)

    def call(**arguments):
        result = asyncio.run(mcp_server.call_tool("daily_metrics", arguments))
        if isinstance(result, tuple):
            return result[1]
        return json.loads(result[0].text)

    return call


@pytest.fixture
def metric_rows(session):
    from aggregator_common.models import (
        Article,
        ClustererObservationCoverage,
        LlmCall,
        Source,
        ThreadMergeDecision,
    )

    source = Source(name="Daily metrics fixture", feed_url="https://metrics.test/feed", enabled=True)
    session.add(source)
    session.flush()
    rows = []

    def article(timestamp, score, entities):
        row = Article(
            source_id=source.id, dedup_key=str(uuid4()), status="ready", raw_payload={},
            feed_title="Fixture", retrieved_at=BASELINE_START, summarized_at=timestamp,
            importance_score=score, entities=entities,
        )
        rows.append(row)
        return row

    reranked = article(BASELINE_START, 62, ["Helsinki"])
    session.add(reranked)
    session.flush()
    reranked.summarized_at = START
    article(START + timedelta(hours=1), None, [])
    article(END, 100, ["exclusive end"])
    article(BASELINE_START, 62, ["baseline"])
    for _ in range(3):
        article(BASELINE_START + timedelta(days=1), 61, {})

    def decision(timestamp, method, outcome, score=None):
        rows.append(ThreadMergeDecision(
            pass_id=uuid4(), decided_at=timestamp, keep_id=10001, absorb_id=10002,
            method=method, outcome=outcome, candidate_score=score,
            merge_floor=0.2 if score is not None else None,
            prompt_variant="v4b" if score is not None else None,
            model="fixture-control" if score is not None else None,
        ))

    decision(START, "llm", "merged", nextafter(0.3, 0))
    decision(START, "llm", "not_same_story", 0.3)
    decision(START, "llm", "malformed_response", 0.4)
    decision(START, "llm", "transport_error", 0.4)
    decision(START, "cache", "skipped")
    decision(START, "title", "merged")
    decision(END, "llm", "merged", 0.3)
    decision(BASELINE_START, "llm", "merged", 0.3)
    for _ in range(3):
        decision(BASELINE_START + timedelta(days=1), "llm", "not_same_story", 0.3)

    def provider(timestamp, operation, model, arm, status, cost):
        rows.append(LlmCall(
            created_at=timestamp, service="clusterer", operation=operation, model=model, arm=arm,
            experiment="daily-metrics" if arm else None, status=status, cost_usd=cost,
            prompt_tokens=0, completion_tokens=0, total_tokens=0, cached_tokens=0, latency_ms=1,
        ))

    provider(START, "merge", "fixture-control", None, "success", 0.01)
    provider(START, "merge", "fixture-control", "control", "error", None)
    provider(START, "merge", "fixture-shadow", "candidate", "success", 0.02)
    provider(START, "classify", "fixture-control", None, "success", 0.03)
    provider(END, "merge", "fixture-control", None, "success", 1.0)
    provider(BASELINE_START, "merge", "fixture-control", None, "success", 0.07)

    # Rollout begins halfway through the baseline, with a fully covered report day.
    baseline_coverage = ClustererObservationCoverage(
        started_at=START - timedelta(days=3), ended_at=START, heartbeat_interval_seconds=60,
    )
    day_coverage = ClustererObservationCoverage(
        started_at=START, ended_at=END, heartbeat_interval_seconds=60,
    )
    rows.extend([baseline_coverage, day_coverage])
    session.add_all(rows)
    session.commit()
    try:
        yield baseline_coverage, day_coverage
    finally:
        session.rollback()
        for row in rows:
            session.delete(row)
        session.flush()
        session.delete(source)
        session.commit()


def test_daily_metrics_reconcile_fixture_queries(call_metrics, metric_rows, session, monkeypatch):
    report = call_metrics(
        report_date="2026-03-29", importance_cutoff=62, importance_cutoff_source="fixture",
        alternate_floors=[0.3],
    )
    assert report["bounds"]["day"] == {
        "timezone": ZONE, "start_date": "2026-03-29", "end_date_exclusive": "2026-03-30",
        "start_utc": START.isoformat(), "end_utc": END.isoformat(), "calendar_days": 1,
    }
    assert report["bounds"]["baseline"]["start_utc"] == BASELINE_START.isoformat()
    assert report["bounds"]["baseline"]["end_utc"] == START.isoformat()
    assert report["current_health"]["worker_settings"]["status"] == "unavailable"

    with session.begin():
        session.execute(text("SET TRANSACTION READ ONLY"))
        for label, (start, end) in {"day": (START, END), "baseline": (BASELINE_START, START)}.items():
            bounds = {"start": start, "end": end}
            retained, entities, graded, high = session.execute(text("""
                SELECT count(*), count(*) FILTER (WHERE CASE WHEN jsonb_typeof(entities) = 'array'
                    THEN jsonb_array_length(entities) > 0 END),
                    count(importance_score), count(*) FILTER (WHERE importance_score >= 62)
                FROM articles WHERE summarized_at >= :start AND summarized_at < :end
            """), bounds).one()
            article = report["article_metrics"][label]
            assert article["retained_count"] == retained
            assert article["entities"]["share"] == entities / retained
            assert article["importance"]["share"] == high / graded

            table = session.execute(text("""
                SELECT service, operation, model,
                    CASE WHEN arm IS NULL OR arm = 'control' THEN 'production' ELSE 'shadow' END AS traffic,
                    count(*), count(*) FILTER (WHERE status = 'error'),
                    count(*) FILTER (WHERE cost_usd IS NULL), sum(cost_usd)
                FROM llm_calls WHERE created_at >= :start AND created_at < :end
                GROUP BY 1, 2, 3, 4
            """), bounds)
            actual = {
                (g["service"], g["operation"], g["model"], g["traffic"]):
                (g["provider_attempts"], g["errors"], g["unpriced_call_count"], g["known_cost_usd"])
                for g in report["provider_telemetry"][label]["groups"]
            }
            assert actual == {
                (service, operation, model, traffic): (calls, errors, unpriced, float(cost) if cost is not None else None)
                for service, operation, model, traffic, calls, errors, unpriced, cost in table
            }

        day_bounds = {"start": START, "end": END}
        checks, confirms = session.execute(text("""
            SELECT count(*), count(*) FILTER (WHERE outcome = 'merged')
            FROM thread_merge_decisions WHERE method = 'llm'
                AND decided_at >= :start AND decided_at < :end
        """), day_bounds).one()
        summarized = session.scalar(text("""
            SELECT count(*) FROM articles WHERE summarized_at >= :start AND summarized_at < :end
        """), day_bounds)
        attempts, known_cost = session.execute(text("""
            SELECT count(*), sum(cost_usd) FROM llm_calls
            WHERE created_at >= :start AND created_at < :end
        """), day_bounds).one()

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "deploy" / "openclaw"))
    from digest import render_digest

    digest = render_digest(date(2026, 3, 29), ZoneInfo(ZONE), 62, "fixture", report)
    assert f"Summarized retained articles {summarized} " in digest
    assert f"LLM merge confirmation rate {confirms / checks:.1%} " in digest
    assert f"Provider attempts {attempts} " in digest
    assert f"Total known cost (USD) ${known_cost:.4f} " in digest
    assert "7d merge coverage partial" in digest

    day = report["merge_metrics"]["day"]
    assert day["coverage"]["status"] == "complete"
    assert day["counts"] == {
        "logical_production_llm_checks": 4, "committed_llm_merges": 1, "valid_negatives": 1,
        "malformed_responses": 1, "transport_failures": 1, "cache_skips": 1, "title_merges": 1,
    }
    assert day["confirmation_rate"] == 0.25
    assert day["alternate_floors"]["results"] == [
        {"floor": 0.3, "checks_below_floor": 1, "confirmed_merges_below_floor": 1},
    ]
    baseline = report["merge_metrics"]["baseline"]
    assert baseline["coverage"] == {
        "status": "partial", "uncovered_utc_ranges": [{
            "start_utc": BASELINE_START.isoformat(), "end_utc": (START - timedelta(days=3)).isoformat(),
        }],
    }
    assert baseline["confirmation_rate"] is None
    comparison = report["comparisons"]["article_metrics"]
    assert comparison["importance_share"]["baseline_rate"] == 0.25
    assert comparison["retained_count"]["baseline_daily_mean"] == pytest.approx(4 / 7)
    assert report["comparisons"]["provider_telemetry"]["totals"]["known_cost_usd"]["baseline_daily_mean"] == pytest.approx(0.01)


def test_partial_day_and_weighted_full_baseline(call_metrics, metric_rows, session):
    baseline, day = metric_rows
    baseline.started_at = BASELINE_START
    day.started_at = START + timedelta(seconds=60)
    session.commit()
    report = call_metrics(report_date="2026-03-29")
    assert report["merge_metrics"]["day"]["coverage"]["status"] == "partial"
    assert report["merge_metrics"]["day"]["confirmation_rate"] is None
    assert report["merge_metrics"]["baseline"]["coverage"]["status"] == "complete"
    assert report["comparisons"]["merge_metrics"]["confirmation_rate"]["baseline_rate"] == 0.25
    importance = report["article_metrics"]["day"]["importance"]
    assert importance["graded_denominator"] == 1
    assert importance["cutoff"] is None
    assert importance["share"] is None


def test_autumn_bounds_and_covered_zero(call_metrics, session):
    from aggregator_common.models import ClustererObservationCoverage

    start = datetime(2026, 10, 24, 21, tzinfo=UTC)
    end = datetime(2026, 10, 25, 22, tzinfo=UTC)
    coverage = ClustererObservationCoverage(started_at=start, ended_at=end, heartbeat_interval_seconds=60)
    session.add(coverage)
    session.commit()
    try:
        report = call_metrics(report_date="2026-10-25", importance_cutoff=62, importance_cutoff_source="fixture")
        assert report["bounds"]["day"]["start_utc"] == start.isoformat()
        assert report["bounds"]["day"]["end_utc"] == end.isoformat()
        day = report["merge_metrics"]["day"]
        assert day["coverage"]["status"] == "complete"
        assert day["counts"]["logical_production_llm_checks"] == 0
        assert day["confirmation_rate"] is None
        assert report["merge_metrics"]["baseline"]["coverage"]["status"] == "unavailable"
        assert report["article_metrics"]["day"]["importance"]["share"] is None
        assert report["article_metrics"]["day"]["entities"]["share"] is None
    finally:
        session.delete(coverage)
        session.commit()


def test_rejects_invalid_zone(call_metrics):
    with pytest.raises(ToolError, match="Unknown IANA timezone"):
        call_metrics(timezone="Europe/NoSuchCity")
