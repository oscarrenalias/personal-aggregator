"""Render only the numeric aggregates and recognized statuses from daily_metrics."""

from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from zoneinfo import ZoneInfo


def field(value, *path):
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def instant(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is not None:
                return parsed.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None


def bounds_match(bounds, start: date, days: int, zone: ZoneInfo) -> bool:
    end = start + timedelta(days=days)
    return (
        field(bounds, "timezone") == zone.key
        and field(bounds, "start_date") == start.isoformat()
        and field(bounds, "end_date_exclusive") == end.isoformat()
        and field(bounds, "calendar_days") == days
        and instant(field(bounds, "start_utc")) == datetime.combine(start, time.min, zone).astimezone(UTC)
        and instant(field(bounds, "end_utc")) == datetime.combine(end, time.min, zone).astimezone(UTC)
    )


def measure(value, unit=""):
    # The same formatter handles the day's totals and fractional baseline means.
    if type(value) not in (int, float) or not 0 <= value < 1e15 or not isfinite(value):
        return "unavailable"
    if unit == "%":
        return f"{value:.1%}" if value <= 1 else "unavailable"
    if unit == "$":
        if 0 < value < 0.0001:
            return f"${value:.3g}"
        return f"${value:,.4f}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def compare(label, values, show_baseline, unit="", *, daily):
    basis = "baseline_rate" if unit == "%" else "baseline_daily_mean"
    reference = field(values, basis) if show_baseline else None
    return f"{label} {measure(daily, unit)} (7d {measure(reference, unit)})"


def pricing(window):
    status = field(window, "pricing")
    if status == "complete":
        return "complete"
    if status == "partial":
        return "partial"
    return "unavailable"


def render_health(health):
    if not isinstance(field(health, "pipeline"), dict):
        return "Current health • unavailable"
    pipeline = health["pipeline"]
    sampled = instant(field(health, "sampled_at_utc"))
    sampled_label = sampled.strftime("%Y-%m-%d %H:%M UTC") if sampled else "sample time unavailable"
    counts = field(pipeline, "article_counts")
    lines = [
        f"Current health • {sampled_label}",
        f"In flight {measure(field(pipeline, 'in_flight'))} · "
        f"sources enabled {measure(field(pipeline, 'sources', 'enabled'))}, "
        f"disabled {measure(field(pipeline, 'sources', 'disabled'))}",
        f"Pending processing {measure(field(counts, 'pending_processing'))} · "
        f"pending ranking {measure(field(counts, 'pending_ranking'))}",
        f"Processing failures {measure(field(counts, 'failed_processing'))} · "
        f"ranking failures {measure(field(counts, 'failed_ranking'))}",
    ]
    if field(health, "worker_settings", "status") != "available":
        lines.append("Live worker settings unavailable")
    return "\n".join(lines)


def render_digest(
    report_date: date, zone: ZoneInfo, cutoff: int, cutoff_source: str,
    report=None, *, request_error: Exception | None = None, show_bounds: bool = False,
) -> str:
    lines = [f"Personal Aggregator • {report_date.isoformat()} ({zone.key})"]
    if request_error is not None or not isinstance(report, dict):
        lines.extend(["Daily metrics unavailable • MCP request failed", "Current health • unavailable"])
        return "\n".join(lines)

    health = render_health(field(report, "current_health"))
    bounds = field(report, "bounds")
    if not bounds_match(field(bounds, "day"), report_date, 1, zone):
        lines.extend(["Daily metrics unavailable • missing or mismatched day bounds", "", health])
        return "\n".join(lines)
    baseline_ok = bounds_match(field(bounds, "baseline"), report_date - timedelta(days=7), 7, zone)
    if show_bounds:
        day = field(bounds, "day")
        lines.append(f"Day UTC • {instant(day['start_utc']).isoformat()} to {instant(day['end_utc']).isoformat()}")
        if baseline_ok:
            baseline = field(bounds, "baseline")
            lines.append(
                f"Baseline UTC • {instant(baseline['start_utc']).isoformat()} to "
                f"{instant(baseline['end_utc']).isoformat()}"
            )
    if baseline_ok:
        lines.append("7d reference • daily means and aggregate rates")
    else:
        lines.append("7d baseline unavailable • missing or mismatched bounds")

    comparisons = field(report, "comparisons")
    articles = field(report, "article_metrics", "day")
    if isinstance(articles, dict):
        values = field(comparisons, "article_metrics")
        article_baseline = baseline_ok and isinstance(field(report, "article_metrics", "baseline"), dict)
        lines.append(compare("Summarized retained articles", field(values, "retained_count"),
                             article_baseline, daily=field(articles, "retained_count")))
        lines.append(compare("Entity coverage (retained articles)", field(values, "entity_share"),
                             article_baseline, "%", daily=field(articles, "entities", "share")))
        importance = field(articles, "importance")
        if field(importance, "cutoff") == cutoff and field(importance, "cutoff_source") == cutoff_source:
            reference = field(report, "article_metrics", "baseline", "importance")
            importance_baseline = (
                article_baseline and field(reference, "cutoff") == cutoff
                and field(reference, "cutoff_source") == cutoff_source
            )
            lines.append(compare(f"Graded at or above {cutoff}", field(values, "importance_share"),
                                 importance_baseline, "%", daily=field(importance, "share")))
        else:
            lines.append(f"Graded at or above {cutoff} unavailable • missing or mismatched cutoff")
    else:
        lines.append("Retained article metrics unavailable")

    merge = field(report, "merge_metrics", "day")
    baseline_merge = field(report, "merge_metrics", "baseline")
    if isinstance(merge, dict):
        values = field(comparisons, "merge_metrics")
        coverage = field(merge, "coverage", "status")
        baseline_coverage = field(baseline_merge, "coverage", "status") if baseline_ok else None
        if coverage != "complete":
            label = "partial (observed counts only)" if coverage == "partial" else "unavailable"
            lines.append(f"Merge coverage {label}")
        if baseline_ok and baseline_coverage != "complete":
            label = "partial" if baseline_coverage == "partial" else "unavailable"
            lines.append(f"7d merge coverage {label}")
        for key, label in (
            ("logical_production_llm_checks", "Logical LLM merge checks"),
            ("committed_llm_merges", "Committed LLM merges"),
        ):
            observed = field(merge, "counts", key) if coverage in ("complete", "partial") else None
            lines.append(compare(label, field(values, "counts", key), baseline_coverage == "complete",
                                 daily=observed))
        lines.append(compare(
            "LLM merge confirmation rate", field(values, "confirmation_rate"),
            baseline_coverage == "complete", "%",
            daily=field(merge, "confirmation_rate") if coverage == "complete" else None,
        ))
    else:
        lines.append("Merge metrics unavailable")

    provider = field(report, "provider_telemetry", "day")
    baseline_provider = field(report, "provider_telemetry", "baseline")
    if isinstance(provider, dict):
        lines.append("Provider telemetry • recording coverage unverified")
        values = field(comparisons, "provider_telemetry")
        for group, label in ((None, "Total"), ("production", "Production"), ("shadow", "Shadow")):
            path = ("by_traffic", group) if group else ("totals",)
            day_totals = field(provider, *path)
            ref_totals = field(baseline_provider, *path) if baseline_ok else None
            totals = field(values, *path)
            if group is None:
                for key, metric in (("provider_attempts", "Provider attempts"), ("errors", "Provider errors")):
                    lines.append(compare(metric, field(totals, key), isinstance(ref_totals, dict),
                                         daily=field(day_totals, key)))
            lines.append(compare(f"{label} known cost (USD)", field(totals, "known_cost_usd"),
                                 isinstance(ref_totals, dict), "$", daily=field(day_totals, "known_cost_usd")))
            lines.append(
                compare("  Unpriced calls", field(totals, "unpriced_call_count"), isinstance(ref_totals, dict),
                        daily=field(day_totals, "unpriced_call_count"))
                + f" · pricing {pricing(day_totals)} (7d {pricing(ref_totals)})"
            )
    else:
        lines.append("Provider attempts and known cost unavailable • pricing unavailable")

    lines.extend(["", health])
    return "\n".join(lines)
