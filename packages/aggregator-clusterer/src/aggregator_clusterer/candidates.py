from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aggregator_common.models import Article, Thread, ThreadMembership
from aggregator_common.text_norm import normalize_entity
from aggregator_clusterer.config import ClustererSettings
from aggregator_common.text_norm import normalize_title_tokens

CANDIDATE_WEIGHTS: dict[str, float] = {
    "entity": 0.30,
    "topic": 0.20,
    "fts": 0.20,
    "url": 0.10,
    "title": 0.15,
    "time": 0.05,
}

# Aliases kept for backwards compatibility.
_ENTITY_W = CANDIDATE_WEIGHTS["entity"]
_TOPIC_W = CANDIDATE_WEIGHTS["topic"]
_FTS_W = CANDIDATE_WEIGHTS["fts"]
_URL_W = CANDIDATE_WEIGHTS["url"]
_TITLE_W = CANDIDATE_WEIGHTS["title"]
_TIME_W = CANDIDATE_WEIGHTS["time"]


def composite_from_signals(
    signals: dict,
    time_proximity: float,
    weights: Mapping[str, float] = CANDIDATE_WEIGHTS,
) -> float:
    """Weighted composite of candidate-retrieval signals.

    ``signals`` uses the CandidateMatch.signals keys; ``time_proximity`` is the
    normalised 0..1 recency value (not stored in signals).
    """
    return (
        weights["entity"] * signals["entity_overlap"]
        + weights["topic"] * signals["topic_overlap"]
        + weights["fts"] * min(signals["fts_score"], 1.0)
        + weights["url"] * (1.0 if signals["url_match"] else 0.0)
        + weights["title"] * signals["title_jaccard"]
        + weights["time"] * time_proximity
    )


@dataclass
class CandidateMatch:
    thread_id: int
    composite_score: float
    signals: dict  # keys: entity_overlap, topic_overlap, fts_score, url_match, title_jaccard, time_delta_hours


def _to_set(value: Any) -> frozenset:
    if value is None:
        return frozenset()
    if isinstance(value, list):
        return frozenset(str(v) for v in value if v is not None)
    if isinstance(value, dict):
        return frozenset(str(k) for k in value)
    return frozenset()


def _entity_set(value: Any) -> frozenset:
    """Like _to_set but normalises each entity string and drops empty results."""
    raw = _to_set(value)
    result = set()
    for s in raw:
        normalized = normalize_entity(s)
        if normalized:
            result.add(normalized)
    return frozenset(result)


def _jaccard(a: frozenset, b: frozenset) -> float:
    union = len(a | b)
    return len(a & b) / union if union > 0 else 0.0


def _raw_url(article: Article) -> Optional[str]:
    if isinstance(article.raw_payload, dict):
        return article.raw_payload.get("link") or article.raw_payload.get("url")
    return None


def get_candidates(
    session: Session,
    article: Article,
    settings: ClustererSettings,
) -> list[CandidateMatch]:
    return get_candidate_pool(session, article, settings)[1]


def select_candidates(
    pool: list[CandidateMatch],
    title_threshold: float,
    cap: int,
) -> list[CandidateMatch]:
    """Select the candidates handed to the classifier from a scored pool.

    ``pool`` must be sorted by composite_score descending. Guaranteed title
    matches (title_jaccard >= ``title_threshold``) come first and are never cut
    by the cap; the rest fill up to ``cap`` in composite order.
    """
    guaranteed = [c for c in pool if c.signals["title_jaccard"] >= title_threshold]
    others = [c for c in pool if c.signals["title_jaccard"] < title_threshold]
    remaining = max(0, cap - len(guaranteed))
    return guaranteed + others[:remaining]


def gate_extended_candidates(
    pool: list[CandidateMatch],
    fast_hours: float,
    min_score: float,
    title_threshold: float,
) -> list[CandidateMatch]:
    """Score-gate a candidate pool drawn from the extended time window (spec-1071605c).

    A candidate is kept when any of these holds (all boundaries inclusive):
    ``time_delta_hours <= fast_hours``, ``composite_score >= min_score`` or
    ``title_jaccard >= title_threshold``. Everything else is dropped. Pure:
    input order is preserved and no DB/settings access happens.
    """
    return [
        c
        for c in pool
        if c.signals["time_delta_hours"] <= fast_hours
        or c.composite_score >= min_score
        or c.signals["title_jaccard"] >= title_threshold
    ]


