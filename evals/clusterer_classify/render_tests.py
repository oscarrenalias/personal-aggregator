"""
render_tests.py -- classify dataset + labels -> promptfoo test cases

CLI:
  render_tests.py --dataset <file> --labels <file> --out <file>
                  [--include-silver]
                  [--only-stratum S]... [--exclude-stratum S]...
                  [--limit N] [--seed S]

Joins the JSONL dataset and the labels CSV on decision_id. Only ``human``
labels become tests by default; ``--include-silver`` also admits merge-derived
(``labeled_by=merge``) rows. Writes promptfoo test cases as YAML or JSON.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

import yaml

try:
    from clusterer_classify import labels as labels_mod
except ImportError:  # run as a script
    import labels as labels_mod


def load_dataset(path: str) -> dict[int, dict]:
    """Load JSONL dataset, keyed by decision_id."""
    out: dict[int, dict] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rec = json.loads(line)
                out[int(rec["decision_id"])] = rec
    return out


def build_test_cases(
    dataset: dict[int, dict],
    labels: dict[int, dict],
    include_silver: bool = False,
    only_strata: list[str] | None = None,
    exclude_strata: list[str] | None = None,
    limit: int | None = None,
    seed: int = 0,
) -> tuple[list[dict], int]:
    """Return (test_cases, missing_count). missing = labels absent from dataset."""
    only_strata = only_strata or []
    exclude_strata = exclude_strata or []
    allowed = {"human"} | ({"merge"} if include_silver else set())
    cases: list[dict] = []
    missing = 0
    for did in sorted(labels):
        row = labels[did]
        labeled_by = row.get("labeled_by", "")
        if labeled_by not in allowed:
            continue
        rec = dataset.get(did)
        if rec is None:
            missing += 1
            print(f"WARNING: label decision_id {did} not found in dataset", file=sys.stderr)
            continue
        strata = list(rec.get("strata") or [])
        if only_strata and not any(s in strata for s in only_strata):
            continue
        if exclude_strata and any(s in strata for s in exclude_strata):
            continue
        gold = labels_mod.parse_gold(row.get("gold", ""))
        gold_str = "new" if gold is None else ";".join(str(g) for g in gold)
        presented = list(rec.get("presented_ids") or [])
        cases.append({
            "description": f"decision {did} ({gold_str})",
            "vars": {
                "decision_id": did,
                "classifier_input": rec.get("classifier_input"),
            },
            "metadata": {
                "decision_id": did,
                "gold": gold,
                "presented_ids": presented,
                "strata": strata,
                "labeled_by": labeled_by,
                "created_thread": rec.get("created_thread"),
                "result_thread_id": rec.get("result_thread_id"),
            },
        })
    if limit is not None and len(cases) > limit:
        rng = random.Random(seed)
        keep = sorted(rng.sample(range(len(cases)), limit))
        cases = [cases[i] for i in keep]
    return cases, missing


def write_yaml(test_cases: list[dict], out_path: str) -> None:
    with open(out_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(test_cases, f, allow_unicode=True, sort_keys=False)


def write_json(test_cases: list[dict], out_path: str) -> None:
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(test_cases, f, ensure_ascii=False, indent=2)
        f.write("\n")


def main() -> None:
    p = argparse.ArgumentParser(description="Convert classify dataset + labels into promptfoo tests.")
    p.add_argument("--dataset", required=True)
    p.add_argument("--labels", required=True)
    p.add_argument("--out", required=True, help="Output file (.yaml/.yml or .json)")
    p.add_argument("--include-silver", action="store_true", help="Also include merge-derived labels")
    p.add_argument("--only-stratum", dest="only_strata", action="append", default=[], metavar="S")
    p.add_argument("--exclude-stratum", dest="exclude_strata", action="append", default=[], metavar="S")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args()

    cases, missing = build_test_cases(
        load_dataset(args.dataset),
        labels_mod.load_labels(args.labels),
        include_silver=args.include_silver,
        only_strata=args.only_strata,
        exclude_strata=args.exclude_strata,
        limit=args.limit,
        seed=args.seed,
    )
    if Path(args.out).suffix.lower() in (".yaml", ".yml"):
        write_yaml(cases, args.out)
    else:
        write_json(cases, args.out)
    print(f"wrote {len(cases)} test cases to {args.out}")
    if missing:
        print(f"WARNING: {missing} label decision_id(s) not found in dataset", file=sys.stderr)


if __name__ == "__main__":
    main()
