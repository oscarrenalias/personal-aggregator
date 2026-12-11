import uuid
from datetime import datetime
from enum import Enum as PyEnum
from typing import List, Optional

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Date, Enum, Float, ForeignKey, Index, Integer, Numeric, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION, JSONB, TIMESTAMP, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.schema import Identity


class ThreadStatus(PyEnum):
    active = "active"
    dormant = "dormant"
    archived = "archived"


class ThreadTier(PyEnum):
    must_know = "must_know"
    worth_tracking = "worth_tracking"
    deep_read = "deep_read"
    low_noise = "low_noise"


class ClassificationLabel(PyEnum):
    new_thread = "new_thread"
    same_thread_new_fact = "same_thread_new_fact"
    same_thread_new_angle = "same_thread_new_angle"
    same_thread_duplicate = "same_thread_duplicate"
    same_thread_background_only = "same_thread_background_only"
    correction_or_clarification = "correction_or_clarification"
    related_new_thread = "related_new_thread"
    irrelevant_or_low_value = "irrelevant_or_low_value"


# Postgres enum type declared here; Python-level enum and state machine live in state.py
article_status_type = Enum(
    "pending_processing",
    "pending_ranking",
    "ready",
    "failed_processing",
    "failed_ranking",
    "skipped",
    name="article_status",
)

thread_status_type = Enum("active", "dormant", "archived", name="thread_status")

thread_tier_type = Enum("must_know", "worth_tracking", "deep_read", "low_noise", name="thread_tier")

classification_label_type = Enum(
    "new_thread",
    "same_thread_new_fact",
    "same_thread_new_angle",
    "same_thread_duplicate",
    "same_thread_background_only",
    "correction_or_clarification",
    "related_new_thread",
    "irrelevant_or_low_value",
    name="classification_label",
)


class Base(DeclarativeBase):
    pass


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    feed_url: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    refresh_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default="3600")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    next_check_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    etag: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_modified: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    default_image_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class Article(Base):
    __tablename__ = "articles"
    __table_args__ = (UniqueConstraint("source_id", "dedup_key", name="uq_articles_source_dedup"),)

    # Identity / dedup
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    source_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("sources.id"), nullable=False)
    dedup_key: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(article_status_type, nullable=False)

    # Claim / failure
    claimed_by: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Raw (retriever)
    raw_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    feed_title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    feed_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    feed_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    feed_published_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    comments_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    retrieved_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)

    # Processed (processor)
    clean_title: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    clean_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    excerpt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    author: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    header_image_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    word_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    language: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    processed_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    search_vector: Mapped[Optional[str]] = mapped_column(TSVECTOR, nullable=True)

    # LLM (summarize-rank)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    topics: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    entities: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    importance_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    importance_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    llm_meta: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    summarized_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)

    # Categorization
    categories: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Interaction (web)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    read_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    is_saved: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    is_hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    # Thread clustering
    thread_membership: Mapped[Optional["ThreadMembership"]] = relationship(
        "ThreadMembership", back_populates="article", uselist=False
    )


