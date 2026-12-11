"""Migration + CHECK-constraint tests for article_cluster_decisions (spec-91a10904 AC1)."""
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

_PACKAGE_ROOT = Path(__file__).parent.parent
_ALEMBIC_INI = _PACKAGE_ROOT / "alembic.ini"
_MIGRATIONS_DIR = _PACKAGE_ROOT / "src" / "aggregator_common" / "migrations"
_REV = "a1c4e7d90b23"
_TABLE = "article_cluster_decisions"


def _ensure_docker_host() -> None:
    if "DOCKER_HOST" in os.environ:
        return
    if Path("/var/run/docker.sock").exists():
        os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
        return
    orbstack = Path.home() / ".orbstack" / "run" / "docker.sock"
    if orbstack.exists():
        os.environ["DOCKER_HOST"] = f"unix://{orbstack}"
        return
    raise RuntimeError("No Docker socket found. Ensure Docker or OrbStack is running.")


@pytest.fixture(scope="module")
def migrated():
    from testcontainers.postgres import PostgresContainer

    _ensure_docker_host()
    with PostgresContainer("postgres:16") as postgres:
        db_url = postgres.get_connection_url().replace("postgresql+psycopg2://", "postgresql+psycopg://")
        cfg = Config(str(_ALEMBIC_INI))
        cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
        cfg.set_main_option("sqlalchemy.url", db_url)
        old = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = db_url
        try:
            command.upgrade(cfg, "head")
            engine = create_engine(db_url)
            yield cfg, engine
            engine.dispose()
        finally:
            if old is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = old


def _insert(engine, **overrides):
    values = {
        "decided_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "article_id": 1,
        "path": "llm",
        "created_thread": False,
    }
    values.update(overrides)
    cols = ", ".join(values)
    params = ", ".join(f":{k}" for k in values)
    with engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO {_TABLE} ({cols}) VALUES ({params})"),
            {k: (None if v is None else v) for k, v in values.items()},
        )


def _rejected(engine, **overrides):
    with pytest.raises(IntegrityError):
        _insert(engine, **overrides)


def test_table_columns_indexes_and_no_foreign_keys(migrated):
    _, engine = migrated
    inspector = inspect(engine)
    cols = {c["name"] for c in inspector.get_columns(_TABLE)}
    assert cols == {
        "id", "decided_at", "article_id", "source_id", "path", "label", "llm_thread_id",
        "result_thread_id", "created_thread", "chosen_rank", "confidence", "pool_size",
        "presented_count", "candidates", "classifier_input", "prompt_variant", "model", "error",
    }
    index_cols = {tuple(i["column_names"]) for i in inspector.get_indexes(_TABLE)}
    assert {("decided_at",), ("article_id",), ("result_thread_id",)} <= index_cols
    assert inspector.get_foreign_keys(_TABLE) == []


def test_invalid_path_rejected(migrated):
    _rejected(migrated[1], path="bogus")


@pytest.mark.parametrize("path", ["blocked", "dedup"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("candidates", "[]"),
        ("classifier_input", "msg"),
        ("pool_size", 3),
        ("presented_count", 2),
    ],
)
def test_blocked_dedup_reject_llm_fields(migrated, path, field, value):
    _, engine = migrated
    if field == "candidates":
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        f"INSERT INTO {_TABLE} (decided_at, article_id, path, created_thread, candidates)"
                        " VALUES (now(), 1, :p, false, CAST('[]' AS jsonb))"
                    ),
                    {"p": path},
                )
    else:
        _rejected(engine, path=path, **{field: value})


@pytest.mark.parametrize("field,value", [("label", "new_thread"), ("result_thread_id", 5)])
def test_blocked_and_llm_error_reject_outcome_fields(migrated, field, value):
    _, engine = migrated
    _rejected(engine, path="blocked", **{field: value})
    _rejected(engine, path="llm_error", **{field: value})


@pytest.mark.parametrize("path", ["blocked", "dedup", "llm"])
def test_error_only_allowed_on_llm_error(migrated, path):
    _rejected(migrated[1], path=path, error="boom")


def test_valid_rows_for_each_path(migrated):
    _, engine = migrated
    _insert(engine, path="blocked")
    _insert(engine, path="dedup", label="same_thread_duplicate", result_thread_id=3)
    _insert(
        engine, path="llm", label="new_thread", result_thread_id=4, created_thread=True,
        pool_size=3, presented_count=2, classifier_input="msg", confidence=0.8,
    )
    _insert(engine, path="llm_error", pool_size=3, presented_count=2, classifier_input="msg", error="timeout: x")
    with engine.connect() as conn:
        paths = {r[0] for r in conn.execute(text(f"SELECT path FROM {_TABLE}"))}
    assert {"blocked", "dedup", "llm", "llm_error"} <= paths


def test_downgrade_and_reupgrade(migrated):
    cfg, engine = migrated
    command.downgrade(cfg, "-1")
    assert _TABLE not in inspect(engine).get_table_names()
    command.upgrade(cfg, "head")
    assert _TABLE in inspect(engine).get_table_names()
