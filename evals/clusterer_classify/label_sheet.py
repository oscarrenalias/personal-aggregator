"""label_sheet.py -- classify decisions <-> xlsx labelling sheet.

CLI:
  label_sheet.py export --dataset <jsonl> --labels <csv> --out <sheet.xlsx>
                        [--limit N] [--seed S]
  label_sheet.py import --sheet <sheet.xlsx> --labels <csv> --dataset <jsonl>

Export writes one row per decision that has no label yet, or only a ``merge``
(silver) label that a human should confirm. Columns: decision_id | source |
article_title | article_summary | candidates | your_gold | tags | notes.
Candidates are ``rank. [P] thread_id: title`` lines (``[P]`` = presented to the
LLM; title from ``classifier_input`` when presented, else ``current_title``).
The production label, chosen thread, confidence and absorbed_into are never
shown, to avoid biasing the labeller.

Import validates ``your_gold``: ``new``, ``skip``, or ``;``-separated integers
that appear in the decision's logged candidates or equal its
``absorbed_into_direct``. Blank and ``skip`` are ignored. Nothing is written
if any value is invalid. Valid values become ``human`` rows, replacing any
existing row for the decision. The dataset is needed on import to validate ids.
"""

from __future__ import annotations

import argparse
import datetime
import json
import random
import re
import sys

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

try:
    from clusterer_classify import labels as labels_mod
except ImportError:  # run as a script
    import labels as labels_mod

COLUMNS = [
    "decision_id",
    "source",
    "article_title",
    "article_summary",
    "candidates",
    "your_gold",
    "tags",
    "notes",
]
GOLD_COL_INDEX = COLUMNS.index("your_gold") + 1
GOLD_FILL = PatternFill(start_color="FFFFE0", end_color="FFFFE0", fill_type="solid")
COL_WIDTHS = {
    "decision_id": 12,
    "source": 24,
    "article_title": 40,
    "article_summary": 60,
    "candidates": 80,
    "your_gold": 20,
    "tags": 20,
    "notes": 40,
}
DEFAULT_SEED = 42

_PRESENTED_TITLE_RE = re.compile(r"^### \d+\. thread_id=(\d+): (.*)$")


class ImportError_(Exception):
    """Raised when the sheet contains invalid values."""


def load_dataset(path: str) -> dict[int, dict]:
    out: dict[int, dict] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rec = json.loads(line)
                out[int(rec["decision_id"])] = rec
    return out


def presented_titles(classifier_input: str | None) -> dict[int, str]:
    """Map thread_id -> title from the ``### N. thread_id=ID: title`` headings."""
    titles: dict[int, str] = {}
    for line in (classifier_input or "").split("\n"):
        m = _PRESENTED_TITLE_RE.match(line)
        if m:
            titles[int(m.group(1))] = m.group(2)
    return titles


def format_candidates(record: dict) -> str:
    titles = presented_titles(record.get("classifier_input"))
    cands = sorted(
        record.get("candidates") or [],
        key=lambda c: (c.get("rank") is None, c.get("rank") or 0),
    )
    lines = []
    for c in cands:
        tid = c["thread_id"]
        if c.get("presented"):
            title = titles.get(tid) or c.get("current_title") or ""
            marker = "[P] "
        else:
            title = c.get("current_title") or ""
            marker = ""
        lines.append(f"{c.get('rank')}. {marker}{tid}: {title}")
    return "\n".join(lines)


def select_records(
    dataset: dict[int, dict], labels: dict[int, dict], seed: int, limit: int | None
) -> list[dict]:
    recs = []
    for did in sorted(dataset):
        row = labels.get(did)
        if row is None or (row.get("labeled_by") or "").strip() == "merge":
            recs.append(dataset[did])
    random.Random(seed).shuffle(recs)
    return recs[:limit] if limit is not None else recs


