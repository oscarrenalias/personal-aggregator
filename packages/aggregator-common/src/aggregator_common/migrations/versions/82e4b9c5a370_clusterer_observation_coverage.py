"""Store clusterer observation coverage independently of merge decisions.

Revision ID: 82e4b9c5a370
Revises: 71d3a8b4926f
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "82e4b9c5a370"
down_revision: Union[str, None] = "71d3a8b4926f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "clusterer_observation_coverage",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("started_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("ended_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("heartbeat_interval_seconds", sa.Integer(), nullable=False),
        sa.CheckConstraint("started_at <= ended_at", name="ck_clusterer_observation_coverage_bounds"),
        sa.CheckConstraint("heartbeat_interval_seconds > 0", name="ck_clusterer_observation_coverage_cadence"),
    )
    op.create_index(
        "ix_clusterer_observation_coverage_started_at", "clusterer_observation_coverage", ["started_at"]
    )
    op.create_index(
        "ix_clusterer_observation_coverage_ended_at", "clusterer_observation_coverage", ["ended_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_clusterer_observation_coverage_ended_at", table_name="clusterer_observation_coverage")
    op.drop_index("ix_clusterer_observation_coverage_started_at", table_name="clusterer_observation_coverage")
    op.drop_table("clusterer_observation_coverage")
