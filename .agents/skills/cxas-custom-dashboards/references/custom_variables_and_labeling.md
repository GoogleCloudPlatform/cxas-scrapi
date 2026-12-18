# Custom Variables, CEL `AutoLabelingRule`, and `CorrelationConfig` Guide

This reference powers **Mode 2 (Natural-Language Custom Variables & CEL -> Dashboard)**. Use it whenever a user wants to slice, filter, or stitch conversations by custom CES/Dialogflow session variables, tool outputs, sub-agent hops, transcript phrases, or multi-leg correlation IDs inside `{INSIGHT_DASH_VIEW}` and the CX Insights Filter Bar.

---

## 1. End-to-End Telemetry Pipeline

`{INSIGHT_DASH_VIEW}` does **not** expose `runtimeAnnotations[].cesTurnAnnotation.messages[].chunks[].updatedVariables` as queryable SQL columns, and `ListConversations` / Dashboard Filter Bars cannot filter raw `updatedVariables` directly.

To make any custom session attribute queryable and filterable:
1. **Emit from Agent / Channel Ingress**: Populate the variable in CES `SessionInput.variables` or runtime `callback_context.state` so it records inside `Chunk.updatedVariables`.
2. **Promote via `AutoLabelingRule`**: Configure a CEL rule in `v1/.../autoLabelingRules` (typically via `get_session_params('<var>')`) to copy or derive the value into `conversation.labels`.
3. **Link Multi-Leg Journeys via `CorrelationConfig`** (optional): Configure `fullConversationConfig.correlationRules` with a CEL `joinKeyExpression` (for example `get_session_params('correlation_id')`) to stitch related `SEGMENT` legs into a merged `FULL` conversation.
4. **Query & Filter**: Query `UNNEST(t.custom_labels)` in `{INSIGHT_DASH_VIEW}` SQL and slice via `labels.<key>:"<value>"` in the UI Filter Bar.

---

## 2. Critical CES Variable Authoring Rules

1. **Keep `default: ""` in `app.json` for Exported `STRING` Variables**:
   - At Turn 1, the CES runtime suppresses any `SessionInput.variables` entry from `Chunk.updatedVariables` if its value matches `schema.default` in `app.json`.
   - Always declare telemetry variables as `"type": "STRING"` with `"default": ""` in `app.json`, and assign operational fallback values inside your channel ingress or `before_agent_callback` on `callback_context.state`.
2. **Prefer Scalar `STRING` Values for Direct `get_session_params()` Extraction**:
   - In production, `get_session_params('<key>')` extracts `STRING` values from `updatedVariables` / Dialogflow v3 `parameters`, returning `""` for missing, boolean, numeric, null, object, or list values on many projects (`get_last_session_param` may also return `undeclared reference` depending on project rollout).
   - For `BOOLEAN`, numeric, or nested variables (such as `is_authenticated`, `retry_count`, or `state_machine.status`), traverse `conversation.runtimeAnnotations` chunks (`c.updatedVariables`) explicitly in CEL (see Pattern F below) and verify with `sync_labeling_rules.py test`.
3. **Run `--agent-dir` Scan Early**:
   - Run `discover_insights_corpus.py --agent-dir <APP_DIR>` to flag non-empty `default` suppression risks and identify `unbridged_variables` automatically.

---

## 3. Verified CX Insights CEL Surface

All protobuf field names inside CEL expressions use **camelCase** (e.g., `conversation.turnCount`, `conversation.runtimeAnnotations`, `conversation.transcript.transcriptSegments`). Always guard optional nested objects with `'field' in obj`.

### Verified Built-In CEL Functions

