# offline-evals

## Requirement: Merge-pair export source
<!-- source: spec-13660fe1 -->
The clusterer.merge eval export SHALL read merge pairs from `llm_calls` (`service='clusterer'`, `operation='merge'`) and MUST NOT depend on `llm_shadow_results`.

### Scenario: Export with no experiment running
- **WHEN** `llm_shadow_results` is empty and `llm_calls` has merge calls in the retention window
- **THEN** the export emits one record per distinct merge `ref_id` whose threads still exist, with `shadow_verdicts` = `{}`

## Requirement: Classify replay eval
<!-- source: spec-5a8640db -->

The offline eval tooling SHALL replay logged clusterer classifier inputs byte for byte under each configured prompt and model variant. It SHALL parse responses with the production parser, and score them against human gold labels as `correct`, `wrong_split`, `false_attach`, `wrong_thread` or `parse_error`.

### Scenario: The classifier starts a new thread although the gold thread was presented

- **WHEN** a labelled decision has gold thread 42, thread 42 is among the presented candidates, and the variant's response is `new_thread`
- **THEN** the test fails with outcome class `wrong_split`, and the report counts it in that variant's `wrong_split` rate

### Scenario: Silver labels are excluded by default

- **WHEN** the labels file holds a `merge` row and a `human` row for different decisions, and `render_tests.py` runs without `--include-silver`
- **THEN** only the `human`-labelled decision becomes a test case

## Requirement: Candidate retrieval eval
<!-- source: spec-5a8640db -->

The retrieval eval SHALL re-score logged candidate pools under named configurations, using the production composite and selection functions. It SHALL report recall of the gold thread at the presented, selected and logged-pool levels, and the `production` configuration MUST reproduce the logged presented sets.

### Scenario: A larger classifier cap recovers a cap cut

- **WHEN** a labelled decision's gold thread has logged rank 7, and the configs are `production` (classifier cap 5) and `cap10`
- **THEN** the gold counts as not presented but selected under `production`, and as presented under `cap10`

### Scenario: Production replay matches the log

- **WHEN** `retrieval_eval.py` runs the `production` config over fixture decisions logged by the current code
- **THEN** `replay_mismatches` is 0