def write_workbook(records: list[dict], out_path: str) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Labels"
    for i, name in enumerate(COLUMNS, start=1):
        c = ws.cell(row=1, column=i, value=name)
        c.font = Font(bold=True)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.cell(row=1, column=GOLD_COL_INDEX).fill = GOLD_FILL
    ws.freeze_panes = "A2"
    for r, rec in enumerate(records, start=2):
        values = [
            rec["decision_id"],
            rec.get("source_name") or "",
            rec.get("article_title") or "",
            rec.get("article_summary") or "",
            format_candidates(rec),
            "",
            "",
            "",
        ]
        for i, v in enumerate(values, start=1):
            ws.cell(row=r, column=i, value=v).alignment = Alignment(
                wrap_text=True, vertical="top"
            )
        ws.cell(row=r, column=GOLD_COL_INDEX).fill = GOLD_FILL
    for i, name in enumerate(COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = COL_WIDTHS[name]
    wb.save(out_path)


def validate_gold(value: str, record: dict) -> str:
    """Return the normalised gold string or raise ValueError."""
    v = value.strip()
    if v.lower() == "new":
        return "new"
    allowed = {c["thread_id"] for c in (record.get("candidates") or [])}
    direct = record.get("absorbed_into_direct")
    if direct is not None:
        allowed.add(direct)
    ids: list[int] = []
    for part in v.split(";"):
        part = part.strip()
        if not re.fullmatch(r"\d+", part):
            raise ValueError(f"invalid gold value {value!r}")
        ids.append(int(part))
    bad = [i for i in ids if i not in allowed]
    if bad:
        raise ValueError(f"thread id(s) {bad} not among candidates of this decision")
    return ";".join(str(i) for i in ids)


def _cell(row: tuple, idx: int | None) -> str:
    if idx is None or idx >= len(row) or row[idx] is None:
        return ""
    return str(row[idx]).strip()


def read_sheet(sheet: str, dataset: dict[int, dict]) -> tuple[list[dict], int]:
    """Parse and validate. Returns (human rows, n_skipped). Raises ImportError_."""
    wb = openpyxl.load_workbook(sheet, read_only=True, data_only=True)
    try:
        ws = wb.active
        assert ws is not None
        header = next(ws.iter_rows(min_row=1, max_row=1, values_only=True))
        idx: dict[str, int] = {}
        for i, h in enumerate(header):
            if h is not None:
                idx[str(h).strip().lower()] = i
        if "decision_id" not in idx or "your_gold" not in idx:
            raise ImportError_("could not find required columns (decision_id, your_gold)")
        today = datetime.date.today().isoformat()
        rows: list[dict] = []
        errors: list[str] = []
        skipped = 0
        for n, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            raw_id = _cell(row, idx["decision_id"])
            if not raw_id:
                continue
            gold = _cell(row, idx["your_gold"])
            if not gold or gold.lower() == "skip":
                skipped += 1
                continue
            try:
                did = int(float(raw_id))
            except ValueError:
                errors.append(f"row {n}: invalid decision_id {raw_id!r}")
                continue
            rec = dataset.get(did)
            if rec is None:
                errors.append(f"row {n}: decision {did} not in dataset")
                continue
            try:
                norm = validate_gold(gold, rec)
            except ValueError as e:
                errors.append(f"row {n}: {e}")
                continue
            rows.append(
                {
                    "decision_id": did,
                    "gold": norm,
                    "tags": _cell(row, idx.get("tags")),
                    "notes": _cell(row, idx.get("notes")),
                    "labeled_by": "human",
                    "labeled_at": today,
                }
            )
        if errors:
            raise ImportError_("\n".join(errors))
        return rows, skipped
    finally:
        wb.close()


def cmd_export(args: argparse.Namespace) -> None:
    dataset = load_dataset(args.dataset)
    labels = labels_mod.load_labels(args.labels)
    records = select_records(dataset, labels, args.seed, args.limit)
    write_workbook(records, args.out)
    print(f"wrote {len(records)} rows to {args.out}")


def cmd_import(args: argparse.Namespace) -> None:
    dataset = load_dataset(args.dataset)
    try:
        new_rows, skipped = read_sheet(args.sheet, dataset)
    except ImportError_ as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    existing = labels_mod.load_labels(args.labels)
    added = replaced = 0
    for row in new_rows:
        if row["decision_id"] in existing:
            replaced += 1
        else:
            added += 1
        existing[row["decision_id"]] = row
    if new_rows:
        labels_mod.write_labels(args.labels, list(existing.values()))
    print(f"{added} added, {replaced} replaced, {skipped} skipped")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="classify label sheet tools")
    sub = parser.add_subparsers(dest="command")
    e = sub.add_parser("export", help="Export decisions to an xlsx sheet.")
    e.add_argument("--dataset", required=True)
    e.add_argument("--labels", required=True)
    e.add_argument("--out", required=True)
    e.add_argument("--limit", type=int, default=None, metavar="N")
    e.add_argument("--seed", type=int, default=DEFAULT_SEED, metavar="S")
    i = sub.add_parser("import", help="Import gold values from a filled sheet.")
    i.add_argument("--sheet", required=True)
    i.add_argument("--labels", required=True)
    i.add_argument("--dataset", required=True, help="Dataset JSONL (to validate thread ids)")
    args = parser.parse_args(argv)
    if args.command == "export":
        cmd_export(args)
    elif args.command == "import":
        cmd_import(args)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