class Category(Base):
    __tablename__ = "categories"
    __table_args__ = (UniqueConstraint("name", name="uq_categories_name"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class InterestProfile(Base):
    __tablename__ = "interest_profile"
    __table_args__ = (CheckConstraint("id", name="ck_interest_profile_singleton"),)

    id: Mapped[bool] = mapped_column(Boolean, primary_key=True, server_default="true")
    profile_text: Mapped[str] = mapped_column(Text, nullable=False, server_default="''")
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class Brief(Base):
    __tablename__ = "briefs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    claimed_by: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    period_start: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    generated_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    headline: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    intro: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    origin: Mapped[str] = mapped_column(Text, nullable=False, server_default="auto")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    topics: Mapped[List["BriefTopic"]] = relationship(
        "BriefTopic", back_populates="brief", cascade="all, delete-orphan", order_by="BriefTopic.position"
    )


class BriefTopic(Base):
    __tablename__ = "brief_topics"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    brief_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("briefs.id", ondelete="CASCADE"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    headline: Mapped[str] = mapped_column(Text, nullable=False)
    what_happened: Mapped[str] = mapped_column(Text, nullable=False)
    why_it_matters: Mapped[str] = mapped_column(Text, nullable=False)
    historical_context: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    topic_refs: Mapped[list] = mapped_column("refs", JSONB, nullable=False, server_default="[]")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    brief: Mapped["Brief"] = relationship("Brief", back_populates="topics")


class Thread(Base):
    __tablename__ = "threads"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    representative_title: Mapped[str] = mapped_column(Text, nullable=False)
    rolling_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    known_facts: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    first_seen: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    last_updated: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(thread_status_type, nullable=False, server_default="active")
    source_list: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    source_diversity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    novelty_label: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tier: Mapped[Optional[str]] = mapped_column(thread_tier_type, nullable=True)
    tier_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    relevance_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    novelty_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    importance_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    diversity_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    time_sensitivity_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    deltas: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    relevance_gate_hash: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    relevance_gate_pass: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    surfaced: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    top_grade: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    dismissed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    last_viewed_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    known_facts_condensed_len: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    members: Mapped[List["ThreadMembership"]] = relationship(
        "ThreadMembership", back_populates="thread", cascade="all, delete-orphan"
    )


class ThreadMembership(Base):
    __tablename__ = "thread_memberships"
    __table_args__ = (UniqueConstraint("article_id", name="uq_thread_memberships_article_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    thread_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("threads.id", ondelete="CASCADE"), nullable=False)
    article_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("articles.id"), nullable=False)
    classification_label: Mapped[Optional[str]] = mapped_column(classification_label_type, nullable=True)
    new_facts: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    suppressed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    assigned_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)

    thread: Mapped["Thread"] = relationship("Thread", back_populates="members")
    article: Mapped["Article"] = relationship("Article", back_populates="thread_membership")


class ClusterState(Base):
    """Singleton control row for the thread clustering worker.

    Mechanism: the worker poll loop checks ``recluster_requested`` every cycle.
    To trigger a full recluster pass, callers upsert this row with
    ``recluster_requested=True``.  The worker atomically reads and clears the
    flag in one statement::

        UPDATE cluster_state
           SET recluster_requested = false
         WHERE recluster_requested = true
         RETURNING *

    Because the UPDATE is atomic, concurrent callers can safely enqueue without
    losing a signal, and the worker never processes the same request twice.
    """

    __tablename__ = "cluster_state"
    __table_args__ = (CheckConstraint("id", name="ck_cluster_state_singleton"),)

    id: Mapped[bool] = mapped_column(Boolean, primary_key=True, server_default="true")
    recluster_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    requested_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    dirty: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    last_consolidated_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class ThreadMergeVerdict(Base):
    __tablename__ = "thread_merge_verdicts"

    # keep_id < absorb_id enforced by convention; PK is composite
    keep_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("threads.id", ondelete="CASCADE"), primary_key=True
    )
    absorb_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("threads.id", ondelete="CASCADE"), primary_key=True
    )
    keep_last_updated: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    absorb_last_updated: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)


