import json
import logging
import os
import signal
import socket
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

import litellm
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from aggregator_common import experiment
from aggregator_common.db import SessionFactory as _DefaultSessionFactory
from aggregator_common.experiment import CallOutcome
from aggregator_common.llm_params import apply_reasoning_params
from aggregator_common.models import Article, ArticleClusterDecision, ClustererObservationCoverage, Thread, ThreadMembership
from aggregator_common.queries import list_unassigned_ready_articles
from aggregator_clusterer.candidates import CandidateMatch, get_candidate_pool
from aggregator_clusterer.classification import classify_article, is_section_title_blocked
from aggregator_clusterer.config import ClustererSettings
from aggregator_clusterer.consolidate import MergeCheckResult, run_aging_pass, run_consolidation_pass
from aggregator_clusterer.dedup import check_duplicate
from aggregator_clusterer.scoring import compute_surfaced
from aggregator_clusterer.upsert import process_classification

logger = logging.getLogger(__name__)

# Stable advisory lock key for the clusterer daemon ('CRLS' hex → 1129855059)
_ADVISORY_LOCK_KEY = 1129855059
_COVERAGE_GAP_POLL_INTERVALS = 3

# Merge system prompt: shared prefix + per-variant suffix
_MERGE_SYSTEM_PROMPT_V1 = (
    "You are a news editor deciding whether two thread summaries cover the "
    "same story. Reply with a JSON object only — no markdown: "
    '{"same_story": true|false, "reason": "..."}. '
    "Be conservative: only answer true when both threads are unambiguously "
    "about the same event or ongoing story."
)

_MERGE_SYSTEM_PROMPT_V2 = (
    "You are a news editor deciding whether two thread summaries cover the "
    "same story. Reply with a JSON object only — no markdown: "
    '{"same_story": true|false, "reason": "..."}. '
    "Answer true when both threads follow the same ongoing story, even if each focuses on a "
    "different development or angle of it — e.g. qualifying and the race of the same grand "
    "prix, polls and the result of the same election, the features and the security fixes of "
    "the same software release. Answer false when they only share a domain, a company or a "
    "person but cover separate stories — e.g. two different elections, two different products "
    "from one company, a game's reviews and an unrelated patch, or a reaction piece about a "
    "different event. If unsure, answer false."
)

_MERGE_SYSTEM_PROMPT_V4B = (
    "You are a news editor deciding whether two news threads should be combined into one. "
    "Reply with a JSON object only — no markdown: "
    '{"same_story": true|false, "reason": "..."}. '
    "A thread follows one specific subject over time. First decide what each thread is "
    "specifically about, then answer true when it is the same specific subject, even if the "
    "threads cover different events, dates, angles, speakers or companies. In particular:\n"
    "- One product's launch and reception is one subject: rumours, announcement, launch, "
    "reviews and first impressions, pricing and availability, early sales — e.g. a new game "
    "console's leaks, its launch day and its reviews. One specific problem with a product — a "
    "defect, recall or outage — together with its reports, investigation and fix is also one "
    "subject. But separate features, tips, accessories or side stories about the same product "
    "are not the same subject as each other or as the launch — e.g. a console's new controller "
    "feature and a guide to its parental controls; an e-reader's new note-taking mode and "
    "a tip for extending its battery life.\n"
    "- One specific issue, question or debate is one subject, even when different people or "
    "organisations weigh in on different occasions — e.g. a mayor arguing that congestion "
    "charging works and the transport agency publishing the scheme's first-year results; two "
    "airlines both reporting that few passengers use their new chatbot booking.\n"
    "- One event together with its developments and aftermath is one subject — e.g. a storm's "
    "landfall, the damage reports and the recovery effort; an election's results, the legal "
    "fights over the count and the new majority's first plans.\n"
    "- The same situation reported at a different scope is one subject — e.g. a region-wide "
    "drought emergency and one country in that region rationing water because of it.\n"
    "- Deal and discount coverage for the same named sales event (Black Friday, Cyber Monday, "
    "Prime Day, Singles' Day and the like) is one subject, whichever retailer, brand or product "
    "each thread features. This applies only to deal and price coverage, not to other news that "
    "happens to mention the event.\n"
    "Answer false when the threads only share a broad actor or domain but are about different "
    "specific subjects — e.g. a prime minister's trade policy and his handling of a party "
    "rebellion; a company's new phone and its unrelated new headphones; a carmaker's recall and "
    "a separate antitrust probe into the same carmaker; two different startups raising money in "
    "the same sector.\n"
    "A shared broad theme alone (\"AI\", \"the economy\", one company, one person) is not enough: "
    "the specific subject must be the same. If you are still unsure, answer false."
)

