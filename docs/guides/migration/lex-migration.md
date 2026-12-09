---
title: Amazon Lex to CXAS Migration
description: Step-by-step guide to migrating Amazon Lex (V2 and V1) bots, AWS Lambda fulfillment handlers, and Amazon Connect contact flows to CX Agent Studio using cxas migrate lex and the cxas-lex-migration skill.
---

# Amazon Lex to CXAS Migration

The **`cxas migrate lex`** CLI command and bundled **`cxas-lex-migration`** AI skill automate the migration of **Amazon Lex (V2 and V1)** bots, **AWS Lambda** fulfillment/validation handlers, and optional **Amazon Connect** contact flows into **CX Agent Studio (CXAS 2.0 / CES)** multi-agent workspaces.

The migration engine runs locally with zero external runtime dependencies beyond the Python 3.10+ standard library, generates a `cxas-agent-foundry`-compatible workspace that passes `cxas lint` with 0 errors and 0 warnings, and prepares the app for `cxas push`.

---

## Architectural Mapping

| Amazon Lex / AWS Concept | CX Agent Studio (CXAS 2.0) | Migration Transformation |
| --- | --- | --- |
| **Lex Bot + Intents (N)** | **Hub-and-Spoke Multi-Agent App (1 + M)** | Granular Lex intents are clustered into domain specialist sub-agents (e.g., `billing_agent`, `order_status_agent`, `technical_support_agent`) wired under a single `root_agent` hub dispatcher. |
| **Lex Slots & SlotTypes** | **`variableDeclarations` (`<= 95` Cap)** | Slots and session attributes are normalized to canonical `snake_case`, deduplicated semantically, and mapped to JSON Schemas (`STRING`, `NUMBER`, `BOOLEAN`, `ARRAY`, `OBJECT`, `enum`), excluding platform-predefined `current_date`. |
| **Intent Dialog, Slots & Confirmation** | **PIF XML `<taskflow>` Instructions** | Sample utterances, prioritized slot elicitation, `conditionalSpecification` branches, confirmation/declination prompts, and `StartIntent` handoffs compile into `cxas lint`-clean XML instructions. |
| **AWS Lambda CodeHooks** | **CXAS Python Tools & Cloud Run OpenAPI 3.0** | Translates Lambda handlers into typed CXAS Python Function Tools (with `mock_mode` and `agent_action` error contracts) and/or a deployable Google Cloud Run FastAPI service + OpenAPI 3.0 Toolset. |
| **Amazon Polly SSML & Cards** | **Composite v2 Voice Tags & Modality Blocks** | Converts `<break>`, `<prosody>`, and `<emphasis>` into Composite v2 tags (`<short pause>`, `<long pause>`, `<prosody rate="...">...<prosody rate="100%">`, `<empathetic>`) and emits `{@startModality_Voice}` / `{@startModality_Text}` blocks when both SSML and `ImageResponseCard` prompts exist. |
| **Fallback / Silence / Connect Flow** | **Deterministic Agent Callbacks** | Synthesizes `before_agent_callbacks_01` (session bootstrap with `C009` early-return guard) and `before_model_callbacks_01` (Turn-0 welcome greeting, 3-strike silence recovery, and `_action_trigger` escalation chaining). |
| **Slot PII Obfuscation** | **Redaction & Masking Guardrails** | Preserves `DEFAULT_OBFUSCATION` flags as PII masking instructions in `global_instruction.txt`, masked tool responses, and `enableRedaction: true` in `app.json`. |

---

## Prerequisites

1. **Install `cxas-scrapi`**:

   ```bash
   pip install cxas-scrapi
   ```

   *(Optional)* Run `cxas init` to unpack the bundled AI skills—including `cxas-lex-migration`—into your project for Claude Code or Gemini CLI (see [Installing Skills](../skills/installation.md)).

2. **Export your Amazon Lex bot**:
   - **Lex V2**: Export the bot as a `.zip` archive (or extract it to a directory containing `Bot.json` and `BotLocales/`).
   - **Lex V1**: Export the bot as a `.json` file.
   - *(Optional)* Place your AWS Lambda fulfillment scripts (`.py` / `.js`) in a local folder and/or export your Amazon Connect contact flow `.json`.

