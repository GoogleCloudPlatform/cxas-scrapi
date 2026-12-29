# CX Insights Dashboard Use-Case Catalog & Mode 1 Ideation Guide

This reference powers **Mode 1 (Open-Ended Discovery & Use-Case Ideation)**. When a stakeholder asks *"what dashboards can we build?"* or shares broad operational goals without exact chart specs, run corpus discovery first and map discovered signals to the 9 CX Insights analytics pillars below.

---

## 1. Signal-to-Pillar Readiness Matrix

Never propose charts for unpopulated signals. Match `discover_insights_corpus.py` output fields to eligible analytics pillars:

| Pillar | Discovery Signal Required | Best Visual Tier | Primary Audience |
| :--- | :--- | :--- | :--- |
| **1. Executive Containment & Volume** | `sampled_conversations > 0` | Executive Bento | Leadership, Product Owners |
| **2. Quality AI Conversation Outcomes** | `conversation_outcome_classification` or custom scorecards in `full_sample_qa_scorecards` | Executive Bento or Standard | CX Ops, Product, Bot Authors |
| **3. Agent Quality & Behavioral Coaching** | `agent_quality` or portable custom `qaScorecards` (via `CreateQaScorecard`) | Standard Operational | Conversation Designers, QA |
| **4. Guardrails & Safety Posture** | `guardrails` scorecard or `full_sample_interventions > 0` | Standard or Bento | Trust & Safety, SecOps, Risk |
| **5. Voice Audio & Redaction Health** | `medium_breakdown.PHONE_CALL > 0` or `voice_quality` or `full_sample_redaction_turns > 0` | Standard Operational | Telephony, Compliance, SRE |
| **6. Tool Reliability, Sub-Agents & Latency SLOs** | `full_sample_tools_seen` or `full_sample_turns_with_e2e_latency > 0` | Executive Bento or Standard | Platform Eng, SRE, Backend |
| **7. Topic Drivers & Phrase Highlights** | `issue_models` / `full_sample_issues_seen` / `phrase_matchers` | Standard Operational | Operations Analysts, Product |
| **8. Agent Assist Adoption & Knowledge ROI** | `full_sample_agent_assist_signals` or `full_sample_summaries_count > 0` | Standard Operational | Contact Center Ops, WFO |
| **9. Custom Variable Cohorts & Multi-Leg Journeys** | `populated_labels`, `unbridged_variables`, or `correlation_config.configured` | Executive Bento or Standard | Solutions Architects, Analytics |

---

## 2. Detailed Pillar Catalog & KPI Menu

### Pillar 1: Executive Containment & Volume
- **Core Questions Answered**: How much traffic is handled self-service? Which applications or channels outperform? Is sentiment positive?
- **Recommended Tiles**:
  - `Containment Rate (%)` (`SCORE_CARD` or `4x4` Bento Hero with daily volume ramp + resolved/partial/escalated split)
  - `Total Sessions` & `Unique Users` (`SCORE_CARD` using `userIdentifier` label or obfuscated user ID)
  - `Average Handle Time (s)` & `Average Turn Depth` (`SCORE_CARD` / `BAR`)
  - `Contained vs Escalated Volume by Application` (`BAR` grouped/stacked by `adm.agent_display_name` or mapped UUIDs)
  - `Daily Conversation Volume by Channel / Medium` (`BAR` or `AREA` across `CHAT` and `PHONE_CALL`)
  - `Portfolio Summary Matrix` (`TABLE` with `col1..colN`)

### Pillar 2: Quality AI Conversation Outcomes & Funnel Drop-Off
- **Core Questions Answered**: Beyond technical handoff flags, did the virtual agent actually resolve the user's intent or leave them partially resolved, redirected, or abandoned?
- **Built-in Scorecard Signals** (`qa_scorecard_id = 'conversation_outcome_classification'`):
  - `conversation_outcome_RC01`: `succeeded`, `partially_succeeded`, `redirected`, `abandoned`, `escalated` (or `successfully resolved`, `partially resolved`, `abandoned`, `redirected`, `escalated`)
  - `conversation_escalation_initiator_role_RC01`: `user`, `agent`, `no_escalation`
  - `conversation_ai_aversion_RC01`: `no_aversion`, `moderate_aversion`, `high_aversion`
  - `conversation_escalation_reason_RC01`: free-text or categorized escalation trigger