_MERGE_SYSTEM_PROMPTS: dict[str, str] = {
    "v1": _MERGE_SYSTEM_PROMPT_V1,
    "v2": _MERGE_SYSTEM_PROMPT_V2,
    "v4b": _MERGE_SYSTEM_PROMPT_V4B,
}


def _build_merge_messages(keep: "Thread", absorb: "Thread", variant: str = "v1") -> list:
    return [
        {
            "role": "system",
            "content": _MERGE_SYSTEM_PROMPTS[variant],
        },
        {
            "role": "user",
            "content": (
                f"Thread A:\nTitle: {keep.representative_title or '(no title)'}\n"
                f"Summary: {keep.rolling_summary or '(no summary)'}\n\n"
                f"Thread B:\nTitle: {absorb.representative_title or '(no title)'}\n"
                f"Summary: {absorb.rolling_summary or '(no summary)'}\n\n"
                "Are these the same story?"
            ),
        },
    ]


def _make_llm_facts_fn(settings: ClustererSettings) -> Callable[[int, list[str]], list[str] | None]:
    """Return a litellm-backed known_facts summariser for the facts consolidation pass.

    Returns None on any LLM or parse error (fail-open signal) so consolidate.py
    can keep facts unchanged and record the attempt in known_facts_condensed_len
    to prevent perpetual retry on the same unchanged list.
    """
    target_total = max(1, int(settings.clusterer_max_known_facts * settings.clusterer_facts_condensed_target_ratio))
    target = max(1, target_total - settings.clusterer_known_facts_keep_recent)

    def llm_facts_fn(thread_id: int, old_facts: list[str]) -> list[str] | None:
        ref_id = str(thread_id)
        facts_text = "\n".join(f"- {f}" for f in old_facts)
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a news editor. Given a list of facts from a running news thread, "
                    "consolidate them into a shorter set of non-redundant, concise bullets. "
                    "Preserve the most important developments. Drop near-duplicates and minor updates. "
                    f"Target: at most {target} bullets. "
                    "Respond with a JSON array of strings only — no markdown, no commentary."
                ),
            },
            {
                "role": "user",
                "content": f"Facts to consolidate:\n{facts_text}",
            },
        ]
        base_metadata: dict = {"service": "clusterer", "operation": "consolidate_facts", "ref_id": ref_id}
        decision = experiment.decide("clusterer.consolidate_facts", ref_id)

        control_kwargs: dict = apply_reasoning_params(
            {
                "model": settings.clusterer_facts_llm_model,
                "messages": messages,
                "max_tokens": settings.clusterer_facts_llm_max_output_tokens,
                "temperature": settings.clusterer_llm_temperature,
                "timeout": settings.clusterer_llm_timeout_seconds,
                "metadata": decision.control_metadata(base_metadata) if decision is not None else base_metadata,
            },
            settings.clusterer_facts_llm_reasoning_effort,
        )

        def attempt(call_kwargs: dict) -> CallOutcome:
            response = litellm.completion(**call_kwargs)
            content = response.choices[0].message.content or ""
            data = json.loads(content)
            if isinstance(data, list):
                result = [str(f) for f in data]
                return CallOutcome(
                    status="ok",
                    value=result,
                    output=result,
                    raw_output=content,
                    attempts=1,
                    request_ids=[response.id] if getattr(response, "id", None) else [],
                    error=None,
                )
            raise ValueError("LLM facts response is not a list")

        try:
            control_outcome = attempt(control_kwargs)
        except Exception:
            logger.exception("LLM facts consolidation call failed; signalling failure")
            return None

        experiment.submit_shadow(decision, control_kwargs, control_outcome, attempt)
        return control_outcome.value  # list[str]

    return llm_facts_fn


