# Generating & Interpreting Reports

## Report Types

### 1. Iteration Report (primary)
Generated automatically by `run-and-report.py` after each eval run. Shows what changed, pass rates by eval type, and failure triage.

```bash
# Automatic (recommended) -- runs evals + triage + report in one command
python .agents/skills/cxas-agent-foundry/scripts/run-and-report.py --message "Describe what changed and why" --runs 5

# Manual -- generate report from existing results
python .agents/skills/cxas-agent-foundry/scripts/generate-iteration-report.py report --message "Fixed X by doing Y"
```

Output: HTML report in `<project>/eval-reports/iterations/iteration-N/`. Includes:
- Agent diff (what changed since last iteration)
- Golden pass rates (per-eval and overall)
- Sim pass rates (per-eval and overall)
- Tool test results
- Callback test results
- Triage categories for failures

### 2. Combined Report
Cross-iteration trend analysis and multi-modal evaluation report compiled across simulations, goldens, tool tests, and callback tests.

```bash
# Generate combined report from evaluation directory
cxas evals report --output-dir <project>/eval-reports

# Run evals and compile with Audio Analysis (opt-in; off by default)
cxas evals report \
  --run \
  --app-name "$APP_NAME" \
  --modality audio \
  --audio-analysis \
  --output-dir <project>/eval-reports

# Run with k-of-N majority voting, infra retries, pass-rate gate, and GCS bundle upload
cxas evals report \
  --run \
  --app-name "$APP_NAME" \
  --modality audio \
  --runs 3 \
  --min-run-passes 2 \
  --min-pass-rate 0.85 \
  --suite-name sims-audio \
  --gcs-bundle-uri "gs://my-bucket/evals/main/run-1" \
  --github-step-summary \
  --output-dir <project>/eval-reports
```

Output: Interactive HTML report (`combined_eval_report.html`) and machine-readable JSON (`combined_eval_report.json`). Includes:
- **Overview Dashboard**: High-level pass rates, test breakdowns, and KPI tiles.
- **Audio Analysis Tab**: (Opt-in via `--audio-analysis`) Voice naturalness grading, 5 multimodal Gemini checks, ITU-R BS.1770 LUFS loudness, articulation rate, pitch spread, and TTS voice drift/seam detection.
- **Conversations Tab**: Interactive run-by-run conversation explorer with per-turn transcript dialogs, audio playback, intent filtering, and issue tagging.

### 3. Coverage Analysis
On-demand analysis of eval coverage against agent architecture. **Dispatch the `agents/coverage-analyst.md` sub-agent** with `app_dir`, `evals_dir`, and `output_path`. It reads every agent instruction, every eval, every tool, and every callback, then produces the markdown report following the template below. This is intentionally a sub-agent — doing it inline burns several thousand tokens per invocation.

### 4. Interactive Diagnostic Dashboard
Generates a responsive single-page HTML report from simulation results with **dynamic Gemini LLM failure clustering** and **universal session parameter cross-filtering**.

```bash
# Generate from existing simulation results JSON
python .agents/skills/cxas-agent-foundry/scripts/generate_interactive_report.py \
  --input <path_to_sim_results.json> \
  --output <path_to_report.html> \
  --title "Agent Simulation Evaluation Dashboard"

# Or auto-run simulations first, then generate interactive report
python .agents/skills/cxas-agent-foundry/scripts/generate_interactive_report.py \
  --run \
  --app-name <APP_NAME> \
  --output <path_to_report.html>
```

Key features:
- **Dynamic LLM Failure Clustering**: Uses Gemini to analyze failed test expectations and turn justifications, grouping failure modes into 3–8 concise diagnostic categories without rigid hardcoding.
- **Universal Session Parameter Filtering**: Dynamically extracts every session parameter key found in `session_parameters` (e.g. `account_type`, `user_tier`, `region`) and provides interactive multi-select filters.
- **Adjusted Pass Rate Metric**: Automatically computes Overall Pass Rate vs. Adjusted Pass Rate (excluding platform/sim infra glitches and timeouts).
- **Direct CES Session Links**: Deep-links each simulation test case directly into the CES live conversation console.

### 5. Results History in BigQuery
Keeps every eval result across runs, to answer questions about pass-rate history, regressions, or flaky evals. Add `--bq-dataset` to the combined report command:

