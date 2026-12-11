"""Execute evals/clusterer_classify/export.sql against Postgres in a READ ONLY transaction."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

SQL_PATH = Path(__file__).resolve().parents[3] / "evals" / "clusterer_classify" / "export.sql"
NOW = datetime.now(timezone.utc)
T_OLD = NOW - timedelta(days=100)


def _thread(conn, tid, title, first_seen):
    conn.execute(
        text(
            "INSERT INTO threads (id, representative_title, first_seen, last_updated) "
            "OVERRIDING SYSTEM VALUE VALUES (:id, :t, :fs, :fs)"
        ),
        {"id": tid, "t": title, "fs": first_seen},
    )


def _merge(conn, pass_id, keep, absorb, when, outcome="merged"):
    conn.execute(
        text(
            "INSERT INTO thread_merge_decisions (pass_id, decided_at, keep_id, absorb_id, method, outcome) "
            "VALUES (CAST(:p AS uuid), :d, :k, :a, 'title', :o)"
        ),
        {"p": pass_id, "d": when, "k": keep, "a": absorb, "o": outcome},
    )


def _decision(conn, did, **kw):
    row = {
        "id": did, "decided_at": NOW - timedelta(days=1), "article_id": did * 10, "source_id": 1,
        "path": "llm", "label": "new_thread", "llm_thread_id": None, "result_thread_id": None,
        "created_thread": False, "chosen_rank": None, "confidence": None, "pool_size": None,
        "presented_count": None, "candidates": None, "classifier_input": "input %d" % did,
        "prompt_variant": "v1", "model": "m",
    }
    row.update(kw)
    if row["candidates"] is not None:
        row["candidates"] = json.dumps(row["candidates"])
    conn.execute(
        text(
            "INSERT INTO article_cluster_decisions (id, decided_at, article_id, source_id, path, label, "
            "llm_thread_id, result_thread_id, created_thread, chosen_rank, confidence, pool_size, "
            "presented_count, candidates, classifier_input, prompt_variant, model) "
            "OVERRIDING SYSTEM VALUE VALUES (:id, :decided_at, :article_id, :source_id, :path, :label, "
            ":llm_thread_id, :result_thread_id, :created_thread, :chosen_rank, :confidence, :pool_size, "
            ":presented_count, CAST(:candidates AS jsonb), :classifier_input, :prompt_variant, :model)"
        ),
        row,
    )


@pytest.fixture
def exported(db_engine, clean_db):
    with db_engine.connect() as conn:
        conn.execute(text("DELETE FROM article_cluster_decisions"))
        conn.execute(text("DELETE FROM thread_merge_decisions"))
        conn.execute(
            text("INSERT INTO sources (id, name, feed_url) OVERRIDING SYSTEM VALUE VALUES (1, 'Feed One', 'https://x/f')")
        )
        _thread(conn, 2, "Final survivor", T_OLD)
        _thread(conn, 7, "Live candidate", T_OLD + timedelta(days=1))
        # thread 5 (direct keep) and 10 (absorbed) deleted; 999 deleted candidate
        p1, p2 = (
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002",
        )
        _merge(conn, p1, 5, 10, NOW - timedelta(days=5))
        _merge(conn, p2, 2, 5, NOW - timedelta(days=3))
        cands = [
            {"thread_id": 7, "rank": 1, "composite_score": 0.5},
            {"thread_id": 999, "rank": 2, "composite_score": 0.4},
        ]
        # 1: created thread 10, absorbed 10->5->2
        _decision(conn, 1, created_thread=True, result_thread_id=10, candidates=cands,
                  pool_size=2, presented_count=2)
        # 2: created thread 20, never merged
        _decision(conn, 2, created_thread=True, result_thread_id=20, candidates=cands)
        # 3: attach, null candidates
        _decision(conn, 3, label="attach", result_thread_id=7, chosen_rank=1, confidence=0.9)
        # 4: dedup path excluded; 5: too old; 6: llm_error excluded
        _decision(conn, 4, path="dedup", label=None, classifier_input=None, prompt_variant=None, model=None)
        _decision(conn, 5, decided_at=NOW - timedelta(days=45))
        _decision(conn, 6, path="llm_error", label=None)
        conn.commit()

    sql = SQL_PATH.read_text(encoding="utf-8")
    with db_engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        rows = conn.exec_driver_sql(sql).fetchall()
        # A write in the same transaction must be rejected, proving it is read only.
        with pytest.raises(DBAPIError):
            conn.execute(text("DELETE FROM article_cluster_decisions"))
        conn.rollback()
    return {r[0]["id"]: r[0] for r in rows}


def test_filters_path_and_age(exported):
    assert sorted(exported) == [1, 2, 3]


def test_section2_fields(exported):
    rec = exported[1]
    for key in ("id", "decided_at", "article_id", "source_id", "source_name", "label", "llm_thread_id",
                "result_thread_id", "created_thread", "chosen_rank", "confidence", "pool_size",
                "presented_count", "candidates", "classifier_input", "prompt_variant", "model",
                "absorbed_into", "absorbed_into_direct"):
        assert key in rec
    assert rec["source_name"] == "Feed One"
    assert rec["result_thread_id"] == 10 and rec["created_thread"] is True
    assert rec["classifier_input"] == "input 1"


def test_candidates_enriched_and_deleted_thread_null(exported):
    c = exported[1]["candidates"]
    assert [x["thread_id"] for x in c] == [7, 999]
    assert c[0]["current_title"] == "Live candidate" and c[0]["first_seen"] is not None
    assert c[0]["composite_score"] == 0.5
    assert c[1]["current_title"] is None and c[1]["first_seen"] is None


def test_chained_merge_direct_and_final(exported):
    rec = exported[1]
    # direct keep thread 5 was itself deleted; final survivor is 2
    assert rec["absorbed_into_direct"]["thread_id"] == 5
    assert rec["absorbed_into_direct"]["current_title"] is None
    assert rec["absorbed_into_direct"]["first_seen"] is None
    assert rec["absorbed_into"]["thread_id"] == 2
    assert rec["absorbed_into"]["current_title"] == "Final survivor"
    assert rec["absorbed_into"]["first_seen"] is not None


def test_unmerged_and_null_candidates(exported):
    assert exported[2]["absorbed_into"] is None and exported[2]["absorbed_into_direct"] is None
    assert exported[3]["candidates"] == []
    assert exported[3]["absorbed_into"] is None
