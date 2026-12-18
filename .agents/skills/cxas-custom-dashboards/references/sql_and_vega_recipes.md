# CX Insights `{INSIGHT_DASH_VIEW}` SQL & Standard Vega-Lite Recipes

Production-verified SQL schema, domain query recipes, Vega-Lite v5/v6 chart templates, and external-safe IAM / Console viewing reference for CX Insights Configurable Dashboards (`Standard Operational` tier).

---

## 1. Core `{INSIGHT_DASH_VIEW}` Schema Contract

On standard production GCP projects, CX Insights `:generativeInsights` executes queries against **`FROM {INSIGHT_DASH_VIEW} AS t`** (write `{INSIGHT_DASH_VIEW}` literally without backticks). Do not query `FROM conversations` unless a project is explicitly configured for raw BigQuery export views.

### Top-Level Scalar & Struct Fields on `t`
- `t.conversation_id` (`STRING`): Conversation resource ID.
- `t.conversation_start_time` (`TIMESTAMP`): Conversation start timestamp (automatically pruned by Tab `date_range` or the Console date picker).
- `t.medium` (`STRING`): `'CHAT'` or `'PHONE_CALL'`.
- `t.turn_count` (`INT64`): Total conversational turns (`WHERE t.turn_count > 0` excludes 0-turn noise).
- `t.duration_nanos` (`INT64`): Total duration in nanoseconds (`SAFE_DIVIDE(t.duration_nanos, 1e9)` for seconds).
- `t.client_sentiment_score` (`FLOAT64`): Overall client sentiment (`-1.0` to `+1.0`).
- `t.agent_sentiment_score` (`FLOAT64`): Overall agent sentiment (`-1.0` to `+1.0`).
- `t.silence_percentage` (`FLOAT64`): Voice call silence percentage (`0.0` to `100.0`).
- `t.agent_speaking_percentage` (`FLOAT64`): Agent share of speaking duration (`0.0` to `100.0`, when populated).
- `t.customer_satisfaction_rating` (`INT64`): Explicit CSAT rating when ingested.
- `t.end_user_dimension_metadata` (`STRUCT<obfuscated_external_user_id STRING>`): Populated from CES `obfuscated_user_id`; enables the built-in backward-looking `-24h` `isRepeatedCallerConversation` label.
- `t.correlation_info` (`STRUCT<full_conversation_correlation_id STRING, merged_full_conversation_correlation_id STRING, correlation_types ARRAY<STRING>>`): When `CorrelationConfig` links segments, Insights creates a synthetic merged `'FULL'` conversation alongside `'SEGMENT'` rows. Always deduplicate segment counts:
  ```sql
  AND (
    ARRAY_LENGTH(t.correlation_info.correlation_types) = 0
    OR 'SEGMENT' IN UNNEST(t.correlation_info.correlation_types)
  )
  ```
- `t.ces_redaction_data` (`STRUCT<turns_with_outcome_count INT64, findings_by_info_type ARRAY<STRUCT<info_type STRING, count INT64>>>`): Redaction volume & DLP info-type counts.
- `t.ces_redaction_health_data` (`STRUCT<turns_by_status ARRAY<STRUCT<status STRING, turn_count INT64>>>`): Redaction health status (`OK`, `PARTIAL_FAIL_OPEN`, `FAIL_OPEN`).
- `t.ces_agent_intervention_aggregated_status` (`STRUCT<monitored BOOL, has_agent_intervention BOOL, total_intervention_count INT64, issue_stats ARRAY<STRUCT<issue_type STRING, issue_turn_count INT64>>>`): Runtime supervisor intervention counters.

### Key `REPEATED` (`ARRAY<STRUCT>`) Fields to `UNNEST`

1. **`UNNEST(t.agent_dimension_metadata) AS adm`**:
   - `adm.agent_id`, `adm.agent_display_name`, `adm.agent_type`, `adm.agent_team`, `adm.deployment_id`, `adm.version_id`.
   - Always filter `adm.agent_id IN (...)` when prototype or unrelated agents share a GCP project.
