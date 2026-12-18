---
name: cxas-vector-steering
description: >-
  Opt-in Two-Tower Hybrid Vector Intent Classification and Routing skill for
  large-catalog CX Agent Studio (CXAS / GECX / CES) and Google ADK agents
  (50-500+ intents, overlapping sibling domains, multi-tenant isolation, or
  strict Turn-1 voice latency) using stateless Cloud Run Functions and managed
  Vertex AI Vector Search. Use when adding vector-based intent routing,
  scaffolding intent_classifier/update_intent tools or fast-route callbacks,
  calibrating similarity/disambiguation thresholds, or auditing intent corpora.
  Do NOT use for small-to-medium agents (<40 tasks) where
  cxas-self-steering-agent or cxas-agent-foundry is simpler with zero external
  GCP infrastructure, or for voice synthesis tuning
  (cxas-composite-voice-agent-optimizer).
---

# CXAS Vector Steering — Two-Tower Hybrid Vector Intent Routing

`cxas-vector-steering` is an **opt-in, additive routing skill** for large-scale CX Agent Studio (`cxas-scrapi`) and Google ADK agents (`50–500+` intents) built on a **100% stateless, horizontally scalable serverless stack** (Gen2 Cloud Run Functions + managed Vertex AI Vector Search):

1. **Tower 1 (Deterministic Semantic Retrieval)**: Vertex AI Embeddings (`text-embedding-005` / `text-embedding-004` / `text-multilingual-embedding-002` with symmetric `SEMANTIC_SIMILARITY` + L2 normalization) + managed Vertex AI Vector Search (`BRUTE_FORCE` for `<30k` exact recall, or `TREE_AH` for `>=30k` scale) retrieves nearest-neighbor intents in `~20 ms` ANN (`~120 ms` server p50 including embedding).
1. **Mathematical Gating Middleware**: Evaluates `similarity_threshold` (`0.75`), `disambiguation_delta` (`0.08`), and deterministic multi-tenant/agent-scope filters.
1. **Tower 2 (Fast-Route Transfer & Focused Gemini Disambiguation)**: On confident matches, `before_model_callback` (`--routing-mode auto` / `callback_fast_route`) transfers directly via `Part.from_agent_transfer` with **0 steering LLM passes** (`2.25x` faster on live CES). On ambiguous ties or out-of-domain turns, it injects only the top `1–3` contrastive candidates into a single Gemini pass—protected by a strict `update_intent` allowlist (`0.0%` intent hallucination).

## How `cxas-vector-steering` Complements Other SCRAPI Skills

This skill is designed to **coexist cleanly** with the rest of `cxas-scrapi` without replacing simpler patterns:

| Scenario                                                                                             | Recommended Skill                                                                        | Why                                                                                                                                                                           |
| :--------------------------------------------------------------------------------------------------- | :--------------------------------------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Small-to-medium agent (`5–40` tasks), zero extra GCP infra**                                       | [cxas-self-steering-agent](../cxas-self-steering-agent/SKILL.md)                         | Single root agent with Jinja progressive disclosure (`open_playbook` / `load_task`), natural single-agent continuity, and zero external cloud resources.                      |
| **End-to-end PRD → build → eval → debug lifecycle**                                                  | [cxas-agent-foundry](../cxas-agent-foundry/SKILL.md)                                     | Core agent lifecycle skill; pair with `cxas-vector-steering` only when intent routing scale justifies a dedicated vector tier.                                                |
| **Large catalog (`50–500+` intents), sibling clashes, multi-tenant, or strict Turn-1 voice latency** | **`cxas-vector-steering`** *(this skill)*                                                | Flat `O(1)` retrieval, `-94%` to `-97%` fewer routing tokens, `90–100%` safe ambiguous-tie clarification (vs. `50%` monolithic at `N=200`), and `1.29 s` live CES Turn-1 p50. |
| **Migrating large DFCX intent catalogs**                                                             | [cxas-dfcx-migration](../cxas-dfcx-migration/SKILL.md) + **`cxas-vector-steering`**      | Migrate structure first, then optionally offload 50–500+ intents to vector steering.                                                                                          |
| **Voice persona, audio tags, & Chirp 3 HD tuning**                                                   | [cxas-composite-voice-agent-optimizer](../cxas-composite-voice-agent-optimizer/SKILL.md) | Orthogonal—run alongside `cxas-vector-steering` on the same voice app.                                                                                                        |

______________________________________________________________________

## Bundled Scripts & Resources

