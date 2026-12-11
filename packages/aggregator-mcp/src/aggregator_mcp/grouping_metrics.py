"""Grouping decision metrics for one window, read from ``article_cluster_decisions``."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

PATHS = ("blocked", "dedup", "llm", "llm_error")
RANK_BUCKETS = ("1", "2", "3", "4", "5", ">5")
LOW_CONFIDENCE = 0.6
DEFAULT_NEAR_MISS_SCORE = 0.35
ATTRIBUTION_CLASSES = ("classifier_split", "cap_cut", "retrieval_miss", "dedup_or_blocked", "unattributed")
MERGE_METHODS = ("llm", "title")


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def read_miss_attribution(session: Session, start: datetime, end: datetime) -> dict[str, dict[str, int]]:
    """Attribute each committed merge in ``[start, end)`` to the decision that founded the absorbed thread."""
    rows = session.execute(
        text("""
            SELECT m.method AS method,
                   CASE
                       WHEN f.id IS NULL THEN 'unattributed'
                       WHEN f.path <> 'llm' THEN 'dedup_or_blocked'
                       WHEN EXISTS (
                           SELECT 1 FROM jsonb_array_elements(COALESCE(f.candidates, '[]'::jsonb)) AS c
                           WHERE (c->>'thread_id')::bigint = m.keep_id AND (c->>'presented')::boolean
                       ) THEN 'classifier_split'
                       WHEN EXISTS (
                           SELECT 1 FROM jsonb_array_elements(COALESCE(f.candidates, '[]'::jsonb)) AS c
                           WHERE (c->>'thread_id')::bigint = m.keep_id
                       ) THEN 'cap_cut'
                       ELSE 'retrieval_miss'
                   END AS klass,
                   count(*) AS total
            FROM thread_merge_decisions m
            LEFT JOIN LATERAL (
                SELECT d.id, d.path, d.candidates
                FROM article_cluster_decisions d
                WHERE d.result_thread_id = m.absorb_id AND d.created_thread
                ORDER BY d.decided_at, d.id
                LIMIT 1
            ) f ON true
            WHERE m.outcome = 'merged' AND m.decided_at >= :start AND m.decided_at < :end
            GROUP BY 1, 2
        """),
        {"start": start, "end": end},
    ).all()
    result = {method: dict.fromkeys(ATTRIBUTION_CLASSES, 0) for method in MERGE_METHODS}
    for row in rows:
        result.setdefault(row.method, dict.fromkeys(ATTRIBUTION_CLASSES, 0))[row.klass] = row.total
    return result


def read_grouping_metrics(
    session: Session,
    start: datetime,
    end: datetime,
    near_miss_score: float = DEFAULT_NEAR_MISS_SCORE,
) -> dict:
    """Compute grouping metrics for ``[start, end)``. Read-only, runs in the caller's session."""
    params = {"start": start, "end": end}

    assigned, unlogged = session.execute(
        text("""
            SELECT count(*) AS assigned,
                   count(*) FILTER (WHERE NOT EXISTS (
                       SELECT 1 FROM article_cluster_decisions d
                       WHERE d.article_id = m.article_id AND d.path IN ('dedup', 'llm')
                   )) AS unlogged
            FROM thread_memberships m
            WHERE m.assigned_at >= :start AND m.assigned_at < :end
        """),
        params,
    ).one()

    path_rows = session.execute(
        text("""
            SELECT path, count(*) AS rows, count(DISTINCT article_id) AS articles,
                   count(*) FILTER (WHERE NOT created_thread) AS attached
            FROM article_cluster_decisions
            WHERE decided_at >= :start AND decided_at < :end
            GROUP BY path
        """),
        params,
    ).all()
    rows_by_path = dict.fromkeys(PATHS, 0)
    articles_by_path = dict.fromkeys(PATHS, 0)
    attached_by_path = dict.fromkeys(PATHS, 0)
    for row in path_rows:
        rows_by_path[row.path] = row.rows
        articles_by_path[row.path] = row.articles
        attached_by_path[row.path] = row.attached
    total_rows = sum(rows_by_path.values())

    if unlogged == 0 and (assigned > 0 or total_rows > 0):
        availability = "complete"
    elif unlogged == assigned:
        availability = "unavailable"
    else:
        availability = "partial"

    label_counts = {
        row.label: row.total
        for row in session.execute(
            text("""
                SELECT label, count(*) AS total FROM article_cluster_decisions
                WHERE decided_at >= :start AND decided_at < :end AND path IN ('dedup', 'llm')
                  AND label IS NOT NULL
                GROUP BY label ORDER BY label
            """),
            params,
        )
    }

    pool = session.execute(
        text("""
            SELECT count(*) FILTER (WHERE pool_size = 0) AS empty_pool,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY pool_size) AS median_pool,
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY pool_size) AS p90_pool
            FROM article_cluster_decisions
            WHERE decided_at >= :start AND decided_at < :end AND path = 'llm' AND pool_size IS NOT NULL
        """),
        params,
    ).one()

    histogram = dict.fromkeys(RANK_BUCKETS, 0)
    for row in session.execute(
        text("""
            SELECT CASE WHEN chosen_rank > 5 THEN '>5' ELSE chosen_rank::text END AS bucket,
                   count(*) AS total
            FROM article_cluster_decisions
            WHERE decided_at >= :start AND decided_at < :end AND path = 'llm'
              AND NOT created_thread AND chosen_rank IS NOT NULL AND chosen_rank >= 1
            GROUP BY 1
        """),
        params,
    ):
        histogram[row.bucket] = row.total

    confidence = session.execute(
        text("""
            SELECT count(*) FILTER (WHERE NOT created_thread AND confidence < :low) AS low_attach,
                   count(*) FILTER (WHERE created_thread AND confidence < :low) AS low_new
            FROM article_cluster_decisions
            WHERE decided_at >= :start AND decided_at < :end AND path IN ('dedup', 'llm')
        """),
        {**params, "low": LOW_CONFIDENCE},
    ).one()

    near_misses = session.execute(
        text("""
            SELECT count(*) FROM article_cluster_decisions d
            WHERE d.decided_at >= :start AND d.decided_at < :end
              AND d.path = 'llm' AND d.created_thread
              AND (
                  SELECT max((c->>'composite_score')::double precision)
                  FROM jsonb_array_elements(COALESCE(d.candidates, '[]'::jsonb)) AS c
                  WHERE (c->>'presented')::boolean
              ) >= :near_miss_score
        """),
        {**params, "near_miss_score": near_miss_score},
    ).scalar_one()

    llm_attempts = rows_by_path["llm"] + rows_by_path["llm_error"]
    return {
        "assigned": assigned,
        "unlogged_assignments": unlogged,
        "availability": availability,
        "decision_rows": total_rows,
        "decision_rows_by_path": rows_by_path,
        "distinct_articles_by_path": articles_by_path,
        "llm_error_rate": _rate(rows_by_path["llm_error"], llm_attempts),
        "label_counts": label_counts,
        "attach_rate": {
            "dedup": _rate(attached_by_path["dedup"], rows_by_path["dedup"]),
            "llm": _rate(attached_by_path["llm"], rows_by_path["llm"]),
            "overall": _rate(
                attached_by_path["dedup"] + attached_by_path["llm"],
                rows_by_path["dedup"] + rows_by_path["llm"],
            ),
        },
        "pool_health": {
            "empty_pool_decisions": pool.empty_pool,
            "median_pool_size": float(pool.median_pool) if pool.median_pool is not None else None,
            "p90_pool_size": float(pool.p90_pool) if pool.p90_pool is not None else None,
            "chosen_rank_histogram": histogram,
        },
        "confidence": {
            "threshold": LOW_CONFIDENCE,
            "low_confidence_attach": confidence.low_attach,
            "low_confidence_new_thread": confidence.low_new,
        },
        "near_misses": {"near_miss_score": near_miss_score, "count": near_misses},
        "miss_attribution": read_miss_attribution(session, start, end),
    }