| Function | Return Type | Behavior |
| :--- | :--- | :--- |
| `get_session_params('key')` | `string` | Scans `cesTurnAnnotation.messages[].chunks[].updatedVariables` and Dialogflow v3 `parameters` reverse-chronologically (latest wins). Returns `""` if missing or non-scalar. |
| `get_first_session_param('key')` | `string` | Scans chronologically (first non-empty value wins, useful for initial entry attributes). |
| `get_last_session_param('key')` | `string` | Rollout-dependent reverse-chronological lookup (`STRING`/`BOOL`/`NUMBER`). May fail with `undeclared reference` on some production projects; prefer `get_session_params('key')` for `STRING` or Pattern F chunk traversal for typed variables. |
| `get_end_session_metadata('key')` | `string` | Extracts a scalar field from the latest CES `end_session` metadata payload. |
| `get_last_tool_output('tool_name', 'field_key')` | `string` | Extracts a scalar field (supports dotted paths and `.output` envelopes) from the latest matching `toolResponse.response`. |
| `get_label('key')` / `get_label_or_empty('key')` | `string` | Reads an existing label on `conversation.labels`. |
| `get_last_subagent()` / `get_last_subagent(['esc'])` | `string` | Display name of the last sub-agent traversed, optionally excluding escalation sub-agents. |
| `get_last_subagent_id()` / `get_last_subagent_id(['esc'])` | `string` | Resource ID of the last sub-agent traversed. |
| `get_app_id()` | `string` | Normalized CES application ID associated with the conversation. |
| `sanitize_std_label_value(val)` | `string` | Sanitizes control chars/HTML brackets and bounds to 64 UTF-8 bytes. |
| `list.first_element_or_empty_string()` | `string` | Returns first element of a `list<string>` or `""` when empty. |
| `has_same_caller_conversation_in_n_hours(hours [, filter])` | `bool` | Checks whether the same `userIdentifier` appeared within `hours` (negative = past, positive = future). |
| `exists_call_back_conversation(filter)` | `bool` | Checks for a matching callback conversation within 24 hours. |

### Evaluation Semantics & Limits
- **Sequential First-Match-Wins**: `conditions` evaluate top-to-bottom. Add a trailing `condition: ""` fallback if every conversation needs a deterministic default label, or omit the fallback if you only want tagged sessions labeled.
- **Ingestion vs Post-Analysis Timing**:
  - Ingestion-time triggers evaluate `transcript`, `turnCount`, `duration`, `agentId`, and `runtimeAnnotations` (`get_session_params`, `toolCall`, `toolResponse`).
  - Fields under `conversation.latestAnalysis` (NLP sentiment, QA scorecards, issue models) are only populated after analysis completes (`TRIGGER_TYPE_POST_CONVERSATION_ANALYSIS`), so prefer ingestion-time expressions when filtering before analysis.
- **Scale & Quotas**: Maximum 100 labels per conversation, up to 256 characters per label value.
- **Testing Rules Live (`:test`)**: `POST .../autoLabelingRules:test` returns `{"labelResult": "<val>"}` (not `"labelValue"`). Use `sync_labeling_rules.py test --medium phone` for quick smoke checks or `--sample-file conv.json` with a real `conversations.get?view=FULL` JSON payload.
- **Finalization & View Latency**: Sessions closed explicitly via `end_session` typically trigger auto-labeling within ~30 to 90 seconds and propagate to `{INSIGHT_DASH_VIEW}` in ~5 minutes; unclosed sessions wait for the CES idle TTL (~7 to 12 minutes). Updating rules clears reconciliation shards for new/reconciled runs; see Pattern I below if historical conversations need client-side backfill.

---

## 4. Common CEL Patterns

### A. Direct Session Variable Promotion
```yaml
- rule_id: "customer_tier"
  display_name: "Customer Tier (Session Variable)"
  label_key: "customer_tier"
  label_key_type: "LABEL_KEY_TYPE_CUSTOM"
  active: true
  conditions:
    - condition: "get_session_params('customer_tier') != ''"
      value: "get_session_params('customer_tier')"
```

### B. Derived Cross-Variable Comparison (ANI vs Profile Phone)
```yaml
- rule_id: "ani_match_status"
  display_name: "Caller ANI vs Profile Phone Match"
  label_key: "ani_match_status"
  label_key_type: "LABEL_KEY_TYPE_CUSTOM"
  active: true
  conditions:
    - condition: >-
        get_session_params('ani') != '' &&
        get_session_params('customer_phone_number') != '' &&
        get_session_params('ani') == get_session_params('customer_phone_number')
      value: "'MATCH'"
    - condition: >-
        get_session_params('ani') != '' &&
        get_session_params('customer_phone_number') != '' &&
        get_session_params('ani') != get_session_params('customer_phone_number')
      value: "'MISMATCH'"
```

