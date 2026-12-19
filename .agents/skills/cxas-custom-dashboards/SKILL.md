---
name: cxas-custom-dashboards
description: End-to-end conversational builder, corpus discoverer, CEL auto-labeling rule manager, and validator for Google Cloud CX Insights (Customer Experience Insights) Configurable Dashboards. Supports 3 natural-language operating modes (Open-Ended Discovery & Ideation, Custom Variables & CEL AutoLabelingRule/CorrelationConfig to Dashboard with historical backfill, and Executive Bento vs Standard Operational visual tiers), live BigQuery SQL and Vega-Lite v5/v6 preflight via :generativeInsights, and deterministic GitOps sync.
---

# CX Insights Configurable Dashboard & Auto-Labeling Builder

Build, validate, preflight-test, and deploy declarative Configurable Dashboards (`dashboards.yaml`) and Auto-Labeling / Correlation rules (`labeling_rules.yaml`) on Google Cloud CX Insights (`contactcenterinsights.googleapis.com`).

> **How this complements `cxas-configurable-dashboards` and `cxas-autolabel-rules`:** Those skills provide lightweight `cxas insights` CRUD commands for pre-written YAMLs. Use `cxas-custom-dashboards` when you want a unified conversational workflow spanning live/offline corpus and `app.json` variable discovery, Production-verified CEL + `CorrelationConfig` testing and historical backfill, live `:generativeInsights` SQL/Vega-Lite v6 preflight verification, and Executive Bento or Standard Operational multi-tab templates.

Run scripts from your workspace root (or set `SKILL_DIR` to the folder containing this `SKILL.md`):

```bash
SKILL_DIR=".agents/skills/cxas-custom-dashboards"
```

______________________________________________________________________

## 1. Three Natural-Language Operating Modes

Detect the user's intent from natural language and start in the right mode (or run Mode 1 -> Mode 2 -> Mode 3 sequentially on greenfield projects):

### Mode 1: Open-Ended Discovery & Use-Case Ideation

**Trigger**: *"Explore my Insights project"*, *"What dashboards can we build from our data?"*, *"Analyze my conversations and propose KPIs"*, or when no KPI list exists yet.

1. Run [`scripts/discover_insights_corpus.py`](scripts/discover_insights_corpus.py) against the target GCP project (using `--auto-locate` if the region is unknown, and optionally `--agent-dir <path>` to inspect local CX Agent Studio `app.json` variables):

   ```bash
   uv run python "$SKILL_DIR/scripts/discover_insights_corpus.py" \
     --project-id "$PROJECT_ID" \
     --auto-locate \
     --probe-sql \
     --out discovery_report.json
   ```

1. Inspect `recommended_dashboard_tabs`, `restricted_view_detected`, `agents`, `mediums`, `labels_summary`, `issues`, `qa_scorecards`, `tool_outcomes`, `turn_latency_summary`, `correlation_config`, and `unbridged_variables` in `discovery_report.json`.

1. Map discovered signals to the 9-domain catalog in [`references/use_case_catalog_and_ideation.md`](references/use_case_catalog_and_ideation.md) (Executive Overview, Containment & Escalation, Intent & Topic Drivers, Tool Reliability & Latency, Turn Performance & Error Rates, Customer Experience & QA Scorecards, Multi-Turn Journey & Repeat Contact, Compliance & Redaction, Channel Mix) and propose **1 to 4 focused dashboard tabs** tailored to the actual data present.

### Mode 2: Natural-Language Custom Variables & CEL Auto-Labeling -> Dashboard

**Trigger**: *"Track session variable X in a dashboard"*, *"Categorize conversations where tool Y failed or customer called back within 24 hours"*, *"Bridge my CES variables into Insights"*, or *"Unify customer ID across voice and chat"*.

1. If the user has a local CX Agent Studio export directory, scan it first (works offline too):

   ```bash
   uv run python "$SKILL_DIR/scripts/discover_insights_corpus.py" \
     --agent-dir "$AGENT_DIR" \
     --offline
   ```

   Check `unbridged_variables` to spot variables declared in `app.json` (excluding `current_date` and runtime-only blanks) that are not yet indexed by an `AutoLabelingRule`.