- **Recommended Tiles**:
  - `Verified Resolution Rate (%)` & `AI Aversion Rate (%)` (`SCORE_CARD`)
  - `Outcome Mix` (Center-labeled Donut `PIE` + bottom callout tiles)
  - `Escalation Initiator vs AI Aversion Matrix` (`BAR` multi-row breakdown)
  - `Outcome Mix by Application or Entry Sub-Agent` (`BAR` 100% stacked or grouped)

### Pillar 3: Agent Quality & Behavioral Coaching
- **Core Questions Answered**: Why are sessions stalling? Are agents repeating loops, falling back to system errors, ignoring context, or being overly verbose?
- **Built-in Scorecard Signals** (`qa_scorecard_id = 'agent_quality'` or custom QA scorecards):
  - Loop detection (`stuck_in_loop`), system error fallbacks, abrupt disconnects, silent transfers, context retention, helpfulness, hallucination checks, frustration handling, excessive verbosity, off-topic drift.
- **Recommended Tiles**:
  - `Agent Quality Pass Rate (%)` (`SCORE_CARD` or `GAUGE`)
  - `Behavioral Check Pass/Fail Leaderboard` (`BAR` progress-track cards across checks)
  - `Sentiment vs Turn Effort` (`SCATTER` plotting `turn_count` vs `client_sentiment_score`)
  - `NLU Fallback & Low-Confidence Intents` (`TABLE` over `t.dialogflow_interaction_data`)

### Pillar 4: Guardrails & Safety Posture
- **Core Questions Answered**: Is the virtual agent leaking internal prompt/tool text, encountering adversarial jailbreaks, or triggering runtime supervisor interventions?
- **Signals**: `qa_scorecard_id = 'guardrails'` + `t.ces_agent_intervention_aggregated_status.issue_stats`.
- **Recommended Tiles**:
  - `Guardrails Pass Rate (%)` & `Supervisor Impacted Sessions` (`SCORE_CARD`)
  - `Safety Evaluator Compliance Bars` (Internal verbiage leakage, adversarial behavior, brand safety)
  - `Runtime Supervisor Intervention Breakdown` (`TABLE` by `stats.issue_type`)

### Pillar 5: Voice Audio Quality & Redaction Health
- **Core Questions Answered**: Are callers dropping due to silence/dead air, audio cutoffs, STT mismatches, or barge-in friction? Are PII redaction gates failing open?
- **Signals**: `t.silence_percentage`, `t.ccai_transcription_metadata`, `qa_scorecard_id = 'voice_quality'`, `t.ces_redaction_data`, `t.ces_redaction_health_data`, plus CEL DLP fallback labels when `ces_redaction_*` is `NULL`.
- **Recommended Tiles**:
  - `Voice Quality Pass Rate (%)`, `Average Silence (%)`, `Redacted Turns`, `Fail-Open Redaction Turns` (`SCORE_CARD`)
  - `Redaction Turns by Status` (`BAR`: `OK`, `PARTIAL_FAIL_OPEN`, `FAIL_OPEN`)
  - `Redacted Findings by Info Type` (`PIE` over `t.ces_redaction_data.findings_by_info_type`)
  - `High-Silence Voice Outliers` (`TABLE`)

