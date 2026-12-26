from __future__ import annotations

FIVE_HOUR_MINUTES = 300
WEEKLY_MINUTES = 10080

_NORM_SQL = """
CASE
    WHEN lower(%(m)s) = 'sol-latest' THEN 'gpt-6.2-sol'
    WHEN lower(%(m)s) = 'opus-latest' THEN 'claude-opus-5-6'
    WHEN lower(%(m)s) = 'haiku-latest' THEN 'claude-haiku-5-5'
    WHEN lower(%(m)s) = 'fable-latest' THEN 'claude-fable-5-2'
    WHEN lower(%(m)s) ~ '^gemini-(?:4-)?helium(?:-(?:minimal|low|medium|high|xhigh|max))?$'
        THEN 'gemini-helium'
    WHEN %(m)s ~ '^(gemini|claude|gpt|o[134])-.+-(minimal|low|medium|high|xhigh|max)$'
        THEN regexp_replace(%(m)s, '-(minimal|low|medium|high|xhigh|max)$', '')
    ELSE coalesce(nullif(%(m)s, ''), 'unknown')
END
"""

_EFF_SQL = """
coalesce(
    nullif(lower(trim(%(e)s)), ''),
    nullif((regexp_match(%(m)s, '^(?:gemini|claude|gpt|o[134])-.+-(minimal|low|medium|high|xhigh|max)$'))[1], ''),
    'unset'
)
"""

_PROV_SQL = """
CASE
    WHEN lower(coalesce(%(p)s, '')) IN ('anthropic', 'openai', 'gemini', 'kimi', 'glm', 'openrouter', 'abliteration')
        THEN lower(%(p)s)
    WHEN lower(coalesce(%(m)s, '')) ~ '^(claude|opus|sonnet|haiku|fable)' THEN 'anthropic'
    WHEN lower(coalesce(%(m)s, '')) ~ '^gemini' THEN 'gemini'
    WHEN lower(coalesce(%(m)s, '')) ~ '^(gpt|codex|sol|o[134]-)' THEN 'openai'
    WHEN lower(coalesce(%(m)s, '')) ~ '^(kimi|k[0-9])' THEN 'kimi'
    WHEN lower(coalesce(%(m)s, '')) ~ '^glm' THEN 'glm'
    WHEN lower(coalesce(%(p)s, '')) IN ('claude', 'claudeagent') THEN 'anthropic'
    WHEN lower(coalesce(%(p)s, '')) = 'codex' THEN 'openai'
    WHEN lower(coalesce(%(p)s, '')) IN ('antigravity', 'google') THEN 'gemini'
    ELSE coalesce(nullif(lower(trim(%(p)s)), ''), 'unknown')
END
"""

_TASK_CLASS_SQL = """
CASE lower(trim(coalesce(%(c)s, '')))
    WHEN '' THEN 'unspecified'
    WHEN 'review_judge' THEN 'review_eval_judge'
    WHEN 'visual_ui' THEN 'visual_docs_ui'
    WHEN 'visual' THEN 'visual_docs_ui'
    WHEN 'review' THEN 'review_eval_judge'
    WHEN 'architecture' THEN 'architecture_planning'
    WHEN 'hard_code' THEN 'hard_code_debug'
    WHEN 'daily' THEN 'daily_coord_exec'
    WHEN 'tight_spec' THEN 'tight_spec_worker'
    WHEN 'lightweight' THEN 'lightweight_meta'
    WHEN 'e2e' THEN 'e2e_browser_cua'
    WHEN 'quota' THEN 'quota_fallback'
    ELSE lower(trim(%(c)s))
END
"""

THREAD_CLASSES_CTE = """thread_classes AS (
    SELECT DISTINCT ON (host, thread_id)
        host,
        thread_id,
        task_class
    FROM t3_runs
    WHERE task_class IS NOT NULL AND trim(task_class) <> ''
    ORDER BY host, thread_id, completed_at DESC NULLS LAST, ordinal DESC
),
thread_classes_any_host AS (
    SELECT DISTINCT ON (thread_id)
        thread_id,
        task_class
    FROM t3_runs
    WHERE task_class IS NOT NULL AND trim(task_class) <> ''
    ORDER BY thread_id, completed_at DESC NULLS LAST, ordinal DESC
)"""

