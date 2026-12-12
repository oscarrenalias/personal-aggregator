"""Grouping metrics tests (spec-91a10904 AC8)."""
import itertools
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from aggregator_common.models import (
    Article,
    ArticleClusterDecision,
    Source,
    Thread,
    ThreadMembership,
    ThreadMergeDecision,
)
from aggregator_mcp.grouping_metrics import (
    read_grouping_metrics,
    read_miss_attribution,
    read_per_source,
    read_suspected_unrepaired_splits,
)

W0 = datetime(2026, 6, 10, tzinfo=UTC)
W1 = W0 + timedelta(days=1)
NOON = W0 + timedelta(hours=12)

_seq = itertools.count(1)


@pytest.fixture
def src(session):
    s = Source(name="Alpha Feed", feed_url=f"https://gm-{uuid4()}.test/feed", enabled=True)
    session.add(s)
    session.flush()
    return s


def cand(thread_id, rank, score, presented):
    return {"thread_id": thread_id, "rank": rank, "composite_score": score, "presented": presented, "signals": {}}


def decision(session, **kw):
    values = dict(decided_at=NOON, article_id=next(_seq) + 10_000_000, path="llm", created_thread=False)
    values.update(kw)
    row = ArticleClusterDecision(**values)
    session.add(row)
    session.flush()
    return row


def llm_created(session, absorb_id, candidates, **kw):
    return decision(session, result_thread_id=absorb_id, created_thread=True, label="new_thread",
                    candidates=candidates, pool_size=len(candidates), presented_count=1, **kw)


def merge(session, keep, absorb, method="llm", outcome="merged", at=NOON):
    extra = dict(candidate_score=0.5, merge_floor=0.2, prompt_variant="v", model="m") if method == "llm" else {}
    session.add(ThreadMergeDecision(pass_id=uuid4(), decided_at=at, keep_id=keep, absorb_id=absorb,
                                    method=method, outcome=outcome, **extra))
    session.flush()


# ---------------------------------------------------------------- miss attribution


def test_every_attribution_class_by_method(session):
    llm_created(session, 1001, [cand(10, 1, 0.6, True)])                      # classifier_split
    llm_created(session, 1002, [cand(11, 1, 0.6, True), cand(12, 2, 0.2, False)])  # cap_cut (keep=12)
    llm_created(session, 1003, [cand(99, 1, 0.6, True)])                      # retrieval_miss
    decision(session, path="dedup", created_thread=True, result_thread_id=1004, label="same_thread_duplicate")
    llm_created(session, 1006, [cand(20, 1, 0.6, True)])                      # classifier_split via title
    llm_created(session, 1007, [cand(21, 1, 0.6, True)])                      # outside the window
    llm_created(session, 1009, [cand(22, 1, 0.6, True)])                      # not_same_story: ignored
    merge(session, 10, 1001)
    merge(session, 12, 1002)
    merge(session, 13, 1003)
    merge(session, 14, 1004)
    merge(session, 15, 1005)                                                   # unattributed (no row)
    merge(session, 20, 1006, method="title")
    merge(session, 21, 1007, at=W1)
    merge(session, 22, 1009, outcome="not_same_story")
    result = read_miss_attribution(session, W0, W1)
    assert result["llm"] == {"classifier_split": 1, "cap_cut": 1, "retrieval_miss": 1,
                             "dedup_or_blocked": 1, "unattributed": 1}
    assert result["title"] == {"classifier_split": 1, "cap_cut": 0, "retrieval_miss": 0,
                               "dedup_or_blocked": 0, "unattributed": 0}


def test_multiple_founding_rows_uses_earliest(session):
    llm_created(session, 1008, [cand(30, 1, 0.6, True)], decided_at=NOON)
    llm_created(session, 1008, [cand(99, 1, 0.6, True)], decided_at=NOON + timedelta(hours=1))
    merge(session, 30, 1008)
    assert read_miss_attribution(session, W0, W1)["llm"]["classifier_split"] == 1


def test_attribution_empty_window_all_zero(session):
    result = read_miss_attribution(session, W0, W1)
    assert set(result) == {"llm", "title"}
    assert all(v == 0 for counts in result.values() for v in counts.values())


