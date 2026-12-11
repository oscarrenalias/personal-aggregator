"""Cluster decision retention (spec-91a10904 AC7)."""
import logging
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import sessionmaker

from aggregator_common.models import ArticleClusterDecision
from aggregator_common.retention import purge_expired_cluster_decisions
from aggregator_janitor.config import JanitorSettings
from aggregator_janitor.janitor import _run_retention


def _row(article_id: int, decided_at: datetime) -> ArticleClusterDecision:
    return ArticleClusterDecision(
        decided_at=decided_at, article_id=article_id, path="blocked", created_thread=False
    )


@pytest.fixture
def decisions(db_session):
    db_session.query(ArticleClusterDecision).delete()
    db_session.commit()
    yield db_session
    db_session.query(ArticleClusterDecision).delete()
    db_session.commit()


def test_default_is_30_and_negative_rejected():
    assert JanitorSettings().janitor_cluster_decision_retention_days == 30
    with pytest.raises(ValidationError):
        JanitorSettings(janitor_cluster_decision_retention_days=-1)


def test_purge_deletes_old_keeps_new_returns_count(decisions):
    now = datetime.now(UTC)
    decisions.add_all([
        _row(1, now - timedelta(days=31)),
        _row(2, now - timedelta(days=45)),
        _row(3, now - timedelta(days=29)),
        _row(4, now),
    ])
    decisions.commit()
    assert purge_expired_cluster_decisions(decisions, 30) == 2
    decisions.commit()
    assert sorted(r.article_id for r in decisions.query(ArticleClusterDecision)) == [3, 4]


def test_purge_returns_zero_when_nothing_expired(decisions):
    decisions.add(_row(1, datetime.now(UTC)))
    decisions.commit()
    assert purge_expired_cluster_decisions(decisions, 30) == 0
    assert decisions.query(ArticleClusterDecision).count() == 1


def test_sweep_purges_and_logs_count(decisions, db_engine, caplog):
    now = datetime.now(UTC)
    decisions.add_all([_row(1, now - timedelta(days=10)), _row(2, now - timedelta(days=1))])
    decisions.commit()
    settings = JanitorSettings(janitor_cluster_decision_retention_days=5)
    with caplog.at_level(logging.INFO, logger="aggregator_janitor.janitor"):
        _run_retention(settings, sessionmaker(bind=db_engine, autoflush=False))
    decisions.expire_all()
    assert [r.article_id for r in decisions.query(ArticleClusterDecision)] == [2]
    assert "cluster_decisions=1" in caplog.text