class _MalformedMergeResponse(ValueError):
    """A provider response did not contain a valid same-story verdict."""


def _make_llm_merge_fn(settings: ClustererSettings) -> Callable[[Thread, Thread], MergeCheckResult]:
    """Return a LiteLLM-backed decider with explicit fail-open outcomes."""
    control_variant = settings.clusterer_merge_prompt_variant

    def llm_merge_fn(keep: Thread, absorb: Thread) -> MergeCheckResult:
        ref_id = f"{min(keep.id, absorb.id)}:{max(keep.id, absorb.id)}"
        messages = _build_merge_messages(keep, absorb, variant=control_variant)
        base_metadata: dict = {"service": "clusterer", "operation": "merge", "ref_id": ref_id}
        decision = experiment.decide("clusterer.merge", ref_id)

        control_kwargs: dict = apply_reasoning_params(
            {
                "model": settings.clusterer_merge_llm_model,
                "messages": messages,
                "response_format": {"type": "json_object"},
                "max_tokens": settings.clusterer_merge_llm_max_output_tokens,
                "temperature": 0.0,
                "timeout": settings.clusterer_llm_timeout_seconds,
                "metadata": decision.control_metadata(base_metadata) if decision is not None else base_metadata,
            },
            settings.clusterer_merge_llm_reasoning_effort,
        )

        def attempt(call_kwargs: dict) -> CallOutcome:
            response = litellm.completion(**call_kwargs)
            try:
                content = response.choices[0].message.content
                data = json.loads(content)
            except (AttributeError, LookupError, TypeError, ValueError) as exc:
                raise _MalformedMergeResponse("Invalid merge response") from exc
            if not isinstance(data, dict) or type(data.get("same_story")) is not bool:
                raise _MalformedMergeResponse("Merge response requires a boolean same_story")
            same_story = data["same_story"]
            return CallOutcome(
                status="ok",
                value=same_story,
                output={"same_story": same_story, "reason": data.get("reason", "")},
                raw_output=content,
                attempts=1,
                request_ids=[response.id] if getattr(response, "id", None) else [],
                error=None,
                response=response,
            )

        try:
            control_outcome = attempt(control_kwargs)
        except _MalformedMergeResponse:
            logger.warning("Malformed LLM merge response for threads %s/%s; skipping merge", keep.id, absorb.id)
            return MergeCheckResult.MALFORMED_RESPONSE
        except Exception:
            logger.exception(
                "LLM merge check failed for threads %s/%s; skip merge (fail-open)",
                keep.id,
                absorb.id,
            )
            return MergeCheckResult.TRANSPORT_ERROR

        variant_messages: dict | None = None
        if decision is not None:
            needed = decision.prompt_variants(control_variant)
            if needed:
                variant_messages = {
                    v: _build_merge_messages(keep, absorb, variant=v)
                    for v in needed
                }

        experiment.submit_shadow(
            decision,
            control_kwargs,
            control_outcome,
            attempt,
            control_variant=control_variant,
            variant_messages=variant_messages,
        )
        return MergeCheckResult.SAME_STORY if control_outcome.value else MergeCheckResult.NOT_SAME_STORY

    return llm_merge_fn


def _try_acquire_advisory_lock(session: Session) -> bool:
    result = session.execute(
        text("SELECT pg_try_advisory_lock(:key)"), {"key": _ADVISORY_LOCK_KEY}
    )
    return bool(result.scalar())


