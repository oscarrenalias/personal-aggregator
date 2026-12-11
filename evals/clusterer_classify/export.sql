-- Read-only export query: one JSON object per LLM-path classify decision.
-- Run via: .claude/skills/prod-db/prod-db.sh psql -qAt -f - < evals/clusterer_classify/export.sql
-- Single CTE/SELECT statement; no session statements (prod-db.sh enforces read-only).
-- Article title/summary stay inside classifier_input (no join to articles), so purged
--   articles remain usable.
-- absorbed_into_direct: first keep_id of a committed merge that absorbed the thread this
--   decision created. absorbed_into: that chain followed to the final surviving thread.
WITH decisions AS (
    SELECT d.*
    FROM article_cluster_decisions d
    WHERE d.path = 'llm'
      AND d.decided_at >= now() - interval '30 days'
),
-- Earliest committed merge that absorbed each thread created by a decision.
direct_merge AS (
    SELECT DISTINCT ON (m.absorb_id)
        m.absorb_id,
        m.keep_id
    FROM thread_merge_decisions m
    WHERE m.outcome = 'merged'
      AND m.absorb_id IN (
          SELECT result_thread_id FROM decisions
          WHERE created_thread AND result_thread_id IS NOT NULL
      )
    ORDER BY m.absorb_id, m.decided_at ASC, m.id ASC
),
-- Follow keep_id chains. keep_id < absorb_id on every row, so chains cannot cycle.
chain AS (
    SELECT dm.absorb_id AS origin_id, dm.keep_id AS current_id, 1 AS depth
    FROM direct_merge dm
    UNION ALL
    SELECT c.origin_id, nxt.keep_id, c.depth + 1
    FROM chain c
    JOIN LATERAL (
        SELECT m.keep_id
        FROM thread_merge_decisions m
        WHERE m.outcome = 'merged'
          AND m.absorb_id = c.current_id
        ORDER BY m.decided_at ASC, m.id ASC
        LIMIT 1
    ) nxt ON true
),
final_survivor AS (
    SELECT DISTINCT ON (origin_id) origin_id, current_id AS final_id
    FROM chain
    ORDER BY origin_id, depth DESC
),
absorbed AS (
    SELECT
        dm.absorb_id,
        dm.keep_id   AS direct_id,
        fs.final_id,
        td.representative_title AS direct_title,
        td.first_seen           AS direct_first_seen,
        tf.representative_title AS final_title,
        tf.first_seen           AS final_first_seen
    FROM direct_merge dm
    JOIN final_survivor fs ON fs.origin_id = dm.absorb_id
    LEFT JOIN threads td ON td.id = dm.keep_id
    LEFT JOIN threads tf ON tf.id = fs.final_id
),
candidates_enriched AS (
    SELECT
        d.id AS decision_id,
        jsonb_agg(
            c.cand || jsonb_build_object(
                'current_title', t.representative_title,
                'first_seen',    t.first_seen
            )
            ORDER BY c.ord
        ) AS candidates
    FROM decisions d
    CROSS JOIN LATERAL jsonb_array_elements(d.candidates) WITH ORDINALITY AS c(cand, ord)
    LEFT JOIN threads t ON t.id = (c.cand ->> 'thread_id')::bigint
    WHERE jsonb_typeof(d.candidates) = 'array'
    GROUP BY d.id
)
SELECT
    jsonb_build_object(
        'id',                 d.id,
        'decided_at',         d.decided_at,
        'article_id',         d.article_id,
        'source_id',          d.source_id,
        'source_name',        s.name,
        'label',              d.label,
        'llm_thread_id',      d.llm_thread_id,
        'result_thread_id',   d.result_thread_id,
        'created_thread',     d.created_thread,
        'chosen_rank',        d.chosen_rank,
        'confidence',         d.confidence,
        'pool_size',          d.pool_size,
        'presented_count',    d.presented_count,
        'candidates',         COALESCE(ce.candidates, '[]'::jsonb),
        'classifier_input',   d.classifier_input,
        'prompt_variant',     d.prompt_variant,
        'model',              d.model,
        'absorbed_into',
            CASE WHEN ab.absorb_id IS NULL THEN NULL
                 ELSE jsonb_build_object(
                     'thread_id',     ab.final_id,
                     'first_seen',    ab.final_first_seen,
                     'current_title', ab.final_title
                 )
            END,
        'absorbed_into_direct',
            CASE WHEN ab.absorb_id IS NULL THEN NULL
                 ELSE jsonb_build_object(
                     'thread_id',     ab.direct_id,
                     'first_seen',    ab.direct_first_seen,
                     'current_title', ab.direct_title
                 )
            END
    )
FROM decisions d
LEFT JOIN sources s ON s.id = d.source_id
LEFT JOIN candidates_enriched ce ON ce.decision_id = d.id
LEFT JOIN absorbed ab ON d.created_thread AND ab.absorb_id = d.result_thread_id
ORDER BY d.id;
