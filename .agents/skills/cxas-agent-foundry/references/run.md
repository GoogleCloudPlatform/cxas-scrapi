# Agent Foundry: Eval Runner

Run evals, triage failures, and generate reports for GECX conversational agents.

## Table of Contents

- [Before Starting](#before-starting)
- [Eval Execution Strategy](#eval-execution-strategy)
- [Four Eval Types](#four-eval-types)
- [Run Everything](#run-everything)
- [Choosing Golden vs Sim](#choosing-golden-vs-sim)
- [Filtering](#filtering)
- [Audio Scoring](#audio-scoring)
- [Reporting](#reporting)

### Load additional references as needed:
- **Eval YAML formats and templates**: `references/eval-templates.md`
- **Generating and interpreting reports**: `references/generating-reports.md`
- **Eval scoring thresholds and schemas**: `references/api-schemas/evaluations.md`

## Run Steps

Initialize your `todo.md` checklist with:
1. Run Goldens, Sims & Tool Tests
2. Triage Results & Generate Report

## Before Starting

Check memory for project-specific context (app ID, variable handling rules, known platform bugs). If not available, ask the user for:
1. **App name** -- full resource path (`projects/{project}/locations/{location}/apps/{app_id}`)
2. **Eval file locations** -- where goldens and simulations YAML files live (in `<project>/evals/`, relative to the active project folder)
3. **Variable handling** -- which variables the agent derives automatically vs needs as overrides (check the agent's `before_agent_callback` if unsure)

**CRITICAL: Evaluation Channel Enforcement**
If the app's `gecx-config.json` specifies `"modality": "audio"` (audio-only), you MUST NOT run Foundry runner scripts in text mode. The runner scripts will throw a fatal error if you attempt to bypass this. *(Exception: for a single **dual-channel** app serving both chat and voice via `_session.modality`, run both `uv run cxas evals report --run --modality text` and `--modality audio` separately against the same `simulations.yaml`.)*

When calling `cxas evals report --run` directly, always run `mkdir -p <output_dir>` first (`cxas-scrapi` raises `ValueError` if `--output-dir` does not exist), and pass `--app-dir <project>/evals/callback_tests/` when including `callbacks`.

## Eval Execution Strategy

Prefer tight feedback loops over casting a wide net. Running the full eval suite on every iteration is slow and buries the signal you care about in noise from unrelated tests.

**After building or pushing a new agent:**
1. Run 2–3 smoke-test evals first (e.g., one happy path, one edge case) and confirm they pass.
2. Only then run the full battery. If smoke tests fail, fix them before wasting time on the full suite.

**When fixing a specific problem:**
1. Run only the eval(s) where the problem surfaces. Iterate until they pass.
2. Once the targeted evals pass, run the full suite to check for regressions.

The goal is to minimize the time between "make a change" and "see whether it worked." A 2-minute targeted run that tells you exactly what broke is worth more than a 15-minute full run where you have to hunt for the relevant result.

## Four Eval Types

- **Conversation-level:** goldens, simulations (test end-to-end agent behavior)
- **Component-level:** tool tests, callback tests (test individual pieces in isolation)

### 1. Platform Goldens -- deterministic flows
Turn-by-turn **ideal** conversations. The platform replays user inputs and scores agent responses via semantic similarity and tool call matching.

**Use for:** routing, escalation, auth checks -- any flow where the agent path is predictable and callbacks enforce the behavior.

**Design principle:** Goldens represent ideal PRD behavior, not current agent behavior. Capturing agent transcripts as goldens is circular.

**Run goldens at least 5 times** using the high-level reporting script (`run-and-report.py`) to average across runs.

### 2. Local & Platform Milestone Simulations -- open-ended flows
Uses SCRAPI's Sessions API with Gemini as the sim user to test flows where the conversation varies each run. Runs locally in parallel (~1 min for the full suite), or can be converted and executed directly on the CES platform as **CXAS 2.0 Milestone Evaluations** (`cxas push-eval --file <sims.yaml>` + `cxas run --eval-type scenarios --wait`, `cxas evals report --platform-sims`, or `SimulationEvals.run_simulations(..., run_on_platform=True)`).

**Use for:** troubleshooting cadence, multi-step failures, knowledge base queries, any flow where tool responses determine the agent's path.

**Default filter:** `run-and-report.py` runs sims with `--priority P0` by default. To run other priorities, pass `--priority P1` (single) or `--priority P0,P1,P2` (comma-separated) to the script — the value is forwarded through `run-evals.py` to `scrapi-sim-runner.py`.

### 3. Tool Tests -- isolated tool validation (runs locally)
Tests individual tools with specific inputs and validates outputs. These run against the deployed app via SCRAPI -- not pushed to the platform as eval objects.

```python
from cxas_scrapi.evals.tool_evals import ToolEvals

tool_evals = ToolEvals(app_name=app_name)
test_cases = tool_evals.load_tool_tests_from_dir("<project>/evals/tool_tests")
results_df = tool_evals.run_tool_tests(test_cases)
```

### 4. Callback Tests -- isolated callback validation (runs locally)
Tests agent callbacks using pytest against local callback code. These never touch the platform -- they import the callback Python directly and test with mock objects.

```python
from cxas_scrapi.evals.callback_evals import CallbackEvals

cb = CallbackEvals()
results_df = cb.test_all_callbacks_in_app_dir(app_dir="<project>/evals/callback_tests")
```

## Run Everything

```bash
# Single command: run evals + triage + generate iteration report
python .agents/skills/cxas-agent-foundry/scripts/run-and-report.py --message "Describe what changed and why" --auto-revert
```

The script reads the channel from `gecx-config.json` automatically. It runs all eval types, triages failures, and generates an iteration report -- no need to run triage separately.

To re-triage with different options (e.g., averaging across multiple runs), use the triage script directly:

```bash
python .agents/skills/cxas-agent-foundry/scripts/triage-results.py           # latest run
python .agents/skills/cxas-agent-foundry/scripts/triage-results.py --last 3  # average across runs
```

This categorizes each failure (timeout, tool missing, text mismatch, scoring inconsistency) so you know what to fix vs what's a platform issue.

## Choosing Golden vs Sim

See `interview-guide.md` -> "Golden vs Scenario Decision" for the decision table. Key rule: if a golden keeps failing because responses inherently vary (KB-dependent), convert to a sim.

## Filtering

All commands support `--priority P0` and `--tag <tag>`.

## Audio Scoring

**Goldens:** Use `evaluation_status` directly (1=PASS, 2=FAIL). The `--audio` flag does NOT apply to goldens.

**Sims:** The sim runner handles audio scoring automatically. Tool expectations (`expect_tools`) cause silent failures in audio mode -- use `expect_criteria` (LLM judges) instead.

## Reporting

`run-and-report.py` automatically generates an iteration report after each run. Reports are saved to `<project>/eval-reports/iterations/`.

**For a combined HTML report:**
```bash
cxas evals report --output-dir <project>/eval-reports/

# Include comprehensive Audio Analysis (opt-in; off by default)
cxas evals report \
  --run \
  --app-name "$APP_NAME" \
  --modality audio \
  --audio-analysis \
  --output-dir <project>/eval-reports/
```

**To keep a history of results (pass rate over time, regressions, flaky evals):** add `--bq-dataset` to the combined report command to export every result to BigQuery. Ask the user which BigQuery dataset to use; don't create one without their agreement.
```bash
cxas evals report --output-dir <project>/eval-reports/ \
  --suite-name <suite> --bq-dataset <gcp-project>.<dataset>
```

**For a trends report from that history (Markdown with charts):**
```bash
cxas evals trends --bq-dataset <gcp-project>.<dataset> --days 30 \
  --output <project>/eval-reports/eval_trends.md
```

**For an interactive diagnostic dashboard (dynamic parameter filters & LLM failure clustering):**
```bash
python .agents/skills/cxas-agent-foundry/scripts/generate_interactive_report.py \
  --input <project>/eval-reports/sim_results.json \
  --output <project>/eval-reports/interactive_report.html
```

This produces a responsive single-page HTML report showing Overall & Adjusted Pass Rates, turn-by-turn trace details, and cross-filtering across dynamic session parameters.

For guidance on interpreting reports (key metrics, triage categories, when to adjust vs fix), see `references/generating-reports.md`.
