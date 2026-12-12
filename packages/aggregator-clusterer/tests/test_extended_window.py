"""Extended candidate window with score gate (spec-1071605c AC1-AC5)."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from aggregator_clusterer import worker
from aggregator_clusterer.candidates import (
    CandidateMatch,
    gate_extended_candidates,
    get_candidate_pool,
)
from aggregator_clusterer.classification import ClassificationResult
from aggregator_clusterer.config import ClustererSettings
from aggregator_clusterer.worker import _run_one_cycle
from aggregator_common.models import (
    ArticleClusterDecision,
    ClassificationLabel,
    ThreadMembership,
)

from .conftest import make_article, make_source, make_thread

ENTS = ["Acme", "Globex"]
TOPS = ["chips", "export"]
ART_TITLE = "Quarterly semiconductor shipment forecast revised"


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _ago(hours: float) -> datetime:
    return _now() - timedelta(hours=hours)


def _cand(delta: float, score: float, jaccard: float = 0.0, tid: int = 1) -> CandidateMatch:
    return CandidateMatch(tid, score, {"time_delta_hours": delta, "title_jaccard": jaccard})


# ------------------------------------------------------------------ AC1: config


class TestConfig:
    def test_defaults(self):
        s = ClustererSettings()
        assert s.clusterer_candidate_window_hours_fast == 48
        assert s.clusterer_candidate_window_hours_extended == 120
        assert s.clusterer_extended_candidate_min_score == 0.15

    def test_extended_below_fast_rejected(self):
        with pytest.raises(ValidationError):
            ClustererSettings(clusterer_candidate_window_hours_fast=48,
                              clusterer_candidate_window_hours_extended=47)

    def test_extended_equal_fast_accepted(self):
        s = ClustererSettings(clusterer_candidate_window_hours_fast=48,
                              clusterer_candidate_window_hours_extended=48)
        assert s.clusterer_candidate_window_hours_extended == 48

    @pytest.mark.parametrize("bad", [-0.01, 1.01])
    def test_min_score_out_of_range_rejected(self, bad):
        with pytest.raises(ValidationError):
            ClustererSettings(clusterer_extended_candidate_min_score=bad)

    @pytest.mark.parametrize("ok", [0, 1, 0.0, 1.0])
    def test_min_score_bounds_accepted(self, ok):
        assert ClustererSettings(clusterer_extended_candidate_min_score=ok)

    def test_env_var_names(self, monkeypatch):
        monkeypatch.setenv("CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED", "100")
        monkeypatch.setenv("CLUSTERER_EXTENDED_CANDIDATE_MIN_SCORE", "0.4")
        s = ClustererSettings()
        assert s.clusterer_candidate_window_hours_extended == 100
        assert s.clusterer_extended_candidate_min_score == 0.4


# ------------------------------------------------------------------ AC2: gate unit


class TestGate:
    def test_recent_low_score_kept(self):
        assert gate_extended_candidates([_cand(10, 0.01)], 48, 0.15, 0.7)

    def test_older_high_score_kept(self):
        assert gate_extended_candidates([_cand(72, 0.30)], 48, 0.15, 0.7)

    def test_older_low_score_high_title_kept(self):
        assert gate_extended_candidates([_cand(72, 0.02, jaccard=0.9)], 48, 0.15, 0.7)

    def test_older_low_score_low_title_dropped(self):
        assert gate_extended_candidates([_cand(72, 0.10, jaccard=0.3)], 48, 0.15, 0.7) == []

    def test_boundary_exactly_fast_hours_kept(self):
        assert gate_extended_candidates([_cand(48.0, 0.0)], 48, 0.15, 0.7)

    def test_just_over_fast_hours_dropped(self):
        assert gate_extended_candidates([_cand(48.001, 0.0)], 48, 0.15, 0.7) == []

    def test_boundary_exactly_min_score_kept(self):
        assert gate_extended_candidates([_cand(72, 0.15)], 48, 0.15, 0.7)

    def test_title_threshold_boundary_kept(self):
        assert gate_extended_candidates([_cand(72, 0.0, jaccard=0.7)], 48, 0.15, 0.7)

    def test_order_preserved_and_empty(self):
        pool = [_cand(72, 0.5, tid=1), _cand(72, 0.01, tid=2), _cand(5, 0.0, tid=3), _cand(80, 0.2, tid=4)]
        assert [c.thread_id for c in gate_extended_candidates(pool, 48, 0.15, 0.7)] == [1, 3, 4]
        assert gate_extended_candidates([], 48, 0.15, 0.7) == []


# ------------------------------------------------------------------ AC3: retrieval


def _member(session, src, thread, key, entities=ENTS, topics=TOPS):
    art = make_article(session, source_id=src.id, dedup_key=key, clean_title=f"Member {key}",
                       entities=entities, topics=topics, feed_published_at=_ago(1))
    session.add(ThreadMembership(thread_id=thread.id, article_id=art.id, classification_label="new_thread",
                                 suppressed=False, assigned_at=_now()))
    session.commit()


def _strong(session, src, hours, key):
    t = make_thread(session, title=f"Strong match {key}", last_updated=_ago(hours))
    _member(session, src, t, key)
    return t


def _weak(session, hours, title="Unrelated gardening notes"):
    return make_thread(session, title=title, last_updated=_ago(hours))


def _article(session, src, key="new-art"):
    return make_article(session, source_id=src.id, dedup_key=key, clean_title=ART_TITLE,
                        entities=ENTS, topics=TOPS, feed_published_at=_now())


class TestRetrieval:
    def test_150h_thread_never_in_pool(self, db_session):
        src = make_source(db_session, url="https://ew-150.test/feed.xml")
        old = _strong(db_session, src, 150, "s150")
        recent = _strong(db_session, src, 10, "s10")
        pool, selected = get_candidate_pool(db_session, _article(db_session, src), ClustererSettings())
        assert old.id not in [c.thread_id for c in pool]
        assert old.id not in [c.thread_id for c in selected]
        assert recent.id in [c.thread_id for c in pool]

    def test_strong_72h_thread_included_and_presented(self, db_session):
        src = make_source(db_session, url="https://ew-strong.test/feed.xml")
        t = _strong(db_session, src, 72, "s72")
        pool, selected = get_candidate_pool(db_session, _article(db_session, src), ClustererSettings())
        match = next(c for c in pool if c.thread_id == t.id)
        assert match.composite_score >= 0.30
        assert 71.9 < match.signals["time_delta_hours"] < 72.5
        assert t.id in [c.thread_id for c in selected]

    def test_weak_72h_thread_excluded(self, db_session):
        src = make_source(db_session, url="https://ew-weak.test/feed.xml")
        weak = _weak(db_session, 72)
        recent_weak = _weak(db_session, 10, title="Another unrelated recipe")
        pool, selected = get_candidate_pool(db_session, _article(db_session, src), ClustererSettings())
        ids = [c.thread_id for c in pool]
        assert weak.id not in ids and weak.id not in [c.thread_id for c in selected]
        # recent low-score threads are still kept, and pool length counts only gated threads
        assert ids == [recent_weak.id]

    def test_old_low_score_high_title_kept(self, db_session):
        src = make_source(db_session, url="https://ew-title.test/feed.xml")
        t = _weak(db_session, 72, title=ART_TITLE)
        art = make_article(db_session, source_id=src.id, dedup_key="ttl", clean_title=ART_TITLE,
                           feed_published_at=_now())
        pool, _ = get_candidate_pool(db_session, art, ClustererSettings())
        assert [c.thread_id for c in pool] == [t.id]
        assert pool[0].signals["title_jaccard"] >= 0.7

    def test_time_proximity_normalised_by_extended_window(self, db_session):
        from aggregator_clusterer.candidates import composite_from_signals

        src = make_source(db_session, url="https://ew-norm.test/feed.xml")
        t = _strong(db_session, src, 72, "norm")
        pool, _ = get_candidate_pool(db_session, _article(db_session, src), ClustererSettings())
        c = next(c for c in pool if c.thread_id == t.id)
        d = c.signals["time_delta_hours"]
        assert c.composite_score == composite_from_signals(c.signals, 1.0 - d / 120.0)
        assert c.composite_score != composite_from_signals(c.signals, max(0.0, 1.0 - d / 48.0))

    def test_slow_path_uses_seven_days_without_gate(self, db_session):
        src = make_source(db_session, url="https://ew-slow.test/feed.xml")
        weak = _weak(db_session, 72)       # would be gated out on the fast path
        too_old = _weak(db_session, 200)   # beyond 7 days = 168h
        art = make_article(db_session, source_id=src.id, dedup_key="slow", clean_title=ART_TITLE,
                           feed_published_at=_ago(100))
        pool, _ = get_candidate_pool(db_session, art, ClustererSettings())
        assert [c.thread_id for c in pool] == [weak.id]
        c = pool[0]
        from aggregator_clusterer.candidates import composite_from_signals
        d = c.signals["time_delta_hours"]
        assert c.composite_score == composite_from_signals(c.signals, 1.0 - d / 168.0)
        assert too_old.id not in [x.thread_id for x in pool]

    def test_empty_threads_early_return(self, db_session):
        src = make_source(db_session, url="https://ew-empty.test/feed.xml")
        assert get_candidate_pool(db_session, _article(db_session, src), ClustererSettings()) == ([], [])

    def test_single_thread_query(self, db_session):
        from sqlalchemy import event

        src = make_source(db_session, url="https://ew-q.test/feed.xml")
        _strong(db_session, src, 72, "q72")
        _weak(db_session, 100)
        art = _article(db_session, src)
        stmts: list[str] = []

        def grab(conn, cursor, statement, *a):
            if "FROM threads" in statement and "thread_memberships" not in statement and "ts_rank" not in statement:
                stmts.append(statement)

        engine = db_session.get_bind()
        event.listen(engine, "before_cursor_execute", grab)
        try:
            get_candidate_pool(db_session, art, ClustererSettings())
        finally:
            event.remove(engine, "before_cursor_execute", grab)
        assert len(stmts) == 1


# ------------------------------------------------------------------ AC4: rollback


class TestRollback:
    def test_extended_equals_fast_matches_previous_behaviour(self, db_session):
        from aggregator_clusterer.candidates import composite_from_signals

        src = make_source(db_session, url="https://ew-rb.test/feed.xml")
        a = _strong(db_session, src, 10, "rb10")
        b = _strong(db_session, src, 30, "rb30")
        c = _weak(db_session, 20)
        _strong(db_session, src, 72, "rb72")    # outside 48h: must be absent
        _weak(db_session, 100)
        settings = ClustererSettings(clusterer_candidate_window_hours_extended=48)
        pool, selected = get_candidate_pool(db_session, _article(db_session, src), settings)

        assert {x.thread_id for x in pool} == {a.id, b.id, c.id}
        # Pre-change composite: time proximity normalised by the 48h fast window, no gate.
        for m in pool:
            d = m.signals["time_delta_hours"]
            assert d < 48
            assert m.composite_score == composite_from_signals(m.signals, 1.0 - d / 48.0)
        # Strong entity/topic matches: a (10h) before b (30h) before the weak thread.
        assert [x.thread_id for x in pool] == [a.id, b.id, c.id]
        assert [x.thread_id for x in selected] == [a.id, b.id, c.id]
        by_id = {m.thread_id: m for m in pool}
        for tid in (a.id, b.id):
            s = by_id[tid].signals
            assert s["entity_overlap"] == 1.0 and s["topic_overlap"] == 1.0
            # exact expected value: 0.30 + 0.20 + 0.20*min(fts,1) + 0.15*jaccard + 0.05*tp
            expected = (0.30 + 0.20 + 0.20 * min(s["fts_score"], 1.0) + 0.15 * s["title_jaccard"]
                        + 0.05 * (1.0 - s["time_delta_hours"] / 48.0))
            assert by_id[tid].composite_score == pytest.approx(expected, abs=1e-12)

    def test_weak_recent_thread_kept_without_gate_when_equal(self, db_session):
        src = make_source(db_session, url="https://ew-rb2.test/feed.xml")
        c = _weak(db_session, 40)
        settings = ClustererSettings(clusterer_candidate_window_hours_extended=48)
        pool, _ = get_candidate_pool(db_session, _article(db_session, src), settings)
        assert [x.thread_id for x in pool] == [c.id]
        assert pool[0].composite_score < 0.15


# ------------------------------------------------------------------ AC5: worker


@pytest.fixture
def factory(db_engine):
    return sessionmaker(bind=db_engine, autocommit=False, autoflush=False)


class TestWorkerLogging:
    def test_older_gated_in_thread_logged_with_true_delta(self, db_session, factory, db_engine):
        with db_engine.connect() as conn:
            conn.execute(text("DELETE FROM article_cluster_decisions"))
            conn.commit()
        src = make_source(db_session, url="https://ew-worker.test/feed.xml")
        older = _strong(db_session, src, 72, "w72")
        weak_old = _weak(db_session, 72)
        _weak(db_session, 150, title="Ancient unrelated")
        recent = _weak(db_session, 5, title="Recent unrelated topic")
        art = _article(db_session, src, key="worker-art")

        def fake(a, presented, session, settings):
            return ClassificationResult(
                label=ClassificationLabel.new_thread, thread_id=None, confidence=0.8, reason="stub",
                user_message="U", presented_ids=[c.thread_id for c in presented], raw_thread_id=None,
                model="m", prompt_variant="v")

        with patch.object(worker, "_check_should_consolidate", lambda *a, **k: (False, None)), \
                patch.object(worker, "classify_article", fake):
            _run_one_cycle(ClustererSettings(), factory, threading.Event())

        db_session.expire_all()
        row = (db_session.query(ArticleClusterDecision)
               .filter(ArticleClusterDecision.article_id == art.id).one())
        ids = [c["thread_id"] for c in row.candidates]
        assert older.id in ids and weak_old.id not in ids
        assert row.pool_size == 2  # older strong + recent weak; gated thread and 150h excluded
        entry = next(c for c in row.candidates if c["thread_id"] == older.id)
        assert entry["presented"] is True
        assert 71.9 < entry["signals"]["time_delta_hours"] < 73.0
        assert recent.id in ids
