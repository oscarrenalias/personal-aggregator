from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker

from aggregator_common import retention
from aggregator_common.models import (
    Article,
    ClustererObservationCoverage,
    LlmCall,
    Source,
    ThreadMergeDecision,
)
from aggregator_janitor.config import JanitorSettings
from aggregator_janitor.janitor import _run_retention


def test_merge_expiry_uses_override_and_preserves_other_sources(db_session, db_engine, monkeypatch):
    now = datetime(2026, 12, 5, 6, tzinfo=UTC)
    cutoff = now - timedelta(days=2)
    old = cutoff - timedelta(seconds=1)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    monkeypatch.setattr(retention, "datetime", FixedClock)
    monkeypatch.setenv("JANITOR_MERGE_OBSERVATION_RETENTION_DAYS", "2")
    settings = JanitorSettings(
        janitor_article_retention_days=14,
        janitor_llm_telemetry_retention_days=30,
    )
    assert settings.janitor_merge_observation_retention_days == 2

    pass_id = uuid4()
    for timestamp, absorb_id in ((old, 2), (cutoff, 3)):
        db_session.add(ThreadMergeDecision(
            pass_id=pass_id, keep_id=1, absorb_id=absorb_id,
            decided_at=timestamp, method="title", outcome="merged",
        ))

    intervals = [
        ClustererObservationCoverage(started_at=old, ended_at=cutoff, heartbeat_interval_seconds=60),
        ClustererObservationCoverage(started_at=old, ended_at=now, heartbeat_interval_seconds=60),
    ]
    db_session.add_all(intervals)
    source = Source(name="Retention fixture", feed_url="https://retention.test/feed", enabled=True)
    db_session.add(source)
    db_session.flush()
    article = Article(
        source_id=source.id, dedup_key="retention-fixture", raw_payload={}, status="ready",
        retrieved_at=old, summarized_at=old,
    )
    telemetry = LlmCall(
        created_at=old, service="clusterer", operation="merge", model="retention-fixture",
        prompt_tokens=0, completion_tokens=0, total_tokens=0, cached_tokens=0,
        latency_ms=1, status="success", cost_usd=0.01,
    )
    db_session.add_all([article, telemetry])
    db_session.flush()
    interval_ids = [interval.id for interval in intervals]
    source_id, article_id, call_id = source.id, article.id, telemetry.id
    db_session.commit()
    try:
        _run_retention(settings, sessionmaker(bind=db_engine, autoflush=False))
        decisions = db_session.scalars(
            select(ThreadMergeDecision.decided_at).where(ThreadMergeDecision.pass_id == pass_id)
        ).all()
        assert decisions == [cutoff]
        remaining = db_session.execute(
            select(ClustererObservationCoverage.started_at, ClustererObservationCoverage.ended_at)
            .where(ClustererObservationCoverage.id.in_(interval_ids))
        ).all()
        assert remaining == [(cutoff, now)]
        assert db_session.get(Article, article_id, populate_existing=True).summarized_at == old
        assert db_session.get(LlmCall, call_id, populate_existing=True).created_at == old
    finally:
        db_session.rollback()
        db_session.execute(delete(ThreadMergeDecision).where(ThreadMergeDecision.pass_id == pass_id))
        db_session.execute(delete(ClustererObservationCoverage).where(
            ClustererObservationCoverage.id.in_(interval_ids)
        ))
        db_session.execute(delete(LlmCall).where(LlmCall.id == call_id))
        db_session.execute(delete(Article).where(Article.id == article_id))
        db_session.execute(delete(Source).where(Source.id == source_id))
        db_session.commit()