---

## 4-Stage Stateful Pipeline

Both **`cxas migrate lex`** and the stage scripts under `.agents/skills/cxas-lex-migration/scripts/` call the same engine (`cxas_scrapi.migration.lex`) and share state through `<target>_ir.json` and `<target>_grouping.json`.

### Stage 0: Ingestion, Dependency Graph, and Pre-Flight HTML Preview

Parse the source Lex export and inspect the topology preview (`<target>_tree_preview.html`) before scaffolding:

```bash
cxas migrate lex \
  --source ./cymbal_support_lex_v2.zip \
  --lambda-dir ./cymbal_lambdas \
  --target-name "Cymbal Support" \
  --target-dir ./output/lex_migrated \
  --preview-only
```

### Stage 1: Variable Deduplication and N→M Intent Consolidation

Generate the deduplicated variable table (`<= 95` cap) and the editable `<target>_grouping.json` manifest:

```bash
cxas migrate lex \
  --source ./cymbal_support_lex_v2.zip \
  --target-name "Cymbal Support" \
  --target-dir ./output/lex_migrated \
  --stage stage-1
```

To customize intent-to-agent groupings, edit `output/lex_migrated/cymbal_support/cymbal_support_grouping.json` and pass `--grouping-json` to the full run.

### Stage 2 & Stage 3: Full Compilation, Cloud Run Scaffolding, and Linter Gate

Compile PIF XML instructions, Python function tools, Cloud Run + OpenAPI 3.0 toolsets, 4-tier evaluation suites (`goldens/`, `simulations/`, `tool_tests/`, `callback_tests/`), and run the built-in CXAS 2.0 linter verification gate:

```bash
cxas migrate lex \
  --source ./cymbal_support_lex_v2.zip \
  --lambda-dir ./cymbal_lambdas \
  --lambda-target both \
  --target-name "Cymbal Support" \
  --project-id your-gcp-project \
  --location us \
  --target-dir ./output/lex_migrated
```

Use `--lambda-target` to choose between `python-tools`, `cloud-run`, or `both` (default). Use `--modality text --model gemini-3-flash` for text-only chat bots. See [`cxas migrate`](../../cli/migrate.md) for the complete flag reference.

---

## Generated Workspace Structure

```text
output/lex_migrated/cymbal_support/
├── gecx-config.json                       # CXAS Foundry project configuration
├── tdd.md                                 # Living Technical Design Document
├── todo.md                                # Post-migration verification checklist
├── cymbal_support_tree_preview.html       # Standalone pre-flight topology preview
├── cymbal_support_grouping.json           # Editable N->M intent consolidation manifest
├── cymbal_support_ir.json                 # Persistent CXAS IRBundle
├── cymbal_support_migration_report.md     # Audit report and linter summary
├── cxas_app/cymbal_support/               # Push-ready CXAS application bundle
│   ├── app.json
│   ├── global_instruction.txt
│   ├── agents/
│   ├── tools/
│   └── toolsets/
├── cloud_run/cymbal_support_lambda_service/
│   ├── main.py
│   ├── requirements.txt
│   ├── Dockerfile
│   └── deploy.sh
└── evals/
    ├── goldens/
    ├── simulations/
    ├── tool_tests/
    └── callback_tests/
```

---

## Verify and Deploy

1. **Validate with [`cxas lint`](../../cli/lint.md):**

   ```bash
   cxas lint --app-dir ./output/lex_migrated/cymbal_support/cxas_app/cymbal_support
   ```

2. **Deploy with [`cxas push`](../../cli/push.md):**

   ```bash
   cxas push \
     --app-dir ./output/lex_migrated/cymbal_support/cxas_app/cymbal_support \
     --display-name "Cymbal Support" \
     --project-id your-gcp-project \
     --location us
   ```

For migrating Dialogflow CX agents instead, see [DFCX to CXAS Migration](dfcx-migration.md).
