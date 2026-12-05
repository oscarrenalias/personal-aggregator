from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from aggregator_common.models import LlmCall

PROVIDER_BASIS = "retained_llm_calls_by_created_at"
GROUP_FIELDS = ("service", "operation", "model", "traffic")
TRAFFIC_TYPES = ("production", "shadow")


def _totals(
    attempts: int, errors: int, unpriced: int, known_cost: Decimal | None
) -> dict:
    if known_cost is None:
        pricing = "unavailable"
    else:
        pricing = "partial" if unpriced else "complete"
    return {
        "provider_attempts": attempts,
        "errors": errors,
        "known_cost_usd": float(known_cost) if known_cost is not None else None,
        "unpriced_call_count": unpriced,
        "pricing": pricing,
    }


def read_provider_metrics(session: Session, start: datetime, end: datetime) -> dict:
    traffic = case(
        (LlmCall.arm.is_(None) | (LlmCall.arm == "control"), "production"),
        else_="shadow",
    ).label("traffic")
    dimensions = (LlmCall.service, LlmCall.operation, LlmCall.model, traffic)
    rows = session.execute(
        select(
            *dimensions,
            func.count().label("attempts"),
            func.count().filter(LlmCall.status == "error").label("errors"),
            func.count().filter(LlmCall.cost_usd.is_(None)).label("unpriced"),
            func.sum(LlmCall.cost_usd).label("known_cost"),
        )
        .where(LlmCall.created_at >= start, LlmCall.created_at < end)
        .group_by(LlmCall.service, LlmCall.operation, LlmCall.model, "traffic")
        .order_by(LlmCall.service, LlmCall.operation, LlmCall.model, "traffic")
    ).mappings().all()
    groups = [
        {
            **{field: row[field] for field in GROUP_FIELDS},
            **_totals(row["attempts"], row["errors"], row["unpriced"], row["known_cost"]),
        }
        for row in rows
    ]

    def summarize(group_rows: Sequence[RowMapping]) -> dict | None:
        if not group_rows:
            return None
        costs = [row["known_cost"] for row in group_rows if row["known_cost"] is not None]
        return _totals(
            sum(row["attempts"] for row in group_rows),
            sum(row["errors"] for row in group_rows),
            sum(row["unpriced"] for row in group_rows),
            sum(costs, Decimal(0)) if costs else None,
        )

    return {
        "basis": PROVIDER_BASIS,
        "measurement_coverage": "unverified",
        "totals": summarize(rows),
        "by_traffic": {
            traffic_type: summarize([row for row in rows if row["traffic"] == traffic_type])
            for traffic_type in TRAFFIC_TYPES
        },
        "groups": groups,
    }
