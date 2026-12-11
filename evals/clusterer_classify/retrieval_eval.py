#!/usr/bin/env python3
"""
retrieval_eval.py --dataset <f> --labels <f> [--configs retrieval-configs.yaml] [--human-only] [--json]

Deterministic candidate-retrieval eval for clusterer.classify. Re-scores the logged candidate
pool of every labelled decision whose gold is a thread set under each named config, using the
production ``composite_from_signals`` / ``select_candidates``. No DB, no network, no LLM.

Per config and ``labeled_by`` split it reports n, recall@presented / @selected / @logged_pool,
median gold rank, not_in_logged_pool and (production only) replay_mismatches.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

import yaml

from aggregator_clusterer.candidates import (
    CANDIDATE_WEIGHTS,
    CandidateMatch,
    composite_from_signals,
    select_candidates,
)

try:
    from clusterer_classify import labels as labels_mod
except ImportError:  # run as a script
    import labels as labels_mod

DEFAULT_CONFIGS = Path(__file__).with_name("retrieval-configs.yaml")
PRODUCTION = "production"
NULL = "n/a"


def load_dataset(path: str | Path) -> dict[int, dict]:
    out: dict[int, dict] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rec = json.loads(line)
                out[int(rec.get("decision_id", rec.get("id")))] = rec
    return out


def load_configs(path: str | Path) -> dict[str, dict]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    configs = data.get("configs", data)
    if not isinstance(configs, dict) or not configs:
        raise ValueError(f"no configs found in {path}")
    return configs


def _time_proximity(cand: dict) -> float:
    signals = cand["signals"]
    base = composite_from_signals(signals, 0.0, CANDIDATE_WEIGHTS)
    tp = (cand["composite_score"] - base) / CANDIDATE_WEIGHTS["time"]
    return min(1.0, max(0.0, tp))


def score_pool(cands: list[dict], name: str, config: dict) -> list[CandidateMatch]:
    """Score and sort the logged pool (score desc, logged rank asc)."""
    scored = []
    for c in cands:
        if name == PRODUCTION:
            score = c["composite_score"]
        else:
            score = composite_from_signals(
                c["signals"], _time_proximity(c), config.get("weights") or CANDIDATE_WEIGHTS
            )
        scored.append((score, c.get("rank", 0), CandidateMatch(c["thread_id"], score, c["signals"])))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [t[2] for t in scored]


def evaluate_decision(record: dict, gold: list[int], name: str, config: dict) -> dict:
    cands = record.get("candidates") or []
    pool = score_pool(cands, name, config)
    selected = select_candidates(
        pool, config["title_jaccard_threshold"], config["max_candidate_threads"]
    )
    presented = selected[: config["max_classifier_candidates"]]
    gold_set = set(gold)
    pool_ids = [c.thread_id for c in pool]
    sel_ids = [c.thread_id for c in selected]
    pres_ids = {c.thread_id for c in presented}
    in_pool = bool(gold_set & set(pool_ids))
    in_selected = bool(gold_set & set(sel_ids))
    sel_positions = [i + 1 for i, t in enumerate(sel_ids) if t in gold_set]
    pool_positions = [i + 1 for i, t in enumerate(pool_ids) if t in gold_set]
    if sel_positions:
        rank: Optional[int] = min(sel_positions)
    elif pool_positions:
        rank = min(pool_positions)
    else:
        rank = None
    out = {
        "presented": bool(gold_set & pres_ids),
        "selected": in_selected,
        "in_logged_pool": in_pool,
        "gold_rank": rank,
        "mismatch": False,
    }
    if name == PRODUCTION:
        logged = {c["thread_id"] for c in cands if c.get("presented")}
        out["mismatch"] = logged != pres_ids
    return out


def _rate(num: int, den: int) -> Optional[float]:
    return num / den if den else None


def aggregate(rows: list[dict]) -> dict:
    n = len(rows)
    ranks = [r["gold_rank"] for r in rows if r["gold_rank"] is not None]
    return {
        "n": n,
        "recall@presented": _rate(sum(r["presented"] for r in rows), n),
        "recall@selected": _rate(sum(r["selected"] for r in rows), n),
        "recall@logged_pool": _rate(sum(r["in_logged_pool"] for r in rows), n),
        "median_gold_rank": statistics.median(ranks) if ranks else None,
        "not_in_logged_pool": sum(1 for r in rows if not r["in_logged_pool"]),
    }


def run(
    dataset: dict[int, dict],
    labels: dict[int, dict],
    configs: dict[str, dict],
    human_only: bool = False,
) -> dict:
    items = []
    for did in sorted(labels):
        lab = labels[did]
        gold = labels_mod.parse_gold(lab.get("gold", ""))
        if gold is None or did not in dataset:
            continue
        by = lab.get("labeled_by") or "human"
        if human_only and by != "human":
            continue
        items.append((did, gold, by, dataset[did]))

    result: dict[str, Any] = {"configs": {}}
    for name, cfg in configs.items():
        evals = [(did, by, evaluate_decision(rec, gold, name, cfg)) for did, gold, by, rec in items]
        entry: dict[str, Any] = {"all": aggregate([e for _, _, e in evals]), "by_labeled_by": {}}
        splits: dict[str, list] = defaultdict(list)
        for _, by, e in evals:
            splits[by].append(e)
        for by in sorted(splits):
            entry["by_labeled_by"][by] = aggregate(splits[by])
        if name == PRODUCTION:
            ids = [did for did, _, e in evals if e["mismatch"]]
            entry["all"]["replay_mismatches"] = len(ids)
            entry["replay_mismatch_ids"] = ids
            for by, rows in splits.items():
                entry["by_labeled_by"][by]["replay_mismatches"] = sum(1 for r in rows if r["mismatch"])
        result["configs"][name] = entry
    return result


def _fmt(v: Any) -> str:
    if v is None:
        return NULL
    if isinstance(v, float):
        return f"{v:.2f}"
    return str(v)


COLUMNS = ["n", "recall@presented", "recall@selected", "recall@logged_pool",
           "median_gold_rank", "not_in_logged_pool", "replay_mismatches"]


def render(result: dict) -> str:
    lines = []
    for name, entry in result["configs"].items():
        lines.append(f"== {name} ==")
        lines.append("labeled_by  " + "  ".join(COLUMNS))
        splits = [("all", entry["all"])] + list(entry["by_labeled_by"].items())
        for label, agg in splits:
            lines.append(f"{label:<10}  " + "  ".join(_fmt(agg.get(c)) for c in COLUMNS))
        if entry.get("replay_mismatch_ids"):
            lines.append(
                f"WARNING: replay_mismatches={len(entry['replay_mismatch_ids'])} "
                f"decision ids: {entry['replay_mismatch_ids']}"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--labels", required=True)
    ap.add_argument("--configs", default=str(DEFAULT_CONFIGS))
    ap.add_argument("--human-only", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    result = run(
        load_dataset(args.dataset),
        labels_mod.load_labels(args.labels),
        load_configs(args.configs),
        human_only=args.human_only,
    )
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print(render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