### Pillar 6: Tool Reliability, Sub-Agent Routing & Latency SLOs
- **Core Questions Answered**: Which tools or remote sub-agents add tail latency or fail silently? Are turns staying within the target latency SLO (for example <= 5,000 ms or <= 2,500 ms)?
- **Signals**: `t.dialogflow_interaction_data` (`end_to_end_latency_ms`, `llm_data`, `tts_data`, `tool_data`), `t.conversational_agent_tool_data`, `lastTransferSubAgentNames`.
- **Recommended Tiles**:
  - `Measured Turns`, `E2E p50 / p95 (ms)`, `Turns Within SLO Target (%)`, `Tool Success Rate (%)` (`SCORE_CARD` sparklines)
  - `Interactive Latency by Segment (p50 / p90 / p95)` (`BAR` with clickable pill toggle)
  - `Daily Turn Latency Percentiles with SLO Threshold` (`LINE` + `rule` mark)
  - `Critical Path Breakdown (E2E vs LLM vs Tool)` (`BAR` grouped with `xOffset`)
  - `Entry Sub-Agent Containment` & `Tool Execution Leaderboard` (`BAR` / `TABLE`)

### Pillar 7: Topic Drivers & Phrase Highlights
- **Core Questions Answered**: What are callers asking about most, which topics fail containment, and how often do custom compliance or churn phrases appear?
- **Signals**: `UNNEST(t.issue_dimension_metadata)` + `phrase_matchers`.
- **Recommended Tiles**:
  - `Top 10 Contact Drivers by Volume & Containment` (`BAR`)
  - `Average Handle Time by Issue Category` (`BAR`)
  - `Issue Performance & Sentiment Matrix` (`TABLE`)

### Pillar 8: Agent Assist Adoption & Knowledge ROI
- **Core Questions Answered**: When human agents handle escalated or direct sessions, are Knowledge Assist, Smart Reply, Summarization, and AI Coach suggestions displayed, clicked, and adopted?
- **Signals**: `t.knowledge_search_results`, `t.knowledge_assist_results`, `t.summarization_results`, `t.smart_reply_results`, `t.ai_coach_results`.
- **Recommended Tiles**:
  - `Knowledge Assist Trigger & Click-Through Rate (%)` (`SCORE_CARD`)
  - `Summarization Generation & Agent Edit Distance` (`BAR` / `TABLE`)
  - `AI Coach Suggestion Adoption by Trigger Event` (`BAR`)

### Pillar 9: Custom Variable Cohorts & Multi-Leg Journeys
- **Core Questions Answered**: How do containment, latency, and escalation vary by business segment (`customer_tier`, `auth_level`, `ingress_channel`, `product_line`), and how do multi-leg sessions stitch together?
- **Signals**: Custom `AutoLabelingRule` keys in `UNNEST(t.custom_labels)`, `CorrelationConfig` (`SEGMENT` vs `FULL`), and local `app.json` `unbridged_variables`.
- **Recommended Tiles**:
  - `Tagged Sessions`, `Distinct Correlation IDs`, `Multi-Leg Shared Journeys` (`SCORE_CARD`)
  - `Containment by Business Tier & Auth Level` (`BAR`)
  - `Filter-Ready Session & Correlation Lookup Ledger` (`TABLE` including correlation keys, caller attributes, and timestamps)

---

## 3. Mode 1 Discovery-to-Proposal Conversation Pattern

Follow this structured sequence when the user starts open-ended:

1. **Run Discovery First**:
   - Execute `discover_insights_corpus.py --project-id <PROJECT_ID> --auto-locate --probe-sql` (plus `--agent-dir <PATH>` if a local CES app exists).
2. **Summarize Live Corpus Reality in 4 Bullets**:
   - Active region, sampled conversation count, date span, and mediums (`CHAT` vs `PHONE_CALL`).
   - Detected applications/agents (`agent_id_breakdown`) and whether test/prototype traffic should be excluded.
   - Populated signals: QAI scorecards, tool/latency telemetry, custom labels, correlation status, and any `unbridged_variables` found in `app.json`.
3. **Propose a Tailored Tab Blueprint (3 to 5 Tabs)**:
   - Present `recommended_dashboard_tabs` mapped to the customer's persona (e.g. Executive Launch Report vs SRE & Ops Cockpit).
   - Offer the choice between **Executive Bento** (rich narrative multi-layer cards) and **Standard Operational** (clean Material charts).
   - Ask 1 concise confirmation question before generating `labeling_rules.yaml` / `dashboards.yaml`.