2. **`UNNEST(t.custom_labels) AS l`**:
   - `l.label_key`, `l.label_value` (`STRING`).
   - Standard built-in CES labels: `sessionContained`, `sessionEscalated`, `agentRoleType`, `lastTransferSubAgentNames`, `isRepeatedCallerConversation`, `userIdentifier`.
   - Custom attributes bridged via `AutoLabelingRule` appear here under their configured `labelKey`.
3. **`UNNEST(t.qa_scorecard_results) AS sc, UNNEST(sc.qa_question_scores) AS q`**:
   - `sc.qa_scorecard_id`, `sc.normalized_score`, `q.qa_question_id`, `q.question_body`, `q.answer_value`, `q.score`, `q.potential_score`, `q.normalized_score`.
   - Built-in Quality AI scorecards:
     - `conversation_outcome_classification`: `conversation_outcome_RC01`, `conversation_escalation_initiator_role_RC01`, `conversation_ai_aversion_RC01`, `conversation_escalation_reason_RC01`.
     - `agent_quality`, `voice_quality`, `guardrails`, `customer_satisfaction`.
   - Note: In `{INSIGHT_DASH_VIEW}`, `q.answer_value` may be a scalar `STRING` or `STRUCT` depending on schema deployment (`q.answer_value` as `STRING` in `ces_analytics` normalized view vs `.string_value` in raw legacy tables). Always validate live with `sync_dashboards.py verify`.
4. **`UNNEST(t.dialogflow_interaction_data) AS d`** (Turn-Level Telemetry):
   - `d.intent_display_name`, `d.match_type`, `d.end_to_end_latency_ms`, `d.live_agent_handoff`.
   - Nested arrays: `UNNEST(d.llm_data) AS llm` (`llm.latency_ms`), `UNNEST(d.tts_data) AS tts` (`tts.latency_ms`), `UNNEST(d.tool_data) AS td` (`td.display_name`, `td.overall_latency_ms`, `td.tool_succeeded`), `UNNEST(d.webhook_data) AS wh` (`wh.status_code`, `wh.latency_ms`).
5. **`UNNEST(t.conversational_agent_tool_data) AS tool`** (Conversation-Level Tool Telemetry):
   - `tool.tool_id`, `tool.display_name`, `tool.total_invocation_count`, `tool.successful_invocation_count`, `tool.cumulative_latency_ms`, `tool.latency_count`.
6. **`UNNEST(t.issue_dimension_metadata) AS iss`**:
   - `iss.issue_id`, `iss.issue_display_name`, `iss.issue_model_id`.
7. **Agent Assist Signals**:
   - `UNNEST(t.knowledge_search_results)`, `UNNEST(t.knowledge_assist_results)`, `UNNEST(t.summarization_results)`, `UNNEST(t.smart_reply_results)`, `UNNEST(t.ai_coach_results)`.

> **Schema Note (`{INSIGHT_DASH_VIEW}` vs BigQuery Export & Restricted Views)**: `:generativeInsights` inside Native Dashboards always queries `{INSIGHT_DASH_VIEW}`. External BigQuery exports use either the normalized 3-table export (`conversations`, `actions`, `annotations`) or legacy `insights_conversations`. On projects without full conversation metadata export enabled, fields such as `custom_labels`, `adm.agent_display_name`, `adm.agent_team`, and per-question rationale may be omitted from `{INSIGHT_DASH_VIEW}`; fall back to `COALESCE(adm.agent_display_name, adm.agent_id, 'Default Agent')` and `sc.normalized_score` when targeting restricted views.

