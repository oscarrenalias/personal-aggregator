from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from aggregator_mcp.article_metrics import ARTICLE_BASIS, read_article_metrics
from aggregator_mcp.merge_metrics import measure_coverage, read_coverage_intervals, read_merge_metrics
from aggregator_mcp.provider_metrics import (
    GROUP_FIELDS,
    PROVIDER_BASIS,
    TRAFFIC_TYPES,
    read_provider_metrics,
)

DEFAULT_TIMEZONE = "Europe/Helsinki"
BASELINE_DAYS = 7


def report_dates(
    timezone: str, report_date: str | None, now: datetime
) -> tuple[ZoneInfo, list[date], list[datetime]]:
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown IANA timezone {timezone!r}") from exc

    today = now.astimezone(zone).date()
    try:
        day = date.fromisoformat(report_date) if report_date is not None else today - timedelta(days=1)
    except ValueError as exc:
        raise ValueError("report_date must use YYYY-MM-DD") from exc
    if report_date is not None and report_date != day.isoformat():
        raise ValueError("report_date must use YYYY-MM-DD")
    if day >= today:
        raise ValueError("report_date must be a completed local calendar day")

    try:
        dates = [day + timedelta(days=offset) for offset in range(-BASELINE_DAYS, 2)]
        boundaries = [datetime.combine(value, time.min, tzinfo=zone).astimezone(UTC) for value in dates]
    except OverflowError as exc:
        raise ValueError("report_date is outside the supported calendar range") from exc
    return zone, dates, boundaries


def validate_filters(
    cutoff: int | None, cutoff_source: str | None, alternate_floors: list[float] | None
) -> tuple[str | None, tuple[float, ...]]:
    source = cutoff_source.strip() if cutoff_source is not None else None
    if cutoff is not None:
        if not 0 <= cutoff <= 100:
            raise ValueError("importance_cutoff must be between 0 and 100")
        if not source:
            raise ValueError("importance_cutoff_source is required with importance_cutoff")
    elif cutoff_source is not None:
        raise ValueError("importance_cutoff_source requires importance_cutoff")
    floors = tuple(dict.fromkeys(alternate_floors or ()))
    if any(not isfinite(floor) or not 0 <= floor <= 1 for floor in floors):
        raise ValueError("alternate_floors must contain finite values between 0 and 1")
    return source, floors


def _bounds(timezone: str, dates: list[date], boundaries: list[datetime]) -> dict:
    return {
        "timezone": timezone,
        "start_date": dates[0].isoformat(),
        "end_date_exclusive": dates[-1].isoformat(),
        "start_utc": boundaries[0].isoformat(),
        "end_utc": boundaries[-1].isoformat(),
        "calendar_days": len(dates) - 1,
    }


def _compare(day: int | float | None, baseline: int | float | None, *, additive: bool) -> dict:
    reference = baseline / BASELINE_DAYS if additive and baseline is not None else baseline
    return {
        "day": day,
        "baseline_daily_mean" if additive else "baseline_rate": reference,
        "difference": day - reference if day is not None and reference is not None else None,
    }


def _article_comparison(day: dict, baseline: dict) -> dict:
    return {
        "basis": ARTICLE_BASIS,
        "retained_count": _compare(day["retained_count"], baseline["retained_count"], additive=True),
        "populated_entities_count": _compare(
            day["entities"]["populated_count"], baseline["entities"]["populated_count"], additive=True
        ),
        "entity_share": _compare(day["entities"]["share"], baseline["entities"]["share"], additive=False),
        "graded_count": _compare(
            day["importance"]["graded_denominator"], baseline["importance"]["graded_denominator"], additive=True
        ),
        "meeting_cutoff_count": _compare(
            day["importance"]["meeting_cutoff_count"], baseline["importance"]["meeting_cutoff_count"], additive=True
        ),
        "importance_share": _compare(
            day["importance"]["share"], baseline["importance"]["share"], additive=False
        ),
    }