def _release_advisory_lock(session: Session) -> bool:
    result = session.execute(
        text("SELECT pg_advisory_unlock(:key)"), {"key": _ADVISORY_LOCK_KEY}
    )
    return bool(result.scalar())


def _owns_advisory_lock(session: Session) -> bool:
    # Postgres stores a single bigint advisory key as two halves in pg_locks.
    return bool(session.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_locks "
            "WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
            "AND classid = 0 AND objid = CAST(:key AS oid) AND objsubid = 1 "
            "AND mode = 'ExclusiveLock' AND granted)"
        ),
        {"key": _ADVISORY_LOCK_KEY},
    ).scalar_one())


def _stage_observation(
    session: Session,
    cadence: int,
    previous: tuple[int, datetime] | None,
    cycle_started_at: datetime | None = None,
) -> tuple[int, datetime]:
    """Stage an interval, or a zero-duration start after a gap.

    Continuity is judged by the idle time between the previous observation
    and the start of this cycle, not by the total elapsed time to now: a
    healthy cycle that runs long (LLM classification, merge checks, a
    recluster full sweep) is still continuous coverage. Only the wait between
    cycles is bounded by ``_COVERAGE_GAP_POLL_INTERVALS * cadence``.
    """
    # Keep ownership through the coverage commit after releasing the session lock.
    session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": _ADVISORY_LOCK_KEY}
    )
    observed_at = datetime.now(timezone.utc)
    if cycle_started_at is None:
        cycle_started_at = observed_at
    started_at = observed_at
    if previous is not None:
        previous_id, previous_at = previous
        if previous_at <= cycle_started_at <= observed_at and (
            cycle_started_at - previous_at
            <= timedelta(seconds=_COVERAGE_GAP_POLL_INTERVALS * cadence)
        ):
            latest_id = session.scalar(
                select(ClustererObservationCoverage.id)
                .order_by(ClustererObservationCoverage.id.desc())
                .limit(1)
            )
            # Another lock owner may have observed a cycle between our polls.
            if latest_id == previous_id:
                started_at = previous_at

    interval = ClustererObservationCoverage(
        started_at=started_at,
        ended_at=observed_at,
        heartbeat_interval_seconds=cadence,
    )
    session.add(interval)
    session.flush()
    return interval.id, observed_at


def _check_and_clear_recluster_flag(session: Session) -> bool:
    """Atomically clear recluster_requested. Returns True if it was set."""
    result = session.execute(
        text(
            "UPDATE cluster_state "
            "SET recluster_requested = false "
            "WHERE id = true AND recluster_requested = true "
            "RETURNING id"
        )
    )
    return result.rowcount > 0


def _set_dirty_flag(session: Session) -> None:
    """Set dirty=true on cluster_state, creating the singleton row if absent."""
    session.execute(
        text(
            "INSERT INTO cluster_state (id, recluster_requested, dirty) "
            "VALUES (true, false, true) "
            "ON CONFLICT (id) DO UPDATE SET dirty = true"
        )
    )


def _check_should_consolidate(
    session: Session, settings: ClustererSettings
) -> tuple[bool, datetime | None]:
    """Return (should_consolidate, last_consolidated_at).

    Returns (True, last_consolidated_at) when dirty=true and the minimum
    interval has elapsed. last_consolidated_at is None on the first ever pass.
    Returns (False, None) otherwise. Reading last_consolidated_at here avoids
    a separate DB query at the call site.
    """
    row = session.execute(
        text("SELECT dirty, last_consolidated_at FROM cluster_state WHERE id = true")
    ).one_or_none()
    if row is None or not row.dirty:
        return False, None
    min_interval = timedelta(minutes=settings.clusterer_consolidation_min_interval_minutes)
    epoch = datetime.fromtimestamp(0, tz=timezone.utc)
    elapsed = datetime.now(tz=timezone.utc) - (row.last_consolidated_at or epoch)
    if elapsed >= min_interval:
        return True, row.last_consolidated_at
    return False, None