### Production SQL, Voice Telemetry & Vega-Lite Gotchas
- **Reserved BigQuery aliases**: Do not alias CTEs or columns as `nulls` or `rows` (both are reserved words in BigQuery SQL and fail with syntax errors).
- **Never put literal `{INSIGHT_DASH_VIEW}` inside SQL string literals**: The backend substitutes every occurrence of `{INSIGHT_DASH_VIEW}` in the SQL string with an internal temporary view name, corrupting prose notes inside static tables.
- **Per-tool success rates**: Prefer `UNNEST(t.conversational_agent_tool_data) AS tool` (`tool.display_name`, `tool.total_invocation_count`, `tool.successful_invocation_count`, `tool.cumulative_latency_ms`) over per-turn `d.tool_data` (where `display_name` and `tool_succeeded` can be empty/false on CES turns). Note that nested Python tools called via `tools.<name>(...)` can mask downstream failures as successes unless tracked via an explicit session variable + CEL rule.
- **Multi-layer bar sorting & shared axes**: Use `"sort": null` on every layer of a multi-layer bar chart and order rows in SQL (single-layer `"sort": "-x"` falls back to alphabetical). Never put `"axis": null` on one child layer when a sibling layer shares that axis scale, or Vega-Lite suppresses the axis title.
- **Native handle duration & CES generative voice telemetry**: Use `t.duration_nanos` (`SAFE_DIVIDE(t.duration_nanos, 1e9)` for seconds, `1e6` for milliseconds) rather than guessing `duration_seconds` or per-turn `create_time`. On native CX Agent Studio generative voice calls, legacy STT/Dialogflow fields (`t.silence_percentage`, `t.agent_speaking_percentage`, `dialogflowIntentMatchData.maxConfidence`) often report `0` or `NULL`; pair `{INSIGHT_DASH_VIEW}` with CES BigQuery export spans or Cloud Monitoring for VAD/TTS acoustic telemetry.
- **Business timezone grouping**: Pass an explicit IANA timezone when grouping daily charts for regional operations, e.g. `FORMAT_DATE('%Y-%m-%d', DATE(t.conversation_start_time, 'America/New_York'))`.
- **Cloud DLP redaction fallback**: Query `t.ces_redaction_health_data` and `t.ces_redaction_data` first; on projects where multi-tenant `{INSIGHT_DASH_VIEW}` projects `NULL` for those structs while CES `v1` `loggingSettings.redactionConfig` is active, audit redacted `[INFOTYPE]` tokens via CEL auto-labeling rules as a fallback.

---

## 2. Standard Widget Recipes Across All Visualization Types

The CX Insights Console renders dashboards in an **8-column Material grid** (`width: 1..8`, `height` in `120px` row units). Every `encoding` field/datum must declare an explicit `"type"` (except `xOffset` / `yOffset`).

### A. KPI Scorecard (`SCORE_CARD`)
Wrap KPI expressions in `COALESCE(..., 0)` so single-row scorecards never return `NULL`:
```yaml
- chart:
    display_name: "Containment Rate (%)"
    chart_visualization_type: "SCORE_CARD"
    width: 2
    height: 2
    data_source:
      generative_insights:
        sql_query: >-
          SELECT
            COALESCE(ROUND(SAFE_DIVIDE(
              COUNTIF(EXISTS(
                SELECT 1 FROM UNNEST(t.custom_labels) l
                WHERE l.label_key = 'sessionContained' AND l.label_value = 'true'
              )),
              COUNT(DISTINCT t.conversation_id)
            ) * 100, 1), 0) AS containment_pct
          FROM {INSIGHT_DASH_VIEW} AS t
          WHERE t.turn_count > 0
            AND (ARRAY_LENGTH(t.correlation_info.correlation_types) = 0
                 OR 'SEGMENT' IN UNNEST(t.correlation_info.correlation_types))
        chart_spec:
          $schema: "https://vega.github.io/schema/vega-lite/v5.json"
          data: {values: []}
          mark: "text"
          encoding:
            text: {field: "containment_pct", type: "quantitative"}
```

