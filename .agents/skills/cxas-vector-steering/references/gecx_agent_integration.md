# CXAS SCRAPI (GECX / CES) & Google ADK Integration Guide

This reference details how Vector Steering integrates natively with `cxas-scrapi` local agent workspaces (`app.json`, `environment.json`, `toolsets/`, `tools/`, `agents/`) as well as standalone Google ADK Python agents.

---

## 1. Native `cxas-scrapi` OpenAPI Toolset & `environment.json` Contract

In CX Agent Studio (CES), Python tools execute inside a sandboxed runtime without raw internet sockets; outbound HTTPS calls route through declared **OpenAPI Toolsets** (`toolsets/<toolset_name>/`).

1. **Tool Invocation Namespace**:
   CES exposes each OpenAPI operation inside Python tools as:
   ```python
   tools.<toolset_displayName>_<operationId>(payload)
   ```
   When `toolset_name: "vector_intent_router"` and `operation_id: "classify_intent"`, `scaffold_agent_tools.py` wires `tools.vector_intent_router_classify_intent(payload)` automatically.
2. **Environment-Specific URL Resolution (`$env_var` + `environment.json`)**:
   Passing `--sync-env-json` to `scaffold_agent_tools.py` sets `url: $env_var` inside `open_api_schema.yaml` and writes the target Cloud Function URL into `<app_dir>/environment.json` under `toolsets.vector_intent_router.openApiToolset.url`. When you run `uv run cxas push --app-dir <app_dir> --to <app> --env-file <app_dir>/environment.json`, SCRAPI resolves `$env_var` cleanly per environment (dev, UAT, prod) without mutating committed schema files.

---

## 2. Structured Session State (`_vector_steering_state`) & `cxas lint` Hygiene

To prevent session variable sprawl and satisfy `cxas lint` (`V100` / `V101` / `V102`), Vector Steering registers:
1. `Intent` (`STRING`): Canonical resolved intent consumed by child-agent `transferRules` (`Intent == 'cancel_order'`).
2. `tenant_id` (`STRING`): Optional active brand, plan, or tier identifier.
3. `_vector_steering_state` (`OBJECT`): Encapsulates multi-turn disambiguation state (`mode`, `last_query`, `previous_top_intents`, `no_match_count`).

Pass `--merge-app-vars` to `scaffold_agent_tools.py` to merge missing variable declarations into `<app_dir>/app.json`, and `--wire-steering-agent <AgentName>` to register `intent_classifier`, `update_intent`, and `vector_intent_router` on your steering sub-agent JSON.

---

## 3. Two-Turn Disambiguation & Zero-Hop Fast Path

1. **Turn 1 (Ambiguous Utterance)**:
   - Caller: *"I need to check my card balance."*
   - `intent_classifier` queries the Cloud Function -> receives `check_credit_balance` (`0.78`) and `check_gift_card_balance` (`0.76`).
   - Because `0.78 - 0.76 = 0.02 < 0.08` (`disambiguation_delta`), `processed_action` is `"DISAMBIGUATION_REQUIRED"`, enriching each candidate with `intent_description` and saving `previous_top_intents`.
   - Gemini either auto-resolves from prior conversation history or asks one concise clarification question in natural customer language.
2. **Turn 2 (Zero-Hop Resolution)**:
   - Caller: *"My gift card."*
   - **Zero-Hop Fast Path**: The steering prompt maps the caller's choice directly to `check_gift_card_balance` from Turn 1's candidates and invokes `update_intent(Intent="check_gift_card_balance")` with `0ms` extra vector DB latency.
   - **Re-Query Safety Net**: If the caller switches topics completely on Turn 2 and `intent_classifier` is called again while `_vector_steering_state.mode == "single"`, it intersects against `previous_top_intents` above `single_mode_min_confidence` (`0.60`) or promotes a high-confidence topic switch automatically.

---

## 4. Latency-Optimized Routing Modes (`--routing-mode`)