def test_decisions_predate_rollout_unattributed_and_partial(session, src):
    """Scenario: Decisions predate the rollout."""
    thread = Thread(representative_title="Old", first_seen=NOON, last_updated=NOON, status="active")
    art_a = Article(source_id=src.id, dedup_key=str(uuid4()), raw_payload={}, status="ready", retrieved_at=NOON)
    art_b = Article(source_id=src.id, dedup_key=str(uuid4()), raw_payload={}, status="ready", retrieved_at=NOON)
    session.add_all([thread, art_a, art_b])
    session.flush()
    for art in (art_a, art_b):
        session.add(ThreadMembership(thread_id=thread.id, article_id=art.id, suppressed=False, assigned_at=NOON))
    session.flush()
    decision(session, article_id=art_a.id, result_thread_id=thread.id)  # only one of the two logged
    merge(session, 5, 6)                                                # absorbed thread has no founding row
    report = read_grouping_metrics(session, W0, W1)
    assert report["miss_attribution"]["llm"]["unattributed"] == 1
    assert report["assigned"] == 2 and report["unlogged_assignments"] == 1
    assert report["availability"] == "partial"


# ---------------------------------------------------------------- suspected splits


def founded(session, src, title, entities, at=NOON, clean=True, path="llm", created=True, article=True,
            thread=True, source=None):
    thread_row = None
    if thread:
        thread_row = Thread(representative_title=title or "rep", first_seen=at, last_updated=at, status="active")
        session.add(thread_row)
        session.flush()
    art = None
    if article:
        art = Article(source_id=(source or src).id, dedup_key=str(uuid4()), raw_payload={}, status="ready", retrieved_at=NOON,
                      clean_title=title if clean else None, feed_title=None if clean else title, entities=entities)
        session.add(art)
        session.flush()
    thread_id = thread_row.id if thread_row else 5_000_000 + next(_seq)
    decision(session, article_id=art.id if art else 7_000_000 + next(_seq), decided_at=at, path=path,
             created_thread=created, result_thread_id=thread_id, label="new_thread")
    return thread_row


def splits(session, include_examples=True):
    return read_suspected_unrepaired_splits(session, W0, W1, include_examples)


def test_split_by_shared_entities_only(session, src):
    a = founded(session, src, "Apple unveils chip", ["Apple", "TSMC", "Intel"])
    b = founded(session, src, "Quarterly earnings drop", ["TSMC", "Apple"], at=NOON + timedelta(hours=1))
    result = splits(session)
    assert result["count"] == 1
    [ex] = result["examples"]
    assert sorted(ex["thread_ids"]) == sorted([a.id, b.id])
    assert ex["shared_entities"] == ["Apple", "TSMC"] or sorted(ex["shared_entities"]) == ["Apple", "TSMC"]
    assert ex["sources"] == ["Alpha Feed", "Alpha Feed"] and len(ex["titles"]) == 2


def test_split_by_title_jaccard_only(session, src):
    founded(session, src, "Fed raises interest rates sharply today", [])
    founded(session, src, "Fed raises interest rates sharply", [], at=NOON + timedelta(hours=2))
    assert splits(session)["count"] == 1


def test_one_shared_entity_low_jaccard_not_flagged(session, src):
    founded(session, src, "Apple unveils chip", ["Apple"])
    founded(session, src, "Quarterly earnings drop hard", ["Apple"], at=NOON + timedelta(hours=1))
    assert splits(session)["count"] == 0


def test_more_than_48h_apart_not_flagged(session, src):
    founded(session, src, "Same exact headline words", ["A", "B"], at=NOON)
    founded(session, src, "Same exact headline words", ["A", "B"], at=NOON + timedelta(hours=49))
    assert splits(session)["count"] == 0


def test_absorbed_thread_excluded(session, src):
    founded(session, src, "Same exact headline words", ["A", "B"])
    founded(session, src, "Same exact headline words", ["A", "B"], thread=False)  # thread deleted by a merge
    assert splits(session)["count"] == 0


def test_purged_founding_article_skipped(session, src):
    founded(session, src, "Same exact headline words", ["A", "B"])
    founded(session, src, "Same exact headline words", ["A", "B"], article=False)
    assert splits(session)["count"] == 0


