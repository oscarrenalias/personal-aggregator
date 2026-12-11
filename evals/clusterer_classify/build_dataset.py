"""
Export output -> frozen, stratified JSONL dataset for clusterer classify evals.

Usage:
    python build_dataset.py --out <file> [--per-stratum N=60] [--seed S=0] < export.jsonl

Reads export.sql output (one JSON object per line) from stdin and writes a
dataset keyed by ``decision_id``. Each record carries the export fields plus
``presented_ids``, ``article_title`` / ``article_summary`` (parsed from the
``## Article`` block of ``classifier_input``) and ``strata``.

Strata: merge_split (all), near_miss / low_confidence / attach (up to N each),
random (N uniform). A decision may carry several strata. Sampling is
deterministic for a given seed and input. Refuses to overwrite an existing file.

``--labels <csv>`` appends ``labeled_by=merge`` rows (gold = ``absorbed_into_direct``) for
merge_split records whose keep thread existed at decision time and that have no label yet.
"""

import argparse
import datetime
import json
import random
import sys
from pathlib import Path

try:
    from clusterer_classify import labels as labels_mod
except ImportError:  # run as a script
    import labels as labels_mod

NEAR_MISS_THRESHOLD = 0.35
LOW_CONFIDENCE_THRESHOLD = 0.6
STRATUM_ORDER = ["merge_split", "near_miss", "low_confidence", "attach", "random"]


def _placeholder_to_none(text: str | None, placeholder: str) -> str | None:
    if text is None:
        return None
    text = text.strip()
    if not text or text == placeholder:
        return None
    return text


def parse_article(classifier_input: str | None) -> tuple[str | None, str | None]:
    """Return (title, summary) parsed from the ``## Article`` block."""
    if not isinstance(classifier_input, str):
        return None, None
    lines = classifier_input.split("\n")
    in_article = False
    title: str | None = None
    summary_lines: list[str] | None = None
    for line in lines:
        if not in_article:
            if line.strip() == "## Article":
                in_article = True
            continue
        if summary_lines is not None:
            if line.startswith("Topics: "):
                break
            summary_lines.append(line)
            continue
        if line.startswith("Title: ") and title is None:
            title = line[len("Title: "):]
        elif line.startswith("Summary: "):
            summary_lines = [line[len("Summary: "):]]
        elif line.startswith("## "):
            break
    summary = "\n".join(summary_lines) if summary_lines is not None else None
    return (
        _placeholder_to_none(title, "(no title)"),
        _placeholder_to_none(summary, "(no summary)"),
    )


def presented_ids(record: dict) -> list[int]:
    cands = record.get("candidates") or []
    return [c["thread_id"] for c in cands if c.get("presented")]


def _max_presented_score(record: dict) -> float | None:
    scores = [
        c.get("composite_score")
        for c in (record.get("candidates") or [])
        if c.get("presented") and c.get("composite_score") is not None
    ]
    return max(scores) if scores else None


def _eligible(record: dict) -> dict[str, bool]:
    created = bool(record.get("created_thread"))
    top = _max_presented_score(record)
    conf = record.get("confidence")
    return {
        "merge_split": record.get("absorbed_into") is not None,
        "near_miss": created and top is not None and top >= NEAR_MISS_THRESHOLD,
        "low_confidence": conf is not None and conf < LOW_CONFIDENCE_THRESHOLD,
        "attach": not created,
        "random": True,
    }


def build_records(rows: list[dict], per_stratum: int, seed: int) -> list[dict]:
    """Assign strata and sample. Returns records sorted by decision_id."""
    by_id: dict[int, dict] = {}
    for row in rows:
        by_id[row["id"]] = row  # last occurrence wins
    ordered = [by_id[k] for k in sorted(by_id)]

    eligible = {s: [] for s in STRATUM_ORDER}
    for row in ordered:
        for stratum, ok in _eligible(row).items():
            if ok:
                eligible[stratum].append(row["id"])

    tags: dict[int, list[str]] = {}
    for stratum in STRATUM_ORDER:
        ids = eligible[stratum]
        if stratum == "merge_split" or len(ids) <= per_stratum:
            chosen = ids
        else:
            rng = random.Random(f"{seed}:{stratum}")
            chosen = rng.sample(ids, per_stratum)
        for did in chosen:
            tags.setdefault(did, []).append(stratum)

    out = []
    for did in sorted(tags):
        row = by_id[did]
        title, summary = parse_article(row.get("classifier_input"))
        record = dict(row)
        record["decision_id"] = did
        record["presented_ids"] = presented_ids(row)
        record["article_title"] = title
        record["article_summary"] = summary
        record["strata"] = tags[did]
        out.append(record)
    return out


def _parse_ts(value) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return ts


def _keep_existed(record: dict, keep_id: int, first_seen) -> bool:
    """True if the keep thread existed at decision time."""
    if any(c.get("thread_id") == keep_id for c in record.get("candidates") or []):
        return True
    seen, decided = _parse_ts(first_seen), _parse_ts(record.get("decided_at"))
    return seen is not None and decided is not None and seen < decided


def silver_rows(records: list[dict], existing: dict[int, dict], today: str) -> list[dict]:
    """Merge-derived rows for merge_split records without any label yet."""
    rows = []
    for rec in records:
        did = rec["decision_id"]
        if did in existing:
            continue
        direct = rec.get("absorbed_into_direct")
        if "merge_split" not in rec.get("strata", []) or not isinstance(direct, dict):
            continue
        keep_id = direct.get("thread_id")
        if keep_id is None or not _keep_existed(rec, keep_id, direct.get("first_seen")):
            continue
        rows.append({
            "decision_id": did,
            "gold": str(keep_id),
            "tags": "",
            "notes": "",
            "labeled_by": "merge",
            "labeled_at": today,
        })
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build a frozen stratified dataset from classify export.sql output."
    )
    parser.add_argument("--out", required=True, help="Output JSONL file path")
    parser.add_argument("--per-stratum", type=int, default=60)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--labels",
        help="Labels CSV; append merge-derived silver rows (never overwrites existing rows)",
    )
    args = parser.parse_args(argv)

    out_path = Path(args.out)
    if out_path.exists():
        print(
            f"error: output file already exists: {out_path}\n"
            "Datasets are immutable; choose a new filename.",
            file=sys.stderr,
        )
        sys.exit(1)

    rows = []
    for lineno, raw in enumerate(sys.stdin.read().splitlines(), start=1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError as exc:
            print(f"error: line {lineno}: invalid JSON: {exc}", file=sys.stderr)
            sys.exit(1)
        if not isinstance(row, dict) or not isinstance(row.get("id"), int):
            print(f"error: line {lineno}: record must be an object with integer id", file=sys.stderr)
            sys.exit(1)
        rows.append(row)

    records = build_records(rows, args.per_stratum, args.seed)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "x", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    print(f"wrote {out_path} ({len(records)} records from {len(rows)} decisions)")
    if args.labels:
        existing = labels_mod.load_labels(args.labels)
        today = datetime.date.today().isoformat()
        new_rows = silver_rows(records, existing, today)
        if new_rows:
            labels_mod.append_labels(args.labels, new_rows)
        print(f"appended {len(new_rows)} merge labels to {args.labels}")


if __name__ == "__main__":
    main()
