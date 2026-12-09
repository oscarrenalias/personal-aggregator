from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text

from aggregator_clusterer import consolidate, worker
from aggregator_clusterer.config import ClustererSettings
from aggregator_clusterer.consolidate import MergeCheckResult
from aggregator_common.llm_telemetry import LlmTelemetryLogger
from aggregator_common.models import (
    ClustererObservationCoverage,
    LlmCall,
    Thread,
    ThreadMergeDecision,
    ThreadMergeVerdict,
)

from .conftest import make_thread


def response(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


@pytest.fixture
def merge_pair(db_session, monkeypatch):
    prior_id = db_session.scalar(select(ThreadMergeDecision.id).order_by(ThreadMergeDecision.id.desc()).limit(1)) or 0
    keep = make_thread(db_session, title="Coastal weather warnings").id
    absorb = make_thread(db_session, title="Airport workers return").id
    score = 0.299999999999
    monkeypatch.setattr(consolidate, "find_scored_merge_candidates", lambda *a, **k: [(keep, absorb, score)])
    monkeypatch.setattr(worker.experiment, "decide", lambda *a: None)
    monkeypatch.setattr(worker.experiment, "submit_shadow", lambda *a, **k: None)

    def decisions():
        return list(db_session.scalars(
            select(ThreadMergeDecision).where(ThreadMergeDecision.id > prior_id).order_by(ThreadMergeDecision.id)
        ))

    try:
        yield keep, absorb, score, decisions
    finally:
        db_session.rollback()
        db_session.execute(delete(ThreadMergeDecision).where(ThreadMergeDecision.id > prior_id))
        db_session.commit()


def test_committed_llm_merge_survives_deletion_of_both_threads(db_session, merge_pair, monkeypatch):
    keep, absorb, score, decisions = merge_pair
    settings = ClustererSettings(clusterer_merge_similarity_floor=0.2, clusterer_merge_llm_model="fixture/model")
    provider = Mock(return_value=response('{"same_story": true}'))
    monkeypatch.setattr(worker.litellm, "completion", provider)

    assert consolidate.run_merge_pass(db_session, settings, worker._make_llm_merge_fn(settings)) == 1
    db_session.commit()
    assert db_session.get(Thread, absorb) is None
    db_session.delete(db_session.get(Thread, keep))
    db_session.commit()
    assert db_session.get(Thread, keep) is None
    row, = decisions()
    assert (row.keep_id, row.absorb_id, row.method, row.outcome) == (keep, absorb, "llm", "merged")
    assert (row.candidate_score, row.merge_floor, row.prompt_variant, row.model) == (
        score, 0.2, settings.clusterer_merge_prompt_variant, "fixture/model",
    )


def test_rolled_back_merge_keeps_independent_provider_attempt(db_session, db_session_factory, merge_pair, monkeypatch):
    keep, absorb, _, decisions = merge_pair
    settings = ClustererSettings()
    request_id = str(uuid4())
    logger = LlmTelemetryLogger(db_session_factory)

    def completion(**kwargs):
        now = datetime.now(UTC)
        # Reproduce LiteLLM's normal callback transaction with a fake response.
        logger.log_failure_event({
            "model": kwargs["model"], "litellm_call_id": request_id,
            "litellm_params": {"metadata": kwargs["metadata"]},
            "exception": RuntimeError("fixture provider attempt failed"),
        }, None, now, now)
        return response('{"same_story": true}')

    monkeypatch.setattr(worker.litellm, "completion", completion)
    try:
        assert consolidate.run_merge_pass(db_session, settings, worker._make_llm_merge_fn(settings)) == 1
        db_session.flush()
        assert len(decisions()) == 1
        assert db_session.get(Thread, absorb) is None
        db_session.rollback()

        assert decisions() == []
        assert db_session.get(Thread, keep) is not None
        assert db_session.get(Thread, absorb) is not None
        attempt = db_session.scalars(select(LlmCall).where(LlmCall.request_id == request_id)).one()
        assert (attempt.service, attempt.operation, attempt.status, attempt.cost_usd) == (
            "clusterer", "merge", "error", None,
        )
    finally:
        db_session.rollback()
        db_session.execute(delete(LlmCall).where(LlmCall.request_id == request_id))
        db_session.commit()


def test_not_same_story_is_cached_and_skipped_on_next_pass(db_session, merge_pair, monkeypatch):
    keep, absorb, _, decisions = merge_pair
    settings = ClustererSettings(clusterer_merge_verdict_cache=True)
    provider = Mock(return_value=response('{"same_story": false}'))
    monkeypatch.setattr(worker.litellm, "completion", provider)
    check = worker._make_llm_merge_fn(settings)

    for _ in range(2):
        assert consolidate.run_merge_pass(db_session, settings, check) == 0
        db_session.commit()
    assert provider.call_count == 1
    assert db_session.get(ThreadMergeVerdict, (keep, absorb)) is not None
    assert db_session.get(Thread, absorb) is not None

    assert consolidate.run_merge_pass(db_session, settings, check, bypass_verdict_cache=True) == 0
    db_session.commit()
    assert provider.call_count == 2
    rows = decisions()
    assert [(row.method, row.outcome) for row in rows] == [
        ("llm", "not_same_story"), ("cache", "skipped"), ("llm", "not_same_story"),
    ]
    assert len({row.pass_id for row in rows}) == 3


@pytest.mark.parametrize(("content", "error", "outcome"), [
    ('{"same_story": "false"}', None, "malformed_response"),
    (None, RuntimeError("fixture timeout"), "transport_error"),
])
def test_failure_outcomes_are_not_cached_and_rechecked_next_pass(
    db_session, merge_pair, monkeypatch, content, error, outcome,
):
    keep, absorb, _, decisions = merge_pair
    settings = ClustererSettings(clusterer_merge_verdict_cache=True)
    provider = Mock(return_value=response(content), side_effect=error)
    monkeypatch.setattr(worker.litellm, "completion", provider)
    check = worker._make_llm_merge_fn(settings)

    for _ in range(2):
        assert consolidate.run_merge_pass(db_session, settings, check) == 0
        db_session.commit()
    assert provider.call_count == 2
    assert db_session.get(ThreadMergeVerdict, (keep, absorb)) is None
    assert db_session.get(Thread, absorb) is not None
    rows = decisions()
    assert [(row.method, row.outcome) for row in rows] == [("llm", outcome), ("llm", outcome)]
    assert len({row.pass_id for row in rows}) == 2


@pytest.mark.parametrize("outcome", [
    consolidate.MergeCheckResult.TRANSPORT_ERROR,
    consolidate.MergeCheckResult.MALFORMED_RESPONSE,
])
def test_stubbed_failure_outcome_leaves_no_verdict(db_session, merge_pair, outcome):
    keep, absorb, _, decisions = merge_pair
    settings = ClustererSettings(clusterer_merge_verdict_cache=True)
    check = Mock(return_value=outcome)

    for _ in range(2):
        assert consolidate.run_merge_pass(db_session, settings, check) == 0
        db_session.commit()
    assert check.call_count == 2
    assert db_session.get(ThreadMergeVerdict, (keep, absorb)) is None
    assert [(row.method, row.outcome) for row in decisions()] == [
        ("llm", outcome.value), ("llm", outcome.value),
    ]


def test_title_merge_skips_provider(db_session, merge_pair):
    keep, absorb, _, decisions = merge_pair
    db_session.get(Thread, absorb).representative_title = db_session.get(Thread, keep).representative_title
    db_session.commit()
    check = Mock(side_effect=AssertionError("Title merge must not check the provider"))
    assert consolidate.run_merge_pass(db_session, ClustererSettings(), check) == 1
    db_session.commit()
    check.assert_not_called()
    row, = decisions()
    assert (row.method, row.outcome, row.candidate_score) == ("title", "merged", None)


def test_positive_shadow_does_not_override_control(db_session, merge_pair, monkeypatch):
    _, absorb, _, decisions = merge_pair
    shadow = Mock()
    monkeypatch.setattr(worker.experiment, "decide", lambda *a: shadow)
    shadow.control_metadata.side_effect = lambda metadata: {**metadata, "arm": "control"}
    shadow.prompt_variants.return_value = []
    provider = Mock(side_effect=[response('{"same_story": false}'), response('{"same_story": true}')])
    monkeypatch.setattr(worker.litellm, "completion", provider)

    def submit_shadow(decision, kwargs, control, attempt, **options):
        assert decision is shadow
        assert control.value is False
        assert attempt({**kwargs, "metadata": {"arm": "fixture-shadow"}}).value is True

    monkeypatch.setattr(worker.experiment, "submit_shadow", submit_shadow)
    settings = ClustererSettings()
    assert consolidate.run_merge_pass(db_session, settings, worker._make_llm_merge_fn(settings)) == 0
    db_session.commit()
    assert db_session.get(Thread, absorb) is not None
    row, = decisions()
    assert (row.method, row.outcome) == ("llm", "not_same_story")
    assert [call.kwargs["metadata"]["arm"] for call in provider.call_args_list] == ["control", "fixture-shadow"]


def test_idle_cycles_record_startup_outage_and_restart(db_session, db_session_factory, monkeypatch):
    initial = datetime(2026, 3, 29, 0, tzinfo=UTC)
    clock = initial

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return clock.astimezone(tz)

    monkeypatch.setattr(worker, "datetime", FixedClock)
    settings = ClustererSettings(clusterer_poll_interval_seconds=60)
    stop = Event()
    try:
        previous = None
        for seconds, restart in [(0, True), (60, False), (600, False), (660, False), (720, True)]:
            clock = initial + timedelta(seconds=seconds)
            previous = worker._run_one_cycle(settings, db_session_factory, stop, None if restart else previous)
            assert previous is not None

        coverage = db_session.execute(
            select(ClustererObservationCoverage.started_at, ClustererObservationCoverage.ended_at)
            .where(ClustererObservationCoverage.ended_at.between(initial, clock))
            .order_by(ClustererObservationCoverage.id)
        ).all()
        assert [
            (int((start - initial).total_seconds()), int((end - initial).total_seconds()))
            for start, end in coverage
        ] == [(0, 0), (0, 60), (600, 600), (600, 660), (720, 720)]
    finally:
        db_session.rollback()
        db_session.execute(delete(ClustererObservationCoverage).where(
            ClustererObservationCoverage.ended_at.between(initial, clock)
        ))
        db_session.commit()


def test_candidate_threads_not_locked_during_llm_call(db_session, db_engine, merge_pair):
    """A concurrent last_viewed_at stamp must not block on an in-flight merge check."""
    keep, absorb, _, decisions = merge_pair
    viewed_at = datetime.now(UTC)
    stamped: list[int] = []

    def check(keep_thread, absorb_thread):
        # Simulate GET /threads/{id} while the merge LLM call is in flight.
        with db_engine.connect() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '1s'"))
            for thread_id in (keep, absorb):
                conn.execute(
                    text("UPDATE threads SET last_viewed_at = :ts WHERE id = :id"),
                    {"ts": viewed_at, "id": thread_id},
                )
                stamped.append(thread_id)
            conn.commit()
        return MergeCheckResult.NOT_SAME_STORY

    settings = ClustererSettings(clusterer_merge_verdict_cache=True)
    assert consolidate.run_merge_pass(db_session, settings, check) == 0
    db_session.commit()
    assert stamped == [keep, absorb]
    assert db_session.get(Thread, keep, populate_existing=True).last_viewed_at == viewed_at
    row, = decisions()
    assert (row.method, row.outcome) == ("llm", "not_same_story")


def test_concurrently_deleted_thread_is_not_recorded_as_merged(db_session, db_engine, merge_pair):
    keep, absorb, _, decisions = merge_pair

    def check(keep_thread, absorb_thread):
        # Janitor purge (or any writer) removes the absorb thread mid-check.
        with db_engine.connect() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '1s'"))
            conn.execute(text("DELETE FROM threads WHERE id = :id"), {"id": absorb})
            conn.commit()
        return MergeCheckResult.SAME_STORY

    assert consolidate.run_merge_pass(db_session, ClustererSettings(), check) == 0
    db_session.commit()
    assert db_session.get(Thread, keep, populate_existing=True) is not None
    assert [row.outcome for row in decisions() if row.outcome == "merged"] == []