def _mark_consolidation_done(session: Session) -> None:
    """Clear dirty flag and record last_consolidated_at = now."""
    session.execute(
        text(
            "UPDATE cluster_state "
            "SET dirty = false, last_consolidated_at = now() "
            "WHERE id = true"
        )
    )


def _build_candidates_json(
    pool: list[CandidateMatch],
    presented: list[CandidateMatch],
    log_pool_size: int,
) -> list[dict]:
    """Build the decision-log candidates JSON.

    Includes the first ``log_pool_size`` pool entries plus any presented entry
    ranked beyond that, ordered by rank. ``rank`` is the 1-based index in
    ``pool``; ``presented`` marks entries handed to the classifier. Signals are
    stored unrounded.
    """
    presented_ids = {c.thread_id for c in presented}
    entries = []
    for idx, cand in enumerate(pool):
        rank = idx + 1
        is_presented = cand.thread_id in presented_ids
        if rank > log_pool_size and not is_presented:
            continue
        entries.append(
            {
                "thread_id": cand.thread_id,
                "rank": rank,
                "composite_score": cand.composite_score,
                "presented": is_presented,
                "signals": dict(cand.signals),
            }
        )
    entries.sort(key=lambda e: e["rank"])
    return entries


def _record_decision(session: Session, **fields) -> ArticleClusterDecision:
    """Single seam inserting an ArticleClusterDecision row (add + flush)."""
    row = ArticleClusterDecision(**fields)
    session.add(row)
    session.flush()
    return row


def _record_blocked_decision(session: Session, art: Article) -> None:
    """Write one blocked row per article; no-op if one already exists."""
    try:
        existing = session.execute(
            select(ArticleClusterDecision.id)
            .where(
                ArticleClusterDecision.article_id == art.id,
                ArticleClusterDecision.path == "blocked",
            )
            .limit(1)
        ).first()
        if existing is not None:
            return
        fields = dict(
            decided_at=datetime.now(tz=timezone.utc),
            article_id=art.id,
            source_id=art.source_id,
            path="blocked",
            created_thread=False,
        )
    except Exception:
        logger.error("Failed to build blocked decision row for article %s; skipping row", art.id, exc_info=True)
        return
    _record_decision(session, **fields)


def _record_dedup_decision(session: Session, art: Article, thread_id: int, label) -> None:
    try:
        fields = dict(
            decided_at=datetime.now(tz=timezone.utc),
            article_id=art.id,
            source_id=art.source_id,
            path="dedup",
            label=getattr(label, "value", label),
            result_thread_id=thread_id,
            created_thread=False,
            candidates=None,
            classifier_input=None,
            pool_size=None,
            presented_count=None,
        )
    except Exception:
        logger.error("Failed to build dedup decision row for article %s; skipping row", art.id, exc_info=True)
        return
    _record_decision(session, **fields)


def _llm_decision_fields(
    art: Article,
    result,
    pool: list[CandidateMatch],
    presented: list[CandidateMatch],
    settings: ClustererSettings,
) -> dict:
    """Fields shared by llm and llm_error decision rows."""
    return dict(
        decided_at=datetime.now(tz=timezone.utc),
        article_id=art.id,
        source_id=art.source_id,
        pool_size=len(pool),
        presented_count=len(presented),
        candidates=_build_candidates_json(pool, presented, settings.clusterer_decision_log_pool_size),
        classifier_input=result.user_message,
        model=result.model,
        prompt_variant=result.prompt_variant,
        llm_thread_id=result.raw_thread_id,
    )


def _record_llm_error_decision(
    session: Session,
    art: Article,
    result,
    pool: list[CandidateMatch],
    presented: list[CandidateMatch],
    settings: ClustererSettings,
) -> None:
    try:
        fields = _llm_decision_fields(art, result, pool, presented, settings)
        message = f"{result.error_status or 'error'}: {result.error or ''}"
        fields.update(path="llm_error", created_thread=False, error=message[:2048])
    except Exception:
        logger.error("Failed to build llm_error decision row for article %s; skipping row", art.id, exc_info=True)
        return
    _record_decision(session, **fields)


