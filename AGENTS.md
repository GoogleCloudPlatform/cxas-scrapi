# cxas-scrapi

This repository is a workspace and SDK for building and managing GECX (Google Customer Engagement Suite) conversational agents.

## Repository Structure

```
cxas-scrapi/                    # SDK source code
.agents/skills/                 # Collection of reusable agent skills
├── cxas-agent-foundry/         # Composite skill for end-to-end agent lifecycle
├── cxas-arc/                   # Skill for driving Arc, the CX Agent Studio AI assistant
├── cxas-sim-eval/              # Skill for converting evals
└── ...
<project_name>/                 # (Optional) App-specific agent workspaces managed by skills (e.g., cymbal/)
.venv/                          # Shared virtual environment
AGENTS.md                       # Workspace overview (this file)
.active-project                 # (Optional) Points to the currently active project folder
```

## Setup

Run the setup script to create a virtual environment and install the `cxas-scrapi` SDK from the local source:

```bash
.agents/skills/cxas-agent-foundry/scripts/setup.sh          # Full setup (install + configure)
.agents/skills/cxas-agent-foundry/scripts/setup.sh --configure  # Reconfigure only
```

Requires Python 3.10+ and [astral-uv](https://docs.astral.sh/uv/getting-started/installation/).

- Always execute `cxas` commands using `uv run cxas` instead of using .venv/.
- **App directory convention**: Keep `"app_dir": "cxas_app/"` inside `<project>/gecx-config.json` (Foundry scripts locate `*/app.json` beneath it), and pass `--app-dir <project>/cxas_app/<AppName>` (the inner folder holding `app.json`, and `cxaslint.yaml` when present) to `cxas lint` and `cxas push`.

## Default Architecture & Lifecycle Routing

- **Default architecture (`<40` tasks)**: `self-steering` — one root agent with zero conversational `childAgents`, zero `afterModelCallbacks`, `open_playbook` / `load_task`, dynamic tool hiding, and `set_next_agent_actions` (built with **`cxas-self-steering-agent`**).
  - If a BRD or RFP requests a multi-subagent tree for `<40` tasks, push back politely (cite phantom `transfer_to_agent` announcements and duplicated auth/state), propose self-steering playbooks/tasks, and record the departure in `tdd.md`. Use `childAgents` only for a guardrail `transferAgent` handler or an explicitly confirmed `multi-agent` / brownfield app.
  - For **`>=40` tasks** (large catalogs, overlapping sibling domains), route to **`cxas-vector-steering`**.
  - Persist `"architecture": "self-steering" | "vector-steering" | "multi-agent"` in `<project>/gecx-config.json` so every skill and sub-agent applies the matching rule set. On **new** `<40`-task agents, `architecture` defaults to `self-steering`; on existing brownfield apps with no `architecture` key, treat `open_playbook` + zero conversational `childAgents` as `self-steering` and otherwise `multi-agent`. When `architecture` is `self-steering`, **`cxas-self-steering-agent/SKILL.md`** overrides legacy multi-agent conventions in `cxas-agent-foundry/references/gecx-design-guide.md`.
- **End-to-end lifecycle handoffs** (each stage reads/writes durable files under `<project>/`):
  1. **Discover** *(optional, from raw BRDs/diagrams/specs)*: **`cxas-cuj-report-generator`** → `<project>/cuj_output/transcripts/*.yaml` + HTML reports (pass raw YAML, not HTML alone, downstream).
  2. **Design**: **`cxas-agent-foundry`** (`agents/tdd-writer.md`, draft mode) → `<project>/tdd.md` + open questions → human approval.
  3. **Build & local gates**: **`cxas-self-steering-agent`** for `self-steering` (default; uses `scaffold_from_sample.py`, `cxas lint`, `check_tool_visibility.py`, `sync_tool_descriptions.py --check`, `run_locally.py`). For `multi-agent`, use Foundry's `agents/scaffolder.md`. For `vector-steering` (`>=40` tasks), scaffold the base multi-agent app with `agents/scaffolder.md` first, then overlay **`cxas-vector-steering`**.
  4. **Reverse-TDD sync, evals & debug**: **`cxas-agent-foundry`** (`tdd-writer.md` reverse mode → `eval-writer.md` → `cxas evals report --run` / `run-and-report.py` → `references/debug.md`), keeping self-steering invariants intact when `architecture` is `self-steering`.
  5. **Optional voice / dual-channel add-on**: **`cxas-composite-voice-agent-optimizer`** (using built-in `_session.modality` when sharing one self-steering app across chat and voice).

## Available Skills

This workspace provides several specialized AI skills to assist with development.

- **`cxas-agent-foundry`**: The primary lifecycle orchestrator for GECX agents: setup, TDD drafting and reverse-sync, eval generation and execution, failure debugging, and multi-agent scaffolding. For new `<40`-task builds (`architecture: self-steering`, default), it delegates Gate 3 implementation and architecture rules to `cxas-self-steering-agent`.
- **`cxas-arc`**: Talk to Arc, the AI assistant built into the CX Agent Studio console, via `cxas arc`. Use this to ask Arc about an app, design an agent contract, build an agent from a PRD, attach local app/eval files, answer confirmation cards and clarification options, and run or hillclimb evaluations on a sticky session.
- **`cxas-autolabel-rules`**: Author, validate, and manage Contact Center AI (CCAI) Insights Autolabeling Rules declaratively via YAML and CEL.
- **`cxas-composite-voice-agent-optimizer`**: Audits, optimizes, and remediates CXAS agent configurations for Gemini Composite v2: upgrades the model, configures prebuilt (`Aoede` default) or custom cloned voices (`NO_INSTRUCTION`), clears Director's Notes while keeping prebuilt speaking styles concise (`<=25` words / ~12-word speaker profile), migrates inline audio tags to English angle brackets, and enforces `Scope:`-guarded conditional text normalization.
- **`cxas-configurable-dashboards`**: Author, validate, and manage CCAI Insights Configurable Dashboards declaratively via YAML, Vega-Lite specs, and SQL metrics queries.
- **`cxas-cuj-report-generator`**: Ingests customer requirement documents (BRDs, diagrams, API specs, legacy exports) into structured YAML dialogue transcripts (`<project>/cuj_output/transcripts/`) and interactive HTML CUJ reports (supports both voice and chat/text channels). Feed the raw YAML transcripts into `cxas-agent-foundry` `tdd-writer`.
- **`cxas-dfcx-migration`**: Migrates Dialogflow CX (DFCX) agents to CXAS.
- **`cxas-loss-analysis`**: Clusters non-contained CCAI Insights conversations (losses) into failure patterns and regression reports.
- **`cxas-self-steering-agent`**: Default build skill for new CXAS agents (`<40` tasks). Builds and refactors self-steering CXAS conversational agents with one root agent, Jinja progressive disclosure (`open_playbook` and `load_task`, dynamic tool hiding), and deterministic actions (`set_next_agent_actions`). Pairs with `cxas-agent-foundry` for TDD, evals, and debugging.
- **`cxas-sim-eval`**: A utility skill for converting CXAS golden evaluations to SCRAPI SimulationEvals test cases.
- **`cxas-vector-steering`**: Opt-in two-tower hybrid semantic vector intent routing skill for large-catalog (`50–500+` intents) CXAS/CES and Google ADK agents — pairs stateless Cloud Run Functions + Vertex AI Vector Search with `before_model_callback` fast-routing (`--routing-mode auto`), calibrated ambiguity gating, multi-tenant isolation, offline threshold calibration, and strict `update_intent` allowlist validation (complements `cxas-self-steering-agent`, which remains preferred for `<40` tasks with zero external GCP infra).

## CLI Features

- **`cxas arc`**: Drive Arc, the CX Agent Studio AI assistant, from the terminal the way the console does. `cxas arc chat --app-name <app> --message "..."` (or `--message-file prd.md`, `--attach <dir>`) sends a turn on a sticky session; `cxas arc confirm --confirmed` clicks a pending confirmation card; `cxas arc answer --choices A,B` submits a clarification option panel; `cxas arc sessions list|get|new|delete`, `cxas arc cancel` and `cxas arc suggestions` manage the session. Evaluation runs started by Arc are polled and the session resumed automatically; add `--format json` for machine-readable output. See `.agents/skills/cxas-arc/SKILL.md`.
- **`cxas deployments`**: Manage app deployments and channel settings. Use `cxas deployments create --app-name <app> --deployment-id <id> --version-id <ver> [--channel-type <type>] [--persona-property {CONCISE,CHATTY}] [--noise-suppression-level {low,moderate,high,very_high}] [--phone-number-type {PSTN,VIRTUAL}] [--country-code <int>] [--telephony-region <region>]` to configure channel profiles, audio settings, and atomic Google Telephony Platform PSTN/Virtual phone number provisioning, and `cxas deployments update` to modify mutable settings on existing deployments.
- **`cxas evals report`**: Run and generate comprehensive HTML/CSV/JSON evaluation reports across simulations, goldens, and turn evals. Supports deterministic `tool_expectations` assertions on tool arguments, return values, ordering, and session termination in simulations, `--modality {text,audio}` with acoustic background noise injection (`--background-noise <preset|file>`, `--bg-noise-snr <dB|level>`, `--bg-noise-level {LOW,MEDIUM,HIGH}`, `--burst-noise <file>`, `--burst-noise-snr <dB|level>`, `--burst-noise-level {LOW,MEDIUM,HIGH}`) across 13 built-in acoustic presets (`white`, `pink`, `brown`, `cafe`, `call_center`, `traffic`, `cross_talk`, `baby_crying`, `kids_noise`, `dog_barking`, `tv_radio`, `kitchen`, `wind`) and shorthand syntax (`<preset>:LOW`, `<preset>:MEDIUM`, `<preset>:HIGH`), caller TTS selection (`--sim-user-voices` supporting regional Cloud TTS, `<locale>:<voice>`, and bare multilingual Gemini voices; `--sim-user-tts-model`), and custom audio analysis configuration (`--audio-analysis`, `--trace-config`, `--audio-analysis-questions`, `--audio-analysis-metrics`). Add `--bq-dataset <project.dataset>` to also export every result to BigQuery (`eval_runs` / `eval_results` tables) and keep a history of runs; an export failure never changes the gate result.
- **`cxas evals trends`**: Write a Markdown trends report with Mermaid charts from the results exported with `cxas evals report --bq-dataset`: pass rate per day and per category, new failures and fixes since the previous run, longest-failing cases, worst tags, most frequent failed expectations, run time, and flaky cases. Use it for questions about pass-rate history, regressions, or flaky evals. Supports `--days <n>`, `--suite-name <suite>`, `--git-ref <ref>`, `--min-tag-cases <n>`, and `--github-step-summary`. Example: `cxas evals trends --bq-dataset <project.dataset> --days 30 --output eval_trends.md`.
- **`cxas help`**: Interactive terminal help documentation detailing all available CLI commands and sub-commands. Example: `cxas help llm-lint`.
- **`cxas lint`**: Fast, deterministic static structural linter across 60+ structural, configuration, callback naming, and CES schema checks (including `--env-file <file>` validation of `"$env_var"` `variableDeclarations` via rule `A017` and `tools/` / `toolsets/` placeholders via rule `A018`). Run this continuously while coding or in Git pre-commit hooks to ensure absolute structural validity before deployment.
- **`cxas llm-lint`**: An AI-driven semantic prompt linter for GECX sub-agent instructions. Uses Gemini to deeply review natural language rules, tone, persona consistency, and dynamic instructions (`before_agent_callbacks`) for a single sub-agent at a time. Run this when authoring prompts or preparing qualitative reviews. Example: `cxas llm-lint --agent-dir <dir>`.
- **`cxas pull`**: Export a platform CES conversational agent to local declarative files (`app.json`, `agents/`, `tools/`, `toolsets/`, `callbacks/`), automatically preserving `"$env_var"` placeholders in `variableDeclarations`, `tools/`, and `toolsets/` while syncing exported values into `environment.json`. Supports exporting the live draft or a specific immutable version snapshot via `--version-id <version>` (accepts display names like `v1.0`, bare IDs like `001`, or full resource paths). Example: `cxas pull <app-name> --version-id v1.0 --target-dir cxas_app/`.
- **`cxas push`**: Upload a local agent directory to CX Agent Studio (`--to <target>`, `--env-file <file>`, `--create-version`, `--overwrite`), automatically resolving `"$env_var"` placeholders in `app.json` / `app.yaml` `variableDeclarations` (`app.variableDeclarations`), `tools/`, and `toolsets/` from `environment.json` in a staging directory without mutating local files.
- **`cxas run`**: Trigger and monitor evaluations. Supports `--modality {text,audio}`, `--background-noise <preset|file>`, `--bg-noise-snr <dB|level>`, `--bg-noise-level {LOW,MEDIUM,HIGH}`, `--burst-noise <file>`, `--burst-noise-snr <dB|level>`, and `--burst-noise-level {LOW,MEDIUM,HIGH}`.
- **`cxas trace search`**: Find conversations whose transcript contains a query, mirroring the console search box. Uses the server-side `ces_transcript.search(...)` full-text function (case-insensitive, substring/prefix; searches the user + agent transcript only). Use `--match {phrase,all,any}` for multi-word handling and `--snippets` to show highlighted excerpts. Example: `cxas trace search "app crashing" --app-name <app> --match all --snippets`. Run `cxas trace search --help` for details.
- **`cxas versions`**: Manage immutable app version snapshots on the platform (list, create, compare). Use `cxas versions create --app-name <app> [--display-name <name>] [--description <desc>] [--json]` to snapshot an app state before major edits or deployments, `cxas versions list --app-name <app>` to inspect deployed versions, and `cxas versions compare --app-name <app> --source <v1> --target <v2> [--web]` to diff two versions.
- **`cxas redaction`**: Verify logging redaction (DLP templates in `loggingSettings.redactionConfig`) against a declarative `redaction_policy.yaml` (must redact / must not redact categories). `cxas redaction replay --app-name <app> --evaluation-run <run>` replays raw eval transcripts through the app's templates offline; `cxas redaction live --app-name <app> --script <script.yaml> [--modality audio]` compares live session turns with the persisted, redacted conversation. Sims and goldens accept an optional `redaction_expectations` block. Exits 1 when thresholds are exceeded.

*Note: For detailed development workflows, linter policies, and GECX-specific conventions, refer to the documentation within the respective skills (e.g., `.agents/skills/cxas-agent-foundry/SKILL.md`).*
