"""Tests for evals/clusterer_classify/report.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "classify_report",
    Path(__file__).parent.parent / "clusterer_classify" / "report.py",
)
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)


def _res(did, outcome="correct", effective="new", prompt="v1", provider="luna",
         strata=("random",), created=True, result_id=None, labeled_by="human",
         gnp=False, repeat=0):
    named = {c: 0 for c in ("correct",) + report.BAD_CLASSES}
    named[outcome] = 1
    named["gold_not_presented"] = int(gnp)
    return {
        "prompt": {"label": prompt}, "provider": {"label": provider},
        "repeatIndex": repeat,
        "testCase": {"metadata": {
            "decision_id": did, "strata": list(strata), "labeled_by": labeled_by,
            "created_thread": created, "result_thread_id": result_id,
        }},
        "gradingResult": {"namedScores": named, "metadata": {
            "outcome": outcome, "effective_outcome": effective,
            "gold_not_presented": gnp}},
    }


def test_rates_and_sorting():
    results = [
        _res(1, "correct", prompt="a"), _res(2, "wrong_split", prompt="a"),
        _res(3, "correct", prompt="b"), _res(4, "correct", prompt="b"),
    ]
    rows, _, _ = report.aggregate(results)
    assert [r["prompt"] for r in rows] == ["b", "a"]
    a = rows[1]
    assert a["n"] == 2 and a["accuracy"] == 0.5
    assert a["wrong_split"] == 1 and a["wrong_split_rate"] == 0.5
    assert a["false_attach_rate"] == 0.0


def test_requirement_scenario_wrong_split_rate():
    results = [_res(1, "wrong_split", effective="new", gnp=False)]
    rows, _, _ = report.aggregate(results)
    assert rows[0]["wrong_split"] == 1
    assert rows[0]["wrong_split_rate"] == 1.0
    assert "wrong_split_rate" in report.render(rows, [], False)


def test_prod_agree_and_gold_not_presented():
    results = [
        _res(1, effective="new", created=True),            # agree
        _res(2, effective="7", created=False, result_id=7),  # agree
        _res(3, effective="8", created=False, result_id=7),  # disagree
        _res(4, "parse_error", effective=None, created=True, gnp=True),  # disagree
    ]
    rows, _, _ = report.aggregate(results)
    assert rows[0]["prod_agree"] == 0.5
    assert rows[0]["gold_not_presented"] == 1


def test_null_rates_when_no_denominator():
    r = _res(1)
    r["testCase"]["metadata"].pop("created_thread")
    rows, _, _ = report.aggregate([r])
    assert rows[0]["prod_agree"] is None
    assert report.NULL in report.render(rows, [], False)
    rows, srows, _ = report.aggregate([])
    assert rows == [] and srows == []
    assert "no results" in report.render(rows, srows, False)


def test_per_stratum_table():
    results = [
        _res(1, "correct", strata=("near_miss", "random")),
        _res(2, "wrong_split", strata=("near_miss",)),
    ]
    rows, srows, _ = report.aggregate(results)
    by = {s["stratum"]: s for s in srows}
    assert by["near_miss"]["n"] == 2 and by["near_miss"]["accuracy"] == 0.5
    assert by["random"]["accuracy"] == 1.0
    text = report.render(rows, srows, False)
    assert "Accuracy by stratum" in text and "near_miss" in text


def test_strata_filters():
    results = [_res(1, strata=("a",)), _res(2, strata=("b",))]
    rows, _, _ = report.aggregate(results, only_strata={"a"})
    assert rows[0]["n"] == 1
    rows, _, _ = report.aggregate(results, exclude_strata={"a"})
    assert rows[0]["n"] == 1


def test_silver_warning():
    rows, srows, silver = report.aggregate([_res(1, labeled_by="merge")])
    assert silver
    assert "WARNING" in report.render(rows, srows, silver)
    rows, srows, silver = report.aggregate([_res(1)])
    assert not silver
    assert "WARNING" not in report.render(rows, srows, silver)


def test_dedup_by_decision_and_repeat():
    rows, _, _ = report.aggregate([_res(1), _res(1), _res(1, repeat=1)])
    assert rows[0]["n"] == 2


def test_real_promptfoo_record_shape():
    """gradingResult.metadata is empty in promptfoo output; the assertion metadata
    lives under componentResults[*].metadata."""
    import json

    rec = json.loads((Path(__file__).parent / "fixtures" / "promptfoo_classify_record.json").read_text())
    assert not rec["gradingResult"].get("metadata")
    assert report._effective(rec) == "11"
    assert report._outcome(rec) == "correct"
    rows, _, _ = report.aggregate([rec])
    assert rows[0]["prod_agree"] == 1.0