All scripts and starter templates live inside `.agents/skills/cxas-vector-steering/` (installed automatically into any workspace via `uv run cxas init`):

- [scripts/bootstrap_from_scrapi.py](scripts/bootstrap_from_scrapi.py): Reads `gecx-config.json` and harvests existing specialist sub-agents from a pulled CXAS app (`cxas_app/<App>/`) into `vector_steering/vector_steering.yaml`, `vector_steering/intents_catalog.yaml`, and `vector_steering/training_phrases.csv`.
- [scripts/analyze_dataset.py](scripts/analyze_dataset.py): Pre-indexing `--strict` corpus diagnostic gate catching nulls, phrase collisions, `>5x` class skew, unmasked catalog nouns, and accidental PII/PHI leaks across `.csv`, `.tsv`, `.json`, and `.jsonl`.
- [scripts/config_loader.py](scripts/config_loader.py): Strict regex security validators, `gecx-config.json` workspace locator, and proactive ML/Vector DB config advisor (`advise_vector_configuration`).
- [scripts/provision_infra.py](scripts/provision_infra.py): End-to-end GCP provisioner (`--dry-run` supported) for GCS, `BRUTE_FORCE` / `TREE_AH` Index, Index Endpoint, and OIDC-authenticated Gen2 Cloud Function ([resources/cloud_function/main.py](resources/cloud_function/main.py)).
- [scripts/embed_and_sync.py](scripts/embed_and_sync.py): Multi-environment embedder, timestamped GCS backup archiver, resumable uploader, and Vertex AI index updater (`--skip-upload`, `--upload-and-trigger`).
- [scripts/scaffold_agent_tools.py](scripts/scaffold_agent_tools.py): Compiles CES-compliant `toolsets/` (`url: $env_var` + `environment.json`), `tools/`, optional `before_model_callbacks/` (`--routing-mode {auto,callback_fast_route,callback_inject,tool_call}`), `app.json` variable declarations, sub-agent wiring, tool unit tests, starter `cxas evals` TurnEvals YAML (`vector_steering_turn_evals.yaml`), and steering XML instructions for CXAS (`--target gecx`) and Google ADK (`--target adk`).
- [scripts/calibrate_thresholds.py](scripts/calibrate_thresholds.py): Fast offline `numpy` calibrator that sweeps `(similarity_threshold, disambiguation_delta)` over `symmetric_embeddings.json` (Leave-One-Out or held-out + OOD) to maximize 0-LLM fast-routing while bounding false routes and surfacing confusable sibling pairs.
- [scripts/benchmark_scaling.py](scripts/benchmark_scaling.py): Reproducible `50 / 100 / 150 / 200` intent scaling benchmark comparing monolithic prompt routing against all three Vector Steering latency modes (and optional live CXAS CES `runSession` span telemetry). See empirical results in [references/benchmarks.md](references/benchmarks.md).

______________________________________________________________________

## Mandatory Safety & Approval Gates

1. **No Unapproved Cloud Provisioning or Billing Spend**: Always run `provision_infra.py --dry-run` and `embed_and_sync.py --dry-run` first. Present the exact GCP project, region, machine type, and resources to the user and obtain **explicit written approval** before creating or updating cloud resources.
1. **No Unapproved Remote Agent Push**: Before pushing to CX Agent Studio, snapshot the current live state with `uv run cxas versions create`, run `uv run cxas lint --app-dir cxas_app/<YourAgentDir>`, suggest running `uv run cxas llm-lint` on the modified steering agent directory, and obtain **explicit written approval** before running `uv run cxas push`.
1. **Zero Customer Hardcoding & Zero PII/PHI in Corpora**: Keep all project IDs, buckets, index IDs, thresholds, tenant rules, and entity masks inside `vector_steering/vector_steering.yaml`, `vector_steering/intents_catalog.yaml`, and `environment.json`. Never include real customer PII/PHI/PCI (names, SSNs, MRNs, card/order numbers, emails, or phone numbers) in `training_phrases.csv`.

______________________________________________________________________

## End-to-End SCRAPI Deployment Workflow

Follow these phases in order when deploying Vector Steering to any new or existing CXAS SCRAPI or Google ADK agent.

### Phase 0: Architectural Fit, Latency Mode Selection & Proactive Vector DB Advisory

Read [references/vector_db_and_embedding_tuning.md](references/vector_db_and_embedding_tuning.md) and [references/benchmarks.md](references/benchmarks.md) first so you proactively guide the user toward optimal model, index, and latency routing settings:

