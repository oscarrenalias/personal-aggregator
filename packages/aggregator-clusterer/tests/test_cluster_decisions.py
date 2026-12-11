"""Grouping decision telemetry tests (spec-91a10904 AC2-AC6)."""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from aggregator_clusterer import worker
from aggregator_clusterer.candidates import CandidateMatch, get_candidate_pool, get_candidates
from aggregator_clusterer.classification import ClassificationResult
from aggregator_clusterer.config import ClustererSettings
from aggregator_clusterer.worker import _build_candidates_json, _run_one_cycle
from aggregator_common.models import (
    Article,
    ArticleClusterDecision,
    ClassificationLabel,
    Thread,
    ThreadMembership,
)

from .conftest import make_article, make_source, make_thread

_SETTINGS = ClustererSettings()


@pytest.fixture(autouse=True)
def _isolate(db_engine, clean_db):
    with db_engine.connect() as conn:
        conn.execute(text("DELETE FROM article_cluster_decisions"))
        conn.commit()
    with patch.object(worker, "_check_should_consolidate", lambda *a, **k: (False, None)):
        yield


@pytest.fixture
def factory(db_engine):
    return sessionmaker(bind=db_engine, autocommit=False, autoflush=False)


def _cycle(factory, settings=_SETTINGS):
    _run_one_cycle(settings, factory, threading.Event())


def _decisions(db_session, article_id=None):
    db_session.expire_all()
    q = db_session.query(ArticleClusterDecision).order_by(ArticleClusterDecision.id)
    if article_id is not None:
        q = q.filter(ArticleClusterDecision.article_id == article_id)
    return q.all()


def _result(label="new_thread", thread_id=None, raw=None, confidence=0.8, presented=None, **kw):
    return ClassificationResult(
        label=ClassificationLabel(label),
        thread_id=thread_id,
        confidence=confidence,
        reason="stub",
        user_message="USER MESSAGE",
        presented_ids=presented or [],
        raw_thread_id=raw if raw is not None else thread_id,
        model="stub-model",
        prompt_variant="stub-variant",
        **kw,
    )


def _error_result():
    return ClassificationResult(
        label=ClassificationLabel.new_thread, thread_id=None, confidence=0.0,
        reason="classification_error", is_error=True, user_message="USER MESSAGE",
        presented_ids=[], model="stub-model", prompt_variant="stub-variant",
        error_status="timeout", error="x" * 5000,
    )


def _stub(result_fn):
    """Patch worker.classify_article, recording the candidates it received."""
    calls = []

    def fake(art, presented, session, settings):
        calls.append([c.thread_id for c in presented])
        return result_fn(art, presented, session)

    return patch.object(worker, "classify_article", fake), calls


def _now():
    return datetime.now(tz=timezone.utc)


def _setup(db_session, n_threads=0, url="https://cd.test/feed.xml", title="Brand new topic", **art_kw):
    src = make_source(db_session, url=url)
    threads = [make_thread(db_session, title=f"Unrelated thread {i}") for i in range(n_threads)]
    art = make_article(db_session, source_id=src.id, dedup_key="cd-1", clean_title=title,
                       feed_published_at=_now(), **art_kw)
    return src, threads, art


