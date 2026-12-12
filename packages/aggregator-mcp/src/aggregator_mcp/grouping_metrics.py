"""Grouping decision metrics for one window, read from ``article_cluster_decisions``."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from aggregator_common.text_norm import normalize_entity, normalize_title_tokens

PATHS = ("blocked", "dedup", "llm", "llm_error")
RANK_BUCKETS = ("1", "2", "3", "4", "5", ">5")
LOW_CONFIDENCE = 0.6
DEFAULT_NEAR_MISS_SCORE = 0.35
ATTRIBUTION_CLASSES = ("classifier_split", "cap_cut", "retrieval_miss", "dedup_or_blocked", "unattributed")
MERGE_METHODS = ("llm", "title")
# Candidates older than this count as "older threads"; matches the clusterer CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST default.
OLDER_THREAD_HOURS = 48
SPLIT_WINDOW = timedelta(hours=48)
SPLIT_MIN_SHARED_ENTITIES = 2
SPLIT_TITLE_JACCARD = 0.5
SPLIT_MAX_EXAMPLES = 10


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


def _entity_set(raw: object) -> dict[str, str]:
    """Map normalised entity -> original string for a JSONB entity list."""
    result: dict[str, str] = {}
    if not isinstance(raw, list):
        return result
    for item in raw:
        if isinstance(item, dict):
            item = item.get("name")
        if not isinstance(item, str):
            continue
        norm = normalize_entity(item)
        if norm:
            result.setdefault(norm, item)
    return result


def read_suspected_unrepaired_splits(
    session: Session, start: datetime, end: datetime, include_examples: bool = False
) -> dict:
    """Count pairs of surviving llm-founded threads that look like one story split in two.

    Founded threads are those whose founding ``llm`` decision falls in ``[start, end)``; each is paired with
    surviving llm-founded threads within 48 h (partners may lie just outside the window). Absorbed threads are
    deleted, so joining ``threads`` excludes them; purged founding articles are skipped.
    """
    rows = session.execute(
        text("""
            SELECT f.decided_at, f.thread_id, f.article_id, t.representative_title,
                   COALESCE(NULLIF(a.clean_title, ''), a.feed_title) AS title,
                   a.entities, s.name AS source_name
            FROM (
                SELECT DISTINCT ON (d.result_thread_id)
                       d.result_thread_id AS thread_id, d.article_id, d.decided_at
                FROM article_cluster_decisions d
                WHERE d.path = 'llm' AND d.created_thread AND d.result_thread_id IS NOT NULL
                  AND d.decided_at >= :lo AND d.decided_at < :hi
                ORDER BY d.result_thread_id, d.decided_at, d.id
            ) f
            JOIN threads t ON t.id = f.thread_id
            JOIN articles a ON a.id = f.article_id
            LEFT JOIN sources s ON s.id = a.source_id
            ORDER BY f.decided_at, f.thread_id
        """),
        {"lo": start - SPLIT_WINDOW, "hi": end + SPLIT_WINDOW},
    ).all()

    items = []
    for r in rows:
        items.append(
            {
                "at": r.decided_at,
                "in_window": start <= r.decided_at < end,
                "thread_id": r.thread_id,
                "title": r.representative_title,
                "source": r.source_name,
                "entities": _entity_set(r.entities),
                "tokens": normalize_title_tokens(r.title) if r.title else frozenset(),
            }
        )

    entity_index: dict[str, list[int]] = defaultdict(list)
    token_index: dict[str, list[int]] = defaultdict(list)
    count = 0
    examples: list[dict] = []
    for j, cur in enumerate(items):
        shared_entities: Counter[int] = Counter()
        shared_tokens: Counter[int] = Counter()
        for ent in cur["entities"]:
            for i in reversed(entity_index[ent]):
                if cur["at"] - items[i]["at"] > SPLIT_WINDOW:
                    break
                shared_entities[i] += 1
        for tok in cur["tokens"]:
            for i in reversed(token_index[tok]):
                if cur["at"] - items[i]["at"] > SPLIT_WINDOW:
                    break
                shared_tokens[i] += 1
        for i in sorted(set(shared_entities) | set(shared_tokens)):
            prev = items[i]
            if not (cur["in_window"] or prev["in_window"]):
                continue
            entity_hit = shared_entities[i] >= SPLIT_MIN_SHARED_ENTITIES
            union = len(cur["tokens"]) + len(prev["tokens"]) - shared_tokens[i]
            title_hit = union > 0 and shared_tokens[i] / union >= SPLIT_TITLE_JACCARD
            if not (entity_hit or title_hit):
                continue
            count += 1
            if include_examples and len(examples) < SPLIT_MAX_EXAMPLES:
                examples.append(
                    {
                        "thread_ids": [prev["thread_id"], cur["thread_id"]],
                        "titles": [prev["title"], cur["title"]],
                        "sources": [prev["source"], cur["source"]],
                        "shared_entities": sorted(
                            prev["entities"][e] for e in cur["entities"] if e in prev["entities"]
                        ),
                    }
                )
        for ent in cur["entities"]:
            entity_index[ent].append(j)
        for tok in cur["tokens"]:
            token_index[tok].append(j)

    return {"count": count, "examples": examples if include_examples else []}


def read_per_source(session: Session, start: datetime, end: datetime) -> list[dict]:
    """Per-source decision count, threads created, attach rate and single-member created threads.

    Attach rate covers ``dedup``/``llm`` decisions only (null when there are none). Single-member threads are
    threads created in the window whose membership count is exactly one at report time.
    """
    rows = session.execute(
        text("""
            SELECT d.source_id, s.name AS source_name,
                   count(*) AS decisions,
                   count(*) FILTER (WHERE d.created_thread) AS created,
                   count(*) FILTER (WHERE d.path IN ('dedup', 'llm')) AS scored,
                   count(*) FILTER (WHERE d.path IN ('dedup', 'llm') AND NOT d.created_thread) AS attached,
                   count(DISTINCT d.result_thread_id) FILTER (
                       WHERE d.created_thread AND d.result_thread_id IS NOT NULL
                         AND (SELECT count(*) FROM thread_memberships m WHERE m.thread_id = d.result_thread_id) = 1
                   ) AS single_member
            FROM article_cluster_decisions d
            LEFT JOIN sources s ON s.id = d.source_id
            WHERE d.decided_at >= :start AND d.decided_at < :end
            GROUP BY d.source_id, s.name
            ORDER BY count(*) DESC, d.source_id
        """),
        {"start": start, "end": end},
    ).all()
    return [
        {
            "source_id": r.source_id,
            "source": r.source_name,
            "decisions": r.decisions,
            "threads_created": r.created,
            "attach_rate": _rate(r.attached, r.scored),
            "single_member_created_threads": r.single_member,
        }
        for r in rows
    ]


def read_grouping_metrics(
    session: Session,
    start: datetime,
    end: datetime,
    near_miss_score: float = DEFAULT_NEAR_MISS_SCORE,
    include_examples: bool = False,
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

    extended = session.execute(
        text("""
            SELECT count(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM jsonb_array_elements(COALESCE(d.candidates, '[]'::jsonb)) AS c
                       WHERE (c->'signals'->>'time_delta_hours')::double precision > :older_hours
                   )) AS with_older,
                   count(*) FILTER (WHERE NOT d.created_thread AND EXISTS (
                       SELECT 1 FROM jsonb_array_elements(COALESCE(d.candidates, '[]'::jsonb)) AS c
                       WHERE (c->>'thread_id')::bigint = d.result_thread_id
                         AND (c->'signals'->>'time_delta_hours')::double precision > :older_hours
                   )) AS attaches_older,
                   count(*) FILTER (WHERE NOT d.created_thread) AS attaches
            FROM article_cluster_decisions d
            WHERE d.decided_at >= :start AND d.decided_at < :end AND d.path = 'llm'
        """),
        {**params, "older_hours": OLDER_THREAD_HOURS},
    ).one()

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
        "extended_window": {
            "decisions_with_older_presented": extended.with_older,
            "attaches_to_older": extended.attaches_older,
            "attach_to_older_rate": _rate(extended.attaches_older, extended.attaches),
        },
        "miss_attribution": read_miss_attribution(session, start, end),
        "per_source": read_per_source(session, start, end),
        "suspected_unrepaired_splits": read_suspected_unrepaired_splits(session, start, end, include_examples),
    }