### B. Grouped or Stacked Bar Chart (`BAR`)
```yaml
- chart:
    display_name: "Contained vs Escalated by Application"
    chart_visualization_type: "BAR"
    width: 4
    height: 3
    data_source:
      generative_insights:
        sql_query: >-
          WITH base AS (
            SELECT DISTINCT
              t.conversation_id,
              COALESCE(
                (SELECT COALESCE(adm.agent_display_name, adm.agent_id) FROM UNNEST(t.agent_dimension_metadata) adm LIMIT 1),
                'Default Agent'
              ) AS app_name,
              IF(EXISTS(
                SELECT 1 FROM UNNEST(t.custom_labels) l
                WHERE l.label_key = 'sessionEscalated' AND l.label_value = 'true'
              ), 'Escalated', 'Contained') AS status
            FROM {INSIGHT_DASH_VIEW} AS t
            WHERE t.turn_count > 0
              AND (ARRAY_LENGTH(t.correlation_info.correlation_types) = 0
                   OR 'SEGMENT' IN UNNEST(t.correlation_info.correlation_types))
          )
          SELECT app_name, status, COUNT(1) AS conversations
          FROM base
          GROUP BY 1, 2
          ORDER BY conversations DESC
        chart_spec:
          $schema: "https://vega.github.io/schema/vega-lite/v5.json"
          width: "container"
          height: "container"
          data: {values: []}
          mark: {type: "bar", tooltip: true}
          encoding:
            x: {field: "conversations", type: "quantitative", title: "Conversations"}
            y: {field: "app_name", type: "nominal", sort: "-x", title: "Application"}
            color:
              field: "status"
              type: "nominal"
              title: "Resolution"
              scale:
                domain: ["Contained", "Escalated"]
                range: ["#0D9488", "#E11D48"]
            tooltip:
              - {field: "app_name", type: "nominal", title: "Application"}
              - {field: "status", type: "nominal", title: "Status"}
              - {field: "conversations", type: "quantitative", title: "Conversations", format: ","}
```

### C. Grouped Bar with `xOffset` (Critical Path Percentiles)
```yaml
- chart:
    display_name: "Critical Path Latency (p50 vs p90 vs p95)"
    chart_visualization_type: "BAR"
    width: 4
    height: 3
    data_source:
      generative_insights:
        sql_query: >-
          WITH turns AS (
            SELECT
              CAST(d.end_to_end_latency_ms AS FLOAT64) AS e2e_ms,
              (SELECT AVG(CAST(l.latency_ms AS FLOAT64)) FROM UNNEST(d.llm_data) l WHERE l.latency_ms > 0) AS llm_ms,
              (SELECT SUM(CAST(td.overall_latency_ms AS FLOAT64)) FROM UNNEST(d.tool_data) td WHERE td.overall_latency_ms > 0) AS tool_ms
            FROM {INSIGHT_DASH_VIEW} AS t,
              UNNEST(t.dialogflow_interaction_data) AS d
            WHERE t.turn_count > 0 AND d.end_to_end_latency_ms > 0
          ),
          unpivoted AS (
            SELECT 'End-to-End Turn' AS segment, e2e_ms AS ms FROM turns WHERE e2e_ms > 0
            UNION ALL
            SELECT 'LLM Inference' AS segment, llm_ms AS ms FROM turns WHERE llm_ms > 0
            UNION ALL
            SELECT 'Tool Execution' AS segment, tool_ms AS ms FROM turns WHERE tool_ms > 0
          ),
          q AS (
            SELECT
              segment,
              ROUND(APPROX_QUANTILES(ms, 100)[OFFSET(50)], 0) AS p50,
              ROUND(APPROX_QUANTILES(ms, 100)[OFFSET(90)], 0) AS p90,
              ROUND(APPROX_QUANTILES(ms, 100)[OFFSET(95)], 0) AS p95
            FROM unpivoted
            GROUP BY 1
          )
          SELECT segment, 'p50' AS percentile, p50 AS latency_ms FROM q
          UNION ALL
          SELECT segment, 'p90' AS percentile, p90 AS latency_ms FROM q
          UNION ALL
          SELECT segment, 'p95' AS percentile, p95 AS latency_ms FROM q
        chart_spec:
          $schema: "https://vega.github.io/schema/vega-lite/v5.json"
          width: "container"
          height: "container"
          data: {values: []}
          mark: {type: "bar", cornerRadiusTopLeft: 4, cornerRadiusTopRight: 4, tooltip: true}
          encoding:
            x: {field: "segment", type: "nominal", title: null}
            xOffset: {field: "percentile"}
            y: {field: "latency_ms", type: "quantitative", title: "Latency (ms)"}
            color:
              field: "percentile"
              type: "nominal"
              scale:
                domain: ["p50", "p90", "p95"]
                range: ["#2563EB", "#D97706", "#E11D48"]
            tooltip:
              - {field: "segment", type: "nominal", title: "Segment"}
              - {field: "percentile", type: "nominal", title: "Quantile"}
              - {field: "latency_ms", type: "quantitative", title: "Latency (ms)", format: ","}
```

