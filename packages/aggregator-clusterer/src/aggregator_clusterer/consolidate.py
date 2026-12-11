"""Thread consolidation: merge near-duplicates and surface threads.

Two sequential sub-passes are run by ``run_consolidation_pass`` each cycle:

1. **Merge pass** — finds active thread pairs whose composite entity/topic/FTS
   similarity meets ``CLUSTERER_MERGE_SIMILARITY_FLOOR``, confirms duplicates via
   an LLM call, and absorbs the lower-ranked thread into the higher-ranked one.

2. **Surfacing pass** — recomputes ``surfaced`` and ``top_grade`` for every active
   thread.  A thread is surfaced when its top member grade, distinct source count,
   or member count clears the configured thresholds.  See ``scoring.compute_surfaced``
   for the exact OR-conditions.

Hard deletion of expired threads is handled by the dedicated janitor service.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Callable
from uuid import uuid4

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from aggregator_common.management import merge_threads
from aggregator_common.models import Article, Thread, ThreadMembership, ThreadMergeDecision, ThreadMergeVerdict
from aggregator_common.text_norm import normalize_entity
from aggregator_clusterer.config import ClustererSettings
from aggregator_common.text_norm import normalize_title_tokens
from aggregator_clusterer.scoring import compute_surfaced

logger = logging.getLogger(__name__)


@dataclass
class ConsolidationResult:
    merges: int
    curated: int
    pruned: int
    facts_consolidated: int = 0
    aged: int = 0


class MergeCheckResult(StrEnum):
    SAME_STORY = "same_story"
    NOT_SAME_STORY = "not_same_story"
    MALFORMED_RESPONSE = "malformed_response"
    TRANSPORT_ERROR = "transport_error"


MergeCheck = Callable[[Thread, Thread], MergeCheckResult | bool]


_ENTITY_W = 0.40
_TOPIC_W = 0.30
_FTS_W = 0.30


def _to_set(value: object) -> frozenset:
    if value is None:
        return frozenset()
    if isinstance(value, list):
        return frozenset(str(v) for v in value if v is not None)
    if isinstance(value, dict):
        return frozenset(str(k) for k in value)
    return frozenset()


def _to_entity_set(value: object) -> frozenset:
    """Build an entity frozenset with normalize_entity applied; empty strings dropped."""
    if value is None:
        return frozenset()
    if isinstance(value, list):
        result: set[str] = set()
        for v in value:
            if v is not None:
                normed = normalize_entity(str(v))
                if normed:
                    result.add(normed)
        return frozenset(result)
    return frozenset()


def _jaccard(a: frozenset, b: frozenset) -> float:
    union = len(a | b)
    return len(a & b) / union if union > 0 else 0.0


def find_merge_candidates(
    session: Session,
    settings: ClustererSettings,
    *,
    changed_since: datetime | None = None,
    full_sweep: bool = False,
) -> list[tuple[int, int]]:
    """Return (keep_id, absorb_id) pairs whose similarity meets the merge floor.

    keep_id is always the lower integer id.
    """
    return [
        (keep_id, absorb_id)
        for keep_id, absorb_id, _ in find_scored_merge_candidates(
            session, settings, changed_since=changed_since, full_sweep=full_sweep,
        )
    ]


def find_scored_merge_candidates(
    session: Session,
    settings: ClustererSettings,
    *,
    changed_since: datetime | None = None,
    full_sweep: bool = False,
) -> list[tuple[int, int, float]]:
    """Return pairs with the exact composite used to admit and rank them.

    When changed_since is provided and settings.clusterer_incremental_merge is
    True (incremental mode), stale×stale pairs (both threads last_updated <
    changed_since) are excluded from BOTH the SQL FTS self-join and the Python
    scoring loop, so the expensive ts_rank computation is bounded to pairs
    involving at least one recently-changed thread.

    For full passes (changed_since=None or incremental_merge=False), the working
    set is capped to threads updated within clusterer_merge_candidate_window_days
    so the self-join stays O(window^2) rather than O(all_active^2) as the thread
    table grows. full_sweep=True bypasses this window (used for explicit operator
    recluster where all pairs should be re-evaluated).
    """
    incremental = changed_since is not None and settings.clusterer_incremental_merge

    # Determine recency window cutoff for non-incremental full passes.
    # Incremental mode already scopes work to changed threads via the SQL filter;
    # full_sweep bypasses the window for explicit operator recluster.
    window_cutoff: datetime | None = None
    if not incremental and not full_sweep:
        window_cutoff = datetime.now(timezone.utc) - timedelta(
            days=settings.clusterer_merge_candidate_window_days
        )

    # Load threads for entity/topic scoring.
    # Incremental: load ALL active threads — a stale thread can still be paired
    # with a recently-changed one, so we need entity/topic data for all of them.
    # Full pass: restrict to the recency window so the Python loop is also bounded.
    if window_cutoff is not None:
        threads_q = select(Thread).where(
            Thread.status == "active",
            Thread.last_updated >= window_cutoff,
        )
    else:
        threads_q = select(Thread).where(Thread.status == "active")

    threads: list[Thread] = list(session.execute(threads_q).scalars().all())

    if len(threads) < 2:
        return []

    thread_ids = [t.id for t in threads]

    # Get entity/topic data from each thread's most-recent member articles.
    # Entities: union of the 3 most-recent members (normalize_entity applied, empties dropped).
    # Topics: only the single most-recent member article (rn == 1).
    # ROW_NUMBER with (assigned_at DESC, article_id DESC) avoids tie-row duplication.
    rn_col = func.row_number().over(
        partition_by=ThreadMembership.thread_id,
        order_by=[ThreadMembership.assigned_at.desc(), Article.id.desc()],
    ).label("rn")

    ranked_sub = (
        select(
            ThreadMembership.thread_id,
            Article.entities,
            Article.topics,
            rn_col,
        )
        .join(Article, ThreadMembership.article_id == Article.id)
        .where(ThreadMembership.thread_id.in_(thread_ids))
        .subquery()
    )

    member_rows = session.execute(
        select(
            ranked_sub.c.thread_id,
            ranked_sub.c.entities,
            ranked_sub.c.topics,
            ranked_sub.c.rn,
        ).where(ranked_sub.c.rn <= 3)
    ).all()

    thread_entities: dict[int, frozenset] = {}
    thread_topics: dict[int, frozenset] = {}
    for row in member_rows:
        # Entities: union across up to 3 most-recent members
        entity_set = _to_entity_set(row.entities)
        if row.thread_id in thread_entities:
            thread_entities[row.thread_id] |= entity_set
        else:
            thread_entities[row.thread_id] = entity_set
        # Topics: latest article only (rn == 1)
        if row.rn == 1:
            thread_topics[row.thread_id] = _to_set(row.topics)

    # Batch FTS similarity via a Postgres self-join, pushing the
    # incremental/recency bound into the WHERE clause so ts_rank is not
    # computed for C(all_active, 2) pairs on every cycle.
    ta = Thread.__table__.alias("ta")
    tb = Thread.__table__.alias("tb")

    fts_where = [
        ta.c.id < tb.c.id,
        ta.c.status == "active",
        tb.c.status == "active",
    ]
    if incremental:
        # Only score pairs where at least one side changed since last consolidation.
        # This collapses work from C(all,2) to ~(changed × active).
        fts_where.append(
            or_(ta.c.last_updated >= changed_since, tb.c.last_updated >= changed_since)
        )
    elif window_cutoff is not None:
        # Full pass: both sides must be within the recency window.
        fts_where.extend([
            ta.c.last_updated >= window_cutoff,
            tb.c.last_updated >= window_cutoff,
        ])

    fts_rows = session.execute(
        select(
            ta.c.id.label("tid_a"),
            tb.c.id.label("tid_b"),
            func.ts_rank(
                func.to_tsvector(
                    "english",
                    func.concat_ws(" ", ta.c.representative_title, ta.c.rolling_summary),
                ),
                func.plainto_tsquery(
                    "english",
                    func.concat_ws(" ", tb.c.representative_title, tb.c.rolling_summary),
                ),
            ).label("fts_score"),
        )
        .where(*fts_where)
    ).all()

    fts_scores: dict[tuple[int, int], float] = {
        (row.tid_a, row.tid_b): float(row.fts_score) for row in fts_rows
    }

    # Compute a composite similarity score for each relevant pair.
    floor = settings.clusterer_merge_similarity_floor
    scored: list[tuple[int, int, float]] = []

    for i, ta_t in enumerate(threads):
        for tb_t in threads[i + 1:]:
            # Skip stale×stale pairs when incremental mode is active.
            if incremental and (
                ta_t.last_updated < changed_since  # type: ignore[operator]
                and tb_t.last_updated < changed_since  # type: ignore[operator]
            ):
                continue

            lo, hi = (ta_t.id, tb_t.id) if ta_t.id < tb_t.id else (tb_t.id, ta_t.id)

            entity_overlap = _jaccard(
                thread_entities.get(ta_t.id, frozenset()),
                thread_entities.get(tb_t.id, frozenset()),
            )
            topic_overlap = _jaccard(
                thread_topics.get(ta_t.id, frozenset()),
                thread_topics.get(tb_t.id, frozenset()),
            )
            fts = min(fts_scores.get((lo, hi), 0.0), 1.0)

            composite = (
                _ENTITY_W * entity_overlap
                + _TOPIC_W * topic_overlap
                + _FTS_W * fts
            )

            if composite >= floor:
                scored.append((lo, hi, composite))

    scored.sort(key=lambda candidate: candidate[2], reverse=True)
    return scored


def _upsert_merge_verdict(session: Session, keep: Thread, absorb: Thread) -> None:
    """Upsert a negative merge verdict row for the (keep, absorb) pair.

    keep.id must be < absorb.id (normalized key convention).
    """
    verdict = ThreadMergeVerdict(
        keep_id=keep.id,
        absorb_id=absorb.id,
        keep_last_updated=keep.last_updated,
        absorb_last_updated=absorb.last_updated,
        decided_at=datetime.now(timezone.utc),
    )
    session.merge(verdict)


def _lock_pair_for_merge(session: Session, keep_id: int, absorb_id: int) -> bool:
    """Lock both threads in ID order right before merging; False if either is gone.

    Candidate threads are read without row locks so that LLM calls and cache
    lookups never block concurrent writers (e.g. web ``last_viewed_at`` stamps).
    The lock is taken only immediately before ``merge_threads`` so a thread
    deleted concurrently (e.g. by the janitor) is detected and the merge — and
    its ``merged`` decision row — is skipped rather than recorded as a no-op.
    """
    session.flush()
    for thread_id in sorted((keep_id, absorb_id)):
        if session.get(Thread, thread_id, populate_existing=True, with_for_update=True) is None:
            return False
    return True


def run_merge_pass(
    session: Session,
    settings: ClustererSettings,
    llm_classify_fn: MergeCheck,
    *,
    changed_since: datetime | None = None,
    bypass_verdict_cache: bool = False,
) -> int:
    """Merge near-duplicate thread pairs.

    Two sequential sub-passes:

    1. **Title pre-pass** — auto-merges thread pairs whose representative_title
       token-Jaccard >= clusterer_title_jaccard_threshold.  No LLM call; not
       subject to clusterer_max_merge_checks.  High-precision: only triggered
       when the threshold is cleared.

    2. **LLM-verdict pass** — iterates scored candidates up
       to clusterer_max_merge_checks LLM calls.

    Returns the total number of merges performed.  llm_classify_fn is injectable
    so tests can stub the LLM call.

    changed_since is forwarded to candidate selection for incremental scoping.
    bypass_verdict_cache disables cache reads for this pass (used on explicit
    recluster so operators always get a fresh full evaluation).
    """
    pass_id = uuid4()
    absorbed: set[int] = set()
    threshold = settings.clusterer_title_jaccard_threshold
    incremental = changed_since is not None and settings.clusterer_incremental_merge
    full_sweep = bypass_verdict_cache  # explicit recluster bypasses recency window

    # Determine recency window for full passes (mirrors scored candidate selection).
    window_cutoff: datetime | None = None
    if not incremental and not full_sweep:
        window_cutoff = datetime.now(timezone.utc) - timedelta(
            days=settings.clusterer_merge_candidate_window_days
        )

    # --- Title pre-pass: merge near-identical-title threads without an LLM call ---
    # Load the same bounded thread set used by find_merge_candidates.
    if window_cutoff is not None:
        title_threads_q = select(Thread).where(
            Thread.status == "active",
            Thread.last_updated >= window_cutoff,
        )
    else:
        title_threads_q = select(Thread).where(Thread.status == "active")

    active_threads: list[Thread] = list(
        session.execute(title_threads_q).scalars().all()
    )

    # Pre-compute title tokens once per thread outside the inner loop.
    title_tokens: dict[int, frozenset] = {}
    for t in active_threads:
        tok = normalize_title_tokens(t.representative_title or "")
        if tok:
            title_tokens[t.id] = tok

    title_merges = 0
    for i, t1 in enumerate(active_threads):
        for t2 in active_threads[i + 1:]:
            if t1.id in absorbed or t2.id in absorbed:
                continue
            # Skip stale×stale pairs in incremental mode.
            if incremental and (
                t1.last_updated < changed_since  # type: ignore[operator]
                and t2.last_updated < changed_since  # type: ignore[operator]
            ):
                continue
            t1_tokens = title_tokens.get(t1.id)
            t2_tokens = title_tokens.get(t2.id)
            if not t1_tokens or not t2_tokens:
                continue
            title_jac = _jaccard(t1_tokens, t2_tokens)
            if title_jac >= threshold:
                lo, hi = (t1.id, t2.id) if t1.id < t2.id else (t2.id, t1.id)
                # Lock only at merge time so a concurrent deletion cannot turn a
                # recorded merge into a no-op.
                if not _lock_pair_for_merge(session, lo, hi):
                    continue
                merge_threads(session, lo, hi)
                session.add(ThreadMergeDecision(
                    pass_id=pass_id,
                    keep_id=lo,
                    absorb_id=hi,
                    method="title",
                    outcome="merged",
                    decided_at=datetime.now(timezone.utc),
                ))
                absorbed.add(hi)
                title_merges += 1
                logger.info(
                    "title pre-pass: auto-merged thread %d into %d (jaccard=%.2f)",
                    hi, lo, title_jac,
                )
    if title_merges:
        session.flush()  # ensure absorbed rows are gone before find_merge_candidates re-queries
        logger.info("title pre-pass complete: %d auto-merge(s)", title_merges)

    # --- LLM-verdict pass ---
    merge_floor = settings.clusterer_merge_similarity_floor
    candidates = find_scored_merge_candidates(
        session, settings,
        changed_since=changed_since,
        full_sweep=full_sweep,
    )

    max_checks = settings.clusterer_max_merge_checks
    use_cache = settings.clusterer_merge_verdict_cache and not bypass_verdict_cache
    llm_calls = 0
    llm_merges = 0
    cache_skips = 0

    for keep_id, absorb_id, candidate_score in candidates:
        if llm_calls >= max_checks:
            break

        # Skip if either thread was already absorbed in this pass.
        if keep_id in absorbed or absorb_id in absorbed:
            continue

        # Plain read — no row lock is held across the cache lookup or LLM call.
        keep = session.get(Thread, keep_id, populate_existing=True)
        absorb = session.get(Thread, absorb_id, populate_existing=True)
        if keep is None or absorb is None:
            continue

        # Cache lookup — skip the LLM call when a prior negative verdict exists
        # and neither thread has been updated since it was decided.
        if use_cache:
            verdict = session.get(ThreadMergeVerdict, (keep_id, absorb_id))
            if verdict is not None and (
                keep.last_updated <= verdict.keep_last_updated
                and absorb.last_updated <= verdict.absorb_last_updated
            ):
                session.add(ThreadMergeDecision(
                    pass_id=pass_id,
                    keep_id=keep_id,
                    absorb_id=absorb_id,
                    method="cache",
                    outcome="skipped",
                    decided_at=datetime.now(timezone.utc),
                ))
                cache_skips += 1
                continue

        llm_calls += 1
        event = ThreadMergeDecision(
            pass_id=pass_id,
            keep_id=keep_id,
            absorb_id=absorb_id,
            method="llm",
            candidate_score=candidate_score,
            merge_floor=merge_floor,
            prompt_variant=settings.clusterer_merge_prompt_variant,
            model=settings.clusterer_merge_llm_model,
        )

        try:
            result = llm_classify_fn(keep, absorb)
        except Exception:
            logger.exception(
                "llm_classify_fn raised for threads %s/%s; skipping pair",
                keep_id,
                absorb_id,
            )
            event.outcome = MergeCheckResult.TRANSPORT_ERROR.value
        else:
            if isinstance(result, bool):
                result = MergeCheckResult.SAME_STORY if result else MergeCheckResult.NOT_SAME_STORY
            if result is MergeCheckResult.SAME_STORY:
                if not _lock_pair_for_merge(session, keep_id, absorb_id):
                    logger.info(
                        "skipping merge of %s into %s: a thread was deleted concurrently",
                        absorb_id,
                        keep_id,
                    )
                    continue
                merge_threads(session, keep_id, absorb_id)
                event.outcome = "merged"
                absorbed.add(absorb_id)
                llm_merges += 1
                logger.info("merged thread %s into %s", absorb_id, keep_id)
            else:
                event.outcome = result.value
                # Only a valid NOT_SAME_STORY verdict is cached. TRANSPORT_ERROR and
                # MALFORMED_RESPONSE are recorded on the decision row but not cached,
                # so the pair is re-checked on the next consolidation pass.
                if use_cache and result is MergeCheckResult.NOT_SAME_STORY:
                    _upsert_merge_verdict(session, keep, absorb)
        event.decided_at = datetime.now(timezone.utc)
        session.add(event)

    total_merges = title_merges + llm_merges
    logger.info(
        "merge pass complete: merges=%d (title=%d llm=%d) llm_calls=%d cache_skips=%d",
        total_merges,
        title_merges,
        llm_merges,
        llm_calls,
        cache_skips,
    )
    return total_merges


def run_surfacing_pass(session: Session, settings: ClustererSettings) -> int:
    """Compute and persist surfaced/top_grade for all active threads.

    For each thread, derives top_grade from the max importance_score of its
    member articles, then calls compute_surfaced with the config thresholds.
    """
    threads: list[Thread] = list(
        session.execute(
            select(Thread).where(Thread.status == "active")
        ).scalars().all()
    )

    if not threads:
        return 0

    thread_ids = [t.id for t in threads]

    # Fetch max importance_score and member count per thread in one query.
    rows = session.execute(
        select(
            ThreadMembership.thread_id,
            func.max(Article.importance_score).label("max_score"),
            func.count(Article.id).label("member_count"),
        )
        .join(Article, ThreadMembership.article_id == Article.id)
        .where(ThreadMembership.thread_id.in_(thread_ids))
        .group_by(ThreadMembership.thread_id)
    ).all()

    stats: dict[int, tuple[int | None, int]] = {
        row.thread_id: (
            int(row.max_score) if row.max_score is not None else None,
            row.member_count,
        )
        for row in rows
    }

    updated = 0
    for thread in threads:
        top_grade, member_count = stats.get(thread.id, (None, 0))
        distinct_sources = len(set(thread.source_list or []))

        surfaced, top_grade_out = compute_surfaced(
            top_grade,
            distinct_sources,
            member_count,
            min_grade=settings.clusterer_surface_min_grade,
            min_sources=settings.clusterer_surface_min_sources,
            min_members=settings.clusterer_surface_min_members,
        )
        thread.surfaced = surfaced
        thread.top_grade = top_grade_out
        updated += 1

    logger.info("surfacing pass complete: %d threads updated", updated)
    return updated


def run_facts_consolidation_pass(
    session: Session,
    settings: ClustererSettings,
    llm_summarize_fn: Callable[[int, list[str]], list[str] | None],
) -> int:
    """Condense known_facts for active threads that exceed the cap.

    Keeps the most-recent clusterer_known_facts_keep_recent facts verbatim and
    replaces the older head with an LLM-condensed set. Bounded per cycle by
    clusterer_max_facts_consolidations so per-cycle LLM cost stays controlled.

    Hysteresis: the LLM targets clusterer_facts_condensed_target_ratio * max_facts
    total bullets, landing the thread well below the cap so a few new facts do not
    immediately re-trigger condensation. A hard truncate after the LLM call
    guarantees the result is strictly below the cap regardless of LLM output.

    Change-guard: threads whose len(known_facts) has not grown beyond
    known_facts_condensed_len since the last condense (or condense attempt) are
    skipped, preventing perpetual re-condensation of the same unchanged list.
    """
    max_facts = settings.clusterer_max_known_facts
    keep_recent = settings.clusterer_known_facts_keep_recent
    max_consolidations = settings.clusterer_max_facts_consolidations
    # Hard limit: final list must be strictly below the cap
    hard_limit = max(keep_recent + 1, max_facts - 1)

    threads: list[Thread] = list(
        session.execute(
            select(Thread).where(Thread.status == "active")
        ).scalars().all()
    )

    over_cap = [
        t for t in threads
        if len(t.known_facts or []) > max_facts
        and (
            t.known_facts_condensed_len is None
            or len(t.known_facts or []) > t.known_facts_condensed_len
        )
    ]

    consolidated = 0
    for thread in over_cap[:max_consolidations]:
        facts = list(thread.known_facts or [])
        # oldest-first order: recent = tail, older = everything before the tail
        recent = facts[-keep_recent:] if len(facts) >= keep_recent else facts
        older = facts[:-keep_recent] if len(facts) > keep_recent else []

        if not older:
            continue

        try:
            condensed = llm_summarize_fn(thread.id, older)
        except Exception:
            logger.exception(
                "LLM facts condensation failed for thread %d; skipping", thread.id
            )
            continue

        if condensed is None:
            # LLM failed (fail-open): facts unchanged; record attempt so the
            # change-guard prevents perpetual retry on the same unchanged list.
            thread.known_facts_condensed_len = len(facts)
            logger.debug(
                "thread %d: LLM condensation failed; recorded condensed_len=%d to prevent retry loop",
                thread.id,
                len(facts),
            )
            continue

        combined = condensed + recent
        # Hard-truncate: ensure result is strictly below cap regardless of LLM output
        if len(combined) > hard_limit:
            combined = combined[-hard_limit:]

        thread.known_facts = combined
        thread.known_facts_condensed_len = len(combined)
        consolidated += 1
        logger.debug(
            "thread %d: known_facts %d→%d (older %d→%d condensed, recent %d kept verbatim)",
            thread.id,
            len(facts),
            len(combined),
            len(older),
            len(condensed),
            len(recent),
        )

    logger.info("facts consolidation pass: %d thread(s) condensed", consolidated)
    return consolidated


def run_aging_pass(session: Session, settings: ClustererSettings) -> int:
    """Transition idle threads: active→dormant then dormant→archived.

    Two bulk SQL UPDATEs — no per-row Python loops. Safe to run every cycle;
    a no-op when nothing qualifies. Archive cutoff is (dormant_age_days +
    archive_age_days) since last_updated: a thread must have been idle for the
    full combined window before it is archived.

    active→dormant runs first so threads that cross both thresholds in the same
    cycle flow directly to archived without needing an extra cycle.
    """
    now = datetime.now(timezone.utc)
    dormant_cutoff = now - timedelta(days=settings.clusterer_dormant_age_days)
    archive_cutoff = now - timedelta(
        days=settings.clusterer_dormant_age_days + settings.clusterer_archive_age_days
    )

    dormant_count: int = session.execute(
        text("UPDATE threads SET status='dormant' WHERE status='active' AND last_updated < :cutoff"),
        {"cutoff": dormant_cutoff},
    ).rowcount  # type: ignore[union-attr]

    archived_count: int = session.execute(
        text("UPDATE threads SET status='archived' WHERE status='dormant' AND last_updated < :cutoff"),
        {"cutoff": archive_cutoff},
    ).rowcount  # type: ignore[union-attr]

    total = dormant_count + archived_count
    if total > 0:
        logger.info(
            "aging pass: %d thread(s) transitioned (active→dormant=%d, dormant→archived=%d)",
            total, dormant_count, archived_count,
        )
    else:
        logger.debug("aging pass: no threads transitioned (all within age windows)")
    return total


def run_consolidation_pass(
    session: Session,
    settings: ClustererSettings,
    llm_merge_fn: MergeCheck,
    llm_summarize_facts_fn: Callable[[int, list[str]], list[str] | None] | None = None,
    *,
    changed_since: datetime | None = None,
    bypass_verdict_cache: bool = False,
) -> ConsolidationResult:
    """Run merge, surfacing, and (optionally) facts-consolidation sub-passes.

    Calls run_merge_pass, run_surfacing_pass, and (when llm_summarize_facts_fn
    is provided) run_facts_consolidation_pass sequentially. Hard deletion of
    expired threads is handled by the dedicated janitor service, not here.
    The session is not committed here — callers are responsible for commit/rollback.

    changed_since scopes the merge pass to thread pairs updated since that time
    (incremental mode). bypass_verdict_cache forces fresh LLM evaluation for all
    candidates regardless of cached verdicts.
    """
    merges = run_merge_pass(
        session,
        settings,
        llm_merge_fn,
        changed_since=changed_since,
        bypass_verdict_cache=bypass_verdict_cache,
    )
    curated = run_surfacing_pass(session, settings)
    facts_consolidated = 0
    if llm_summarize_facts_fn is not None:
        facts_consolidated = run_facts_consolidation_pass(session, settings, llm_summarize_facts_fn)
    logger.info(
        "consolidation pass complete: merges=%d surfaced=%d facts_consolidated=%d",
        merges, curated, facts_consolidated,
    )
    return ConsolidationResult(merges=merges, curated=curated, pruned=0, facts_consolidated=facts_consolidated)
