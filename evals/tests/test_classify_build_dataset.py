"""Tests for evals/clusterer_classify/build_dataset.py (no DB, no network)."""

import io
import json

import pytest

from clusterer_classify import build_dataset as bd


def _input(title="T", summary="S"):
    return f"## Article\nTitle: {title}\nSummary: {summary}\nTopics: a, b\nEntities: (none)\n"


def _row(i, created=False, conf=0.9, scores=(0.1,), absorbed=None, ci=None):
    return {
        "id": i,
        "created_thread": created,
        "confidence": conf,
        "absorbed_into": absorbed,
        "candidates": [
            {"thread_id": 1000 + n, "rank": n + 1, "composite_score": s, "presented": True}
            for n, s in enumerate(scores)
        ]
        + [{"thread_id": 9999, "rank": 50, "composite_score": 0.9, "presented": False}],
        "classifier_input": ci if ci is not None else _input(),
    }


def test_parse_multiline_summary():
    ci = "## Article\nTitle: Hello\nSummary: line one\nline two\n\nline four\nTopics: x\nEntities: y"
    assert bd.parse_article(ci) == ("Hello", "line one\nline two\n\nline four")


def test_parse_placeholders():
    ci = _input("(no title)", "(no summary)")
    assert bd.parse_article(ci) == (None, None)


def test_parse_missing_or_non_string():
    assert bd.parse_article(None) == (None, None)
    assert bd.parse_article("nothing here") == (None, None)


def test_strata_assignment():
    rows = [
        _row(1, created=True, scores=(0.2, 0.4)),  # near_miss
        _row(2, created=True, scores=(0.2,)),  # none but random
        _row(3, conf=0.5),  # low_confidence + attach
        _row(4, created=True, absorbed={"thread_id": 5}),  # merge_split
        _row(5, created=False, scores=(0.9,)),  # attach; unpresented 0.9 ignored for near_miss
    ]
    recs = {r["decision_id"]: r for r in bd.build_records(rows, per_stratum=100, seed=0)}
    assert recs[1]["strata"] == ["near_miss", "random"]
    assert recs[2]["strata"] == ["random"]
    assert recs[3]["strata"] == ["low_confidence", "attach", "random"]
    assert recs[4]["strata"] == ["merge_split", "random"]
    assert recs[5]["strata"] == ["attach", "random"]
    assert recs[1]["presented_ids"] == [1000, 1001]
    assert recs[1]["article_title"] == "T"


def test_near_miss_ignores_unpresented_high_score():
    rows = [_row(1, created=True, scores=(0.1,))]
    assert "near_miss" not in bd.build_records(rows, 10, 0)[0]["strata"]


def test_caps_and_merge_split_keep_all():
    rows = [_row(i, absorbed={"thread_id": 1}, created=True) for i in range(1, 11)]
    rows += [_row(i) for i in range(11, 41)]  # 30 attach
    recs = bd.build_records(rows, per_stratum=5, seed=1)
    count = lambda s: sum(s in r["strata"] for r in recs)
    assert count("merge_split") == 10
    assert count("attach") == 5
    assert count("random") == 5


def test_deterministic_per_seed():
    rows = [_row(i) for i in range(1, 200)]
    a = bd.build_records(rows, 10, 3)
    b = bd.build_records(list(reversed(rows)), 10, 3)
    assert a == b
    c = bd.build_records(rows, 10, 4)
    assert [r["decision_id"] for r in a] != [r["decision_id"] for r in c]


def test_main_writes_and_refuses_overwrite(tmp_path, monkeypatch, capsys):
    out = tmp_path / "sub" / "ds.jsonl"
    data = "\n".join(json.dumps(_row(i)) for i in range(1, 4)) + "\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(data))
    bd.main(["--out", str(out), "--per-stratum", "2"])
    lines = [json.loads(l) for l in out.read_text().splitlines()]
    assert lines and all({"presented_ids", "article_title", "article_summary", "strata"} <= r.keys() for r in lines)
    before = out.read_text()
    monkeypatch.setattr("sys.stdin", io.StringIO(data))
    with pytest.raises(SystemExit) as exc:
        bd.main(["--out", str(out)])
    assert exc.value.code == 1
    assert out.read_text() == before


# --- merge-derived silver labels -------------------------------------------

from clusterer_classify import labels as lb  # noqa: E402


def _merge_row(i, direct, final, decided="2026-11-10T00:00:00+00:00", cands=()):
    r = _row(i, created=True, absorbed={"thread_id": final, "first_seen": "2026-11-01T00:00:00+00:00"})
    r["decided_at"] = decided
    r["absorbed_into_direct"] = direct
    r["candidates"] = [{"thread_id": t, "rank": 1, "composite_score": 0.5, "presented": True} for t in cands]
    return r


def _run(tmp_path, rows, labels_path, monkeypatch):
    out = tmp_path / "ds.jsonl"
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(json.dumps(r) for r in rows)))
    bd.main(["--out", str(out), "--labels", str(labels_path)])
    return lb.load_labels(labels_path)


def test_silver_uses_direct_across_chain(tmp_path, monkeypatch):
    row = _merge_row(
        1,
        direct={"thread_id": 50, "first_seen": "2026-11-01T00:00:00+00:00"},
        final=40,
    )
    got = _run(tmp_path, [row], tmp_path / "l.csv", monkeypatch)
    assert got[1]["gold"] == "50"
    assert got[1]["labeled_by"] == "merge"


def test_silver_skips_postdated_keep(tmp_path, monkeypatch):
    row = _merge_row(
        1,
        direct={"thread_id": 50, "first_seen": "2026-11-20T00:00:00+00:00"},
        final=50,
    )
    assert _run(tmp_path, [row], tmp_path / "l.csv", monkeypatch) == {}


def test_silver_keep_in_candidates_even_if_postdated(tmp_path, monkeypatch):
    row = _merge_row(
        1,
        direct={"thread_id": 50, "first_seen": "2026-11-20T00:00:00+00:00"},
        final=50,
        cands=(50,),
    )
    assert _run(tmp_path, [row], tmp_path / "l.csv", monkeypatch)[1]["gold"] == "50"


def test_silver_never_overwrites_human(tmp_path, monkeypatch):
    path = tmp_path / "l.csv"
    lb.write_labels(
        path,
        [{"decision_id": 1, "gold": "new", "tags": "", "notes": "", "labeled_by": "human", "labeled_at": "2026-11-01"}],
    )
    rows = [
        _merge_row(1, {"thread_id": 50, "first_seen": "2026-11-01T00:00:00+00:00"}, 50),
        _merge_row(2, {"thread_id": 51, "first_seen": "2026-11-01T00:00:00+00:00"}, 51),
    ]
    got = _run(tmp_path, rows, path, monkeypatch)
    assert got[1]["labeled_by"] == "human" and got[1]["gold"] == "new"
    assert got[2]["labeled_by"] == "merge"