1. Read [`references/custom_variables_and_labeling.md`](references/custom_variables_and_labeling.md) and choose only verified CEL helpers documented in CX Insights (`get_session_params`, `get_first_session_param`, `get_end_session_metadata`, `get_last_tool_output`, `get_label`, `get_label_or_empty`, `get_last_subagent`, `get_last_subagent_id`, `get_app_id`, `sanitize_std_label_value`, `first_element_or_empty_string`, `exists_call_back_conversation`, `has_same_caller_conversation_in_n_hours`, `get_same_caller_conversations_in_n_hours`). In production, prefer `get_session_params('<key>')` for `STRING` variables and traverse `conversation.runtimeAnnotations` chunks (`c.updatedVariables`) for `BOOLEAN` or numeric variables (`get_last_session_param` is rollout-dependent and may be rejected on some projects). Never invent unverified CEL helper names (`containsSubAgent`, `hasSessionParam`, etc.).

1. Author declarative `labeling_rules.yaml` (see [`examples/labeling_rules.example.yaml`](examples/labeling_rules.example.yaml)), validate, dry-run test, diff, push, and optionally backfill historical conversations using [`scripts/sync_labeling_rules.py`](scripts/sync_labeling_rules.py):

   ```bash
   uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" validate --file labeling_rules.yaml
   uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" test --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION" --medium phone
   uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" push --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION" --dry-run
   uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" push --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION"
   uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" backfill --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION" --dry-run
   ```

1. Immediately pair each pushed label key (`UNNEST(t.custom_labels)` in SQL and `labels.<key>:"<value>"` in the Filter Bar) or `t.correlation_info.full_conversation_correlation_id` with SQL + Vega-Lite charts in `dashboards.yaml`.

### Mode 3: Visual Tier Selection (`Executive Bento` vs `Standard Operational`)

**Trigger**: *"Build an executive dashboard"*, *"Make it look like a clean Bento summary"*, *"Use KPI cards with sparklines and interactive percentile pills"*, or *"Build an operational analyst drilldown dashboard"*.

- **Standard Operational Tier** (default for analyst debugging and deep drilldowns):
  - Clean single-series or multi-series `SCORE_CARD`, `BAR`, `LINE`, `AREA`, `PIE`, `SANKEY`, `GAUGE`, and flat `TABLE` charts (`mark: "text"` + `col1..colN`).
  - Reference: [`references/sql_and_vega_recipes.md`](references/sql_and_vega_recipes.md) and [`examples/dashboards_standard.example.yaml`](examples/dashboards_standard.example.yaml).
- **Executive Bento Tier** (recommended for leadership readouts, QBRs, and high-signal home tabs):
  - Normalized `[0..100]` top-level `layer` compositions inside CX Insights' 8-column `grid-auto-flow: row dense` grid: `4x4` Containment Hero Cards with daily pill ramps and disposition bars, `2x2` KPI Cards with sparklines, interactive hover tooltips/crosshairs, and status pills (or clean pill-free executive cards), `3x3` Interactive `p50 / p90 / p95` Progress-Track Cards using child-layer `params` + `opacity: 0.001` hit-rect overlays, `2x3` Center-Labeled Donuts with callout tiles, `3x3` Monogrammed Leaderboards, and `8x2` 3-Column Dynamic Takeaway Banners.
  - Reference: [`references/executive_bento_vega_templates.md`](references/executive_bento_vega_templates.md) and [`examples/dashboards_executive_bento.example.yaml`](examples/dashboards_executive_bento.example.yaml).

______________________________________________________________________

## 2. Eight Production Invariants

Every generated or edited dashboard and rule configuration MUST obey these 8 platform invariants (enforced automatically by `sync_dashboards.py` and `sync_labeling_rules.py`):

