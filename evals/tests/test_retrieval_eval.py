"""Deterministic tests for evals/clusterer_classify/retrieval_eval.py (no DB, no network)."""

import json
import math
import subprocess
import sys
from pathlib import Path

from aggregator_clusterer.candidates import CANDIDATE_WEIGHTS, composite_from_signals
from clusterer_classify import labels as labels_mod
from clusterer_classify import retrieval_eval as re_

EVALS = Path(__file__).parent.parent
SCRIPT = EVALS / "clusterer_classify" / "retrieval_eval.py"
CONFIGS = EVALS / "clusterer_classify" / "retrieval-configs.yaml"


def _sig(entity=0.0, topic=0.0, fts=0.0, url=False, title=0.0):
    return {"entity_overlap": entity, "topic_overlap": topic, "fts_score": fts,
            "url_match": url, "title_jaccard": title, "time_delta_hours": 1.0}


def _record(did, specs, presented_n=5, tp=0.5):
    """specs: list of (thread_id, signals) in pool order. Logs as production would."""
    scored = [(tid, s, composite_from_signals(s, tp)) for tid, s in specs]
    scored.sort(key=lambda t: -t[2])
    cands = [
        {"thread_id": tid, "rank": i + 1, "composite_score": sc,
         "presented": i < presented_n, "signals": s}
        for i, (tid, s, sc) in enumerate(scored)
    ]
    return {"decision_id": did, "candidates": cands}


def _ranked_specs(n=8):
    return [(100 + i, _sig(entity=1.0 - 0.1 * i)) for i in range(n)]


def _run(records, labels, configs=None, human_only=False):
    ds = {r["decision_id"]: r for r in records}
    lab = {did: {"decision_id": did, "gold": g, "labeled_by": by}
           for did, (g, by) in labels.items()}
    cfgs = configs or re_.load_configs(CONFIGS)
    return re_.run(ds, lab, cfgs, human_only=human_only)


def test_uses_production_functions():
    assert re_.composite_from_signals is composite_from_signals
    assert re_.CANDIDATE_WEIGHTS is CANDIDATE_WEIGHTS


def test_shipped_configs_order_and_values():
    cfgs = re_.load_configs(CONFIGS)
    assert list(cfgs)[0] == "production"
    assert cfgs["production"]["weights"] == CANDIDATE_WEIGHTS
    assert cfgs["cap10"]["max_classifier_candidates"] == 10
    assert cfgs["title_heavy"]["weights"]["title"] == 0.30


def test_rank7_gold_selected_not_presented_then_presented_under_cap10():
    rec = _record(1, _ranked_specs(8))
    res = _run([rec], {1: ("106", "human")})  # rank 7
    prod = res["configs"]["production"]["all"]
    assert prod["recall@presented"] == 0.0
    assert prod["recall@selected"] == 1.0
    assert prod["median_gold_rank"] == 7
    assert prod["replay_mismatches"] == 0
    assert res["configs"]["cap10"]["all"]["recall@presented"] == 1.0


def test_ties_and_one_ulp_no_spurious_mismatch():
    s = _sig(entity=0.5)
    s2 = _sig(entity=0.5)
    specs = [(1, s), (2, s2), (3, _sig(entity=0.4))]
    rec = _record(2, specs, presented_n=3)
    # one-ulp-apart composites, logged in true order
    hi = 0.5
    lo = math.nextafter(hi, 0.0)
    rec["candidates"][0]["composite_score"] = hi
    rec["candidates"][1]["composite_score"] = lo
    res = _run([rec], {2: ("2", "human")})
    assert res["configs"]["production"]["all"]["replay_mismatches"] == 0
    assert res["configs"]["production"]["replay_mismatch_ids"] == []


def test_tie_broken_by_logged_rank():
    s = _sig(entity=0.5)
    rec = _record(3, [(1, s), (2, s), (3, s)], presented_n=3)
    for c in rec["candidates"]:
        c["composite_score"] = 0.5
    # shuffle the order of the logged list; rank still decides
    rec["candidates"].reverse()
    res = _run([rec], {3: ("2", "human")})
    assert res["configs"]["production"]["all"]["recall@presented"] == 1.0
    assert res["configs"]["production"]["all"]["replay_mismatches"] == 0