class ThreadMergeDecision(Base):
    """A committed observation for one canonically ordered pair in a merge pass."""

    __tablename__ = "thread_merge_decisions"
    __table_args__ = (
        Index("ix_thread_merge_decisions_decided_at", "decided_at"),
        UniqueConstraint("pass_id", "keep_id", "absorb_id", name="uq_thread_merge_decisions_pass_pair"),
        CheckConstraint("keep_id < absorb_id", name="ck_thread_merge_decisions_ordered_pair"),
        CheckConstraint(
            "(method = 'title' AND outcome = 'merged') OR "
            "(method = 'cache' AND outcome = 'skipped') OR "
            "(method = 'llm' AND outcome IN "
            "('merged', 'not_same_story', 'transport_error', 'malformed_response'))",
            name="ck_thread_merge_decisions_method_outcome",
        ),
        CheckConstraint(
            "method <> 'llm' OR (candidate_score IS NOT NULL AND merge_floor IS NOT NULL "
            "AND prompt_variant IS NOT NULL AND model IS NOT NULL)",
            name="ck_thread_merge_decisions_llm_context",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    pass_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    # Historical IDs survive deletion of either thread.
    keep_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    absorb_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    candidate_score: Mapped[Optional[float]] = mapped_column(DOUBLE_PRECISION, nullable=True)
    merge_floor: Mapped[Optional[float]] = mapped_column(DOUBLE_PRECISION, nullable=True)
    prompt_variant: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    model: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class ArticleClusterDecision(Base):
    """One clusterer grouping decision for an article, with its candidate pool.

    No foreign keys: historical IDs survive thread merges, deletion and article purges.
    """

    __tablename__ = "article_cluster_decisions"
    __table_args__ = (
        Index("ix_article_cluster_decisions_decided_at", "decided_at"),
        Index("ix_article_cluster_decisions_article_id", "article_id"),
        Index("ix_article_cluster_decisions_result_thread_id", "result_thread_id"),
        CheckConstraint(
            "path IN ('blocked', 'dedup', 'llm', 'llm_error')",
            name="ck_article_cluster_decisions_path",
        ),
        CheckConstraint(
            "path NOT IN ('blocked', 'dedup') OR (candidates IS NULL AND classifier_input IS NULL "
            "AND pool_size IS NULL AND presented_count IS NULL)",
            name="ck_article_cluster_decisions_no_candidates",
        ),
        CheckConstraint(
            "path NOT IN ('blocked', 'llm_error') OR (label IS NULL AND result_thread_id IS NULL)",
            name="ck_article_cluster_decisions_no_outcome",
        ),
        CheckConstraint(
            "error IS NULL OR path = 'llm_error'",
            name="ck_article_cluster_decisions_error_path",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    decided_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    article_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    llm_thread_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    result_thread_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    created_thread: Mapped[bool] = mapped_column(Boolean, nullable=False)
    chosen_rank: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    confidence: Mapped[Optional[float]] = mapped_column(DOUBLE_PRECISION, nullable=True)
    pool_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    presented_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    candidates: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    classifier_input: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    prompt_variant: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    model: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class ClustererObservationCoverage(Base):
    """Writer-observed UTC interval [started_at, ended_at), independent of decisions.

    Equal bounds represent the first observation before any time span is covered.
    """

    __tablename__ = "clusterer_observation_coverage"
    __table_args__ = (
        Index("ix_clusterer_observation_coverage_started_at", "started_at"),
        Index("ix_clusterer_observation_coverage_ended_at", "ended_at"),
        CheckConstraint("started_at <= ended_at", name="ck_clusterer_observation_coverage_bounds"),
        CheckConstraint("heartbeat_interval_seconds > 0", name="ck_clusterer_observation_coverage_cadence"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    ended_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    heartbeat_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False)


class LlmCall(Base):
    __tablename__ = "llm_calls"
    __table_args__ = (
        Index("ix_llm_calls_created_at", "created_at"),
        Index("ix_llm_calls_service_created_at", "service", "created_at"),
        Index("ix_llm_calls_experiment_arm", "experiment", "arm", "service", "operation", "ref_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    service: Mapped[str] = mapped_column(Text, nullable=False)
    operation: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cached_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_usd: Mapped[Optional[float]] = mapped_column(Numeric(precision=12, scale=8), nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    error_type: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    finish_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    num_tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    tool_names: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    ref_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    request_id: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    prompt_preview: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    prompt_hash: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    experiment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    arm: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reasoning_effort: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reasoning_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class LlmShadowResult(Base):
    __tablename__ = "llm_shadow_results"
    __table_args__ = (
        UniqueConstraint("experiment", "service", "operation", "ref_id", "arm", name="uq_llm_shadow_results_item_arm"),
        Index("ix_llm_shadow_results_experiment_service_operation", "experiment", "service", "operation"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    experiment: Mapped[str] = mapped_column(Text, nullable=False)
    service: Mapped[str] = mapped_column(Text, nullable=False)
    operation: Mapped[str] = mapped_column(Text, nullable=False)
    ref_id: Mapped[str] = mapped_column(Text, nullable=False)
    arm: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_hash: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    output: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    raw_output: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    request_ids: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)


class PodcastEpisode(Base):
    __tablename__ = "podcast_episodes"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    date: Mapped[datetime] = mapped_column(Date, nullable=False)
    origin: Mapped[str] = mapped_column(Text, nullable=False, server_default="auto")
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    episode_theme: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    artwork_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    script_json: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    audio_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    audio_size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    duration_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    llm_model: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tts_model: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tts_voice: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    claimed_by: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    generated_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