REQUEST_CELLS_SQL = f"""
WITH {THREAD_CLASSES_CTE},
normalized AS (
    SELECT
        {_PROV_SQL % {"p": "r.provider", "m": "r.model"}} AS provider,
        {_TASK_CLASS_SQL % {"c": "coalesce(nullif(trim(r.task_class), ''), tc.task_class, tca.task_class)"}} AS task_class,
        {_NORM_SQL % {"m": "r.model"}} AS model,
        {_EFF_SQL % {"e": "r.reasoning_effort", "m": "r.model"}} AS effort,
        r.status,
        r.latency_ms,
        r.latency_first_token_ms,
        r.input_tokens,
        r.cached_input_tokens,
        r.cache_read_tokens,
        r.output_tokens,
        r.reasoning_tokens,
        r.upstream_status_code,
        r.error_code,
        r.upstream_error_code,
        r.error_message,
        r.failure_detail,
        (r.thread_id IS NOT NULL OR s.thread_id IS NOT NULL) AS t3_joined
    FROM request_logs r
    LEFT JOIN t3_native_sessions s ON s.native_id = r.client_session_id
    LEFT JOIN thread_classes tc ON tc.host = s.host AND tc.thread_id = s.thread_id
    LEFT JOIN thread_classes_any_host tca ON tca.thread_id = r.thread_id
    WHERE r.deleted_at IS NULL
      AND r.requested_at > %(since)s
      AND r.requested_at <= %(now)s
)
SELECT
    provider,
    task_class,
    model,
    effort,
    count(*) AS requests,
    count(*) FILTER (WHERE status = 'success') AS success_requests,
    count(*) FILTER (WHERE status = 'interrupted') AS interrupted_requests,
    count(*) FILTER (WHERE status IN ('canceled', 'cancelled', 'aborted')) AS canceled_requests,
    count(*) FILTER (WHERE status NOT IN ('success', 'interrupted', 'canceled', 'cancelled', 'aborted')) AS error_requests,
    count(*) FILTER (WHERE t3_joined) AS t3_joined_requests,
    count(*) FILTER (
        WHERE (
            upstream_status_code = 429
            OR error_code = '429'
            OR coalesce(error_code, '') ILIKE '%%rate_limit%%'
            OR coalesce(upstream_error_code, '') ILIKE '%%rate_limit%%'
        )
        AND NOT (
            coalesce(error_message, '') ~* 'runaway loop breaker'
            OR coalesce(failure_detail, '') ~* 'runaway loop breaker'
        )
    ) AS real_429s,
    count(*) FILTER (
        WHERE coalesce(error_message, '') ~* 'runaway loop breaker'
           OR coalesce(failure_detail, '') ~* 'runaway loop breaker'
    ) AS runaway_breaker_429s,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)
        FILTER (WHERE latency_ms IS NOT NULL AND latency_ms >= 0) AS p50_http_latency_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)
        FILTER (WHERE latency_ms IS NOT NULL AND latency_ms >= 0) AS p95_http_latency_ms,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_first_token_ms)
        FILTER (WHERE latency_first_token_ms IS NOT NULL AND latency_first_token_ms >= 0) AS p50_ttft_ms,
    percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_first_token_ms)
        FILTER (WHERE latency_first_token_ms IS NOT NULL AND latency_first_token_ms >= 0) AS p95_ttft_ms,
    coalesce(sum(input_tokens), 0) AS tokens_in,
    coalesce(sum(coalesce(cached_input_tokens, 0) + coalesce(cache_read_tokens, 0)), 0) AS tokens_cached,
    coalesce(sum(output_tokens), 0) AS tokens_out,
    coalesce(sum(reasoning_tokens), 0) AS reasoning_tokens
FROM normalized
GROUP BY 1, 2, 3, 4
"""