### D. Multi-Series Time-Series Line with SLO Threshold (`LINE`)
Use `fold` transform with `layer` so both multi-line series and a dashed SLO threshold rule share one chart:
```yaml
- chart:
    display_name: "Daily Turn Latency Percentiles vs 5s SLO"
    chart_visualization_type: "LINE"
    width: 4
    height: 3
    data_source:
      generative_insights:
        sql_query: >-
          SELECT
            FORMAT_DATE('%Y-%m-%d', DATE(t.conversation_start_time)) AS call_date,
            ROUND(APPROX_QUANTILES(d.end_to_end_latency_ms, 100)[OFFSET(50)], 0) AS p50,
            ROUND(APPROX_QUANTILES(d.end_to_end_latency_ms, 100)[OFFSET(90)], 0) AS p90,
            ROUND(APPROX_QUANTILES(d.end_to_end_latency_ms, 100)[OFFSET(95)], 0) AS p95
          FROM {INSIGHT_DASH_VIEW} AS t,
            UNNEST(t.dialogflow_interaction_data) AS d
          WHERE t.turn_count > 0 AND d.end_to_end_latency_ms > 0
          GROUP BY 1
          ORDER BY call_date ASC
        chart_spec:
          $schema: "https://vega.github.io/schema/vega-lite/v5.json"
          width: "container"
          height: "container"
          data: {values: []}
          layer:
            - transform:
                - fold: ["p50", "p90", "p95"]
                  as: ["percentile", "latency_ms"]
              mark: {type: "line", point: true, interpolate: "monotone", strokeWidth: 2.2, tooltip: true}
              encoding:
                x: {field: "call_date", type: "ordinal", title: "Date"}
                y: {field: "latency_ms", type: "quantitative", title: "Latency (ms)"}
                color:
                  field: "percentile"
                  type: "nominal"
                  scale:
                    domain: ["p50", "p90", "p95"]
                    range: ["#2563EB", "#D97706", "#E11D48"]
                tooltip:
                  - {field: "call_date", type: "nominal", title: "Date"}
                  - {field: "percentile", type: "nominal", title: "Quantile"}
                  - {field: "latency_ms", type: "quantitative", title: "Latency (ms)", format: ","}
            - mark: {type: "rule", strokeDash: [5, 4], strokeWidth: 1.5, color: "#0D9488"}
              encoding:
                y: {datum: 5000, type: "quantitative"}
```

### E. Gradient Area Volume Trend (`AREA`)
```yaml
- chart:
    display_name: "Daily Conversation Volume"
    chart_visualization_type: "AREA"
    width: 4
    height: 3
    data_source:
      generative_insights:
        sql_query: >-
          SELECT
            FORMAT_DATE('%Y-%m-%d', DATE(t.conversation_start_time)) AS call_date,
            COUNT(DISTINCT t.conversation_id) AS conversations
          FROM {INSIGHT_DASH_VIEW} AS t
          WHERE t.turn_count > 0
            AND (ARRAY_LENGTH(t.correlation_info.correlation_types) = 0
                 OR 'SEGMENT' IN UNNEST(t.correlation_info.correlation_types))
          GROUP BY 1
          ORDER BY call_date ASC
        chart_spec:
          $schema: "https://vega.github.io/schema/vega-lite/v5.json"
          width: "container"
          height: "container"
          data: {values: []}
          mark:
            type: "area"
            line: {color: "#2563EB"}
            color:
              gradient: "linear"
              x1: 1
              y1: 1
              x2: 1
              y2: 0
              stops:
                - {offset: 0, color: "#EFF6FF"}
                - {offset: 1, color: "#2563EB"}
            tooltip: true
          encoding:
            x: {field: "call_date", type: "ordinal", title: "Date"}
            y: {field: "conversations", type: "quantitative", title: "Conversations"}
```

