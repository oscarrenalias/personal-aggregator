"""Store per-article clusterer grouping decisions.

Revision ID: a1c4e7d90b23
Revises: 82e4b9c5a370
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "a1c4e7d90b23"
down_revision: Union[str, None] = "82e4b9c5a370"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # No foreign keys: historical IDs survive thread merges/deletion and article purges.
    op.create_table(
        "article_cluster_decisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("decided_at", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("article_id", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=True),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("llm_thread_id", sa.BigInteger(), nullable=True),
        sa.Column("result_thread_id", sa.BigInteger(), nullable=True),
        sa.Column("created_thread", sa.Boolean(), nullable=False),
        sa.Column("chosen_rank", sa.Integer(), nullable=True),
        sa.Column("confidence", postgresql.DOUBLE_PRECISION(), nullable=True),
        sa.Column("pool_size", sa.Integer(), nullable=True),
        sa.Column("presented_count", sa.Integer(), nullable=True),
        sa.Column("candidates", postgresql.JSONB(), nullable=True),
        sa.Column("classifier_input", sa.Text(), nullable=True),
        sa.Column("prompt_variant", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "path IN ('blocked', 'dedup', 'llm', 'llm_error')",
            name="ck_article_cluster_decisions_path",
        ),
        sa.CheckConstraint(
            "path NOT IN ('blocked', 'dedup') OR (candidates IS NULL AND classifier_input IS NULL "
            "AND pool_size IS NULL AND presented_count IS NULL)",
            name="ck_article_cluster_decisions_no_candidates",
        ),
        sa.CheckConstraint(
            "path NOT IN ('blocked', 'llm_error') OR (label IS NULL AND result_thread_id IS NULL)",
            name="ck_article_cluster_decisions_no_outcome",
        ),
        sa.CheckConstraint(
            "error IS NULL OR path = 'llm_error'",
            name="ck_article_cluster_decisions_error_path",
        ),
    )
    op.create_index("ix_article_cluster_decisions_decided_at", "article_cluster_decisions", ["decided_at"])
    op.create_index("ix_article_cluster_decisions_article_id", "article_cluster_decisions", ["article_id"])
    op.create_index("ix_article_cluster_decisions_result_thread_id", "article_cluster_decisions", ["result_thread_id"])


def downgrade() -> None:
    op.drop_index("ix_article_cluster_decisions_result_thread_id", table_name="article_cluster_decisions")
    op.drop_index("ix_article_cluster_decisions_article_id", table_name="article_cluster_decisions")
    op.drop_index("ix_article_cluster_decisions_decided_at", table_name="article_cluster_decisions")
    op.drop_table("article_cluster_decisions")