```bash
cxas evals report --output-dir <project>/eval-reports \
  --suite-name <suite> --bq-dataset <gcp-project>.<dataset>
```

Output: one row per run in the `eval_runs` table and one row per result in `eval_results` (category, tags, PASS/FAIL/ERROR, duration, failed expectations), plus two daily views (`v_eval_daily`, `v_eval_daily_by_tag`) to query or chart.

Rules:
- **Dataset:** ask the user which BigQuery dataset to use. The export doesn't create it unless you pass `--bq-create-dataset --bq-location <location>`, because a dataset's location can't change later.
- **Suite name:** use the same `--suite-name` for runs that should be compared, and another name for runs filtered by tag or file.
- **Safe to add:** an export failure is printed as a warning and never changes the eval result or the gate. Transcripts, traces and audio are not exported.

### 6. Trends Report (results over time)
Turns the history exported to BigQuery (report type 5) into a Markdown report. Use it when the user asks how results evolve, what broke since the previous run, or which evals are flaky.

```bash
cxas evals trends --bq-dataset <gcp-project>.<dataset> --days 30 \
  --output <project>/eval-reports/eval_trends.md
```

Output: a Markdown file with Mermaid charts. Includes:
- Pass rate, executions, errors, goal completion and expectations met: last day, previous day and whole period. Then executions, pass rate and durations per category.
- Pass rate per day, overall and per category.
- Changes since the previous run (new failures, fixes) and the longest-failing cases.
- Worst tags and the tags whose pass rate changed the most. Tags used by fewer than 5 cases are not reported (`--min-tag-cases`).
- Most frequent failed expectations, executions per day, run time, and flaky cases (PASS and FAIL on the same commit).

Rules:
- **Comparisons:** runs are compared within a `--suite-name` and a category.
- **Git ref:** `--git-ref <ref>` limits the report to runs with that recorded git ref (`GITHUB_REF_NAME` or `CI_COMMIT_REF_NAME`, e.g. `main`; GitHub PR runs are recorded as `<number>/merge`, local runs as `local`).

## Interpreting Results

### Key Metrics

| Metric | Good | Investigate | Action |
|--------|------|-------------|--------|
| Golden pass rate | >90% across 5+ runs | 70-90% | Check triage categories -- fix agent or tune thresholds |
| Sim pass rate | >80% across 3+ runs | 60-80% | Read transcripts, check expectations |
| Tool test pass rate | 100% | <100% | Fix tool code -- these are deterministic |
| Callback test pass rate | 100% | <100% | Fix callback code -- these are deterministic |

### Triage Categories

The triage script (`triage-results.py`) categorizes each failure:

| Category | Meaning | Fix |
|----------|---------|-----|
| TEXT_MISMATCH | Agent phrasing differs from golden | Fix instruction or make response deterministic via callback |
| TOOL_MISSING | Wrong tool or missing tool call | Fix instruction, check tool availability, use trigger pattern |
| EXPECTATION_FAIL | Custom LLM judge expectation not met | Read judge explanation -- fix agent or rephrase expectation |
| EXTRA_TURNS | Agent produces output after golden ends | End golden before transfer, or extend to cover sub-agent |
| HALLUCINATION | Agent fabricates info not in tool output | Remove example phrases from instructions. Add grounding constraint. |
| EVAL_ERROR | Golden config error (empty inputs, invalid args, runtime error) | Fix the golden YAML -- check session params, user turns, tool references |
| SCORES_PASS_BUT_FAIL | Platform scorer bug -- all scores pass, no hallucination, but result is FAIL | Not fixable -- platform issue. Exclude from adjusted pass rate |
| TIMEOUT | Eval timed out | Increase max_turns, check tool latency |

### When to Adjust vs When to Fix

- **Adjusted pass rate** (excluding SCORES_PASS_BUT_FAIL and TIMEOUT) is the real metric -- use this to track progress
- **Don't trust a single run** -- run goldens at least 5 times and use `triage-results.py --last 3` to average
- **4/5 evals are fine** -- the one failure is likely LLM/sim-user variance. Focus on evals at 3/5 or below
- **Golden pass rate up but sim pass rate down** = overfitting. The agent is becoming more rigid, not better

