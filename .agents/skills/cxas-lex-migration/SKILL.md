---
name: cxas-lex-migration
description: >-
  Migrates Amazon Lex (V2 .zip or directory and V1 .json) bots, AWS Lambda
  fulfillment handlers, and Amazon Connect contact flows into Google Customer
  Experience Agent Studio (CXAS 2.0 / CES) Multi-Agent workspaces. Use when
  migrating Amazon Lex bots, converting Lex Intents, Slots, SlotTypes, or
  CodeHooks into CXAS specialist sub-agents and tools, or translating AWS
  Lambda fulfillment functions into CXAS Python tools and Google Cloud Run
  OpenAPI 3.0 toolsets. Don't use for migrating Dialogflow CX agents (use
  cxas-dfcx-migration).
---

# Amazon Lex to Google CXAS 2.0 Migration (`cxas-lex-migration`)

This skill orchestrates the end-to-end migration of **Amazon Lex (V2 and V1)** bots, **AWS Lambda** fulfillment/validation handlers, and optional **Amazon Connect** contact flows into **Google Customer Experience Agent Studio (CXAS 2.0 / CES)** Multi-Agent (`hub-and-spoke`) applications compliant with `cxas-agent-foundry`, `cxas lint`, and live CES `ImportApp` (`cxas push`).

The core migration engine lives in `src/cxas_scrapi/migration/lex/` and is exposed both through the canonical **`cxas migrate lex`** CLI command and the four stage scripts under `.agents/skills/cxas-lex-migration/scripts/`.

For the full set of `cxas lint` and CES `ImportApp` schema, XML, tool, and callback invariants enforced by this skill, see [references/ces_import_and_lint_rules.md](references/ces_import_and_lint_rules.md).

______________________________________________________________________

## Interactive Pre-Flight Configuration

Before running the migration pipeline, gather or confirm the following parameters with the user:

1. **Source Lex Bundle (`--source`)**: Path to the Amazon Lex V2 `.zip` archive, extracted Lex V2 directory, or Lex V1 `.json` export.
1. **AWS Lambda Fulfillment Source (`--lambda-dir` and `--lambda-target`)**:
   - Optional path to AWS Lambda scripts (`.py` or `.js`).
   - Target translation mode (`--lambda-target`):
     - `python-tools`: Native CXAS Python Function Tools (`tools/<tool_name>/python_function/python_code.py`) with `mock_mode` toggle and `agent_action` error contracts.
     - `cloud-run`: Deployable Google Cloud Run FastAPI service (`cloud_run/<service_name>/`) + CXAS OpenAPI 3.0 Toolset (`cxas_app/<App>/toolsets/<service_name>/`).
     - `both` (default): Generates both native CXAS Python tools and the Cloud Run + OpenAPI 3.0 microservice scaffold.
1. **Target CXAS Name, Project, and Workspace (`--target-name`, `--project-id`, `--location`, `--target-dir`)**: Display name, GCP project ID, location (`us` or `eu` — avoid `global`), and output directory.
1. **Modality and Model (`--modality`, `--model`)**:
   - `audio` (default) with `gemini-composite-v2` (includes `Affective_Delivery_and_Voice_Guidelines` and Amazon Polly SSML to angle-bracket tag conversion) or `gemini-3.1-flash-live`.
   - `text` with `gemini-3-flash`.

______________________________________________________________________

## Canonical CLI (`cxas migrate lex`) and Stage Scripts

Both `cxas migrate lex` and the thin stage scripts under `.agents/skills/cxas-lex-migration/scripts/` call `cxas_scrapi.migration.lex.cli`:

| Stage   | CLI Flag / Script                           | What it does                                                                                                                                                                                           | Primary Outputs                                                            |
| ------- | ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------- |
| Stage 0 | `--stage stage-0` / `migrate.py`            | Parses Lex V2/V1 exports, Lambda handlers, and Connect flows; analyzes `StartIntent` edges, contexts, shared slots, and PII flags.                                                                     | `<target>_tree_preview.html`, `<target>_ir.json`, `<target>_grouping.json` |
| Stage 1 | `--stage stage-1` / `stage_1.py`            | Deduplicates slots into canonical `snake_case` variables (`<= 95` cap, excluding platform-predefined `current_date`) and clusters N Lex intents into M CXAS specialist sub-agents.                     | `<target>_grouping.json`, `<target>_ir.json`                               |
| Stage 2 | `--stage stage-2` / `stage_2.py`            | Compiles PIF XML instructions, converts Amazon Polly SSML and `ImageResponseCard` prompts, translates AWS Lambda handlers to Python tools / Cloud Run OpenAPI toolsets, and generates 4-tier `evals/`. | `cxas_app/`, `cloud_run/`, `evals/`, `tdd.md`, `todo.md`                   |
| Stage 3 | `--stage stage-3` (or `all`) / `stage_3.py` | Wires `hub-and-spoke` topology (`root_agent` to specialist `childAgents`), enforces single-parent `S007` and bidirectional tool/agent sync, and runs the CXAS linter gate.                             | `<target>_migration_report.md`, `gecx-config.json`, verified `cxas_app/`   |

### Stage 0: Ingestion, Dependency Analysis, and HTML Pre-Flight Preview

```bash
uv run cxas migrate lex \
  --source <lex_export_zip_or_dir> \
  --lambda-dir <optional_lambda_dir> \
  --target-name <target_app_name> \
  --target-dir ./output/lex_migrated \
  --preview-only
```

### Stage 1: Variable Deduplication (`<= 95` Cap) and N→M Intent Consolidation

```bash
uv run cxas migrate lex \
  --source <lex_export_zip_or_dir> \
  --target-name <target_app_name> \
  --target-dir ./output/lex_migrated \
  --stage stage-1
```

Review and optionally edit `<target>_grouping.json` to customize how Lex intents map to CXAS specialist agents, then pass `--grouping-json <path>` to the full migration run.

### Stages 2 & 3: Full Compilation, Cloud Run Scaffolding, and Linter Gate

```bash
uv run cxas migrate lex \
  --source <lex_export_zip_or_dir> \
  --lambda-dir <optional_lambda_dir> \
  --lambda-target both \
  --target-name <target_app_name> \
  --project-id <your-gcp-project> \
  --location us \
  --target-dir ./output/lex_migrated
```

______________________________________________________________________

## Verification and Deployment Gate

1. **Run `cxas lint` Verification**:

   ```bash
   uv run cxas lint --app-dir ./output/lex_migrated/<target_snake_name>/cxas_app/<target_snake_name>
   ```

1. **Confirm Before Pushing to Google Cloud CES**:

   Verify Application Default Credentials (`gcloud auth application-default login`) and obtain explicit user confirmation before executing `cxas push`:

   ```bash
   uv run cxas push \
     --app-dir ./output/lex_migrated/<target_snake_name>/cxas_app/<target_snake_name> \
     --display-name "<target_app_name>" \
     --project-id <your-gcp-project> \
     --location us
   ```