def test_non_llm_or_non_created_decisions_ignored(session, src):
    founded(session, src, "Same exact headline words", ["A", "B"])
    founded(session, src, "Same exact headline words", ["A", "B"], path="dedup")
    founded(session, src, "Same exact headline words", ["A", "B"], created=False)
    assert splits(session)["count"] == 0


def test_examples_capped_at_ten_but_count_continues_and_flag_off(session, src):
    for i in range(6):  # 15 pairs
        founded(session, src, f"Distinct title {i}", ["X", "Y"], at=NOON + timedelta(minutes=i))
    on = splits(session, include_examples=True)
    off = splits(session, include_examples=False)
    assert on["count"] == 15 and len(on["examples"]) == 10
    assert off["count"] == 15 and off["examples"] == []


def test_entity_matching_case_insensitive_and_ignores_leading_the(session, src):
    founded(session, src, "One headline", ["The Fed", "ECB"])
    founded(session, src, "Another story", ["fed", "ecb"], at=NOON + timedelta(minutes=5))
    assert splits(session)["count"] == 1


def test_missing_clean_title_falls_back_to_feed_title(session, src):
    founded(session, src, "Fed raises interest rates sharply today", [], clean=False)
    founded(session, src, "Fed raises interest rates sharply today", [], clean=False,
            at=NOON + timedelta(minutes=5))
    assert splits(session)["count"] == 1


# ---------------------------------------------------------------- core metrics


def test_empty_window_null_rates(session):
    r = read_grouping_metrics(session, W0, W1)
    assert r["assigned"] == 0 and r["decision_rows"] == 0
    assert r["llm_error_rate"] is None
    assert r["attach_rate"] == {"dedup": None, "llm": None, "overall": None}
    assert r["pool_health"]["median_pool_size"] is None and r["pool_health"]["p90_pool_size"] is None
    assert r["per_source"] == []
    assert r["availability"] == "unavailable"
    assert r["near_misses"] == {"near_miss_score": 0.35, "count": 0}
    assert r["suspected_unrepaired_splits"] == {"count": 0, "examples": []}


def test_near_miss_uses_max_presented_score_not_first(session):
    # Low-scoring guaranteed title match first, strong presented candidate later.
    decision(session, created_thread=True, candidates=[cand(1, 3, 0.10, True), cand(2, 1, 0.50, True)],
             pool_size=3, presented_count=2)
    # Only a non-presented candidate scores high: not a near miss.
    decision(session, created_thread=True, candidates=[cand(3, 1, 0.90, False), cand(4, 2, 0.1, True)],
             pool_size=2, presented_count=1)
    # Attach decisions never count.
    decision(session, created_thread=False, candidates=[cand(5, 1, 0.95, True)], pool_size=1, presented_count=1)
    r = read_grouping_metrics(session, W0, W1, near_miss_score=0.35)
    assert r["near_misses"] == {"near_miss_score": 0.35, "count": 1}
    assert read_grouping_metrics(session, W0, W1, near_miss_score=0.5)["near_misses"]["count"] == 1
    assert read_grouping_metrics(session, W0, W1, near_miss_score=0.51)["near_misses"]["count"] == 0


def _membership(session, src, at=NOON):
    thread = Thread(representative_title="T", first_seen=at, last_updated=at, status="active")
    art = Article(source_id=src.id, dedup_key=str(uuid4()), raw_payload={}, status="ready", retrieved_at=NOON)
    session.add_all([thread, art])
    session.flush()
    session.add(ThreadMembership(thread_id=thread.id, article_id=art.id, suppressed=False, assigned_at=at))
    session.flush()
    return thread, art


def test_availability_complete_ignores_decided_at(session, src):
    thread, art = _membership(session, src)
    # Logged outside the window: still counts as logged.
    decision(session, article_id=art.id, result_thread_id=thread.id, decided_at=W1 + timedelta(days=3))
    r = read_grouping_metrics(session, W0, W1)
    assert (r["assigned"], r["unlogged_assignments"], r["availability"]) == (1, 0, "complete")
    assert r["decision_rows"] == 0


