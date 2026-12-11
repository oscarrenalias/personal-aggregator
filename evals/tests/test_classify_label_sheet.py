"""Tests for evals/clusterer_classify/label_sheet.py (no DB, no network)."""

import json

import openpyxl
import pytest

from clusterer_classify import label_sheet as ls
from clusterer_classify import labels as labels_mod


def _ci(presented):
    lines = ["## Article", "Title: T", "Summary: S", "Topics: a", "Entities: (none)", "",
             "## Candidate threads", "Return ..."]
    for i, (tid, title) in enumerate(presented, start=1):
        lines += ["", f"### {i}. thread_id={tid}: {title}", "Summary: x", "Known facts: (none)"]
    return "\n".join(lines)


def _rec(did, direct=None):
    return {
        "decision_id": did,
        "id": did,
        "source_name": "Src",
        "article_title": f"Art {did}",
        "article_summary": "Sum",
        "label": "attach",
        "result_thread_id": 10,
        "llm_thread_id": 10,
        "confidence": 0.77,
        "absorbed_into": 555,
        "absorbed_into_direct": direct,
        "candidates": [
            {"thread_id": 10, "rank": 1, "presented": True, "current_title": "Renamed ten"},
            {"thread_id": 11, "rank": 2, "presented": False, "current_title": "Eleven now"},
            {"thread_id": 12, "rank": 3, "presented": False, "current_title": None},
        ],
        "classifier_input": _ci([(10, "Original ten")]),
    }


@pytest.fixture
def ds(tmp_path):
    p = tmp_path / "ds.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in [_rec(1), _rec(2, direct=99), _rec(3)]) + "\n")
    return p


def _export(ds, labels, tmp_path, **kw):
    out = tmp_path / "sheet.xlsx"
    ls.main(["export", "--dataset", str(ds), "--labels", str(labels), "--out", str(out)]
            + [x for k, v in kw.items() for x in (f"--{k}", str(v))])
    return out


def _rows(path):
    ws = openpyxl.load_workbook(path).active
    return [[c.value for c in r] for r in ws.iter_rows()]


def _fill(path, values):
    wb = openpyxl.load_workbook(path)
    ws = wb.active
    for r, v in values.items():
        ws.cell(row=r, column=ls.GOLD_COL_INDEX, value=v)
    wb.save(path)


def _import(sheet, labels, ds):
    ls.main(["import", "--sheet", str(sheet), "--labels", str(labels), "--dataset", str(ds)])


def test_hidden_production_fields(ds, tmp_path):
    out = _export(ds, tmp_path / "l.csv", tmp_path)
    rows = _rows(out)
    assert rows[0] == ls.COLUMNS
    flat = json.dumps(rows)
    for hidden in ("0.77", "555", "attach", "confidence", "absorbed", "chosen"):
        assert hidden not in flat
    assert all(r[ls.GOLD_COL_INDEX - 1] in ("", None) for r in rows[1:])


def test_candidate_formatting_and_titles(ds, tmp_path):
    out = _export(ds, tmp_path / "l.csv", tmp_path)
    cands = _rows(out)[1][ls.COLUMNS.index("candidates")]
    assert cands.split("\n") == [
        "1. [P] 10: Original ten",
        "2. 11: Eleven now",
        "3. 12: ",
    ]


def test_export_filter_limit_seed(ds, tmp_path):
    labels = tmp_path / "l.csv"
    labels_mod.write_labels(labels, [
        {"decision_id": 1, "gold": "10", "labeled_by": "human", "labeled_at": "d"},
        {"decision_id": 2, "gold": "99", "labeled_by": "merge", "labeled_at": "d"},
    ])
    out = _export(ds, labels, tmp_path)
    assert sorted(r[0] for r in _rows(out)[1:]) == [2, 3]
    out2 = _export(ds, labels, tmp_path, limit=1)
    assert len(_rows(out2)) == 2


def test_round_trip_and_replace(ds, tmp_path):
    labels = tmp_path / "l.csv"
    labels_mod.write_labels(labels, [
        {"decision_id": 2, "gold": "99", "labeled_by": "merge", "labeled_at": "d"},
    ])
    out = _export(ds, labels, tmp_path)
    by_id = {r[0]: i + 1 for i, r in enumerate(_rows(out)) if i}
    _fill(out, {by_id[2]: "10; 11", by_id[3]: "NEW"})
    _import(out, labels, ds)
    got = labels_mod.load_labels(labels)
    assert got[2]["gold"] == "10;11" and got[2]["labeled_by"] == "human"
    assert got[3]["gold"] == "new" and got[3]["labeled_by"] == "human"
    assert len(got) == 2


def test_absorbed_into_direct_allowed(ds, tmp_path):
    labels = tmp_path / "l.csv"
    out = _export(ds, labels, tmp_path)
    by_id = {r[0]: i + 1 for i, r in enumerate(_rows(out)) if i}
    _fill(out, {by_id[2]: "99"})
    _import(out, labels, ds)
    assert labels_mod.load_labels(labels)[2]["gold"] == "99"


@pytest.mark.parametrize("bad", ["banana", "10;abc", "42", "99", "new;10", "1.5"])
def test_invalid_values_write_nothing(ds, tmp_path, bad, capsys):
    labels = tmp_path / "l.csv"
    labels_mod.write_labels(labels, [
        {"decision_id": 1, "gold": "10", "labeled_by": "human", "labeled_at": "d"},
    ])
    before = labels.read_text()
    out = _export(ds, tmp_path / "none.csv", tmp_path)
    by_id = {r[0]: i + 1 for i, r in enumerate(_rows(out)) if i}
    # decision 1 valid, decision 3 invalid ("99" only valid for decision 2)
    _fill(out, {by_id[1]: "11", by_id[3]: bad})
    with pytest.raises(SystemExit):
        _import(out, labels, ds)
    assert labels.read_text() == before


def test_skip_and_blank_ignored(ds, tmp_path, capsys):
    labels = tmp_path / "l.csv"
    out = _export(ds, labels, tmp_path)
    by_id = {r[0]: i + 1 for i, r in enumerate(_rows(out)) if i}
    _fill(out, {by_id[1]: "skip", by_id[2]: "  ", by_id[3]: "Skip"})
    _import(out, labels, ds)
    assert not labels.exists()
    assert "0 added, 0 replaced, 3 skipped" in capsys.readouterr().out
