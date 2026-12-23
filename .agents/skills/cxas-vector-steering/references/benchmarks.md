# Empirical Scaling & Latency Benchmarks (`50 → 200` Intents)

This reference documents live end-to-end benchmarks of `cxas-vector-steering` across **`50`, `100`, `150`, and `200` intents**, explicitly quantifying:

1. **Tool-call round-trip overhead** (`tool_call` mode) vs. single-pass pre-model callback injection (`callback_inject`) vs. zero-LLM fast-path transfer (`callback_fast_route`) vs. monolithic prompt routing (`monolithic_prompt`).
2. **Routing quality, ambiguous-sibling safety, OOD rejection, and token/tail-latency scaling** as intent catalogs grow from 50 to 200 intents.
3. **Live CXAS CES platform end-to-end turn latency** (`SessionServiceClient.run_session` with full CES runtime, OIDC OpenAPI toolset execution, callback sandbox, agent transfer, and specialist reply).

---

## 1. Benchmark Setup & Methodology

- **LLM**: `gemini-3.5-flash` (`location=global`, `temperature=0.0`, `thinkingBudget=0`)
- **Vector Tower**: `text-embedding-005` (`SEMANTIC_SIMILARITY`, 768-d, L2-normalized) + live Vertex AI Vector Search (`COSINE_DISTANCE`, `similarity_threshold=0.75`, `disambiguation_delta=0.08`) behind an OIDC-authenticated Gen2 Cloud Function (`us-central1`).
- **Dataset**: Nested Cymbal Enterprise taxonomy (`50 ⊂ 100 ⊂ 150 ⊂ 200` intents across 10 business domains, 12 training phrases/intent = `2,400` indexed vectors), partitioned cleanly per scale via hardware-enforced Vertex AI namespace filtering (`scale_50`, `scale_100`, `scale_150`, `scale_200`).
- **Held-Out Evaluation Suite (`60` unseen utterances — zero overlap with training phrases)**:
  - `40` clean in-domain paraphrases (drawn from the core 50 intents so the exact same utterances test cross-catalog interference as `N` scales `50 → 200`)
  - `10` genuinely ambiguous sibling queries (e.g., *"I need to check my card balance"* across credit/gift/debit cards — expected behavior: ask 1 clarification question rather than blind-guessing)
  - `10` out-of-domain (OOD) queries (expected behavior: safe rejection / `unknown`)
- **Reproducibility**: Run [scripts/benchmark_scaling.py](../scripts/benchmark_scaling.py) against your own GCP project, Cloud Function URL, `--catalog <intents_catalog.yaml>`, and `--queries <eval_queries.json>` (each query object contains `id`, `query`, `category` in `{"clean", "ambiguous", "ood"}`, and `expected_intent` / `candidate_intents`; the synthetic 200-intent benchmark fixture is intentionally omitted from the skill package to keep the wheel lean). Raw LLM hallucination attempts are tracked symmetrically across all modes before allowlist enforcement.

---

## 2. Controlled Scaling Matrix (`N = 50, 100, 150, 200` Intents)

### End-to-End Routing Latency, Token Usage & Quality