### F. Donut / Pie Chart (`PIE`)
```yaml
- chart:
    display_name: "Quality AI Conversation Outcomes"
    chart_visualization_type: "PIE"
    width: 4
    height: 3
    data_source:
      generative_insights:
        sql_query: >-
          SELECT
            COALESCE(CAST(q.answer_value AS STRING), 'unclassified') AS outcome,
            COUNT(DISTINCT t.conversation_id) AS conversations
          FROM {INSIGHT_DASH_VIEW} AS t,
            UNNEST(t.qa_scorecard_results) AS sc,
            UNNEST(sc.qa_question_scores) AS q
          WHERE t.turn_count > 0
            AND q.qa_question_id LIKE '%outcome%'
            AND q.answer_value IS NOT NULL
          GROUP BY 1
          ORDER BY conversations DESC
        chart_spec:
          $schema: "https://vega.github.io/schema/vega-lite/v5.json"
          width: "container"
          height: "container"
          data: {values: []}
          mark: {type: "arc", innerRadius: 48, tooltip: true}
          encoding:
            theta: {field: "conversations", type: "quantitative"}
            color: {field: "outcome", type: "nominal", title: "Outcome"}
```

### G. Scatter Plot: Sentiment vs Turn Effort (`SCATTER`)
```yaml
- chart:
    display_name: "Client Sentiment vs Conversation Effort"
    chart_visualization_type: "SCATTER"
    width: 4
    height: 3
    data_source:
      generative_insights:
        sql_query: >-
          SELECT
            t.conversation_id,
            t.turn_count,
            ROUND(t.client_sentiment_score, 2) AS sentiment,
            COALESCE(t.medium, 'UNSPECIFIED') AS medium
          FROM {INSIGHT_DASH_VIEW} AS t
          WHERE t.turn_count > 0 AND t.client_sentiment_score IS NOT NULL
          LIMIT 500
        chart_spec:
          $schema: "https://vega.github.io/schema/vega-lite/v5.json"
          width: "container"
          height: "container"
          data: {values: []}
          mark: {type: "circle", size: 65, opacity: 0.65, tooltip: true}
          encoding:
            x: {field: "turn_count", type: "quantitative", title: "Turn Count"}
            y: {field: "sentiment", type: "quantitative", title: "Client Sentiment (-1 to +1)"}
            color: {field: "medium", type: "nominal", title: "Medium"}
```

### H. Production Table Widget (`TABLE`)
Never use `mark: "table"`. Use `mark: "text"` with `col1..colN` encodings:
```yaml
- chart:
    display_name: "Application & Tool Reliability Summary"
    chart_visualization_type: "TABLE"
    width: 8
    height: 4
    data_source:
      generative_insights:
        sql_query: >-
          SELECT
            COALESCE(tool.display_name, tool.tool_id, 'unknown') AS tool_name,
            SUM(tool.total_invocation_count) AS total_calls,
            SUM(tool.successful_invocation_count) AS succeeded_calls,
            ROUND(SAFE_DIVIDE(SUM(tool.successful_invocation_count), NULLIF(SUM(tool.total_invocation_count), 0)) * 100, 2) AS success_pct,
            ROUND(SAFE_DIVIDE(SUM(tool.cumulative_latency_ms), NULLIF(SUM(tool.latency_count), 0)), 0) AS avg_latency_ms
          FROM {INSIGHT_DASH_VIEW} AS t,
            UNNEST(t.conversational_agent_tool_data) AS tool
          WHERE t.turn_count > 0 AND tool.total_invocation_count > 0
          GROUP BY 1
          ORDER BY total_calls DESC
        chart_spec:
          $schema: "https://vega.github.io/schema/vega-lite/v5.json"
          data: {values: []}
          mark: "text"
          encoding:
            col1: {field: "tool_name", type: "nominal", title: "Tool Name"}
            col2: {field: "total_calls", type: "quantitative", title: "Invocations"}
            col3: {field: "succeeded_calls", type: "quantitative", title: "Succeeded"}
            col4: {field: "success_pct", type: "quantitative", title: "Success (%)"}
            col5: {field: "avg_latency_ms", type: "quantitative", title: "Avg Latency (ms)"}
```

---

## 3. Domain SQL Snippets (Redaction, Guardrails, Agent Assist, Cohorts)

