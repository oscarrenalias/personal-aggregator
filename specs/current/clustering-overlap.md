# clustering-overlap

## Requirement: Normalised entity overlap
<!-- source: spec-499532a1 -->
The clusterer SHALL compare entities after `normalize_entity`, which applies NFKC, casefold, whitespace collapse and surrounding-punctuation removal, and drops a leading "the ". Merge candidate scoring SHALL use the union of entities from each thread's 3 most recent member articles.

### Scenario: Case and spacing differences still overlap
- **WHEN** thread A's latest members have entity `"NVIDIA"` and thread B's have `" Nvidia "`
- **THEN** their entity overlap counts the shared entity

### Scenario: Empty after normalisation is dropped
- **WHEN** an entity is `"  ''  "` or `"—"`
- **THEN** `normalize_entity` yields `""` and it is not added to the entity set

### Scenario: Merge scoring uses recent members
- **WHEN** a thread's latest article has no entities, but one of its previous two members has `["Jensen Huang"]`
- **THEN** that thread's entity set for merge scoring contains `"jensen huang"`

## Requirement: Score-gated extended candidate window
<!-- source: spec-1071605c -->

On the fast path, candidate retrieval SHALL consider threads updated within `CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED`. A thread whose last update is older than `CLUSTERER_CANDIDATE_WINDOW_HOURS_FAST` SHALL be kept only when its composite score is at least `CLUSTERER_EXTENDED_CANDIDATE_MIN_SCORE` or its title Jaccard reaches the near-duplicate threshold. When the extended window equals the fast window, retrieval MUST behave exactly as before.

### Scenario: A strongly matching quiet thread is presented

- **WHEN** a new article's best-matching thread was last updated 72 hours ago and scores 0.30, with defaults (fast 48, extended 120, min score 0.15)
- **THEN** the thread is in the pool and presented to the classifier

### Scenario: A weakly matching quiet thread is excluded

- **WHEN** a thread last updated 72 hours ago scores 0.10 and its title Jaccard with the article is below 0.7
- **THEN** the thread is not in the pool, and the logged `pool_size` does not count it

### Scenario: Rollback restores the previous behaviour

- **WHEN** `CLUSTERER_CANDIDATE_WINDOW_HOURS_EXTENDED=48`
- **THEN** the pool and selected candidates are identical to the pre-change implementation for the same fixture, including composite scores