### C. Tool-Call Fallback Classification (`runtimeAnnotations`)
```yaml
- rule_id: "intent_category"
  display_name: "Servicing Intent (Variable + Tool Fallback)"
  label_key: "intent_category"
  label_key_type: "LABEL_KEY_TYPE_CUSTOM"
  active: true
  conditions:
    - condition: "get_session_params('intent_category') != ''"
      value: "get_session_params('intent_category')"
    - condition: >-
        'runtimeAnnotations' in conversation &&
        conversation.runtimeAnnotations
          .filter(a, 'cesTurnAnnotation' in a && 'messages' in a.cesTurnAnnotation)
          .map(a, a.cesTurnAnnotation.messages).flatten()
          .filter(m, 'chunks' in m).map(m, m.chunks).flatten()
          .exists(c, 'toolCall' in c && 'displayName' in c.toolCall && c.toolCall.displayName == 'lookup_order')
      value: "'order_status'"
    - condition: ""
      value: "'general_inquiry'"
```

### D. Extract Nested Tool Output or End-Session Metadata
```cel
// Latest tool output field (checks direct field and .output envelope)
get_last_tool_output('verify_identity', 'verification_status')

// Latest CES end_session metadata field
get_end_session_metadata('handoff_queue')
```

### E. Transcript Keyword / Escalation Demand Detection
```cel
'transcript' in conversation &&
'transcriptSegments' in conversation.transcript &&
conversation.transcript.transcriptSegments.exists(
  s,
  'text' in s && 'segmentParticipant' in s && 'role' in s.segmentParticipant &&
  (s.segmentParticipant.role == 'END_USER' || s.segmentParticipant.role == 3) &&
  s.text.matches('(?i).*\\b(human|representative|supervisor|live agent)\\b.*')
)
```

### F. Boolean & Numeric Session Variables (`updatedVariables` Chunk Traversal)
Use explicit chunk traversal whenever an agent emits `BOOLEAN` or `INTEGER` variables so rules compile reliably on all production projects:
```cel
'runtimeAnnotations' in conversation &&
conversation.runtimeAnnotations
  .filter(a, 'cesTurnAnnotation' in a && 'messages' in a.cesTurnAnnotation)
  .map(a, a.cesTurnAnnotation.messages).flatten()
  .filter(m, 'chunks' in m).map(m, m.chunks).flatten()
  .exists(c, 'updatedVariables' in c && 'is_authenticated' in c.updatedVariables && string(c.updatedVariables['is_authenticated']) == 'true')
```

### G. Caller Disconnect & Hangup Detection (`sys.remote-call-disconnected`)
Neither `end_session.metadata.reason` nor disconnect events have a native `{INSIGHT_DASH_VIEW}` column. Combine any explicit session variable with the CES runtime disconnect event text (`<event>sys.remote-call-disconnected</event>` or `"call disconnected by the client"`):
```yaml
- rule_id: "customer_hangup"
  display_name: "Caller Hangup or Disconnect"
  label_key: "customer_hangup"
  label_key_type: "LABEL_KEY_TYPE_CUSTOM"
  active: true
  conditions:
    - condition: >-
        get_session_params('customer_hangup_flag') == 'true' ||
        ('runtimeAnnotations' in conversation &&
         conversation.runtimeAnnotations
           .filter(a, 'cesTurnAnnotation' in a && 'messages' in a.cesTurnAnnotation)
           .map(a, a.cesTurnAnnotation.messages).flatten()
           .filter(m, 'chunks' in m).map(m, m.chunks).flatten()
           .exists(c,
             ('text' in c && c.text.contains('sys.remote-call-disconnected')) ||
             ('toolCall' in c && 'args' in c.toolCall && 'reason' in c.toolCall.args &&
              string(c.toolCall.args.reason).contains('disconnected by the client'))
           ))
      value: "'true'"
    - condition: ""
      value: "'false'"
```