def get_candidate_pool(
    session: Session,
    article: Article,
    settings: ClustererSettings,
) -> tuple[list[CandidateMatch], list[CandidateMatch]]:
    """Return ``(pool, selected)`` from a single retrieval.

    ``pool`` is the gated list of scored candidates sorted by composite_score
    descending (before guaranteed-title reordering and the max-candidates cap);
    on the fast path with an extended window, threads idle longer than the fast
    window are dropped unless they pass ``gate_extended_candidates``;
    ``selected`` is the capped list handed to the classifier.
    """
    now = datetime.now(tz=timezone.utc)

    # Choose time window based on article age
    article_ts = article.feed_published_at or article.retrieved_at
    if article_ts is not None and article_ts.tzinfo is None:
        article_ts = article_ts.replace(tzinfo=timezone.utc)

    fast_hours = settings.clusterer_candidate_window_hours_fast
    extended_hours = settings.clusterer_candidate_window_hours_extended
    use_extended = extended_hours > fast_hours
    fast_cutoff = now - timedelta(hours=fast_hours)
    if article_ts is None or article_ts >= fast_cutoff:
        if use_extended:
            thread_cutoff = now - timedelta(hours=extended_hours)
            window_hours = float(extended_hours)
        else:
            thread_cutoff = fast_cutoff
            window_hours = float(fast_hours)
    else:
        thread_cutoff = now - timedelta(days=settings.clusterer_candidate_window_days_slow)
        window_hours = float(settings.clusterer_candidate_window_days_slow * 24)

    threads: list[Thread] = list(
        session.execute(
            select(Thread).where(Thread.last_updated >= thread_cutoff)
        ).scalars().all()
    )

    if not threads:
        return [], []

    thread_ids = [t.id for t in threads]

    # Bulk-load all memberships + member articles for candidate threads in one round trip
    membership_rows = session.execute(
        select(ThreadMembership, Article)
        .join(Article, ThreadMembership.article_id == Article.id)
        .where(ThreadMembership.thread_id.in_(thread_ids))
        .order_by(ThreadMembership.thread_id, ThreadMembership.assigned_at.desc())
    ).all()

    members_by_thread: dict[int, list[tuple[ThreadMembership, Article]]] = defaultdict(list)
    for tm, art in membership_rows:
        members_by_thread[tm.thread_id].append((tm, art))

    # Bulk FTS scores via Postgres ts_rank + plainto_tsquery
    query_text = article.clean_title or article.feed_title or ""
    if query_text:
        fts_doc = func.to_tsvector(
            "english",
            func.concat_ws(" ", Thread.representative_title, Thread.rolling_summary),
        )
        fts_query = func.plainto_tsquery("english", query_text)
        fts_rows = session.execute(
            select(Thread.id, func.ts_rank(fts_doc, fts_query).label("score"))
            .where(Thread.id.in_(thread_ids))
        ).all()
        fts_scores: dict[int, float] = {row.id: float(row.score) for row in fts_rows}
    else:
        fts_scores = {tid: 0.0 for tid in thread_ids}

    article_entities = _entity_set(article.entities)
    article_topics = _to_set(article.topics)
    article_url = _raw_url(article)
    article_title_tokens = normalize_title_tokens(article.clean_title or article.feed_title or "")

    candidates: list[CandidateMatch] = []

    for thread in threads:
        last_updated = thread.last_updated
        if last_updated.tzinfo is None:
            last_updated = last_updated.replace(tzinfo=timezone.utc)
        time_delta_hours = (now - last_updated).total_seconds() / 3600.0

        thread_members = members_by_thread.get(thread.id, [])

        # Entity and topic overlap against the union of all thread members' entities/topics
        thread_entities: frozenset = frozenset()
        thread_topics: frozenset = frozenset()
        for _, member_art in thread_members:
            thread_entities = thread_entities | _entity_set(member_art.entities)
            thread_topics = thread_topics | _to_set(member_art.topics)

        entity_overlap = _jaccard(article_entities, thread_entities)
        topic_overlap = _jaccard(article_topics, thread_topics)
        fts_score = fts_scores.get(thread.id, 0.0)

        url_match = False
        if article_url:
            member_urls = {_raw_url(art) for _, art in thread_members}
            url_match = article_url in member_urls

        # Title Jaccard against the thread's representative title
        thread_title_tokens = normalize_title_tokens(thread.representative_title or "")
        title_jaccard = _jaccard(article_title_tokens, thread_title_tokens)

        # Normalise time proximity: 1.0 at t=0, 0.0 at the window boundary
        time_proximity = max(0.0, 1.0 - time_delta_hours / window_hours)

        signals = {
            "entity_overlap": entity_overlap,
            "topic_overlap": topic_overlap,
            "fts_score": fts_score,
            "url_match": url_match,
            "title_jaccard": title_jaccard,
            "time_delta_hours": time_delta_hours,
        }
        composite_score = composite_from_signals(signals, time_proximity)

        candidates.append(
            CandidateMatch(
                thread_id=thread.id,
                composite_score=composite_score,
                signals=signals,
            )
        )

    candidates.sort(key=lambda c: c.composite_score, reverse=True)

    # Fast path with an extended window: threads idle longer than the fast window
    # must pass the score gate (spec-1071605c). Slow path and extended == fast
    # are unchanged.
    if use_extended and (article_ts is None or article_ts >= fast_cutoff):
        candidates = gate_extended_candidates(
            candidates,
            float(fast_hours),
            settings.clusterer_extended_candidate_min_score,
            settings.clusterer_title_jaccard_threshold,
        )

    # Guaranteed inclusion: threads whose representative_title is a near-duplicate
    # of the article title must reach the classifier even if they score low on
    # entity/topic/fts overlap and would otherwise be cut by the cap.
    selected = select_candidates(
        candidates,
        settings.clusterer_title_jaccard_threshold,
        settings.clusterer_max_candidate_threads,
    )
    return list(candidates), selected
