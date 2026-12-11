#!/usr/bin/env python3
"""
report.py <results.json> [--exclude-stratum S]... [--only-stratum S]...

Reads a promptfoo eval JSON output file and prints, for clusterer.classify:

1. One row per prompt x provider: n, accuracy, count and rate of wrong_split,
   false_attach, wrong_thread and parse_error, prod_agree (share of cases whose
   effective outcome equals the logged production outcome) and the
   gold_not_presented count. Rows are sorted by accuracy descending.
2. A per-stratum accuracy table (prompt x provider x stratum).

Rates whose denominator is zero are null (printed as "n/a"). Warns when silver
(labeled_by=merge) cases are included.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Optional

BAD_CLASSES = ("wrong_split", "false_attach", "wrong_thread", "parse_error")
NULL = "n/a"


def _load_results(path: Path) -> list[dict]:
    data = json.loads(path.read_text())
    field = data.get("results", [])
    if isinstance(field, dict):
        return field.get("results") or []
    if isinstance(field, list):
        return field
    return []


def _metadata(result: dict) -> dict:
    tc = result.get("testCase") or {}
    return tc.get("metadata") or result.get("metadata") or {}


def _strata(meta: dict) -> list[str]:
    raw = meta.get("strata") or []
    if isinstance(raw, str):
        raw = raw.replace(",", ";").split(";")
    return [str(s).strip().lower() for s in raw if str(s).strip()]


def _grading(result: dict) -> dict:
    return result.get("gradingResult") or {}


def _named(result: dict) -> dict:
    g = _grading(result)
    return g.get("namedScores") or g.get("named_scores") or {}


def _assert_meta(result: dict, key: str) -> Any:
    """Look up an assertion metadata key.

    promptfoo leaves gradingResult.metadata empty; the assertion's metadata is
    under gradingResult.componentResults[*].metadata.
    """
    g = _grading(result)
    top = g.get("metadata") or {}
    if key in top:
        return top[key]
    for comp in g.get("componentResults") or []:
        m = (comp or {}).get("metadata") or {}
        if key in m:
            return m[key]
    return None


def _outcome(result: dict) -> str:
    """Outcome class for a result; falls back to named scores."""
    named = _named(result)
    for cls in ("correct",) + BAD_CLASSES:
        if int(named.get(cls, 0) or 0):
            return cls
    return _assert_meta(result, "outcome") or "parse_error"


def _effective(result: dict) -> Optional[str]:
    eff = _assert_meta(result, "effective_outcome")
    return None if eff is None else str(eff)


def _prod_outcome(meta: dict) -> Optional[str]:
    """'new' if production created a thread, else the thread id it attached to."""
    if meta.get("created_thread"):
        return "new"
    rid = meta.get("result_thread_id")
    return None if rid is None else str(rid)


def _rate(num: int, den: int) -> Optional[float]:
    return num / den if den else None


def _fmt_rate(r: Optional[float]) -> str:
    return NULL if r is None else f"{round(r * 100)}%"


def aggregate(
    results: list[dict],
    only_strata: set[str] = frozenset(),
    exclude_strata: set[str] = frozenset(),
) -> tuple[list[dict], list[dict], bool]:
    """Return (rows, stratum_rows, has_silver)."""
    has_silver = any(_metadata(r).get("labeled_by") == "merge" for r in results)
    agg: dict[tuple, dict[str, int]] = defaultdict(
        lambda: {"n": 0, "correct": 0, "gnp": 0, "prod_n": 0, "prod_agree": 0,
                 **{c: 0 for c in BAD_CLASSES}}
    )
    strat: dict[tuple, dict[str, int]] = defaultdict(lambda: {"n": 0, "correct": 0})
    seen: set[tuple] = set()

    for r in results:
        meta = _metadata(r)
        strata = _strata(meta)
        if only_strata and not only_strata.issubset(strata):
            continue
        if exclude_strata and exclude_strata.intersection(strata):
            continue
        prompt = (r.get("prompt") or {}).get("label") or ""
        provider = (r.get("provider") or {}).get("label") or ""
        did = meta.get("decision_id") or ((r.get("testCase") or {}).get("vars") or {}).get("decision_id")
        if did is not None:
            key = (prompt, provider, str(did), int(r.get("repeatIndex", 0) or 0))
            if key in seen:
                continue
            seen.add(key)

        outcome = _outcome(r)
        a = agg[(prompt, provider)]
        a["n"] += 1
        if outcome == "correct":
            a["correct"] += 1
        else:
            a[outcome] += 1
        if int(_named(r).get("gold_not_presented", 0) or 0) or _assert_meta(r, "gold_not_presented"):
            a["gnp"] += 1
        prod = _prod_outcome(meta)
        if prod is not None:
            a["prod_n"] += 1
            if _effective(r) == prod:
                a["prod_agree"] += 1
        for s in strata:
            st = strat[(prompt, provider, s)]
            st["n"] += 1
            st["correct"] += outcome == "correct"

    rows = []
    for (prompt, provider), a in agg.items():
        n = a["n"]
        row: dict[str, Any] = {
            "prompt": prompt, "provider": provider, "n": n,
            "correct": a["correct"], "accuracy": _rate(a["correct"], n),
        }
        for c in BAD_CLASSES:
            row[c] = a[c]
            row[f"{c}_rate"] = _rate(a[c], n)
        row["prod_agree"] = _rate(a["prod_agree"], a["prod_n"])
        row["gold_not_presented"] = a["gnp"]
        rows.append(row)
    rows.sort(key=lambda x: (-(x["accuracy"] if x["accuracy"] is not None else -1),
                             x["prompt"], x["provider"]))

    srows = [
        {"prompt": p, "provider": pr, "stratum": s, "n": v["n"],
         "correct": v["correct"], "accuracy": _rate(v["correct"], v["n"])}
        for (p, pr, s), v in strat.items()
    ]
    srows.sort(key=lambda x: (x["stratum"], -(x["accuracy"] if x["accuracy"] is not None else -1),
                              x["prompt"], x["provider"]))
    return rows, srows, has_silver


def _table(headers: list[str], body: list[list[str]]) -> list[str]:
    w = [max([len(h)] + [len(r[i]) for r in body]) for i, h in enumerate(headers)]
    fmt = lambda vals: "  ".join(v.ljust(w[i]) for i, v in enumerate(vals))  # noqa: E731
    head = fmt(headers)
    return [head, "-" * len(head)] + [fmt(r) for r in body]


def render(rows: list[dict], srows: list[dict], has_silver: bool) -> str:
    out: list[str] = []
    if has_silver:
        out.append(
            "WARNING: silver (labeled_by=merge) cases are included in the results; "
            "accuracy may be inflated."
        )
    if not rows:
        out.append("(no results after filtering)")
        return "\n".join(out)
    headers = ["prompt", "provider", "n", "accuracy"]
    for c in BAD_CLASSES:
        headers += [c, f"{c}_rate"]
    headers += ["prod_agree", "gold_not_presented"]
    body = []
    for r in rows:
        line = [r["prompt"], r["provider"], str(r["n"]), _fmt_rate(r["accuracy"])]
        for c in BAD_CLASSES:
            line += [str(r[c]), _fmt_rate(r[f"{c}_rate"])]
        line += [_fmt_rate(r["prod_agree"]), str(r["gold_not_presented"])]
        body.append(line)
    out += _table(headers, body)
    out += ["", "Accuracy by stratum"]
    out += _table(
        ["stratum", "prompt", "provider", "n", "correct", "accuracy"],
        [[s["stratum"], s["prompt"], s["provider"], str(s["n"]), str(s["correct"]),
          _fmt_rate(s["accuracy"])] for s in srows],
    )
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Print classify score tables from a promptfoo eval JSON output file."
    )
    parser.add_argument("results_file", metavar="results.json")
    parser.add_argument("--exclude-stratum", action="append", dest="exclude", default=[])
    parser.add_argument("--only-stratum", action="append", dest="only", default=[])
    args = parser.parse_args()

    path = Path(args.results_file)
    if not path.exists():
        print(f"error: file not found: {path}", file=sys.stderr)
        sys.exit(1)
    results = _load_results(path)
    if not results:
        print("warning: no results found in file", file=sys.stderr)
    rows, srows, silver = aggregate(
        results, {s.lower() for s in args.only}, {s.lower() for s in args.exclude}
    )
    print(render(rows, srows, silver))


if __name__ == "__main__":
    main()