HOURLY_WEIGHTS_SQL = f"""
WITH {THREAD_CLASSES_CTE}
SELECT
    date_trunc('hour', r.requested_at) AS hour_utc,
    {_PROV_SQL % {"p": "r.provider", "m": "r.model"}} AS provider,
    {_TASK_CLASS_SQL % {"c": "coalesce(nullif(trim(r.task_class), ''), tc.task_class, tca.task_class)"}} AS task_class,
    {_NORM_SQL % {"m": "r.model"}} AS model,
    {_EFF_SQL % {"e": "r.reasoning_effort", "m": "r.model"}} AS effort,
    count(*) AS requests,
    coalesce(
        sum(
            coalesce(r.input_tokens, 0)
            + 0.1 * (coalesce(r.cached_input_tokens, 0) + coalesce(r.cache_read_tokens, 0))
            + 5.0 * coalesce(r.output_tokens, 0)
        ),
        0
    ) AS weight
FROM request_logs r
LEFT JOIN t3_native_sessions s ON s.native_id = r.client_session_id
LEFT JOIN thread_classes tc ON tc.host = s.host AND tc.thread_id = s.thread_id
LEFT JOIN thread_classes_any_host tca ON tca.thread_id = r.thread_id
WHERE r.deleted_at IS NULL
  AND r.requested_at > %(since)s
  AND r.requested_at <= %(now)s
GROUP BY 1, 2, 3, 4, 5
"""