1. **Evaluate Fit & Choose the Right Latency Routing Mode**:
   - `< 40` distinct tasks with no strict multi-tenant or mathematical-cutoff requirements: Prefer [cxas-self-steering-agent](../cxas-self-steering-agent/SKILL.md) (zero external GCP infrastructure, natural single-agent history).
   - `50–500+` intents, overlapping domain vocabulary, voice telephony latency constraints, or multi-tenant/regulated workflows: Proceed with Vector Steering and pick the optimal `--routing-mode`:
     - **`callback_fast_route` (Recommended for Voice & Lowest Latency)**: Calls `intent_classifier` inside `before_model_callback`, hides vector tools from Gemini, and transfers directly via `Part.from_agent_transfer` on confident matches (**0 steering LLM passes**, **2.25x faster** end-to-end on live CES than a 200-intent monolithic prompt), falling through to 1 LLM pass only on ambiguous ties or `NO_MATCH`.
     - **`callback_inject` (Single-Pass Pre-Model Injection)**: Calls `intent_classifier` inside `before_model_callback` and injects Top-3 contrastive candidates into `system_instruction`—eliminating the extra LLM tool-call round-trip while keeping Gemini in the loop on every turn (`-79%` to `-94%` fewer prompt tokens).
     - **`tool_call` (Classic Tool-Calling / Multi-Intent Query Reformulation)**: Exposes `intent_classifier` as an LLM tool so Gemini can reformulate multi-turn fragments before querying. Best when conversational query rewriting matters more than the ~1s extra tool-call LLM round-trip.
1. **Proactively Recommend the Optimal Vector Configuration**:
   - **Embedding Model**: `text-embedding-005` (new English builds), `text-embedding-004` (existing calibrated baselines), `text-multilingual-embedding-002` (100+ languages / bilingual callers), or `gemini-embedding-001` (multi-clause triage with MRL `768`/`1536` + `normalize_l2: true`). Always lock symmetric `SEMANTIC_SIMILARITY`.
   - **Index Algorithm**: `BRUTE_FORCE` for `< 30,000` phrases (`100.0%` exact recall in `5–15ms`, zero leaf-partition misses) vs. `TREE_AH` for `>= 30,000` vectors.
   - **Distance Measure**: `COSINE_DISTANCE` (safe default) vs. `DOT_PRODUCT_DISTANCE` paired with `normalize_l2: true` (`~15–25%` faster SIMD throughput at `>500 RPS`).
   - **Update Method**: `BATCH_UPDATE` (GitHub Actions CI/CD releases) vs. `STREAM_UPDATE` (`<5s` real-time operational hotfixes).

### Phase 1: SCRAPI Workspace Bootstrap & Domain Signal Extraction

Read [references/corpus_engineering.md](references/corpus_engineering.md) and [references/domain_playbooks.md](references/domain_playbooks.md) before authoring intents.

1. **Path A — Existing CXAS Agent (Brownfield)**:
   - Pull the latest agent locally if not already exported:
     ```bash
     uv run cxas pull "<App Display Name or Resource>" --target-dir cxas_app/
     ```
   - Bootstrap Vector Steering directly from `gecx-config.json` and the pulled CXAS app directory:
     ```bash
     uv run python .agents/skills/cxas-vector-steering/scripts/bootstrap_from_scrapi.py \
       --app-dir cxas_app/<YourAgentDir> \
       --output-dir vector_steering
     ```
   - Optionally mine real non-contained caller phrasing via `uv run cxas trace search` (scrubbing all PII/PHI before adding to `vector_steering/training_phrases.csv`).
1. **Path B — Greenfield Agent (PRD or Vertical Only)**:
   - Run `bootstrap_from_scrapi.py` to initialize `vector_steering/` from [vector_steering.example.yaml](resources/config/vector_steering.example.yaml) and [intents_catalog.example.yaml](resources/config/intents_catalog.example.yaml), then derive domain intents, confusable sibling pairs, industry acronyms, and `entity_mask_patterns` using [references/domain_playbooks.md](references/domain_playbooks.md).

### Phase 2: Contrastive Catalog & 7-Axis Corpus Synthesis

1. **Author `vector_steering/intents_catalog.yaml`**:
   - Write contrastive 1–2 sentence `description` fields stating both **inclusion** and **exclusion** boundaries against sibling intents.
   - Configure `allowed_tenants`, `excluded_tenants`, and `suppress_in_agents` where applicable.
