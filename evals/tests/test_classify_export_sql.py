"""DB-free static tests for evals/clusterer_classify/export.sql."""

import re
from pathlib import Path

SQL_PATH = Path(__file__).parent.parent / "clusterer_classify" / "export.sql"

FORBIDDEN_KEYWORDS = {
    "SET", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "TRUNCATE",
    "ALTER", "GRANT", "BEGIN", "COMMIT", "ROLLBACK", "COPY",
}

EXPECTED_KEYS = {
    "id", "decided_at", "article_id", "source_id", "source_name", "label",
    "llm_thread_id", "result_thread_id", "created_thread", "chosen_rank",
    "confidence", "pool_size", "presented_count", "candidates",
    "classifier_input", "prompt_variant", "model",
    "current_title", "first_seen", "absorbed_into", "absorbed_into_direct",
}


def _stripped() -> str:
    sql = SQL_PATH.read_text(encoding="utf-8")
    sql = re.sub(r"--[^\n]*", "", sql)
    return re.sub(r"/\*.*?\*/", "", sql, flags=re.DOTALL)


def test_sql_file_exists():
    assert SQL_PATH.exists()


def test_no_forbidden_keywords():
    tokens = {t.upper() for t in re.findall(r"\b\w+\b", _stripped())}
    for kw in FORBIDDEN_KEYWORDS:
        assert kw not in tokens, f"Forbidden keyword {kw!r} in export.sql"
    assert "read_only" not in _stripped()


def test_single_statement_starting_with_with():
    sql = _stripped().strip()
    assert re.match(r"^(WITH|SELECT)\b", sql, re.IGNORECASE)
    assert sql.count(";") == 1 and sql.endswith(";")


def test_expected_keys_present():
    sql = _stripped()
    for key in EXPECTED_KEYS:
        assert f"'{key}'" in sql, f"Key {key!r} missing from export.sql"


def test_filters_and_recursion():
    sql = _stripped()
    assert "path = 'llm'" in sql
    assert "interval '30 days'" in sql
    assert re.search(r"WITH\s+RECURSIVE|\bchain\s+AS", sql, re.IGNORECASE)
    assert "outcome = 'merged'" in sql


def test_no_articles_join():
    tokens = re.findall(r"\b\w+\b", _stripped().lower())
    assert "articles" not in tokens