RUN_CELLS_SQL = f"""
WITH {THREAD_CLASSES_CTE},
session_requests AS (
    SELECT
        s.host,
        s.thread_id,
        {_NORM_SQL % {"m": "r.model"}} AS model,
        {_EFF_SQL % {"e": "r.reasoning_effort", "m": "r.model"}} AS effort,
        nullif(trim(r.task_class), '') AS task_class
    FROM request_logs r
    JOIN t3_native_sessions s ON s.native_id = r.client_session_id
    WHERE r.deleted_at IS NULL
      AND r.requested_at > %(since)s
      AND r.requested_at <= %(now)s
),
session_efforts AS (
    SELECT host, thread_id, model, mode() WITHIN GROUP (ORDER BY effort) AS effort
    FROM session_requests
    WHERE effort <> 'unset'
    GROUP BY 1, 2, 3
),
session_classes AS (
    SELECT host, thread_id, mode() WITHIN GROUP (ORDER BY task_class) AS task_class
    FROM session_requests
    WHERE task_class IS NOT NULL
    GROUP BY 1, 2
),
normalized AS (
    SELECT
        r.host,
        r.thread_id,
        r.ordinal,
        r.completed_at,
        {_PROV_SQL % {"p": "r.provider", "m": "r.model"}} AS provider,
        {_TASK_CLASS_SQL % {"c": "coalesce(nullif(trim(r.task_class), ''), tc.task_class, sc.task_class)"}} AS task_class,
        {_NORM_SQL % {"m": "r.model"}} AS model,
        coalesce(nullif({_EFF_SQL % {"e": "r.effort", "m": "r.model"}}, 'unset'), se.effort, 'unset') AS effort,
        lower(r.status) AS status,
        (r.started_at IS NULL) AS never_started,
        r.is_quota_fallback,
        r.verification_checks,
        r.verification_passed,
        r.hard_floor_hits,
        r.hygiene_blocks,
        r.duration_ms,
        r.input_tokens,
        r.cached_input_tokens,
        r.output_tokens,
        r.reasoning_tokens,
        (t.parent_thread_id IS NOT NULL) AS is_child
    FROM t3_runs r
    LEFT JOIN t3_threads t ON t.host = r.host AND t.thread_id = r.thread_id
    LEFT JOIN thread_classes tc ON tc.host = r.host AND tc.thread_id = r.thread_id
    LEFT JOIN session_classes sc ON sc.host = r.host AND sc.thread_id = r.thread_id
    LEFT JOIN session_efforts se
      ON se.host = r.host
     AND se.thread_id = r.thread_id
     AND se.model = {_NORM_SQL % {"m": "r.model"}}
    WHERE r.completed_at IS NOT NULL
      AND r.completed_at > %(since)s
      AND r.completed_at <= %(now)s
),
thread_counts AS (
    SELECT host, thread_id, count(*) AS thread_runs
    FROM normalized
    GROUP BY 1, 2
),
first_runs AS (
    SELECT
        n.provider,
        n.task_class,
        n.model,
        n.effort,
        n.status,
        n.is_child,
        tc.thread_runs,
        row_number() OVER (PARTITION BY n.host, n.thread_id ORDER BY n.ordinal ASC, n.completed_at ASC) AS rn
    FROM normalized n
    JOIN thread_counts tc ON tc.host = n.host AND tc.thread_id = n.thread_id
),
run_agg AS (
    SELECT
        provider,
        task_class,
        model,
        effort,
        count(*) AS runs,
        count(*) FILTER (WHERE status = 'completed') AS completed_runs,
        count(*) FILTER (WHERE status IN ('failed', 'error', 'errored')) AS failed_runs,
        count(*) FILTER (WHERE status IN ('cancelled', 'canceled', 'aborted')) AS cancelled_runs,
        count(*) FILTER (WHERE status = 'interrupted') AS interrupted_runs,
        count(*) FILTER (WHERE is_quota_fallback) AS quota_fallback_runs,
        count(*) FILTER (WHERE never_started AND status <> 'completed') AS never_started_runs,
        coalesce(sum(verification_checks), 0) AS verification_checks,
        coalesce(sum(verification_passed), 0) AS verification_passed,
        coalesce(sum(hard_floor_hits), 0) AS hard_floor_hits,
        coalesce(sum(hygiene_blocks), 0) AS hygiene_blocks,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms)
            FILTER (WHERE duration_ms IS NOT NULL AND duration_ms >= 0 AND NOT never_started) AS p50_run_duration_ms,
        percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
            FILTER (WHERE duration_ms IS NOT NULL AND duration_ms >= 0 AND NOT never_started) AS p95_run_duration_ms,
        coalesce(sum(input_tokens), 0) AS run_tokens_in,
        coalesce(sum(cached_input_tokens), 0) AS run_tokens_cached,
        coalesce(sum(output_tokens), 0) AS run_tokens_out,
        coalesce(sum(reasoning_tokens), 0) AS run_reasoning_tokens
    FROM normalized
    GROUP BY 1, 2, 3, 4
),
shot_agg AS (
    SELECT
        provider,
        task_class,
        model,
        effort,
        count(*) AS one_shot_total,
        count(*) FILTER (WHERE thread_runs = 1 AND status = 'completed') AS one_shot_ok_count,
        count(*) FILTER (WHERE thread_runs > 1) AS rework_count,
        count(*) FILTER (WHERE is_child) AS child_one_shot_total,
        count(*) FILTER (WHERE is_child AND thread_runs = 1 AND status = 'completed') AS child_one_shot_ok_count,
        count(*) FILTER (WHERE is_child AND thread_runs > 1) AS child_rework_count
    FROM first_runs
    WHERE rn = 1
    GROUP BY 1, 2, 3, 4
)
SELECT
    r.provider,
    r.task_class,
    r.model,
    r.effort,
    r.runs,
    r.completed_runs,
    r.failed_runs,
    r.cancelled_runs,
    r.interrupted_runs,
    r.quota_fallback_runs,
    r.never_started_runs,
    r.verification_checks,
    r.verification_passed,
    r.hard_floor_hits,
    r.hygiene_blocks,
    r.p50_run_duration_ms,
    r.p95_run_duration_ms,
    r.run_tokens_in,
    r.run_tokens_cached,
    r.run_tokens_out,
    r.run_reasoning_tokens,
    coalesce(s.one_shot_total, 0) AS one_shot_total,
    coalesce(s.one_shot_ok_count, 0) AS one_shot_ok_count,
    coalesce(s.rework_count, 0) AS rework_count,
    coalesce(s.child_one_shot_total, 0) AS child_one_shot_total,
    coalesce(s.child_one_shot_ok_count, 0) AS child_one_shot_ok_count,
    coalesce(s.child_rework_count, 0) AS child_rework_count
FROM run_agg r
LEFT JOIN shot_agg s
  ON s.provider = r.provider
 AND s.task_class = r.task_class
 AND s.model = r.model
 AND s.effort = r.effort
"""

USAGE_DELTAS_SQL = """
SELECT
    h.account_id,
    a.provider,
    h.window_minutes,
    date_trunc('hour', h.recorded_at) AS hour_utc,
    h.used_percent,
    h.reset_at
FROM usage_history h
JOIN accounts a ON a.id = h.account_id
WHERE h.window_minutes IN (%(five)s, %(week)s)
  AND h.recorded_at > %(since)s
  AND h.recorded_at <= %(now)s
ORDER BY h.account_id, h.window_minutes, h.recorded_at ASC, h.id ASC
"""