1. **Synthesize `vector_steering/training_phrases.csv` Across All 7 Axes**:
   - Distribute `25–60` phrases per intent (`8–12` for rapid prototypes) across direct imperatives, polite questions, layperson symptom stories, domain acronyms, voice ASR speech, chat shorthand, and hard-negative boundary phrases.
   - Generalize high-gravity catalog nouns and add regex guards to `dataset.entity_mask_patterns` in `vector_steering/vector_steering.yaml`.
1. **Run the Strict Corpus Diagnostic Gate (Mandatory)**:
   ```bash
   uv run python .agents/skills/cxas-vector-steering/scripts/analyze_dataset.py \
     --config vector_steering/vector_steering.yaml \
     --strict
   ```

### Phase 3: GCP Infrastructure Provisioning & Vector Indexing

Read [references/gcp_provisioning_and_cicd.md](references/gcp_provisioning_and_cicd.md) for IAM roles, shard sizing, cross-project ADC quota setup, and regulated-network ingress.

1. **Preview Plan (`--dry-run`) & Obtain User Approval**:
   ```bash
   uv run python .agents/skills/cxas-vector-steering/scripts/provision_infra.py \
     --config vector_steering/vector_steering.yaml \
     --env dev \
     --dry-run
   ```
1. **Provision & Record Resource Identifiers**:
   After explicit user approval, run without `--dry-run` and record `index_resource_name`, `index_endpoint_id`, and `cloud_function_url` in `vector_steering/vector_steering.yaml`.

### Phase 4: CXAS SCRAPI & ADK Agent Integration + Verification

Read [references/gecx_agent_integration.md](references/gecx_agent_integration.md) for SCRAPI `environment.json` `$env_var` resolution, steering sub-agent wiring, and `before_model_callback` single-pass patterns.

1. **Scaffold Tools, OpenAPI Toolset, Callback, `environment.json`, Turn Evals, & Steering Prompt**:
   ```bash
   uv run python .agents/skills/cxas-vector-steering/scripts/scaffold_agent_tools.py \
     --config vector_steering/vector_steering.yaml \
     --app-dir cxas_app/<YourAgentDir> \
     --env dev \
     --merge-app-vars \
     --sync-env-json \
     --wire-steering-agent <SteeringAgentName>
   ```
   *(`--routing-mode` defaults to `auto`, selecting `callback_fast_route` when `target_agent` mappings exist and `callback_inject` otherwise; pass `--routing-mode tool_call` only if you want LLM-driven query rewriting before vector search. For standalone Google ADK Python agents, pass `--target adk`.)*
1. **Calibrate Thresholds Offline (Optional, Recommended Before Prod)**:
   ```bash
   uv run python .agents/skills/cxas-vector-steering/scripts/calibrate_thresholds.py \
     --embeddings vector_steering/symmetric_embeddings.json
   ```
1. **Merge Steering Instructions & Transfer Rules**:
   - Merge the generated `steering_instruction_<modality>.txt` into `agents/<SteeringAgentName>/instruction.txt` non-destructively, preserving existing business/compliance rules.
   - Configure deterministic `transferRules` on child sub-agents keyed on `Intent == '<canonical_intent>'`.
1. **Run Structural Linting, Semantic Linting & Tool Tests**:
   ```bash
   uv run cxas lint --app-dir cxas_app/<YourAgentDir>
   uv run cxas llm-lint --agent-dir cxas_app/<YourAgentDir>/agents/<SteeringAgentName>
   ```
1. **Snapshot & Push (With Explicit User Approval)**:
   ```bash
   uv run cxas versions create --app-name "<App Resource>" --display-name "pre-vector-steering"
   uv run cxas push --app-dir cxas_app/<YourAgentDir> --to "<App Resource>" --env-file cxas_app/<YourAgentDir>/environment.json
   ```

### Phase 5: Day-2 Maintenance, Threshold Calibration & GitOps CI/CD

1. **Trace-Driven Refinement**: Harvest `NO_MATCH` or misrouted utterances via `uv run cxas trace search`, scrub PII, append to `vector_steering/training_phrases.csv`, re-run `analyze_dataset.py --strict`, and sync via `embed_and_sync.py`.
1. **GitHub Actions Automation**: Copy [resources/ci/github-actions.template.yml](resources/ci/github-actions.template.yml) into `.github/workflows/` to run `--strict` corpus validation + `cxas lint` on PRs and `--upload-and-trigger` index updates on merge.