def _record_llm_decision(
    session: Session,
    art: Article,
    result,
    result_thread_id: int | None,
    pool: list[CandidateMatch],
    presented: list[CandidateMatch],
    settings: ClustererSettings,
) -> None:
    try:
        fields = _llm_decision_fields(art, result, pool, presented, settings)
        # A new thread is created when the label has no target, the raw ID was
        # not presented (discarded), or the target thread vanished (upsert fallback).
        created = result.thread_id is None or result_thread_id != result.thread_id
        chosen_rank = None
        if not created and result_thread_id is not None:
            for idx, cand in enumerate(pool):
                if cand.thread_id == result_thread_id:
                    chosen_rank = idx + 1
                    break
        fields.update(
            path="llm",
            label=getattr(result.label, "value", result.label),
            result_thread_id=result_thread_id,
            created_thread=created,
            chosen_rank=chosen_rank,
            confidence=result.confidence,
        )
    except Exception:
        logger.error("Failed to build llm decision row for article %s; skipping row", art.id, exc_info=True)
        return
    _record_decision(session, **fields)


def _run_one_cycle(
    settings: ClustererSettings,
    session_factory,
    stop_event: threading.Event,
    previous_observation: tuple[int, datetime] | None = None,
) -> tuple[int, datetime] | None:
    # Keep the connection checked out through the cycle. Coverage uses this
    # transaction so the lock remains held through the observation commit.
    lock_session = session_factory()
    lock_acquired = False
    # Coverage means "the clusterer was alive, held the lock, and any merge
    # pass it ran recorded its decisions". Only failures that can lose merge
    # decisions clear this flag; per-article classification/clustering errors,
    # thread scoring, the dirty flag, aging and the recluster-flag check are
    # logged but do not invalidate the interval.
    merge_recording_intact = True
    pending_observation = None
    observation = None
    try:
        lock_acquired = _try_acquire_advisory_lock(lock_session)
        if not lock_acquired:
            logger.debug("Advisory lock unavailable; skipping cycle (another instance running)")
            return
        cycle_started_at = datetime.now(tz=timezone.utc)

        since = datetime.now(tz=timezone.utc) - timedelta(
            days=settings.clusterer_candidate_window_days_slow
        )

        fetch_session = session_factory()
        try:
            articles = list_unassigned_ready_articles(
                fetch_session,
                since=since,
                limit=settings.clusterer_batch_size,
            )
            # Capture ids while the session is still open — the Article instances
            # become detached after close() and attribute access would raise
            # DetachedInstanceError.
            article_ids = [a.id for a in articles]
            fetch_session.commit()
        finally:
            fetch_session.close()

        if not article_ids:
            logger.debug("No unassigned articles to cluster")
        else:
            logger.info("Clustering %d unassigned article(s)", len(article_ids))

        touched_thread_ids: set[int] = set()
        any_article_assigned = False

        for article_id in article_ids:
            if stop_event.is_set():
                logger.info("Stop requested; halting between articles for clean shutdown")
                break

            assigned_this_article = False
            work_session = session_factory()
            try:
                art = work_session.get(Article, article_id)
                if art is None:
                    logger.warning("Article %d vanished before clustering; skipping", article_id)
                    work_session.commit()
                    continue

                if is_section_title_blocked(art, settings):
                    _record_blocked_decision(work_session, art)
                    work_session.commit()
                    continue

                llm_ctx = None
                dedup = check_duplicate(work_session, art, settings)
                if dedup is not None:
                    logger.debug(
                        "Article %d is a duplicate of thread %d; skipping LLM",
                        art.id,
                        dedup.thread_id,
                    )
                    process_classification(work_session, art, dedup, settings)
                    _record_dedup_decision(
                        work_session, art, dedup.thread_id, dedup.classification_label
                    )
                else:
                    pool, selected = get_candidate_pool(work_session, art, settings)
                    top_n = min(settings.clusterer_max_classifier_candidates, len(selected))
                    presented = selected[:top_n]
                    result = classify_article(art, presented, work_session, settings)
                    if result.is_error:
                        logger.warning(
                            "Classification error for article %d (%s); skipping — article stays unassigned for retry",
                            art.id,
                            result.reason,
                        )
                        _record_llm_error_decision(work_session, art, result, pool, presented, settings)
                        work_session.commit()
                        continue
                    process_classification(work_session, art, result, settings)
                    llm_ctx = (result, pool, presented)

                # Flush so the ThreadMembership row has its IDs, then read it
                # to learn which thread was touched (handles both new and existing).
                work_session.flush()
                tm = work_session.execute(
                    select(ThreadMembership).where(ThreadMembership.article_id == art.id)
                ).scalar_one_or_none()
                if tm is not None:
                    touched_thread_ids.add(tm.thread_id)
                    assigned_this_article = True

                if llm_ctx is not None:
                    _record_llm_decision(
                        work_session, art, llm_ctx[0],
                        tm.thread_id if tm is not None else None,
                        llm_ctx[1], llm_ctx[2], settings,
                    )

                work_session.commit()
            except Exception:
                work_session.rollback()
                logger.exception("Error clustering article %d; skipping", article_id)
                assigned_this_article = False
            finally:
                work_session.close()

            if assigned_this_article:
                any_article_assigned = True

        # Compute and persist surfaced/top_grade for threads touched during this cycle.
        for thread_id in touched_thread_ids:
            if stop_event.is_set():
                break
            score_session = session_factory()
            try:
                thread = score_session.get(Thread, thread_id)
                if thread is not None:
                    row = score_session.execute(
                        select(
                            func.max(Article.importance_score).label("max_score"),
                            func.count(Article.id).label("member_count"),
                        )
                        .join(ThreadMembership, ThreadMembership.article_id == Article.id)
                        .where(ThreadMembership.thread_id == thread_id)
                    ).one()
                    top_grade = int(row.max_score) if row.max_score is not None else None
                    member_count = row.member_count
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
                    score_session.commit()
            except Exception:
                score_session.rollback()
                logger.exception("Error scoring thread %d; skipping", thread_id)
            finally:
                score_session.close()

        # Mark cluster_state dirty when at least one article was newly assigned.
        # Do NOT set dirty from consolidation's own re-scoring to avoid self-triggering.
        if any_article_assigned:
            dirty_session = session_factory()
            try:
                _set_dirty_flag(dirty_session)
                dirty_session.commit()
            except Exception:
                dirty_session.rollback()
                logger.exception("Error setting dirty flag on cluster_state")
            finally:
                dirty_session.close()

        # Run aging pass every cycle: cheap bulk UPDATEs, no LLM calls.
        # Runs regardless of consolidation trigger to keep lifecycle state current.
        if not stop_event.is_set():
            age_session = session_factory()
            try:
                run_aging_pass(age_session, settings)
                age_session.commit()
            except Exception:
                age_session.rollback()
                logger.exception("Thread aging pass failed; skipping")
            finally:
                age_session.close()

        # Atomically check and clear the recluster flag
        recluster_triggered = False
        flag_session = session_factory()
        try:
            recluster_triggered = _check_and_clear_recluster_flag(flag_session)
            flag_session.commit()
            if recluster_triggered:
                logger.info("recluster flag detected and reset; immediate cycle was triggered")
        except Exception:
            flag_session.rollback()
            logger.exception("Error checking recluster flag")
        finally:
            flag_session.close()

        # Determine consolidation trigger:
        # - Explicit recluster bypasses the interval floor and runs immediately.
        # - Otherwise, only consolidate if dirty=true AND elapsed >= MIN_INTERVAL.
        # An idle clusterer (no new articles, dirty never set) makes zero LLM calls.
        consolidate_trigger: str | None = None
        changed_since_for_consolidation: datetime | None = None
        if recluster_triggered:
            consolidate_trigger = "recluster-request"
            # changed_since_for_consolidation stays None → full sweep
        elif not stop_event.is_set():
            check_session = session_factory()
            try:
                should, last_consolidated_at = _check_should_consolidate(check_session, settings)
                if should:
                    consolidate_trigger = "dirty-threshold"
                    changed_since_for_consolidation = last_consolidated_at
            except Exception:
                # A merge pass that should have run may have been skipped, so
                # this cycle cannot vouch that all merge decisions were
                # recorded; treat it as a coverage gap.
                merge_recording_intact = False
                logger.exception("Error checking consolidation eligibility")
            finally:
                check_session.close()

        if consolidate_trigger is not None and not stop_event.is_set():
            bypass_cache = consolidate_trigger == "recluster-request"
            logger.info("Starting consolidation pass (trigger=%s)", consolidate_trigger)
            consol_session = session_factory()
            try:
                result = run_consolidation_pass(
                    consol_session,
                    settings,
                    _make_llm_merge_fn(settings),
                    _make_llm_facts_fn(settings),
                    changed_since=changed_since_for_consolidation,
                    bypass_verdict_cache=bypass_cache,
                )
                _mark_consolidation_done(consol_session)
                consol_session.commit()
                logger.info(
                    "Consolidation pass complete (trigger=%s): merges=%d curated=%d pruned=%d facts_consolidated=%d",
                    consolidate_trigger,
                    result.merges,
                    result.curated,
                    result.pruned,
                    result.facts_consolidated,
                )
            except Exception:
                # Rolled-back merge decisions are lost: break coverage.
                merge_recording_intact = False
                consol_session.rollback()
                logger.exception("Consolidation pass failed; skipping")
            finally:
                consol_session.close()

        if merge_recording_intact and not stop_event.is_set():
            try:
                if _owns_advisory_lock(lock_session):
                    pending_observation = _stage_observation(
                        lock_session,
                        settings.clusterer_poll_interval_seconds,
                        previous_observation,
                        cycle_started_at,
                    )
                else:
                    logger.warning("Clusterer lost the advisory lock before recording coverage")
            except Exception:
                logger.exception("Could not record clusterer observation coverage")

    finally:
        if lock_acquired:
            try:
                released = _release_advisory_lock(lock_session)
            except Exception:
                logger.exception("Error releasing clusterer advisory lock")
                lock_session.invalidate()
            else:
                if released and pending_observation is not None:
                    try:
                        lock_session.commit()
                        observation = pending_observation
                    except Exception:
                        logger.exception("Could not commit clusterer observation coverage")
        lock_session.close()

    return observation


