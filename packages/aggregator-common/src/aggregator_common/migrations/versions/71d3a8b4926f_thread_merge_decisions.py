"""Store durable thread merge decisions.

Revision ID: 71d3a8b4926f
Revises: d6e7f8a9b0c1
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "71d3a8b4926f"
down_revision: Union[str, None] = "d6e7f8a9b0c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "thread_merge_decisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("pass_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("decided_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("keep_id", sa.BigInteger(), nullable=False),
        sa.Column("absorb_id", sa.BigInteger(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("candidate_score", postgresql.DOUBLE_PRECISION(), nullable=True),
        sa.Column("merge_floor", postgresql.DOUBLE_PRECISION(), nullable=True),
        sa.Column("prompt_variant", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.UniqueConstraint("pass_id", "keep_id", "absorb_id", name="uq_thread_merge_decisions_pass_pair"),
        sa.CheckConstraint("keep_id < absorb_id", name="ck_thread_merge_decisions_ordered_pair"),
        sa.CheckConstraint(
            "(method = 'title' AND outcome = 'merged') OR "
            "(method = 'cache' AND outcome = 'skipped') OR "
            "(method = 'llm' AND outcome IN "
            "('merged', 'not_same_story', 'transport_error', 'malformed_response'))",
            name="ck_thread_merge_decisions_method_outcome",
        ),
        sa.CheckConstraint(
            "method <> 'llm' OR (candidate_score IS NOT NULL AND merge_floor IS NOT NULL "
            "AND prompt_variant IS NOT NULL AND model IS NOT NULL)",
            name="ck_thread_merge_decisions_llm_context",
        ),
    )
    op.create_index("ix_thread_merge_decisions_decided_at", "thread_merge_decisions", ["decided_at"])


def downgrade() -> None:
    op.drop_index("ix_thread_merge_decisions_decided_at", table_name="thread_merge_decisions")
    op.drop_table("thread_merge_decisions")