def test_availability_unavailable_when_all_unlogged(session, src):
    _membership(session, src)
    _membership(session, src)
    r = read_grouping_metrics(session, W0, W1)
    assert (r["assigned"], r["unlogged_assignments"], r["availability"]) == (2, 2, "unavailable")


def test_availability_complete_with_decisions_but_no_assignments(session):
    decision(session, path="blocked", created_thread=False)
    assert read_grouping_metrics(session, W0, W1)["availability"] == "complete"


def test_llm_error_rate_per_attempt_and_distinct_articles(session):
    for _ in range(3):
        decision(session, label="new_thread", created_thread=True)
    aid = 12_345_678
    decision(session, path="llm_error", article_id=aid, error="timeout: x")
    decision(session, path="llm_error", article_id=aid, error="timeout: x")
    r = read_grouping_metrics(session, W0, W1)
    assert r["llm_error_rate"] == pytest.approx(2 / 5)
    assert r["decision_rows_by_path"]["llm_error"] == 2
    assert r["distinct_articles_by_path"]["llm_error"] == 1


def test_chosen_rank_histogram_pool_health_and_confidence(session):
    for rank in (1, 1, 2, 3, 4, 5, 6, 9):
        decision(session, chosen_rank=rank, pool_size=rank, confidence=0.9, label="same_thread_new_fact")
    decision(session, chosen_rank=None, created_thread=True, pool_size=0, confidence=0.5, label="new_thread")
    decision(session, chosen_rank=2, confidence=0.4, label="same_thread_new_fact", pool_size=10)
    r = read_grouping_metrics(session, W0, W1)
    assert r["pool_health"]["chosen_rank_histogram"] == {"1": 2, "2": 2, "3": 1, "4": 1, "5": 1, ">5": 2}
    assert r["pool_health"]["empty_pool_decisions"] == 1
    assert r["confidence"]["low_confidence_attach"] == 1 and r["confidence"]["low_confidence_new_thread"] == 1
    assert r["label_counts"] == {"new_thread": 1, "same_thread_new_fact": 9}


def test_median_and_p90_pool_size(session):
    for size in (1, 2, 3, 4, 10):
        decision(session, pool_size=size)
    p = read_grouping_metrics(session, W0, W1)["pool_health"]
    assert p["median_pool_size"] == 3.0
    assert p["p90_pool_size"] == pytest.approx(7.6)


def test_half_open_window_boundaries(session):
    decision(session, decided_at=W0)
    decision(session, decided_at=W1)
    decision(session, decided_at=W0 - timedelta(seconds=1))
    assert read_grouping_metrics(session, W0, W1)["decision_rows_by_path"]["llm"] == 1


def test_attach_rate_split_by_path(session):
    decision(session, path="dedup", label="same_thread_duplicate", result_thread_id=1)
    decision(session, path="llm", created_thread=True)
    decision(session, path="llm", created_thread=False)
    decision(session, path="llm", created_thread=False)
    decision(session, path="blocked")
    decision(session, path="llm_error", error="x")
    r = read_grouping_metrics(session, W0, W1)
    assert r["attach_rate"]["dedup"] == 1.0
    assert r["attach_rate"]["llm"] == pytest.approx(2 / 3)
    assert r["attach_rate"]["overall"] == pytest.approx(3 / 4)


# ---------------------------------------------------------------- per source


