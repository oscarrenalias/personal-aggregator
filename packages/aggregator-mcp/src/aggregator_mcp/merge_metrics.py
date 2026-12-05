from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from aggregator_common.models import ClustererObservationCoverage, ThreadMergeDecision

Interval = tuple[datetime, datetime]

MERGE_OUTCOMES = {
    ("llm", "merged"): "committed_llm_merges",
    ("llm", "not_same_story"): "valid_negatives",
    ("llm", "transport_error"): "transport_failures",
    ("llm", "malformed_response"): "malformed_responses",
    ("title", "merged"): "title_merges",
    ("cache", "skipped"): "cache_skips",
}


def read_coverage_intervals(session: Session, start: datetime, end: datetime) -> list[Interval]:
    coverage = ClustererObservationCoverage
    rows = session.execute(
        select(coverage.started_at, coverage.ended_at)
        .where(
            coverage.started_at < end,
            coverage.ended_at > start,
            coverage.started_at < coverage.ended_at,
        )
        .order_by(coverage.started_at)
    )
    return [(row.started_at, row.ended_at) for row in rows]


def measure_coverage(days: Sequence[Interval], intervals: Sequence[Interval]) -> dict:
    """Intersect each local day's UTC bounds with ordered observation intervals."""
    gaps: list[Interval] = []
    any_covered = False

    def add_gap(start: datetime, end: datetime) -> None:
        if gaps and gaps[-1][1] == start:
            gaps[-1] = (gaps[-1][0], end)
        else:
            gaps.append((start, end))

    for day_start, day_end in days:
        if day_start == day_end:
            continue
        cursor = day_start
        for start, end in intervals:
            if start >= day_end:
                break
            if end <= cursor:
                continue
            if start > cursor:
                add_gap(cursor, start)
            any_covered = True
            cursor = min(end, day_end)
            if cursor == day_end:
                break
        if cursor < day_end:
            add_gap(cursor, day_end)

    status = "complete"
    if gaps:
        status = "partial" if any_covered else "unavailable"
    return {
        "status": status,
        "uncovered_utc_ranges": [
            {"start_utc": start.astimezone(UTC).isoformat(), "end_utc": end.astimezone(UTC).isoformat()}
            for start, end in gaps
        ],
    }


def _read_floor_metrics(
    session: Session, start: datetime, end: datetime, floors: Sequence[float]
) -> dict[float, tuple[int, int]]:
    if not floors:
        return {}
    rows = session.execute(
        text("""
            SELECT floor.value AS floor, count(decision.id) AS checks_below,
                   count(decision.id) FILTER (WHERE decision.outcome = 'merged') AS confirmed_below
            FROM unnest(CAST(:floors AS double precision[])) AS floor(value)
            LEFT JOIN thread_merge_decisions AS decision
                ON decision.decided_at >= :start AND decision.decided_at < :end
                AND decision.method = 'llm' AND decision.candidate_score < floor.value
            GROUP BY floor.value
        """),
        {"floors": list(floors), "start": start, "end": end},
    )
    return {row.floor: (row.checks_below, row.confirmed_below) for row in rows}


def read_merge_metrics(
    session: Session,
    start: datetime,
    end: datetime,
    coverage: dict,
    floors: Sequence[float],
) -> dict:
    decision = ThreadMergeDecision
    rows = session.execute(
        select(decision.method, decision.outcome, func.count().label("total"))
        .where(decision.decided_at >= start, decision.decided_at < end)
        .group_by(decision.method, decision.outcome)
    ).all()
    complete = coverage["status"] == "complete"
    has_observations = coverage["status"] != "unavailable" or bool(rows)
    counts = dict.fromkeys(MERGE_OUTCOMES.values(), 0 if has_observations else None)
    checks = 0 if has_observations else None
    for method, outcome, total in rows:
        counts[MERGE_OUTCOMES[method, outcome]] = total
        if method == "llm":
            checks = (checks or 0) + total

    merges = counts["committed_llm_merges"]
    floor_counts = _read_floor_metrics(session, start, end, floors) if has_observations else {}
    return {
        "coverage": coverage,
        "count_scope": "full_window" if complete else "observed_only",
        "counts": {**counts, "logical_production_llm_checks": checks},
        "confirmation_rate": merges / checks if complete and checks and merges is not None else None,
        "alternate_floors": {
            "basis": "filters_over_observed_production_llm_checks",
            "explanation": "Earlier merge decisions affect which later pairs exist.",
            "results": [
                {
                    "floor": floor,
                    "checks_below_floor": floor_counts[floor][0] if has_observations else None,
                    "confirmed_merges_below_floor": floor_counts[floor][1] if has_observations else None,
                }
                for floor in floors
            ],
        },
    }