1. **Always query `{INSIGHT_DASH_VIEW}` with defensive SQL**: Query `FROM {INSIGHT_DASH_VIEW} AS t` (never bare `FROM conversations`, never wrap `{INSIGHT_DASH_VIEW}` in backticks, and never place literal `{INSIGHT_DASH_VIEW}` inside SQL string literals), wrap KPI scalars in `COALESCE(..., 0)` / `SAFE_DIVIDE(...)`, avoid reserved BigQuery CTE/column aliases (`NULLS`, `ROWS`), use `t.conversational_agent_tool_data` (rather than per-turn `d.tool_data`) for per-tool success rates, use exact nested columns (`t.conversation_start_time`, `t.duration_nanos`, `UNNEST(t.agent_dimension_metadata)`, `UNNEST(t.custom_labels)`, `UNNEST(t.dialogflow_interaction_data)`, `UNNEST(t.qa_scorecard_results)`), fall back via `COALESCE(adm.agent_display_name, adm.agent_id, 'Default Agent')` on restricted views, and deduplicate correlated legs via `(ARRAY_LENGTH(t.correlation_info.correlation_types) = 0 OR 'SEGMENT' IN UNNEST(t.correlation_info.correlation_types))`.
1. **Valid `dashboard_id` format**: Use lowercase letters, digits, and hyphens only (`^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$`). Underscores fail API validation on creation and updates.
1. **Always set `type` on `encoding` fields**: Every Vega-Lite `encoding` channel with `field` or `datum` (except `xOffset`, `yOffset`, or untyped `order`) must specify `"type": "nominal" | "ordinal" | "quantitative" | "temporal"`. This applies to `TABLE` `col1..colN` fields, inside child layers, and after `transform` (`calculate`, `aggregate`, `joinaggregate`, `window`, `fold`).
1. **Top-level `layer` only & child-layer `params` only**: Never use `hconcat` or `vconcat` (which break CX Insights' `width: "container"` SVG autosizing). In Vega-Lite v6 + Insights rendering, interactive `params` (`select: point`) inside a `layer` spec must be attached to a **single leaf child layer** (with an `opacity: 0.001` top hit-rect layer so pill text clicks register cleanly), never at top-level `layer`.
1. **Tab-level `date_range` & 8-column dense grid sizing**: Top-level `Dashboard.date_range` is ignored by the backend; always set `date_range` (`relative: {quantity: N, unit: "DAY"}`) on each Tab `container` inside `root_container.widgets`. Place `chart` widgets (`width: 1..8`, `height >= 2` for layered cards so compact-scorecard stripping never triggers) directly under each Tab `container` to share a unified 8-column `grid-auto-flow: row dense` grid.
1. **Verified `TABLE` schemas (`mark: "text"` + `col1..colN`)**: `TABLE` widgets MUST NOT use `mark: "table"`. Use `mark: "text"` with `encoding` keys `col1`, `col2`, ... (`title`, `field`, `type`) in display column order.
1. **Live `:generativeInsights` SQL & Vega preflight (`verify`)**: Before `push`, always run `sync_dashboards.py verify` (and `--filter 'labels.<key>:"<value>"'` when custom label filters are used) so every SQL query executes against real `{INSIGHT_DASH_VIEW}` data via `:generativeInsights`.
1. **Verified CEL functions & non-destructive `diff` before `push`**: Keep exported CES `STRING` variables at `"default": ""` in `app.json` so Turn-1 values emit into `updatedVariables`, use only documented Insights CEL helpers in `labeling_rules.yaml`, run `sync_labeling_rules.py test` and `diff` first, and pass `--force` only when intentionally deleting unlisted remote resources.

______________________________________________________________________

## 3. Script Reference (`$SKILL_DIR/scripts/`)

All three scripts use `GOOGLE_ACCESS_TOKEN`, `google.auth.default()`, or `gcloud` CLI fallback (with `requests` and `pyyaml`).

### `discover_insights_corpus.py` (Read-Only Corpus & Agent Variable Discovery)

```bash
# Live discovery across common regions + SQL schema probe
uv run python "$SKILL_DIR/scripts/discover_insights_corpus.py" \
  --project-id "$PROJECT_ID" \
  --auto-locate \
  --probe-sql \
  --max-conversations 300 \
  --full-sample 25 \
  --out discovery_report.json

# Compare remote labels against local CXAS app.json variables (or offline scan)
uv run python "$SKILL_DIR/scripts/discover_insights_corpus.py" \
  --agent-dir "$AGENT_DIR" \
  --offline
```

### `sync_labeling_rules.py` (Auto-Labeling Rules, CorrelationConfig & Backfill)

Supports `AutoLabelingRule` (`conditions[].condition`, `labelKey`, `labelKeyType`, `active`, `displayName`), optional `correlationConfig` (`fullJourneyCorrelationRule`), live `:test` / `:testCorrelationConfig`, and client-side historical `backfill`.

```bash
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" validate --file labeling_rules.yaml
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" list --project-id "$PROJECT_ID" --location "$LOCATION"
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" pull --project-id "$PROJECT_ID" --location "$LOCATION" --out pulled_rules.yaml
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" test --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION" --medium phone
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" diff --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION"
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" push --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION" --dry-run
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" push --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION"
uv run python "$SKILL_DIR/scripts/sync_labeling_rules.py" backfill --file labeling_rules.yaml --project-id "$PROJECT_ID" --location "$LOCATION" --max-conversations 100 --dry-run
```

### `sync_dashboards.py` (Configurable Dashboards GitOps & Live SQL Preflight)

```bash
# Offline structural, grid, SQL, and Vega-Lite v6 AST checks
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" validate --file dashboards.yaml

# Live preflight execution against {INSIGHT_DASH_VIEW} via :generativeInsights
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" verify \
  --file dashboards.yaml \
  --project-id "$PROJECT_ID" \
  --location "$LOCATION" \
  --last-days 30

# Filter a single dashboard or allow zero-row queries during greenfield setup
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" verify \
  --file dashboards.yaml \
  --project-id "$PROJECT_ID" \
  --location "$LOCATION" \
  --only-dashboard exec-bento-overview \
  --allow-empty

# Diff, dry-run push, and live deploy
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" diff --file dashboards.yaml --project-id "$PROJECT_ID" --location "$LOCATION"
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" push --file dashboards.yaml --project-id "$PROJECT_ID" --location "$LOCATION" --dry-run
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" push --file dashboards.yaml --project-id "$PROJECT_ID" --location "$LOCATION"

# Inventory, export, or delete a dashboard
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" list --project-id "$PROJECT_ID" --location "$LOCATION"
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" pull --project-id "$PROJECT_ID" --location "$LOCATION" --out backup_dashboards.yaml
uv run python "$SKILL_DIR/scripts/sync_dashboards.py" delete --project-id "$PROJECT_ID" --location "$LOCATION" --dashboard-id old-tab-id
```

______________________________________________________________________

## 4. Reference & Example Index

- [`references/use_case_catalog_and_ideation.md`](references/use_case_catalog_and_ideation.md): 9 analytics domains, 3-to-4-tab blueprints, discovery-signal-to-chart mapping, and predefined dashboard alignment.
- [`references/custom_variables_and_labeling.md`](references/custom_variables_and_labeling.md): Verified CEL built-in functions, CXAS session parameter / end-session metadata / disconnect / nested tool outcome recipes, multi-channel `CorrelationConfig`, custom Quality AI scorecards & `AnalysisRule` precedence, historical `backfill`, and `labeling_rules.yaml` schema.
- [`references/sql_and_vega_recipes.md`](references/sql_and_vega_recipes.md): `{INSIGHT_DASH_VIEW}` table schema, restricted-view fallbacks, native CES voice/DLP notes, BigQuery SQL helpers, and standard Vega-Lite templates.
- [`references/executive_bento_vega_templates.md`](references/executive_bento_vega_templates.md): Parameterized Executive Bento `[0..100]` Vega-Lite layer patterns (KPI cards with sparklines, progress bars, ranked pill tables, 2x2 quadrants, and interactive multi-metric toggle cards).
- [`examples/labeling_rules.example.yaml`](examples/labeling_rules.example.yaml): Clean generic auto-labeling + journey correlation example.
- [`examples/dashboards_standard.example.yaml`](examples/dashboards_standard.example.yaml): Clean generic Standard Operational multi-tab example.
- [`examples/dashboards_executive_bento.example.yaml`](examples/dashboards_executive_bento.example.yaml): Clean generic Executive Bento example featuring interactive percentile toggles and sparkline KPI cards.

______________________________________________________________________

## 5. Authentication, IAM & Viewing Dashboards in Google Cloud Console

- **Authentication**: Scripts automatically acquire OAuth tokens from `GOOGLE_ACCESS_TOKEN`, Application Default Credentials (`google.auth.default()`), or `gcloud auth print-access-token`, and attach `x-goog-user-project` when needed.
- **IAM Roles**:
  - Viewing dashboards and querying metrics: `roles/contactcenterinsights.viewer` (or `roles/contactcenterinsights.authorizedViewer` when fine-grained access control is enabled; note `viewer` cannot create analyses or write feedback labels).
  - Creating, updating, or deleting dashboards, auto-labeling rules, and correlation configs: `roles/contactcenterinsights.editor` or `roles/contactcenterinsights.admin` (plus `roles/browser` when listing project resources).
- **Console Viewing & Preview UI Notes**:
  - Open **CX Insights -> Dashboards** in the Google Cloud Console (or CX Agent Studio / Insights Console under your project and location) to view deployed tabs alongside predefined dashboards.
  - Manage rules in **Settings -> Auto-labeling rules** and **Correlation settings**.
  - **Preview availability**: Configurable Dashboards and Generative Insights features are rolled out progressively per GCP project. If the REST API (`sync_dashboards.py verify` and `push`) succeeds while a custom tab is not yet visible in your Console navigation, confirm with your Google Cloud account team that the Configurable Dashboards UI preview flag is enabled for your project ID, and continue validating queries live via `sync_dashboards.py verify`.
