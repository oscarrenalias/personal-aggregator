"""daily_metrics tool wiring for grouping_metrics (spec-91a10904 AC8)."""
from datetime import UTC, datetime, timedelta

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy import text

from aggregator_common.models import ArticleClusterDecision

from .test_daily_metrics import START, call_metrics  # noqa: F401  (fixture re-export)

_KEYS = ("assigned", "unlogged_assignments", "availability", "decision_rows_by_path", "pool_health",
         "near_misses", "miss_attribution", "suspected_unrepaired_splits", "per_source")


def test_empty_windows_report_null_rates_and_order(call_metrics):
    report = call_metrics(report_date="2026-03-29", importance_cutoff=62, importance_cutoff_source="fixture")
    keys = list(report)
    assert keys.index("grouping_metrics") < keys.index("merge_metrics")
    comp_keys = list(report["comparisons"])
    assert comp_keys.index("grouping_metrics") < comp_keys.index("merge_metrics")
    assert report["near_miss_score"] == 0.35
    for label in ("day", "baseline"):
        window = report["grouping_metrics"][label]
        assert all(k in window for k in _KEYS)
        assert window["llm_error_rate"] is None
        assert window["attach_rate"] == {"dedup": None, "llm": None, "overall": None}
        assert window["availability"] == "unavailable"
    comparison = report["comparisons"]["grouping_metrics"]
    assert comparison["day_availability"] == "unavailable"
    assert set(comparison["miss_attribution"]) == {"llm", "title"}
    assert set(comparison["decision_rows_by_path"]) == {"blocked", "dedup", "llm", "llm_error"}
    assert "near_misses" in comparison and "suspected_unrepaired_splits" in comparison


def test_near_miss_score_echoed_and_applied(call_metrics, session):
    row = ArticleClusterDecision(
        decided_at=START + timedelta(hours=1), article_id=987654321, path="llm", created_thread=True,
        label="new_thread", pool_size=1, presented_count=1,
        candidates=[{"thread_id": 1, "rank": 1, "composite_score": 0.5, "presented": True, "signals": {}}],
    )
    session.add(row)
    session.commit()
    try:
        before = session.execute(text("SELECT count(*) FROM article_cluster_decisions")).scalar_one()
        low = call_metrics(report_date="2026-03-29", importance_cutoff=62, importance_cutoff_source="fixture",
                           near_miss_score=0.4)
        high = call_metrics(report_date="2026-03-29", importance_cutoff=62, importance_cutoff_source="fixture",
                            near_miss_score=0.6)
        assert low["near_miss_score"] == 0.4
        assert low["grouping_metrics"]["day"]["near_misses"] == {"near_miss_score": 0.4, "count": 1}
        assert high["grouping_metrics"]["day"]["near_misses"]["count"] == 0
        assert low["comparisons"]["grouping_metrics"]["near_misses"]["day"] == 1
        # read-only: the tool wrote nothing
        assert session.execute(text("SELECT count(*) FROM article_cluster_decisions")).scalar_one() == before
    finally:
        session.rollback()
        session.execute(text("DELETE FROM article_cluster_decisions WHERE article_id = 987654321"))
        session.commit()


@pytest.mark.parametrize("value", [1.1, -0.1, float("nan"), float("inf")])
def test_invalid_near_miss_score_rejected(call_metrics, value):
    with pytest.raises(ToolError):
        call_metrics(report_date="2026-03-29", near_miss_score=value)