def _merge_comparison(day: dict, baseline: dict) -> dict:
    day_complete = day["coverage"]["status"] == "complete"
    baseline_complete = baseline["coverage"]["status"] == "complete"
    return {
        "day_coverage": day["coverage"]["status"],
        "baseline_coverage": baseline["coverage"]["status"],
        "counts": {
            key: _compare(
                value if day_complete else None,
                baseline["counts"][key] if baseline_complete else None,
                additive=True,
            )
            for key, value in day["counts"].items()
        },
        "confirmation_rate": _compare(day["confirmation_rate"], baseline["confirmation_rate"], additive=False),
        "alternate_floors": [
            {
                "floor": daily["floor"],
                **{
                    key: _compare(
                        daily[key] if day_complete else None,
                        reference[key] if baseline_complete else None,
                        additive=True,
                    )
                    for key in ("checks_below_floor", "confirmed_merges_below_floor")
                },
            }
            for daily, reference in zip(
                day["alternate_floors"]["results"], baseline["alternate_floors"]["results"], strict=True
            )
        ],
    }


def _compare_provider_totals(day: dict | None, baseline: dict | None) -> dict:
    day = day or {}
    baseline = baseline or {}
    return {
        **{
            key: _compare(day.get(key), baseline.get(key), additive=True)
            for key in ("provider_attempts", "errors", "known_cost_usd", "unpriced_call_count")
        },
        "day_pricing": day.get("pricing", "unavailable"),
        "baseline_pricing": baseline.get("pricing", "unavailable"),
    }


def _provider_comparison(day: dict, baseline: dict) -> dict:
    day_groups, baseline_groups = [
        {tuple(group[field] for field in GROUP_FIELDS): group for group in window["groups"]}
        for window in (day, baseline)
    ]
    return {
        "basis": PROVIDER_BASIS,
        "measurement_coverage": "unverified",
        "baseline_mean_basis": "recorded_totals_divided_by_seven_calendar_days",
        "totals": _compare_provider_totals(day["totals"], baseline["totals"]),
        "by_traffic": {
            traffic: _compare_provider_totals(day["by_traffic"][traffic], baseline["by_traffic"][traffic])
            for traffic in TRAFFIC_TYPES
        },
        "groups": [
            {
                **dict(zip(GROUP_FIELDS, group_key, strict=True)),
                **_compare_provider_totals(day_groups.get(group_key), baseline_groups.get(group_key)),
            }
            for group_key in sorted(day_groups.keys() | baseline_groups.keys())
        ],
    }


def build_daily_metrics(
    session: Session,
    zone: ZoneInfo,
    dates: list[date],
    boundaries: list[datetime],
    cutoff: int | None,
    cutoff_source: str | None,
    floors: tuple[float, ...],
) -> dict:
    intervals = read_coverage_intervals(session, boundaries[0], boundaries[-1])
    windows = {
        "day": (dates[-2:], boundaries[-2:]),
        "baseline": (dates[:-1], boundaries[:-1]),
    }
    bounds = {}
    article_metrics = {}
    merge_metrics = {}
    provider_telemetry = {}
    merge_coverage = {}
    for label, (window_dates, window_boundaries) in windows.items():
        bounds[label] = _bounds(zone.key, window_dates, window_boundaries)
        start, end = window_boundaries[0], window_boundaries[-1]
        days = list(zip(window_boundaries[:-1], window_boundaries[1:], strict=True))
        coverage = measure_coverage(days, intervals)
        merge_coverage[label] = coverage
        article_metrics[label] = read_article_metrics(session, start, end, cutoff, cutoff_source)
        merge_metrics[label] = read_merge_metrics(session, start, end, coverage, floors)
        provider_telemetry[label] = read_provider_metrics(session, start, end)

    return {
        "bounds": bounds,
        "availability": {
            "article_metrics": "retained_rows",
            "merge_metrics": merge_coverage,
            "provider_telemetry": {
                label: "recorded_attempts" if window["totals"] is not None else "unavailable"
                for label, window in provider_telemetry.items()
            },
        },
        "article_metrics": article_metrics,
        "merge_metrics": merge_metrics,
        "provider_telemetry": provider_telemetry,
        "comparisons": {
            "baseline_calendar_days": BASELINE_DAYS,
            "article_metrics": _article_comparison(article_metrics["day"], article_metrics["baseline"]),
            "merge_metrics": _merge_comparison(merge_metrics["day"], merge_metrics["baseline"]),
            "provider_telemetry": _provider_comparison(provider_telemetry["day"], provider_telemetry["baseline"]),
        },
    }