| Intents (`N`) | Mode | Mean (ms) | p50 (ms) | p95 (ms) | Avg Prompt Tokens | Clean Acc | Ambiguous Clarified | OOD Rejected | Hallucination |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **50** | `monolithic_prompt` *(Baseline)* | 1,191 | 1,139 | 1,583 | 1,821 | 100.0% | 80.0% | 100.0% | 0.0% |
| **50** | `tool_call` *(2 LLM passes)* | 2,344 | 2,226 | 3,142 | 798 (-56%) | 100.0% | 90.0% | 100.0% | 0.0% |
| **50** | `callback_inject` *(1 LLM pass)* | 1,277 | 1,222 | 1,740 | 389 (-79%) | 100.0% | 90.0% | 100.0% | 0.0% |
| **50** | **`callback_fast_route`** *(0/1 pass)* | **688** | **220** | 1,630 | **159 (-91%)** | **100.0%** | **90.0%** | **100.0%** | **0.0%** |
| **100** | `monolithic_prompt` *(Baseline)* | 1,254 | 1,160 | 1,783 | 3,509 | 100.0% | 60.0% | 100.0% | 0.0% |
| **100** | `tool_call` *(2 LLM passes)* | 2,430 | 2,340 | 2,899 | 800 (-77%) | 100.0% | 90.0% | 100.0% | 0.0% |
| **100** | `callback_inject` *(1 LLM pass)* | 1,486 | 1,248 | 1,994 | 390 (-89%) | 100.0% | 90.0% | 100.0% | 0.0% |
| **100** | **`callback_fast_route`** *(0/1 pass)* | **699** | **213** | **1,682** | **159 (-95%)** | **100.0%** | **90.0%** | **100.0%** | **0.0%** |
| **150** | `monolithic_prompt` *(Baseline)* | 1,290 | 1,180 | 1,845 | 5,021 | 100.0% | 60.0% | 100.0% | 0.0% |
| **150** | `tool_call` *(2 LLM passes)* | 2,658 | 2,421 | 3,574 | 798 (-84%) | 100.0% | 100.0% | 100.0% | 0.0% |
| **150** | `callback_inject` *(1 LLM pass)* | 1,397 | 1,229 | 1,975 | 388 (-92%) | 100.0% | 100.0% | 100.0% | 0.0% |
| **150** | **`callback_fast_route`** *(0/1 pass)* | **736** | **244** | **1,571** | **178 (-96%)** | **100.0%** | **100.0%** | **100.0%** | **0.0%** |
| **200** | `monolithic_prompt` *(Baseline)* | 1,445 | 1,118 | 3,054 | 6,567 | 100.0% | **50.0%** | 100.0% | 0.0% |
| **200** | `tool_call` *(2 LLM passes)* | 2,371 | 2,255 | 2,867 | 798 (-88%) | 100.0% | **100.0%** | 100.0% | 0.0% |
| **200** | `callback_inject` *(1 LLM pass)* | 1,421 | 1,275 | 2,106 | 389 (-94%) | 100.0% | **100.0%** | 100.0% | 0.0% |
| **200** | **`callback_fast_route`** *(0/1 pass)* | **825** | **1,050**\* | **1,726** | **198 (-97%)** | **100.0%** | **100.0%** | **100.0%** | **0.0%** |

*\*Note on bimodal `p50` at `N=200` for `callback_fast_route`: 33% of the 60-query suite (`20/60`) are intentionally ambiguous ties or OOD queries that always invoke the 1-pass LLM. At `N=200`, `48.3%` of all turns fast-routed in `~180 ms` (0 LLM passes) and `51.7%` invoked the 1-pass LLM (`~1,200 ms`), placing the exact 50th percentile across the bimodal boundary while mean latency remained `825 ms` (`-43%`) and `p95` dropped `-43.5%` (`3,054 ms → 1,726 ms`).*

### Vector Retrieval Latency Breakdown (`O(1)` Flat Across `50 → 200` Intents)

| Intents (`N`) | Embedding p50 (`text-embedding-005`) | Vertex AI Vector Search p50 (`find_neighbors`) | Cloud Function Server Total p50 | Client End-to-End RTT p50 |
| :---: | :---: | :---: | :---: | :---: |
| **50** | 98.9 ms | 21.9 ms | 124.2 ms | 177.2 ms |
| **100** | 90.5 ms | 19.0 ms | 114.2 ms | 171.4 ms |
| **150** | 95.5 ms | 19.2 ms | 118.4 ms | 171.8 ms |
| **200** | 99.5 ms | 19.6 ms | 119.6 ms | 174.5 ms |

---

## 3. Live CXAS CES Platform Benchmark (4 Deployed Agents, 200 Intents)

To validate real-world CX Agent Studio runtime overhead (including CES orchestration, OIDC `serviceAgentIdTokenAuthConfig` OpenAPI calls, Python callback execution, `Part.from_agent_transfer`, and specialist sub-agent generation), four full CXAS apps (`20` specialist child agents, `gemini-3.5-flash`) were pushed via `cxas push` and benchmarked via `SessionServiceClient.run_session` across 12 diverse unseen customer queries:

| Live Deployed CXAS App | CES Root Span p50 | CES Root Span p95 | Wall-Clock p50 | Callback Span p50 | Avg LLM Calls / Turn | Specialist Transfer |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **`callback_fast_route`** (`--routing-mode callback_fast_route`) | **1,286.8 ms** | **1,495.6 ms** | **1,441.7 ms** | 297.8 ms | **1.00** *(0 steering + 1 specialist)* | **100.0%** |
| **`monolithic_200`** *(200-intent prompt baseline)* | 2,896.0 ms | 3,112.8 ms | 3,015.9 ms | 0.0 ms | 3.00 *(2 steering + 1 specialist)* | 100.0% |
| **`callback_inject`** (`--routing-mode callback_inject`)\* | 3,459.0 ms | 3,735.6 ms | 3,510.9 ms | 338.0 ms | 3.00 *(2 steering + 1 specialist)* | 100.0% |
| **`tool_call`** (`--routing-mode tool_call`) | 3,514.0 ms | 3,807.0 ms | 3,637.0 ms | 0.0 ms | 3.33 *(2.33 steering + 1 specialist)* | 91.7% |