def test_per_source_breakdown(session, src):
    other = Source(name="Beta Feed", feed_url=f"https://gm-{uuid4()}.test/feed", enabled=True)
    session.add(other)
    session.flush()
    t_single, art1 = _membership(session, src)
    t_multi, art2 = _membership(session, src)
    extra = Article(source_id=src.id, dedup_key=str(uuid4()), raw_payload={}, status="ready", retrieved_at=NOON)
    session.add(extra)
    session.flush()
    session.add(ThreadMembership(thread_id=t_multi.id, article_id=extra.id, suppressed=False, assigned_at=NOON))
    session.flush()
    # Source A: two created threads (one single-member, one multi-member), one attach.
    decision(session, source_id=src.id, created_thread=True, result_thread_id=t_single.id, article_id=art1.id)
    decision(session, source_id=src.id, created_thread=True, result_thread_id=t_multi.id, article_id=art2.id)
    decision(session, source_id=src.id, created_thread=False, result_thread_id=t_multi.id)
    # Merged/deleted thread (no membership rows) counts as created but not single-member.
    decision(session, source_id=src.id, created_thread=True, result_thread_id=8_888_888)
    # Outside the window: excluded.
    decision(session, source_id=src.id, decided_at=W1)
    # Source B: only blocked + llm_error decisions -> attach_rate None.
    decision(session, source_id=other.id, path="blocked")
    decision(session, source_id=other.id, path="llm_error", error="timeout: x")
    # Null source id.
    decision(session, source_id=None, created_thread=False)
    rows = {r["source"]: r for r in read_per_source(session, W0, W1)}
    a = rows["Alpha Feed"]
    assert a["decisions"] == 4 and a["threads_created"] == 3
    assert a["attach_rate"] == pytest.approx(1 / 4)
    assert a["single_member_created_threads"] == 1
    b = rows["Beta Feed"]
    assert b["decisions"] == 2 and b["threads_created"] == 0 and b["attach_rate"] is None
    assert rows[None]["decisions"] == 1 and rows[None]["source_id"] is None
    ordered = [r["decisions"] for r in read_per_source(session, W0, W1)]
    assert ordered == sorted(ordered, reverse=True)


# ---------------------------------------------------------------- extended window (spec-1071605c AC6)


def ecand(thread_id, delta, presented=True, rank=1):
    return {"thread_id": thread_id, "rank": rank, "composite_score": 0.3, "presented": presented,
            "signals": {"time_delta_hours": delta}}


def ext(session):
    return read_grouping_metrics(session, W0, W1)["extended_window"]


def test_extended_window_zero_attaches_null_rate(session):
    assert ext(session) == {"decisions_with_older_presented": 0, "attaches_to_older": 0,
                            "attach_to_older_rate": None}
    decision(session, created_thread=True, candidates=[ecand(1, 72)])  # only a created thread
    e = ext(session)
    assert e["decisions_with_older_presented"] == 1
    assert e["attach_to_older_rate"] is None


def test_extended_window_48h_exact_not_older_49h_is(session):
    decision(session, result_thread_id=1, candidates=[ecand(1, 48)])
    assert ext(session)["decisions_with_older_presented"] == 0
    assert ext(session)["attaches_to_older"] == 0
    decision(session, result_thread_id=2, candidates=[ecand(2, 49)])
    e = ext(session)
    assert e["decisions_with_older_presented"] == 1
    assert e["attaches_to_older"] == 1
    assert e["attach_to_older_rate"] == pytest.approx(1 / 2)


def test_extended_window_chosen_vs_unchosen_older_candidate(session):
    # Attach to a recent thread while an older one was merely in the candidates.
    decision(session, result_thread_id=1, candidates=[ecand(1, 5), ecand(2, 72, rank=2)])
    # Attach to the older thread.
    decision(session, result_thread_id=3, candidates=[ecand(4, 5), ecand(3, 100, rank=2)])
    e = ext(session)
    assert e["decisions_with_older_presented"] == 2
    assert e["attaches_to_older"] == 1
    assert e["attach_to_older_rate"] == pytest.approx(1 / 2)


def test_extended_window_excludes_created_threads_and_non_llm_paths(session):
    decision(session, created_thread=True, result_thread_id=1, candidates=[ecand(1, 72)])
    # dedup/blocked rows cannot carry candidates (DB check); llm_error rows can.
    decision(session, path="dedup", result_thread_id=2)
    decision(session, path="llm_error", candidates=[ecand(3, 72)], error="x")
    decision(session, path="blocked")
    decision(session, result_thread_id=5, candidates=[ecand(5, 10)])
    e = ext(session)
    assert e["decisions_with_older_presented"] == 1  # only the created-thread llm row
    assert e["attaches_to_older"] == 0
    assert e["attach_to_older_rate"] == 0.0


def test_extended_window_null_candidates_ignored(session):
    decision(session, result_thread_id=1)  # candidates omitted (SQL NULL)
    e = ext(session)
    assert e["decisions_with_older_presented"] == 0 and e["attach_to_older_rate"] == 0.0