def run_once(settings: ClustererSettings, session_factory=None) -> None:
    if session_factory is None:
        session_factory = _DefaultSessionFactory
    worker_id = f"clusterer-{socket.gethostname()}-{os.getpid()}"
    logger.info("clusterer run_once (worker_id=%s)", worker_id)
    stop_event = threading.Event()
    _run_one_cycle(settings, session_factory, stop_event)


def run(settings: ClustererSettings, session_factory=None) -> None:
    if session_factory is None:
        session_factory = _DefaultSessionFactory

    worker_id = f"clusterer-{socket.gethostname()}-{os.getpid()}"
    stop_event = threading.Event()

    def _handle_signal(signum: int, _: object) -> None:
        logger.info("Signal %d received, stopping after current cycle", signum)
        stop_event.set()
        experiment.shutdown()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    logger.info("Clusterer daemon starting (worker_id=%s)", worker_id)

    previous_observation = None
    while not stop_event.is_set():
        try:
            previous_observation = _run_one_cycle(settings, session_factory, stop_event, previous_observation)
        except Exception:
            previous_observation = None
            logger.exception("Unexpected error in poll iteration")
        stop_event.wait(timeout=settings.clusterer_poll_interval_seconds)

    logger.info("Clusterer daemon stopped cleanly")