## Coverage Report Template

When asked to analyze eval coverage, produce this structure:

```markdown
# Eval Coverage Report -- <APP_NAME>

## Agent Architecture
- Root Agent: <name>
- Sub-agents: <list>

## Coverage Summary
| Dimension | Total | Covered | Coverage % | Gaps |
|-----------|-------|---------|------------|------|
| Agents    |       |         |            |      |
| Tools     |       |         |            |      |
| Transfers |       |         |            |      |
| Callbacks |       |         |            |      |

## Instruction Directive Coverage
For each agent, decompose the instruction into testable directives and cross-reference against evals.

| Agent | Category | Directive | Covered? | Covering Eval(s) |
|-------|----------|-----------|----------|-------------------|

Categories: Persona, Conversation Flow, Tool Usage, Conditional Behavior, Guardrails, Escalation, Response Format, Edge Cases, State Management, Transfer Rules.

## Gaps & Recommendations
1. Untested tools
2. Untested transfers
3. Uncovered instruction directives
4. Missing negative/edge case tests
5. Untested callbacks
```

## Experiment Log

The `run-and-report.py` script maintains `<project>/experiment_log.md` tracking what was tried across iterations. Before proposing fixes, check this log to avoid repeating approaches that caused regressions.

---

## Detailed Coverage Report Template

When generating a coverage analysis manually, use `references/api-reference.md` -> Diagnostic REST Commands to fetch agent config, evals, tools, guardrails, and expectations. Then produce this report:

```
# Eval Coverage Report -- <APP_NAME>
Generated: <DATE>

## Agent Architecture
- Root Agent: <name>
- Sub-agents: <list with descriptions>
- Total agents: <N>

## Coverage Summary

| Dimension           | Total | Covered by Evals | Coverage % | Gaps |
|---------------------|-------|-------------------|------------|------|
| Agents              |       |                   |            |      |
| Tools               |       |                   |            |      |
| Agent Transfers     |       |                   |            |      |
| Guardrails          |       |                   |            |      |
| Instruction Intents |       |                   |            |      |

## Evaluation Inventory

| # | Name | Type | Tags | Turns/Rubrics | Tools Tested | Agents Tested | Status |
|---|------|------|------|---------------|-------------|---------------|--------|

## Tool Coverage

| Tool Name | Type | Used in N Evals | Eval Names | Params Tested |
|-----------|------|-----------------|------------|---------------|

## Agent Transfer Coverage

| From Agent | To Agent | Tested? | Eval Names |
|------------|----------|---------|------------|
```

### Instruction Coverage Analysis (Deep Prompt Audit)

This is the most critical section of a coverage report. For EACH agent:

1. **Read the full instruction text** from the agent config
2. **Decompose the instruction into discrete, testable directives** using the categories below
3. **Cross-reference each directive against all evaluations** to determine if any eval exercises that behavior
4. **Flag uncovered directives** as gaps

#### How to Decompose Agent Instructions

Parse the instruction text and extract every distinct directive into one of these categories:

| Category | What to look for | Examples |
|----------|-----------------|---------|
| **Persona / Identity** | Role definitions, tone, communication style | "You are a virtual assistant", "Be professional and factual" |
| **Conversation Flow Rules** | Ordered steps, required sequences, state transitions | "First ask X, then do Y", "After authentication, proceed to..." |
| **Tool Usage Rules** | When to call which tool, required parameters | "Use the FAQ tool when...", "Call the diagnostic tool after..." |
| **Conditional Behaviors** | If/then/else logic, branching on user input or state | "If user has multiple lines, ask which one", "If API fails, escalate" |
| **Guardrails / Constraints** | Things the agent must never do, boundaries | "NEVER ask the user to call...", "Only use information from tool responses" |
| **Escalation Rules** | When to transfer to human or another agent | "Escalate if user uses profanity", "Transfer to sub_agent_a when..." |
| **Response Format Rules** | How to format responses, pronunciation | "Pronounce numbers as individual digits", "Use brief acknowledgements" |
| **Edge Case Handling** | Specific scenarios with special handling | "If user asks about competitor...", "Handle inappropriate questions by..." |
| **Variable / State Management** | Session variables to set, state transitions | "Set auth_status to...", "Update device_type when..." |
| **Transfer Rules** | When to route to child agents | "Transfer to sub_agent_b when user reports a specific issue type" |