def test_replay_mismatch_detected_and_listed():
    rec = _record(4, _ranked_specs(8))
    rec["candidates"][0]["presented"] = False
    res = _run([rec], {4: ("100", "human")})
    assert res["configs"]["production"]["replay_mismatch_ids"] == [4]
    assert "WARNING" in re_.render(res)


def test_not_in_logged_pool():
    rec = _record(5, _ranked_specs(4))
    res = _run([rec], {5: ("999", "human")})
    for cfg in res["configs"].values():
        assert cfg["all"]["not_in_logged_pool"] == 1
        assert cfg["all"]["recall@selected"] == 0.0
        assert cfg["all"]["recall@logged_pool"] == 0.0
        assert cfg["all"]["median_gold_rank"] is None


def test_title_match_survives_low_composite():
    specs = [(100 + i, _sig(entity=1.0 - 0.05 * i)) for i in range(12)]
    specs.append((500, _sig(title=0.9)))  # lowest composite, guaranteed title match
    rec = _record(6, specs, presented_n=5)
    # production presents the guaranteed title match plus the top 4 by composite
    for c in rec["candidates"]:
        c["presented"] = c["thread_id"] == 500 or c["rank"] <= 4
    res = _run([rec], {6: ("500", "human")})
    prod = res["configs"]["production"]["all"]
    assert prod["recall@presented"] == 1.0
    assert prod["median_gold_rank"] == 1
    assert prod["replay_mismatches"] == 0


def test_reweighting_reorders_pool():
    a = _sig(entity=1.0)             # entity-heavy
    b = _sig(title=0.6)              # title-heavy but below title threshold
    specs = [(1, a), (2, b)]
    rec = _record(7, specs, presented_n=1)
    # a classifier cap of 1 makes the pool order decide who is presented
    prod = dict(re_.load_configs(CONFIGS)["production"], max_classifier_candidates=1)
    res = _run([rec], {7: ("2", "human")}, configs={"production": prod})
    assert res["configs"]["production"]["all"]["recall@presented"] == 0.0
    assert res["configs"]["production"]["all"]["replay_mismatches"] == 0
    heavy = {"weights": {"entity": 0.0, "topic": 0.0, "fts": 0.0, "url": 0.0, "title": 1.0, "time": 0.0},
             "max_candidate_threads": 10, "max_classifier_candidates": 1,
             "title_jaccard_threshold": 0.7}
    res = _run([rec], {7: ("2", "human")}, configs={"production": prod, "heavy": heavy})
    assert res["configs"]["heavy"]["all"]["recall@presented"] == 1.0
    assert res["configs"]["heavy"]["all"]["median_gold_rank"] == 1


def test_labeled_by_split_new_gold_and_human_only():
    rec1 = _record(1, _ranked_specs(8))
    rec2 = _record(2, _ranked_specs(8))
    rec3 = _record(3, _ranked_specs(8))
    labels = {1: ("100", "human"), 2: ("106", "merge"), 3: ("new", "human")}
    res = _run([rec1, rec2, rec3], labels)
    prod = res["configs"]["production"]
    assert prod["all"]["n"] == 2  # "new" gold skipped
    assert prod["by_labeled_by"]["human"]["recall@presented"] == 1.0
    assert prod["by_labeled_by"]["merge"]["recall@presented"] == 0.0
    res = _run([rec1, rec2, rec3], labels, human_only=True)
    assert list(res["configs"]["production"]["by_labeled_by"]) == ["human"]


def test_cli_table_and_json(tmp_path):
    ds = tmp_path / "ds.jsonl"
    ds.write_text(json.dumps(_record(1, _ranked_specs(8))) + "\n")
    lab = tmp_path / "labels.csv"
    labels_mod.write_labels(lab, [
        {"decision_id": 1, "gold": "106", "labeled_by": "human"}])
    base = [sys.executable, str(SCRIPT), "--dataset", str(ds), "--labels", str(lab)]
    out = subprocess.run(base, capture_output=True, text=True, check=True).stdout
    for token in ("production", "cap10", "title_heavy", "recall@presented", "replay_mismatches", "human"):
        assert token in out
    js = json.loads(subprocess.run(base + ["--json"], capture_output=True, text=True, check=True).stdout)
    assert js["configs"]["production"]["all"]["recall@selected"] == 1.0
    assert js["configs"]["cap10"]["by_labeled_by"]["human"]["recall@presented"] == 1.0