class TestDecisionRows:
    def test_blocked_row(self, db_session, factory):
        src, _, art = _setup(db_session, title="Top Stories")
        _cycle(factory)
        [row] = _decisions(db_session)
        assert (row.path, row.article_id, row.source_id, row.created_thread) == ("blocked", art.id, src.id, False)
        assert row.label is None and row.result_thread_id is None and row.candidates is None
        assert row.classifier_input is None and row.pool_size is None and row.presented_count is None
        assert db_session.query(ThreadMembership).count() == 0

    def test_two_cycles_over_blocked_article_one_row(self, db_session, factory):
        _setup(db_session, title="Top Stories")
        _cycle(factory)
        _cycle(factory)
        assert [r.path for r in _decisions(db_session)] == ["blocked"]

    def test_dedup_row_committed_with_membership(self, db_session, factory):
        src = make_source(db_session, url="https://cd-dedup.test/feed.xml")
        thread = make_thread(db_session, title="Existing story")
        first = make_article(db_session, source_id=src.id, dedup_key="d0", clean_title="Existing story",
                             raw_payload={"link": "https://x.test/a"}, feed_published_at=_now())
        db_session.add(ThreadMembership(thread_id=thread.id, article_id=first.id,
                                        classification_label="new_thread", suppressed=False,
                                        assigned_at=_now()))
        db_session.commit()
        dup = make_article(db_session, source_id=src.id, dedup_key="d1", clean_title="Other words",
                           raw_payload={"link": "https://x.test/a"}, feed_published_at=_now())
        _cycle(factory)
        [row] = _decisions(db_session, dup.id)
        assert row.path == "dedup" and row.label == "same_thread_duplicate"
        assert row.result_thread_id == thread.id and row.created_thread is False
        assert row.chosen_rank is None and row.candidates is None and row.pool_size is None
        assert row.classifier_input is None and row.presented_count is None
        assert db_session.query(ThreadMembership).filter_by(article_id=dup.id).count() == 1

    def test_llm_attach_row(self, db_session, factory):
        _, threads, art = _setup(db_session, n_threads=3)
        target = threads[1]
        patcher, _ = _stub(lambda a, p, s: _result("same_thread_new_fact", target.id, presented=[c.thread_id for c in p]))
        with patcher:
            _cycle(factory)
        [row] = _decisions(db_session, art.id)
        assert row.path == "llm" and row.label == "same_thread_new_fact"
        assert row.result_thread_id == target.id and row.llm_thread_id == target.id
        assert row.created_thread is False
        assert row.pool_size == 3 and row.presented_count == 3
        assert row.classifier_input == "USER MESSAGE"
        assert row.model == "stub-model" and row.prompt_variant == "stub-variant"
        assert row.confidence == pytest.approx(0.8)
        assert row.error is None
        ranks = {c["thread_id"]: c["rank"] for c in row.candidates}
        assert row.chosen_rank == ranks[target.id]
        assert [c["rank"] for c in row.candidates] == [1, 2, 3]
        assert all(c["presented"] for c in row.candidates)
        assert set(row.candidates[0]["signals"]) >= {"entity_overlap", "topic_overlap", "fts_score",
                                                     "url_match", "title_jaccard", "time_delta_hours"}

    def test_llm_new_thread_row_pool_and_presented_flags(self, db_session, factory):
        # 30-thread-style scenario scaled down: pool 4, only 2 presented.
        settings = ClustererSettings(clusterer_max_classifier_candidates=2)
        _, threads, art = _setup(db_session, n_threads=4)
        patcher, calls = _stub(lambda a, p, s: _result("new_thread", presented=[c.thread_id for c in p]))
        with patcher:
            _cycle(factory, settings)
        [row] = _decisions(db_session, art.id)
        assert row.path == "llm" and row.label == "new_thread" and row.created_thread is True
        assert row.pool_size == 4 and row.presented_count == 2 and row.chosen_rank is None
        assert row.llm_thread_id is None
        assert row.classifier_input == "USER MESSAGE"
        flags = [(c["rank"], c["presented"]) for c in row.candidates]
        assert flags == [(1, True), (2, True), (3, False), (4, False)]
        assert {c["thread_id"] for c in row.candidates if c["presented"]} == set(calls[0])
        membership = db_session.query(ThreadMembership).filter_by(article_id=art.id).one()
        assert membership.thread_id == row.result_thread_id
        assert row.result_thread_id not in {t.id for t in threads}

    def test_non_presented_llm_thread_id(self, db_session, factory):
        settings = ClustererSettings(clusterer_max_classifier_candidates=1)
        _, threads, art = _setup(db_session, n_threads=2)

        def fn(a, presented, s):
            hidden = next(t.id for t in threads if t.id not in {c.thread_id for c in presented})
            # classify_article coerces a non-presented raw id to thread_id None
            return _result("new_thread", thread_id=None, raw=hidden, presented=[c.thread_id for c in presented])

        patcher, calls = _stub(fn)
        with patcher:
            _cycle(factory, settings)
        [row] = _decisions(db_session, art.id)
        hidden = ({t.id for t in threads} - set(calls[0])).pop()
        assert row.llm_thread_id == hidden and row.created_thread is True
        assert row.result_thread_id != hidden and row.chosen_rank is None

    def test_presented_thread_deleted_before_upsert(self, db_session, factory, db_engine):
        _, threads, art = _setup(db_session, n_threads=1)
        doomed = threads[0].id

        def fn(a, presented, s):
            s2 = sessionmaker(bind=db_engine)()
            try:
                s2.execute(text("DELETE FROM threads WHERE id = :i"), {"i": doomed})
                s2.commit()
            finally:
                s2.close()
            return _result("same_thread_new_fact", doomed, presented=[c.thread_id for c in presented])

        patcher, _ = _stub(fn)
        with patcher:
            _cycle(factory)
        [row] = _decisions(db_session, art.id)
        assert row.created_thread is True and row.llm_thread_id == doomed
        assert row.result_thread_id is not None and row.result_thread_id != doomed
        assert row.chosen_rank is None
        assert db_session.query(ThreadMembership).filter_by(article_id=art.id).one().thread_id == row.result_thread_id

    def test_llm_error_then_successful_retry(self, db_session, factory):
        _, _, art = _setup(db_session, n_threads=2)
        patcher, _ = _stub(lambda a, p, s: _error_result())
        with patcher:
            _cycle(factory)
        [err] = _decisions(db_session, art.id)
        assert err.path == "llm_error" and err.label is None and err.result_thread_id is None
        assert err.created_thread is False
        assert err.error.startswith("timeout: ") and len(err.error) <= 2048
        assert err.pool_size == 2 and err.presented_count == 2 and err.classifier_input == "USER MESSAGE"
        assert db_session.query(ThreadMembership).count() == 0

        patcher2, _ = _stub(lambda a, p, s: _result("new_thread", presented=[c.thread_id for c in p]))
        with patcher2:
            _cycle(factory)
        rows = _decisions(db_session, art.id)
        assert [r.path for r in rows] == ["llm_error", "llm"]
        assert rows[1].created_thread is True and rows[1].error is None
        assert db_session.query(ThreadMembership).filter_by(article_id=art.id).count() == 1

    def test_rollback_leaves_neither_membership_nor_row(self, db_session, factory):
        _, _, art = _setup(db_session, n_threads=1)
        patcher, _ = _stub(lambda a, p, s: _result("new_thread", presented=[c.thread_id for c in p]))
        real_commit = worker.Session.commit if hasattr(worker, "Session") else None  # noqa: F841

        with patcher, patch.object(worker, "_record_decision", side_effect=RuntimeError("db boom")):
            _cycle(factory)
        assert _decisions(db_session) == []
        assert db_session.query(ThreadMembership).filter_by(article_id=art.id).count() == 0
        db_session.expire_all()
        unassigned = db_session.get(Article, art.id)
        assert unassigned is not None

    def test_field_build_failure_logs_error_and_still_groups(self, db_session, factory, caplog):
        _, _, art = _setup(db_session, n_threads=1)
        patcher, _ = _stub(lambda a, p, s: _result("new_thread", presented=[c.thread_id for c in p]))
        with patcher, patch.object(worker, "_build_candidates_json", side_effect=ValueError("bad")):
            with caplog.at_level("ERROR", logger=worker.logger.name):
                _cycle(factory)
        assert _decisions(db_session) == []
        assert db_session.query(ThreadMembership).filter_by(article_id=art.id).count() == 1
        assert any(r.levelname == "ERROR" and "decision row" in r.getMessage() for r in caplog.records)

    def test_vanished_article_gets_no_row(self, db_session, factory):
        _, _, art = _setup(db_session)
        real_get = worker.Session.get if hasattr(worker, "Session") else None  # noqa: F841
        with patch("aggregator_clusterer.worker.list_unassigned_ready_articles",
                   return_value=[type("A", (), {"id": 999999})()]):
            _cycle(factory)
        assert _decisions(db_session) == []


