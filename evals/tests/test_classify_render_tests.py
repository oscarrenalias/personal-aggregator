"""Tests for evals/clusterer_classify/render_tests.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "classify_render_tests",
    Path(__file__).parent.parent / "clusterer_classify" / "render_tests.py",
)
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)


def _rec(did, strata, presented=(1, 2), created=False, result=7):
    return {
        "decision_id": did, "classifier_input": f"input {did}",
        "presented_ids": list(presented), "strata": list(strata),
        "created_thread": created, "result_thread_id": result,
    }


def _lab(did, gold, by):
    return {"decision_id": did, "gold": gold, "labeled_by": by}


DATASET = {
    1: _rec(1, ["merge_split"]),
    2: _rec(2, ["random"]),
    3: _rec(3, ["near_miss", "random"]),
}


def test_silver_excluded_by_default():
    labels = {1: _lab(1, "1", "merge"), 2: _lab(2, "new", "human")}
    cases, _ = rt.build_test_cases(DATASET, labels)
    assert [c["metadata"]["decision_id"] for c in cases] == [2]


def test_include_silver_adds_merge_rows():
    labels = {1: _lab(1, "1", "merge"), 2: _lab(2, "new", "human")}
    cases, _ = rt.build_test_cases(DATASET, labels, include_silver=True)
    assert [c["metadata"]["decision_id"] for c in cases] == [1, 2]


def test_stratum_filters():
    labels = {i: _lab(i, "new", "human") for i in (1, 2, 3)}
    only, _ = rt.build_test_cases(DATASET, labels, only_strata=["near_miss"])
    assert [c["metadata"]["decision_id"] for c in only] == [3]
    excl, _ = rt.build_test_cases(DATASET, labels, exclude_strata=["random"])
    assert [c["metadata"]["decision_id"] for c in excl] == [1]


def test_metadata_and_vars():
    labels = {3: _lab(3, "1;2", "human")}
    (case,), _ = rt.build_test_cases(DATASET, labels)
    assert case["vars"]["classifier_input"] == "input 3"
    assert case["metadata"] == {
        "decision_id": 3, "gold": [1, 2], "presented_ids": [1, 2],
        "strata": ["near_miss", "random"], "labeled_by": "human",
        "created_thread": False, "result_thread_id": 7,
    }


def test_new_gold_is_none():
    (case,), _ = rt.build_test_cases(DATASET, {2: _lab(2, "new", "human")})
    assert case["metadata"]["gold"] is None


def test_limit_seed_deterministic_and_missing(capsys):
    labels = {i: _lab(i, "new", "human") for i in (1, 2, 3, 99)}
    a, missing = rt.build_test_cases(DATASET, labels, limit=2, seed=5)
    b, _ = rt.build_test_cases(DATASET, labels, limit=2, seed=5)
    assert len(a) == 2 and a == b and missing == 1
    assert "WARNING" in capsys.readouterr().err


def test_cli_writes_json(tmp_path):
    ds = tmp_path / "d.jsonl"
    ds.write_text("\n".join(json.dumps(r) for r in DATASET.values()))
    lb = tmp_path / "l.csv"
    lb.write_text("decision_id,gold,tags,notes,labeled_by,labeled_at\n2,new,,,human,\n1,1,,,merge,\n")
    out = tmp_path / "o.json"
    import sys
    argv = sys.argv
    sys.argv = ["x", "--dataset", str(ds), "--labels", str(lb), "--out", str(out)]
    try:
        rt.main()
    finally:
        sys.argv = argv
    assert [c["metadata"]["decision_id"] for c in json.loads(out.read_text())] == [2]