Calling `intent_classifier` as a standard LLM tool adds an extra model round-trip (`LLM Pass 1 → Vector Search → LLM Pass 2`), which increases end-to-end turn latency compared to a single-pass prompt when intent count is moderate (`50–200`). `scaffold_agent_tools.py` ships three explicit routing modes so you can choose the exact latency vs. flexibility trade-off for your deployment (see empirical `50/100/150/200` scaling data in [benchmarks.md](benchmarks.md)):

| `--routing-mode` | Execution Path | Steering LLM Passes | Best For |
| :--- | :--- | :---: | :--- |
| **`auto`** *(Default)* | Automatically selects `callback_fast_route` when any intent defines `target_agent`, otherwise falls back to `callback_inject`. | **0/1** | Default zero-config lowest-latency mode for both multi-agent and single-agent CXAS apps. |
| **`callback_fast_route`** *(Recommended for Voice)* | `before_model_callback` invokes `tools.intent_classifier` directly, hides vector tools from the LLM, and returns `Part.from_agent_transfer(agent=target_agent)` immediately on confident matches (`INTENT_SET`). Falls through to 1-pass candidate injection on ties/`NO_MATCH` (and triggers deterministic transfer right after `update_intent`). | **0** on confident match; **1** on tie/OOD | Voice telephony & ultra-low-latency multi-agent routing (`target_agent` set in `intents_catalog.yaml`). |
| **`callback_inject`** | `before_model_callback` invokes `tools.intent_classifier`, hides vector tools, and injects `<vector_steering_candidates>` (Top-3 contrastive descriptions) into `system_instruction` before Gemini executes (with deterministic post-`update_intent` transfer when `target_agent` is mapped). | **1** | Eliminating tool-call round-trip overhead while keeping Gemini in the loop on every turn (or single-agent setups). |
| **`tool_call`** | Gemini invokes `intent_classifier(query=...)` as a standard tool, then inspects `top_matches` on Pass 2 to call `update_intent` or clarify. | **2** | Multi-turn conversational fragment rewriting where LLM query formulation before vector search is prioritized over turn latency. |

> **Important CES Callback Hygiene**: In `callback_inject` and `callback_fast_route` modes, the scaffolded `before_model_callback` automatically hides **both** the Python wrapper (`intent_classifier`) **and** the raw OpenAPI toolset operation (`vector_intent_router_classify_intent`) via `llm_request.config.hide_tool(...)`, and deduplicates follow-up model calls within the same turn using `_vector_steering_state.last_callback_query`.

---

## 5. Calibrating Thresholds with `cxas trace search` & `cxas evals report`

Use `uv run cxas trace search` and `uv run cxas evals report` to inspect live or simulated turns and tune `vector_steering/vector_steering.yaml`:

| Observed Trace Symptom | Adjustment in `vector_steering/vector_steering.yaml` |
| :--- | :--- |
| Casual/out-of-scope remarks trigger specialist flows | Raise `similarity_threshold` from `0.75` -> `0.78–0.80` |
| Paraphrased valid requests land in `NO_MATCH` | Add 10–15 7-axis examples to `training_phrases.csv` or lower `similarity_threshold` to `0.70–0.72` |
| Agent guesses wrong between two sibling intents | Increase `disambiguation_delta` from `0.08` -> `0.10–0.12` |
| Agent asks unnecessary clarification questions | Decrease `disambiguation_delta` from `0.08` -> `0.05` and sharpen `intent_description` exclusions |

---

## 6. Standalone Google ADK Target (`--target adk`)

When building a pure-Python **Google ADK** agent outside CES:
```bash
uv run python .agents/skills/cxas-vector-steering/scripts/scaffold_agent_tools.py \
  --config vector_steering/vector_steering.yaml \
  --app-dir adk_agent/vector_steering_bundle \
  --target adk
```
This compiles `vector_steering_adk_tools.py` with native OIDC `google.oauth2.id_token.fetch_id_token` HTTP transport and `tool_context.state` bindings.
