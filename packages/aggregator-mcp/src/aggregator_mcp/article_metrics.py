from __future__ import annotations

from datetime import datetime

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from aggregator_common.models import Article

ARTICLE_BASIS = "retained_articles_by_latest_successful_summarized_at"


def read_article_metrics(
    session: Session,
    start: datetime,
    end: datetime,
    cutoff: int | None,
    cutoff_source: str | None,
) -> dict:
    populated_entities = case(
        (func.jsonb_typeof(Article.entities) == "array", func.jsonb_array_length(Article.entities) > 0),
        else_=False,
    )
    columns = [
        func.count().label("retained_count"),
        func.count().filter(populated_entities).label("populated_count"),
        func.count(Article.importance_score).label("graded_count"),
    ]
    if cutoff is not None:
        columns.append(func.count().filter(Article.importance_score >= cutoff).label("meeting_count"))
    row = session.execute(
        select(*columns).select_from(Article).where(
            Article.summarized_at >= start,
            Article.summarized_at < end,
        )
    ).mappings().one()
    retained = row["retained_count"]
    populated = row["populated_count"]
    graded = row["graded_count"]
    meeting = row.get("meeting_count")
    return {
        "basis": ARTICLE_BASIS,
        "retained_count": retained,
        "entities": {
            "basis": ARTICLE_BASIS,
            "populated_count": populated,
            "retained_denominator": retained,
            "share": populated / retained if retained else None,
        },
        "importance": {
            "graded_denominator": graded,
            "meeting_cutoff_count": meeting,
            "cutoff": cutoff,
            "cutoff_source": cutoff_source,
            "share": meeting / graded if meeting is not None and graded else None,
        },
    }