#### Instruction Directive Table

For each agent, produce:

| # | Agent | Category | Directive | Instruction Quote | Covered? | Covering Eval(s) | Notes |
|---|-------|----------|-----------|-------------------|----------|-------------------|-------|

#### How to Determine if a Directive is Covered

- **Golden eval covers a directive** if a turn's `userInput` would trigger the directive's condition AND an `expectation` (toolCall, agentResponse, agentTransfer, updatedVariables) verifies the expected outcome
- **Scenario eval covers a directive** if the scenario's `task` triggers the directive AND a `rubric` or `scenarioExpectation` checks the behavior
- **NOT covered** if no eval triggers the condition, or an eval triggers it but has no expectation verifying the outcome, or the covering eval is `invalid: true`

#### Coverage Summary Per Agent

```
### <AGENT_NAME> Instruction Coverage

- **Total directives extracted**: N
- **Covered**: N (X%)
- **Partially covered**: N (X%)
- **Not covered**: N (X%)

**Most critical uncovered directives:**
1. <directive> -- Why it matters: <impact if untested>
2. <directive> -- Why it matters: <impact if untested>
```

### Additional Coverage Tables

```
## Python Code / Callback Coverage

| Location | Callback Type | Description | Tested? | Eval Name |
|----------|---------------|-------------|---------|-----------|

## Guardrail Coverage

| Guardrail | Type | Enabled | Tested? | Eval Name |
|-----------|------|---------|---------|-----------|

## Custom LLM Judges (Evaluation Expectations)

| Name | Prompt Summary | Tags | Used In Evals |
|------|----------------|------|---------------|

## Scheduled Runs

| Name | Frequency | Active | Next Run | Evals Included |
|------|-----------|--------|----------|----------------|

## Evaluation Datasets

| Name | # Evals | Evals Included |
|------|---------|----------------|

## Gaps & Recommendations

1. Untested tools
2. Untested agent transfers
3. Uncovered instruction directives
4. Missing negative/edge case tests
5. Untested guardrails
6. Untested callbacks/python code
7. No scheduled runs (recommend if missing)
```

---

## Tips for Report Generation

- **Instruction analysis is the most important part of coverage** -- read every agent's full instruction text, not just summaries
- When decomposing instructions, look for these textual patterns:
  - Numbered lists / bullet points -> individual directives
  - `<persona>`, `<guidelines>`, `<constraints>` XML tags -> section boundaries
  - "always", "never", "must", "should", "do not" -> hard constraints/guardrails
  - "if...then", "when...do" -> conditional behaviors
  - "transfer to", "escalate", "hand off" -> transfer/escalation rules
  - "call", "use", "invoke" + tool name -> tool usage rules
  - "set", "update", "store" + variable name -> state management rules
  - Indented sub-bullets under a step -> sub-directives (each testable independently)
- Include the **exact quote** from the instruction for each directive so the user can trace it back
- For golden evals: map each expectation's tool reference back to the tool's displayName for readability
- For scenario evals: rubric scores below 0.7 are a concern
- Hallucination scores above 0.3 warrant investigation
- Semantic similarity below 3.0 (on 0-4 scale) indicates response quality issues
- Tool invocation correctness below 1.0 means missed or wrong tool calls
- Compare trends across the last 10 results to spot regressions (for runs exported to BigQuery, `cxas evals trends` lists new failures and the longest-failing cases)
- When a golden eval is marked `invalid: true`, it references a deleted/changed tool -- flag prominently

## Estimating Production Quotas (Trace Extrapolation)

When preparing an agent for production, you can calculate the expected Gemini Enterprise conversational quotas based on past trace history and an assumed traffic volume:

```bash
# Estimate token and tool call production quotas
cxas trace estimate-quota --app-name projects/<project_id>/locations/<location>/apps/<app_id> --peak-text-cpm 100 --peak-audio-cpm 50 --time-filter 7d
```

This will output estimated QPM (Quota per Minute) targets for `Chat/GenerateContent` (Tokens) and `Session/StreamingAnalyzeContent` (Turns).