class TestParity:
    def test_record_decision_noop_gives_identical_behaviour(self, db_session, factory):
        src = make_source(db_session, url="https://cd-parity.test/feed.xml")
        for i in range(4):
            make_thread(db_session, title=f"Unrelated thread {i}")
        make_article(db_session, source_id=src.id, dedup_key="p1", clean_title="Parity story",
                     feed_published_at=_now())

        def run(noop: bool):
            db_session.query(ThreadMembership).delete()
            db_session.commit()
            patcher, calls = _stub(lambda a, p, s: _result("same_thread_new_fact", p[0].thread_id,
                                                           presented=[c.thread_id for c in p]))
            ctx = patch.object(worker, "_record_decision", lambda *a, **k: None) if noop else patch.object(
                worker, "_record_decision", wraps=worker._record_decision)
            with patcher, ctx:
                _cycle(factory)
            db_session.expire_all()
            members = sorted((m.article_id, m.thread_id) for m in db_session.query(ThreadMembership))
            return calls, members

        real_calls, real_members = run(noop=False)
        before = len(_decisions(db_session))
        noop_calls, noop_members = run(noop=True)
        assert real_calls == noop_calls and real_members == noop_members
        assert before == 1 and len(_decisions(db_session)) == 1  # no-op wrote nothing new

    def test_get_candidates_equals_pool_selected(self, db_session):
        src = make_source(db_session, url="https://cd-pool.test/feed.xml")
        for i in range(15):
            make_thread(db_session, title=f"Thread number {i}")
        art = make_article(db_session, source_id=src.id, dedup_key="q1", clean_title="Thread number 3",
                           feed_published_at=_now())
        pool, selected = get_candidate_pool(db_session, art, _SETTINGS)
        assert [c.thread_id for c in get_candidates(db_session, art, _SETTINGS)] == [c.thread_id for c in selected]
        assert len(pool) == 15 and len(selected) == _SETTINGS.clusterer_max_candidate_threads
        scores = [c.composite_score for c in pool]
        assert scores == sorted(scores, reverse=True)

    def test_empty_pool(self, db_session):
        src = make_source(db_session, url="https://cd-empty.test/feed.xml")
        art = make_article(db_session, source_id=src.id, dedup_key="e1", feed_published_at=_now())
        assert get_candidate_pool(db_session, art, _SETTINGS) == ([], [])


