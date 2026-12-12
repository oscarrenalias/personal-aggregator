from typing import List, Optional

from pydantic import Field, field_validator, model_validator

from aggregator_common.config import Settings as BaseSettings
from aggregator_common.experiment import PROMPT_VARIANTS
from aggregator_common.llm_params import REASONING_EFFORTS


def _validate_reasoning_effort(v: object, setting_name: str) -> Optional[str]:
    if v is None or v == "":
        return None
    if not isinstance(v, str):
        raise ValueError(
            f"{setting_name}='{v}' is not valid; "
            f"valid values: {sorted(REASONING_EFFORTS)}"
        )
    if v not in REASONING_EFFORTS:
        raise ValueError(
            f"{setting_name}='{v}' is not valid; "
            f"valid values: {sorted(REASONING_EFFORTS)}"
        )
    return v


class ClustererSettings(BaseSettings):
    clusterer_poll_interval_seconds: int = Field(60, description="Seconds between scheduler poll cycles")
    clusterer_candidate_window_hours_fast: int = Field(
        48,
        description=(
            "Recent/older boundary on the fast path: threads active within this many hours are "
            "candidates unconditionally; older ones (up to the extended window) need the score gate"
        ),
    )
    clusterer_candidate_window_hours_extended: int = Field(
        120,
        description="Outer fast-path candidate window in hours; must be >= CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST",
    )
    clusterer_extended_candidate_min_score: float = Field(
        0.15,
        ge=0.0,
        le=1.0,
        description="Minimum score gate for candidate threads older than the fast window but within the extended window",
    )
    clusterer_candidate_window_days_slow: int = Field(7, description="Days of history for slow-path candidate selection")
    clusterer_max_candidate_threads: int = Field(10, description="Maximum candidate threads per clustering run")
    clusterer_entity_overlap_threshold: float = Field(0.2, description="Minimum entity overlap ratio to consider articles related")
    clusterer_topic_overlap_threshold: float = Field(0.2, description="Minimum topic overlap ratio to consider articles related")
    clusterer_fts_similarity_threshold: float = Field(0.1, description="Minimum FTS similarity score to consider articles related")
    clusterer_llm_model: str = Field("gpt-4.1", description="LLM model for cluster reasoning")
    clusterer_llm_max_output_tokens: int = Field(512, description="Maximum output tokens for LLM calls")
    clusterer_llm_temperature: float = Field(0.0, description="LLM sampling temperature")
    clusterer_llm_timeout_seconds: int = Field(30, description="LLM call timeout in seconds")
    clusterer_claim_lease_seconds: int = Field(600, description="Work-claim lease duration in seconds")
    clusterer_dormant_age_days: int = Field(7, description="Days before an inactive thread is considered dormant")
    clusterer_archive_age_days: int = Field(30, description="Days before a dormant thread is archived")
    clusterer_batch_size: int = Field(20, description="Maximum articles processed per clustering cycle")
    clusterer_title_jaccard_threshold: float = Field(0.7, description="Minimum token Jaccard similarity to treat two titles as near-duplicates")

    # Decision telemetry: logging only, never affects which candidates are presented
    clusterer_decision_log_pool_size: int = Field(
        20,
        ge=1,
        description="Number of scored candidates logged in grouping decision telemetry (log-only; does not affect candidate selection)",
    )

    # Diversity saturation (used in scoring)
    clusterer_diversity_saturation_n: int = Field(4, description="Source count at which diversity score saturates (diminishing returns beyond this)")

    # Thread merging settings
    clusterer_merge_similarity_floor: float = Field(0.35, description="Minimum similarity score required to consider merging two threads")
    clusterer_max_merge_checks: int = Field(20, description="Maximum candidate thread pairs checked for merging per cycle")

    # Consolidation throttle
    clusterer_consolidation_min_interval_minutes: int = Field(
        10,
        description="Minimum minutes between consolidation passes; explicit recluster bypasses this floor",
    )

    # Thread lifecycle settings
    clusterer_thread_view_max_age_days: int = Field(7, description="Maximum age in days for threads shown in the default thread view")

    # Feed section title blocklist — generic RSS section headings that should not be used as thread titles
    clusterer_section_title_blocklist: List[str] = Field(
        default_factory=lambda: ["top stories", "home", "homepage", "latest", "news", "breaking news"],
        description="RSS section/category titles that are too generic to use as thread titles and should be ignored",
    )

    # Surface gate settings
    clusterer_surface_min_grade: int = Field(80, description="Minimum top_grade (0–100) for a single-source thread to surface on its own")
    clusterer_surface_min_sources: int = Field(2, description="Minimum distinct sources required to surface a thread")
    clusterer_surface_min_members: int = Field(3, description="Minimum article members required to surface a thread")

    # Classifier candidate limit
    clusterer_max_classifier_candidates: int = Field(5, description="Maximum candidate threads passed to the LLM classifier per article")

    # Incremental merge and verdict cache feature flags
    clusterer_incremental_merge: bool = Field(True, description="Only re-evaluate thread pairs that changed since the last consolidation pass")
    clusterer_merge_verdict_cache: bool = Field(True, description="Cache per-pair LLM merge verdicts in the database to avoid redundant LLM calls")

    # Recency window for full (non-incremental) consolidation passes
    clusterer_merge_candidate_window_days: int = Field(
        7,
        description="Maximum age in days for threads considered as merge candidates in a full consolidation pass; threads older than this are excluded from the O(n²) pair scoring (explicit recluster bypasses this window)",
    )

    # Known-facts consolidation (bounding the append-only bullet list)
    clusterer_max_known_facts: int = Field(
        40,
        description="Cap on total stored known_facts bullets per thread; threads exceeding this are condensed during the periodic consolidation pass",
    )
    clusterer_known_facts_keep_recent: int = Field(
        20,
        description="Number of most-recent known_facts bullets kept verbatim when condensing; older facts are LLM-summarised",
    )
    clusterer_max_facts_consolidations: int = Field(
        5,
        description="Maximum number of threads whose known_facts are condensed per consolidation cycle, bounding per-cycle LLM cost",
    )
    clusterer_facts_condensed_target_ratio: float = Field(
        0.6,
        description=(
            "Hysteresis ratio: after condensation the total fact list targets "
            "this fraction of CLUSTERER_MAX_KNOWN_FACTS (e.g. 0.6 × 40 = 24), "
            "creating a gap before re-triggering. Must be < 1.0. "
            "Combined with a hard truncate after condensation."
        ),
    )

    # Prompt variant selectors — switch to 'v2' at cutover; default 'v1' = today's prompts
    clusterer_classify_prompt_variant: str = Field("v1", description="Prompt variant for clusterer.classify; validated against PROMPT_VARIANTS at startup")
    clusterer_merge_prompt_variant: str = Field("v1", description="Prompt variant for clusterer.merge; validated against PROMPT_VARIANTS at startup")

    # Per-operation LLM settings for classify (None = fall back to shared clusterer_llm_* value)
    clusterer_classify_llm_model: Optional[str] = Field(None, description="LLM model for classify; falls back to CLUSTERER_LLM_MODEL when unset")
    clusterer_classify_llm_max_output_tokens: Optional[int] = Field(None, description="Max output tokens for classify; falls back to CLUSTERER_LLM_MAX_OUTPUT_TOKENS when unset")
    clusterer_classify_llm_reasoning_effort: Optional[str] = Field(None, description="Reasoning effort for classify; None = standard sampling")

    # Per-operation LLM settings for merge
    clusterer_merge_llm_model: Optional[str] = Field(None, description="LLM model for merge; falls back to CLUSTERER_LLM_MODEL when unset")
    clusterer_merge_llm_max_output_tokens: int = Field(128, description="Max output tokens for merge (today's hard-coded value)")
    clusterer_merge_llm_reasoning_effort: Optional[str] = Field(None, description="Reasoning effort for merge; None = standard sampling")

    # Per-operation LLM settings for consolidate_facts (None = fall back to shared clusterer_llm_* value)
    clusterer_facts_llm_model: Optional[str] = Field(None, description="LLM model for consolidate_facts; falls back to CLUSTERER_LLM_MODEL when unset")
    clusterer_facts_llm_max_output_tokens: Optional[int] = Field(None, description="Max output tokens for facts; falls back to CLUSTERER_LLM_MAX_OUTPUT_TOKENS when unset")
    clusterer_facts_llm_reasoning_effort: Optional[str] = Field(None, description="Reasoning effort for consolidate_facts; None = standard sampling")

    @field_validator("clusterer_classify_prompt_variant")
    @classmethod
    def validate_classify_prompt_variant(cls, v: str) -> str:
        valid = PROMPT_VARIANTS["clusterer.classify"]
        if v not in valid:
            raise ValueError(f"CLUSTERER_CLASSIFY_PROMPT_VARIANT='{v}' is not valid; valid values: {sorted(valid)}")
        return v

    @field_validator("clusterer_merge_prompt_variant")
    @classmethod
    def validate_merge_prompt_variant(cls, v: str) -> str:
        valid = PROMPT_VARIANTS["clusterer.merge"]
        if v not in valid:
            raise ValueError(f"CLUSTERER_MERGE_PROMPT_VARIANT='{v}' is not valid; valid values: {sorted(valid)}")
        return v

    @field_validator("clusterer_classify_llm_reasoning_effort", mode="before")
    @classmethod
    def validate_classify_effort(cls, v: object) -> Optional[str]:
        return _validate_reasoning_effort(v, "CLUSTERER_CLASSIFY_LLM_REASONING_EFFORT")

    @field_validator("clusterer_merge_llm_reasoning_effort", mode="before")
    @classmethod
    def validate_merge_effort(cls, v: object) -> Optional[str]:
        return _validate_reasoning_effort(v, "CLUSTERER_MERGE_LLM_REASONING_EFFORT")

    @field_validator("clusterer_facts_llm_reasoning_effort", mode="before")
    @classmethod
    def validate_facts_effort(cls, v: object) -> Optional[str]:
        return _validate_reasoning_effort(v, "CLUSTERER_FACTS_LLM_REASONING_EFFORT")

    @model_validator(mode="after")
    def _resolve_per_op_fallbacks(self) -> "ClustererSettings":
        if self.clusterer_candidate_window_hours_extended < self.clusterer_candidate_window_hours_fast:
            raise ValueError(
                "CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED "
                f"({self.clusterer_candidate_window_hours_extended}) must be >= "
                f"CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST ({self.clusterer_candidate_window_hours_fast})"
            )
        if self.clusterer_classify_llm_model is None:
            object.__setattr__(self, "clusterer_classify_llm_model", self.clusterer_llm_model)
        if self.clusterer_classify_llm_max_output_tokens is None:
            object.__setattr__(self, "clusterer_classify_llm_max_output_tokens", self.clusterer_llm_max_output_tokens)
        if self.clusterer_merge_llm_model is None:
            object.__setattr__(self, "clusterer_merge_llm_model", self.clusterer_llm_model)
        if self.clusterer_facts_llm_model is None:
            object.__setattr__(self, "clusterer_facts_llm_model", self.clusterer_llm_model)
        if self.clusterer_facts_llm_max_output_tokens is None:
            object.__setattr__(self, "clusterer_facts_llm_max_output_tokens", self.clusterer_llm_max_output_tokens)
        return self
