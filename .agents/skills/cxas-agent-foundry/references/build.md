# Build & Edit Lifecycle

Build, evaluate, and edit GECX conversational agents.

| You have... | Jump to |
|---|---|
| Requirements but no app | [Full Build](#full-build) (gates 0-6) |
| Existing app, no evals | [Eval Creation](#eval-creation-existing-app) |
| Existing app + evals, want to change something | [Editing an Existing Agent](#editing-an-existing-agent) |
| Want a sandboxed copy to experiment in | [Branching for Development Sandboxes](#branching-for-development-sandboxes) |
| Existing app + evals, want to debug failures | `references/debug.md` (not this file) |

---

## Full Build

### Mandatory Sequence

Each gate must be satisfied before the next. Skipping is a deviation, not an optimization.

| Gate | What | How to verify |
|---|---|---|
| **0** | `<project>/todo.md` initialized from the Build Steps checklist below; `architecture` (`self-steering` default for `<40` tasks, `vector-steering` for `>=40`, `multi-agent` only if explicitly confirmed) recorded in `<project>/gecx-config.json` | Files exist; checklist complete; `architecture` set |
| **1** | Requirements gathered (from sources like PRD/spec/sample conversations/profiles, from interview per `references/interview-guide.md` Round 1, or optionally by running `.agents/skills/cxas-cuj-report-generator/SKILL.md` to emit raw `<project>/cuj_output/transcripts/*.yaml` + HTML reports) | Explicit answers to agent purpose, modality, intents, tools, auth flow surfaced in the conversation |
| **2** | `agents/tdd-writer.md` dispatched (with `architecture` and, when `self-steering`, `.agents/skills/cxas-self-steering-agent/SKILL.md` in `sources`, or `.agents/skills/cxas-vector-steering/SKILL.md` when `vector-steering`); main thread runs the user-approval loop | `<project>/tdd.md` exists AND user explicitly approved |
| **3** | **If `self-steering` (default):** build via `.agents/skills/cxas-self-steering-agent/SKILL.md` (`scripts/scaffold_from_sample.py` into `<project>/cxas_app/<AppName>`). **If `multi-agent`:** dispatch `agents/scaffolder.md` against the approved TDD. **If `vector-steering`:** dispatch `agents/scaffolder.md` for the base `multi-agent` app, then overlay `.agents/skills/cxas-vector-steering/SKILL.md`. | App files written cleanly; for `self-steering`, sample tools/vars removed and `cxaslint.yaml` preserved |
| **4** | **Lint & local gates:** run `uv run cxas lint --app-dir <project>/cxas_app/<AppName>` (inner dir holding `app.json`, and `cxaslint.yaml` when present) via `agents/lint-fixer.md` (zero errors & deterministic warnings, including `V105`). **If `self-steering`, also run** `check_tool_visibility.py` (default + key `--state` branches), `sync_tool_descriptions.py --check`, and `run_locally.py` (one flow per task). **If `vector-steering`, also run** its dataset/calibration/infra dry-run checks per `cxas-vector-steering/SKILL.md`. | Lint `status: clean` (0 errors, 0 `V105`), and all architecture-specific checks exit 0 |
| **4.5** | *(Required after `self-steering` build or whenever built names drifted)* Dispatch `agents/tdd-writer.md` in `reverse` mode against `<project>/cxas_app/<AppName>` while preserving the approved Coverage Map and Test Data | `<project>/tdd.md` matches exact tool names, `OBJECT` schemas, and marks the 6 internal plumbing vars `NEVER override` |
| **5** | `agents/eval-writer.md` dispatched once per needed eval type (`sim`, `tool_test`, `callback_test`, and `golden` if applicable) with `architecture`; validate locally before running | Every Coverage Map CUJ covered; offline loaders + `tool_expectations.validate_all` + `cxas test-callbacks` pass with 0 errors |
| **6** | `uv run cxas push --app-dir <project>/cxas_app/<AppName> --to ... --overwrite` exits 0 AND `python scripts/gate-check.py` (or `run_conversation.py` smoke test for `self-steering`) passes | Push exits 0 and verification passes |

**Discipline:**
- **Anti-fabrication:** don't claim "deployed", "linted clean", or "smoke test passed" without verifying. If a tool exited non-zero, the work isn't done.
- **Sub-agent stuck:** read the `unresolved` / `Reason` field, surface judgment calls to the user, re-dispatch with their answer. Don't pull the work back inline.

### Build Steps (todo.md template)

1. Gather requirements & select architecture (gates 0–1)
2. TDD + user approval (gate 2)
3. Build / scaffold app using matching architecture skill (gate 3)
4. Lint & local visibility/runtime gates clean (gate 4)
5. Reverse-sync TDD with built code if names drifted / after self-steering build (gate 4.5)
6. Generate & locally validate evals — one eval-writer dispatch per type (gate 5)
7. Push + verify (gate 6)

### Gather Requirements (gate 1)

Collect available artifacts (PRD/spec, sample conversations, mock data, customer profiles, reference agent). When starting from raw BRDs, diagrams, or API specs and you want stakeholder-reviewable transcripts first, invoke `.agents/skills/cxas-cuj-report-generator/SKILL.md` to generate raw YAML transcripts in `<project>/cuj_output/transcripts/` plus HTML reports (always feed the raw YAML transcripts—not HTML alone—into Gate 2, since HTML is display-only and harder to parse reliably than the structured YAML `tool_call` fields). For pastes longer than ~1 page, save to `<project>/sources/<short-name>.md` first so the dispatch prompt stays compact. Surface a one-message summary of agent purpose, modality, architecture choice (default `self-steering` for `<40` tasks; push back if a BRD proposes sub-agents), intents, tools, and auth flow before checking the box.

For interview structure when requirements are missing, see `references/interview-guide.md`.

### TDD Approval (gate 2)

Dispatch `agents/tdd-writer.md` with `output_path: <project>/tdd.md`, `architecture` (from `gecx-config.json`, default `self-steering` for `<40` tasks), `sources: [{path, description}, ...]` (including `<project>/cuj_output/transcripts/` if present, plus `.agents/skills/cxas-self-steering-agent/SKILL.md` as the mandatory architecture spec when `architecture == "self-steering"`, or `.agents/skills/cxas-vector-steering/SKILL.md` when `architecture == "vector-steering"`), and target app path `<project>/cxas_app/<AppName>`. The sub-agent returns the TDD content + an "Open questions" handoff. Show that to the user, ask for approval, and re-dispatch with change requests until approved.

**If you sent the TDD once and didn't loop, you skipped this gate.** A single tdd-writer dispatch with no follow-up doesn't satisfy gate 2 — the user must explicitly approve.

### Scaffold / Build (gate 3)

Check `architecture` in `<project>/gecx-config.json` (and the approved TDD):

- **`self-steering` (default for `<40` tasks):** Do **NOT** dispatch `agents/scaffolder.md`. Read `.agents/skills/cxas-self-steering-agent/SKILL.md` and its `references/guide.md`, scaffold via `scripts/scaffold_from_sample.py` into `<project>/cxas_app/<AppName>` (reading `gcp_project_id`, `deployed_app_id`, `app_name`, `root_agent` from `gecx-config.json`), keep the sample's `cxaslint.yaml` intact, update `languageSettings` / `timeZoneSettings`, remove `audioProcessingConfig` (and unused audio recording configs) when `modality` is `text`, disable `bigqueryExportSettings` (remove `"$env_var"` and set `environment.json` to `{}`) when BigQuery export is unused, and implement the playbooks, tasks, flat Jinja step chains, router lists, domain tools, and `GREETING`.
- **`multi-agent` (explicit exception / brownfield):** Dispatch `agents/scaffolder.md` with `tdd_path: <project>/tdd.md` and `app_dir: <project>/cxas_app/<AppName>/`. Wait for the manifest, verify file counts match the TDD, and if `status: incomplete`, re-dispatch for missing files only.
- **`vector-steering` (`>=40` tasks):** Dispatch `agents/scaffolder.md` first to generate the base `multi-agent` app (`app.json` and domain `childAgents`), then follow `.agents/skills/cxas-vector-steering/SKILL.md` to add the additive routing layer (`intents_catalog.yaml`, `analyze_dataset.py --strict`, `provision_infra.py --dry-run` with explicit approval, `scaffold_agent_tools.py`, and `calibrate_thresholds.py`).

### Reverse-Sync TDD (gate 4.5)

After a `self-steering` build (or whenever tool/variable names changed during Gate 3), dispatch `agents/tdd-writer.md` with `mode: reverse`, `app_dir: <project>/cxas_app/<AppName>/`, `output_path: <project>/tdd.md`, and `sources` pointing to the existing `tdd.md` (preserving the approved Coverage Map and Test Data) plus `<project>/cuj_output/transcripts/` if present. Confirm the 6 internal self-steering plumbing variables (`current_playbook`, `current_task`, `played_greeting`, `next_agent_actions`, `pending_handoff_reason`, `handoff_summary`) are marked `"NEVER override in eval session_parameters"`.

### Generate Evals (gate 5)

**Plan before writing.** Propose a coverage plan to the user and get approval before dispatching anything.

Then dispatch `agents/eval-writer.md` once per needed eval type (`sim`, `tool_test`, `callback_test`, and `golden` when applicable — sim-centric suites do not require goldens) with `eval_type`, `architecture`, `tdd_path`, and `agent_dir: <project>/cxas_app/<AppName>/`. After writing, run the offline validation checks in `references/eval-templates.md` (`_load_sim_test_cases`, per-scenario `tool_expectations.validate_all`, `sync-callbacks.py --from-local` + `uv run cxas test-callbacks`, and `ToolEvals.__new__(ToolEvals).load_tool_tests_from_dir`) and fix any error before running remote evals.

### Push (gate 6)

**Do not push if gate 4 didn't return `status: clean`.** Pushing with unresolved lint errors fails with unhelpful platform errors (`400 Reference not found`-class).

```bash
uv run cxas push --app-dir <project>/cxas_app/<AppName> \
  --to projects/<project_id>/locations/<location>/apps/<app_id> \
  --project-id <project_id> --location <location> --overwrite
```

(First-time push only: replace `--to` with `--display-name "My App"` — `cxas push` auto-creates. `configure.py` normally pre-creates the app, so `--to` is the standard case.)

Then verify: `python .agents/skills/cxas-agent-foundry/scripts/gate-check.py` (or `--skip-push` for a faster smoke check).

### Run Baseline (post-gate-6)

For mixed suites with goldens:
```bash
uv run python .agents/skills/cxas-agent-foundry/scripts/run-and-report.py --message "Initial baseline" --runs 3
```

For sim-centric suites (no goldens, runs sims + tool tests + callback tests without P0-only filtering — create `--output-dir` first with `mkdir -p` and note `--app-dir` points to `evals/callback_tests/`):
```bash
mkdir -p <project>/eval-reports/baseline
uv run cxas evals report --run \
  --app-name projects/<project_id>/locations/<location>/apps/<app_id> \
  --include sims,tools,callbacks \
  --input-dir <project>/evals/ \
  --app-dir <project>/evals/callback_tests/ \
  --runs 3 --output-dir <project>/eval-reports/baseline/
```

**Don't claim "baseline run" without checking the report.** Read `<project>/eval-reports/iterations/<latest>` (for `run-and-report.py`) or `<project>/eval-reports/baseline/sim_results.json` (for `cxas evals report --run`), verify every scenario's expectations denominator matches `simulations.yaml`, and surface pass rates and any platform errors to the user — the script can succeed with all evals failing.

After the run, update the TDD's Pass Rate History and Changelog — see `references/tdd-guide.md` → "Keeping the TDD Current".

---

## Eval Creation (existing app)

For an existing platform app with no local TDD or evals. Skips gates 1-4 (no requirements gathering, no scaffolding); reverse-engineer the TDD, bootstrap evals from the platform, fill the gaps.

### Build Steps (todo.md template)

1. `cxas pull` to local (idempotent — always do this first; `tdd-writer` reverse mode reads local code):
   ```bash
   cxas pull projects/$PROJECT_ID/locations/$LOCATION/apps/$APP_ID \
     --project-id $PROJECT_ID --location $LOCATION --target-dir <project>/cxas_app/

   # (Optional) Pull a specific version snapshot instead of live draft:
   cxas pull projects/$PROJECT_ID/locations/$LOCATION/apps/$APP_ID \
     --version-id "v1.0.0" --project-id $PROJECT_ID --location $LOCATION --target-dir <project>/cxas_app/
   ```
2. `python scripts/inspect-app.py` — share summary with user
3. Dispatch `agents/tdd-writer.md` with `app_dir: <project>/cxas_app/<AppName>/` (auto-detects reverse mode); show the handoff to the user, ask for approval, re-dispatch on changes
4. `python scripts/bootstrap-evals.py` — exports platform goldens (with stripped expectations), generates tool test skeletons with mined args, syncs callbacks, writes a sim skeleton
5. Dispatch `agents/eval-writer.md` per type to fill the gaps — author expectations on bootstrapped goldens, add new goldens for uncovered Coverage Map behaviors, tighten tool test paths, write callback `test.py` files, write sims from scratch
6. `run-and-report.py` — pushes goldens and runs the baseline

---

## Editing an Existing Agent

The standard edit-test cycle for an agent that's already on the platform:

1. **Pull** the latest platform state to local (or pass `--version-id <version>` for a specific snapshot, and optionally snapshot the baseline):
   ```bash
   cxas pull projects/$PROJECT_ID/locations/$LOCATION/apps/$APP_ID \
     --project-id $PROJECT_ID --location $LOCATION --target-dir <project>/cxas_app/

   # (Optional) Snapshot current deployed state before starting major edits:
   cxas versions create --app-name projects/$PROJECT_ID/locations/$LOCATION/apps/$APP_ID \
     --display-name "pre-edit-snapshot" --description "Baseline before prompt refactoring"
   ```
2. **Edit** local files in `<project>/cxas_app/`
3. **Lint** — dispatch `agents/lint-fixer.md` with `app_dir: <project>/cxas_app/<AppName>` (inner dir containing `app.json`, and `cxaslint.yaml` when present); wait for `status: clean`. If `architecture` is `self-steering`, also run `check_tool_visibility.py`, `sync_tool_descriptions.py --check`, and `run_locally.py`.
4. **Push**:
   ```bash
   cxas push --app-dir <project>/cxas_app/<AppName> \
     --to projects/$PROJECT_ID/locations/$LOCATION/apps/$APP_ID
   ```
5. **Run evals** to verify no regressions:
   ```bash
   python .agents/skills/cxas-agent-foundry/scripts/run-and-report.py --message "Describe what changed and why" --runs 5
   ```

For structural edits (new agent, new tool, new toolset, new `childAgents` entry), also run `python scripts/gate-check.py` after step 5 — eval results don't surface platform-side issues like dropped sub-agents or orphaned tools.

Always pull before editing — pushing without pulling first overwrites whatever's on the platform. Use `cxas versions compare` to review changes against earlier snapshots.

---

## Branching for Development Sandboxes

To develop in isolation:

```bash
cxas branch "projects/$PROJECT_ID/locations/$LOCATION/apps/$APP_ID" \
  --new-name "my-dev-sandbox" \
  --project-id $PROJECT_ID --location $LOCATION
```

Pulls the source app, creates a new app, and pushes the content. To merge back, follow the [Editing an Existing Agent](#editing-an-existing-agent) flow against the original app's resource.

---

## Additional references

- **TDD structure and maintenance**: `references/tdd-guide.md`
- **Architecture, folder structure, conventions**: `references/gecx-design-guide.md`
- **Callback runtime API**: `references/callback-api.md`
- **Interview / gathering requirements**: `references/interview-guide.md`
- **Verification gates after building**: `references/build-verification.md`
- **Eval YAML format and patterns**: `references/eval-templates.md`
- **SCRAPI API calls**: `references/api-reference.md`
- **Project template (copy this for new projects)**: `assets/project-template/`