class TestLogPool:
    def test_build_candidates_json_keeps_presented_beyond_log_size(self):
        pool = [CandidateMatch(i, 1.0 - i / 10, {"title_jaccard": 0.0}) for i in range(1, 8)]
        presented = [pool[6], pool[0]]  # guaranteed title match (rank 7) comes first
        entries = _build_candidates_json(pool, presented, 2)
        assert [(e["thread_id"], e["rank"], e["presented"]) for e in entries] == [
            (1, 1, True), (2, 2, False), (7, 7, True)]

    def test_guaranteed_title_match_beyond_log_pool_logged_with_true_rank(self, db_session, factory):
        settings = ClustererSettings(clusterer_decision_log_pool_size=2)
        src = make_source(db_session, url="https://cd-rank.test/feed.xml")
        title = "Alpha beta gamma delta epsilon zeta"
        ents, tops = ["Acme", "Globex"], ["x", "y"]
        noisy = []
        for i in range(4):
            t = make_thread(db_session, title=f"Other noise {i}")
            m = make_article(db_session, source_id=src.id, dedup_key=f"noise-{i}", clean_title=f"Member {i} pieces",
                             entities=ents, topics=tops, feed_published_at=_now())
            db_session.add(ThreadMembership(thread_id=t.id, article_id=m.id, classification_label="new_thread",
                                            suppressed=False, assigned_at=_now()))
            noisy.append(t)
        match = make_thread(db_session, title=title)
        art = make_article(db_session, source_id=src.id, dedup_key="r1", clean_title=title,
                           entities=ents, topics=tops, feed_published_at=_now())
        db_session.commit()
        patcher, calls = _stub(lambda a, p, s: _result("new_thread", presented=[c.thread_id for c in p]))
        with patcher:
            _cycle(factory, settings)
        [row] = _decisions(db_session, art.id)
        entry = next(c for c in row.candidates if c["thread_id"] == match.id)
        assert entry["presented"] is True and entry["rank"] > 2
        assert match.id in calls[0] and calls[0][0] == match.id
        assert row.pool_size == 5
        assert all(c["rank"] <= 2 or c["presented"] for c in row.candidates)
        assert [c["rank"] for c in row.candidates] == sorted(c["rank"] for c in row.candidates)
        _ = noisy