*\*Note: The live CES `callback_inject` measurement above was captured prior to adding deterministic post-`update_intent` `Part.from_agent_transfer` to `before_model_callback`, which eliminates the second steering LLM transfer pass (`3.00 → 2.00` LLM calls/turn). Live CES runs above measured clean single-turn routing transfers; multi-turn disambiguation and OOD rejection are validated in Section 2 and via unit/live integration tests.*

---

## 4. Key Engineering Takeaways & Mode Selection Guide

1. **Tool-call round-trips DO add real latency**: Exposing `intent_classifier` as an LLM tool (`--routing-mode tool_call`) adds `~1.0–1.2s` of model round-trip latency vs. a 1-pass monolithic prompt at `50–200` intents (`2,226–2,421 ms` vs. `1,118–1,180 ms` p50; `3,514 ms` vs. `2,896 ms` on live CES). Use `tool_call` only when LLM query reformulation on fragmented multi-turn inputs outweighs latency.
2. **Pre-model callbacks eliminate the penalty — and `callback_fast_route` beats monolithic at EVERY scale (`50 → 200`)**:
   - In multi-agent CXAS deployments, **`callback_fast_route`** bypasses **both** steering LLM passes on confident vector matches (`Part.from_agent_transfer`), cutting live CES end-to-end latency by **`-55.6%`** (`2,896 ms → 1,287 ms` root span p50, **`2.25x` faster**) and LLM calls from `3.00 → 1.00` per turn.
   - Even when a turn hits an ambiguous tie, `callback_fast_route` injects Top-3 contrastive candidates into a single steering LLM pass and triggers `Part.from_agent_transfer` deterministically right after `update_intent`—saving another ~600 ms transfer LLM round-trip.
3. **Ambiguous-sibling safety degrades rapidly in monolithic prompts (`80% → 50%`)**: As intent count grows from 50 to 200, monolithic `gemini-3.5-flash` increasingly blind-guesses ambiguous utterances instead of asking a clarification question (`80% → 60% → 60% → 50%`). Mathematical `disambiguation_delta` (`0.08`) gating in Vector Steering holds **`90–100%`** safe clarification at every scale.
4. **Token cost & CES quota protection (`-94%` to `-97%` tokens)**: Monolithic prompt tokens scale linearly (`1,821 → 6,567` tokens/turn; `200`-intent burst traffic quickly exhausts CES `run_session_llm_token_consumption` quota). Vector Steering stays flat at **`389` tokens** (`callback_inject`) or **`159–198` tokens** (`callback_fast_route`), eliminating prompt bloat and quota throttling.

---

## 5. Production Considerations & FAQ

- **When should I NOT use `cxas-vector-steering`?**
  If your agent has fewer than `~30–40` distinct tasks and does not need multi-tenant hardware isolation or mathematical ambiguity gating, [cxas-self-steering-agent](../../cxas-self-steering-agent/SKILL.md) or standard `cxas-agent-foundry` routing is simpler and avoids maintaining a managed Vertex AI Vector Search endpoint.
- **Why Cloud Run Functions + managed Vertex AI Vector Search (instead of in-memory search)?**
  The Gen2 Cloud Function stays completely stateless and horizontally scalable with zero ephemeral state risk across cold starts or autoscaling bursts, while Vertex AI Vector Search handles managed index replication, namespace filtering (`restricts`), and zero-downtime batch/stream index rollouts.
- **What happens after the root steering agent transfers to a specialist sub-agent?**
  In CES multi-agent deployments, the root steering `before_model_callback` only executes while the root steering agent is active. Once `Part.from_agent_transfer` hands control to a specialist sub-agent (e.g., `Orders_Specialist`), follow-up slot-filling turns run natively inside the specialist without re-invoking the vector classifier.
- **Does installing this skill affect existing `cxas-scrapi` workflows or dependencies?**
  No. The skill is 100% opt-in and self-contained under `.agents/skills/cxas-vector-steering/`, adds zero new Python package dependencies to `pyproject.toml` (all GCP scripts use pure REST over `requests` + `google.auth`), and makes zero modifications to `src/cxas_scrapi/`.