### H. Authoritative Nested Tool Outcomes
Nested Python tools invoked programmatically via `tools.<name>(...)` inside another tool can appear as successful spans in `conversational_agent_tool_data` even when the downstream call returned an error. Emit an explicit `STRING` session variable from your callback or wrapper tool (for example `backend_sync_status: "FAILED"`) and promote it via `get_session_params('backend_sync_status')` for authoritative failure tracking.

### I. Client-Side Historical Backfill (`backfill`)
On standard production projects where `BulkAnalyzeConversations` does not retroactively execute `AutoLabelingRule`s, backfill existing conversations via `:test` + `PATCH ?updateMask=labels`:
```bash
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" backfill \
  --file labeling_rules.yaml \
  --project-id "$PROJECT_ID" \
  --location "$LOCATION" \
  --max-conversations 100 \
  --dry-run
```
Remove `--dry-run` after verifying the preview; existing unrelated labels on each conversation are preserved.

### Custom Quality AI Scorecards & `AnalysisRule` Precedence
- **Portable Custom Scorecards**: If predefined scorecards (`agent_quality`, `guardrails`, `customer_satisfaction`) are not enabled on a project, create a custom scorecard via `v1/qaScorecards` (`CreateQaScorecard` -> `CreateQaScorecardRevision` -> `CreateQaQuestion` -> `:tuneQaScorecardRevision` -> `:deploy`). Match server-assigned numeric question IDs portably in dashboard SQL via `sc.qa_scorecard_id = '<id>' AND LOWER(q.question_body) LIKE '...'` with `COALESCE`.
- **`AnalysisRule` Precedence**: Creating **any** active `AnalysisRule` supersedes project-level `Settings.analysis_config` on `CreateAnalysis` / `BulkAnalyzeConversations`. Inspect existing `Settings` and `analysisRules` first, preserve active annotators, and explicitly include built-in `projects/{project_number}/locations/{location}/qaScorecards/conversation_outcome_classification/revisions/default` using the **numeric GCP `project_number`** (string project IDs return HTTP 400).

---

## 5. Multi-Leg `CorrelationConfig` & Segment Deduplication

Link separate chat, voice, or sub-agent conversation segments sharing a correlation identifier (`correlation_id`, `universal_id`, `call_id`) via `correlation_config`:

```yaml
correlation_config:
  full_conversation_config:
    correlation_rules:
      - rule_id: "correlation_id_join"
        active: true
        join_key_expression: "get_session_params('correlation_id')"
```

Operational rules for `CorrelationConfig`:
- Each merged `FULL` conversation holds up to **5 segments**; overly generic join keys matching more than **20 conversations** may be rejected.
- When `CorrelationConfig` merges legs, Insights creates a synthetic `FULL` row alongside `SEGMENT` rows.
- **Always deduplicate segment-level dashboard counts** in `{INSIGHT_DASH_VIEW}` SQL:
  ```sql
  AND (
    ARRAY_LENGTH(t.correlation_info.correlation_types) = 0
    OR 'SEGMENT' IN UNNEST(t.correlation_info.correlation_types)
  )
  ```
- **Filter Bar & `ListConversations` Syntax**: Use colon syntax for custom labels:
  ```text
  labels.correlation_id:"CORR-20261115-MULTI1"
  labels.customer_tier:"platinum"
  ```
  (`=` is rejected for `labels.<key>` in the Filter Bar and `:generativeInsights` `filter`).

---

## 6. CLI Lifecycle (`sync_labeling_rules.py`)

```bash
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" validate --file labeling_rules.yaml
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" test --file labeling_rules.yaml --medium phone
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" diff --file labeling_rules.yaml
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" push --file labeling_rules.yaml --dry-run
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" push --file labeling_rules.yaml
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" backfill --file labeling_rules.yaml --dry-run
```