### Redaction Health (`ces_redaction_health_data` & `ces_redaction_data`)
```sql
SELECT
  s.status,
  SUM(s.turn_count) AS turn_count
FROM {INSIGHT_DASH_VIEW} AS t,
  UNNEST(t.ces_redaction_health_data.turns_by_status) AS s
WHERE t.turn_count > 0
GROUP BY 1
ORDER BY turn_count DESC
```

### Runtime Supervisor Interventions (`ces_agent_intervention_aggregated_status`)
```sql
SELECT
  stats.issue_type,
  COUNT(DISTINCT t.conversation_id) AS flagged_sessions,
  SUM(stats.issue_turn_count) AS flagged_turns
FROM {INSIGHT_DASH_VIEW} AS t,
  UNNEST(t.ces_agent_intervention_aggregated_status.issue_stats) AS stats
WHERE t.turn_count > 0 AND stats.issue_type IS NOT NULL
GROUP BY 1
ORDER BY flagged_sessions DESC
```

### Custom Label Cohort Breakdown (`custom_labels`)
```sql
SELECT
  COALESCE(
    (SELECT l.label_value FROM UNNEST(t.custom_labels) l WHERE l.label_key = 'customer_tier' LIMIT 1),
    'untagged'
  ) AS customer_tier,
  COUNT(DISTINCT t.conversation_id) AS conversations,
  ROUND(SAFE_DIVIDE(
    COUNTIF(EXISTS(
      SELECT 1 FROM UNNEST(t.custom_labels) l
      WHERE l.label_key = 'sessionContained' AND l.label_value = 'true'
    )),
    COUNT(DISTINCT t.conversation_id)
  ) * 100, 1) AS containment_pct
FROM {INSIGHT_DASH_VIEW} AS t
WHERE t.turn_count > 0
  AND (ARRAY_LENGTH(t.correlation_info.correlation_types) = 0
       OR 'SEGMENT' IN UNNEST(t.correlation_info.correlation_types))
GROUP BY 1
ORDER BY conversations DESC
```

---

## 4. Console Viewing URLs, IAM Roles & Preview UI Notes

### Direct Viewing URLs
- **CX Insights Direct View**: `https://ccai.cloud.google.com/insights/projects/<PROJECT_ID>/locations/<LOCATION>/configurable-dashboards/<DASHBOARD_ID>/view/0`
- **All Configurable Dashboards**: `https://ccai.cloud.google.com/insights/projects/<PROJECT_ID>/locations/<LOCATION>/configurable-dashboards`
- **CES App Monitor View**: `https://ces.cloud.google.com/projects/<PROJECT_ID>/locations/<LOCATION>/apps/<CES_APP_ID>/monitor/dashboards/<DASHBOARD_ID>`

### Recommended Public IAM Roles
- **View & Query**: `roles/contactcenterinsights.viewer` (strictly read-only: excludes `analyses.create`, `feedbackLabels` write, and `conversations.export`; or `roles/contactcenterinsights.authorizedViewer` on an Authorized View Set) plus `roles/browser` for Cloud Console navigation.
- **Author & Deploy Dashboards / Labeling Rules**: `roles/contactcenterinsights.editor` or `roles/contactcenterinsights.admin` (or `roles/contactcenterinsights.authorizedEditor` when scoped to Authorized Views).
- **ADC Quota Header**: API requests include `x-goog-user-project: <PROJECT_ID>` so user ADC tokens attribute quota to the target project.

### Preview UI Enablement Notes
- Configurable Dashboards and Auto-Labeling Rules REST (`v1`) create, update, query (`:generativeInsights`), and direct Console viewing work out of the box.
- Some interactive Console UI capabilities (such as in-UI "+ Create dashboard", resize/edit mode, chart CSV export, click-to-filter actions, and "View source data" drilldown) are in Preview and may require enablement on the GCP project through your Google Cloud account team.
- Auto-Labeling Rules and Correlation Config management screens live in the standalone CX Insights Console (`Settings -> Auto Labeling Rules` and `Settings -> Correlation Config`) as well as the `v1` REST API (`sync_labeling_rules.py`).
