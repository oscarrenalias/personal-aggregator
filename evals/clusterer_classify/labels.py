"""Shared CSV helpers for classify labels (``labels/classify-labels.csv``).

Columns: decision_id,gold,tags,notes,labeled_by,labeled_at. ``gold`` is ``new`` or a
``;``-separated list of thread IDs. ``labeled_by`` is ``human`` or ``merge``.
"""

from __future__ import annotations

import csv
from pathlib import Path

FIELDNAMES = ["decision_id", "gold", "tags", "notes", "labeled_by", "labeled_at"]


def load_labels(path: str | Path) -> dict[int, dict]:
    """Return {decision_id: row}. Missing file -> {}. Last row per decision wins."""
    p = Path(path)
    if not p.exists():
        return {}
    out: dict[int, dict] = {}
    with open(p, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            raw = (row.get("decision_id") or "").strip()
            if not raw:
                continue
            out[int(raw)] = {k: (row.get(k) or "") for k in FIELDNAMES}
            out[int(raw)]["decision_id"] = int(raw)
    return out


def parse_gold(gold: str) -> list[int] | None:
    """``new`` -> None; ``1;2`` -> [1, 2]."""
    gold = (gold or "").strip()
    if gold == "new" or not gold:
        return None
    return [int(x) for x in gold.split(";") if x.strip()]


def write_labels(path: str | Path, rows: list[dict]) -> None:
    """Rewrite the whole file, sorted by decision_id."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES, extrasaction="ignore")
        w.writeheader()
        for row in sorted(rows, key=lambda r: int(r["decision_id"])):
            w.writerow({k: row.get(k, "") for k in FIELDNAMES})


def append_labels(path: str | Path, rows: list[dict]) -> None:
    """Append rows, writing the header when the file is missing or empty."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    need_header = not p.exists() or p.stat().st_size == 0
    with open(p, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES, extrasaction="ignore")
        if need_header:
            w.writeheader()
        for row in rows:
            w.writerow({k: row.get(k, "") for k in FIELDNAMES})
