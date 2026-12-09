# cxas migrate

Use `cxas migrate` to migrate resources from legacy systems to CX Agent Studio.

## Subcommands

### `dfcx`

Launch the interactive migration dashboard to migrate a Dialogflow CX agent to CXAS.

#### Usage

```bash
cxas migrate dfcx [--default-agent-name NAME]
```

#### Options

| Option | Required | Default | Description |
|--------|----------|---------|-------------|
| `--default-agent-name NAME` | No | `migrated-agent` | Default name for the target agent if not specified interactively. |

#### Description

This command launches an interactive CLI dashboard that guides you through the process of migrating a Dialogflow CX agent to CXAS. It performs:
- Environment and authentication checks.
- Loading source agent from a local ZIP file or by fetching via Agent ID.
- Interactive resource selection (Playbooks and Flows).
- Automated dependency analysis and topology visualization.
- Transformation and generation of CXAS-optimized instructions, tools and other resources.
- Deployment of migrated resources and agents to your CXAS project.

#### Examples

**Launch the dashboard:**

```bash
cxas migrate dfcx
```

**Launch with a custom default target agent name:**

```bash
cxas migrate dfcx --default-agent-name my-migrated-agent
```

---

### `lex`

Migrate an Amazon Lex (V2 `.zip`/directory or V1 `.json`) bot, optional AWS Lambda fulfillment handlers, and optional Amazon Connect contact flows into a `cxas lint`-clean CXAS 2.0 multi-agent workspace.

#### Usage

```bash
cxas migrate lex --source PATH [OPTIONS]
```

#### Options

| Option | Required | Default | Description |
|--------|----------|---------|-------------|
| `--source PATH` | Yes | — | Path to Amazon Lex V2 `.zip` archive, extracted V2 directory, or V1 `.json` export. |
| `--target-name NAME` | No | Source bot name | Display name for the target CXAS application. |
| `--target-dir DIR` | No | `./output/lex_migrated` | Output directory root for the generated CXAS workspace. |
| `--lambda-dir PATH` | No | — | Directory or file containing AWS Lambda fulfillment/validation scripts (`.py` / `.js`). |
| `--lambda-target MODE` | No | `both` | Lambda translation mode: `python-tools`, `cloud-run`, or `both`. |
| `--cloud-run-url URL` | No | `https://lex-fulfillment-service-uc.a.run.app` | Base URL written into the generated Cloud Run OpenAPI 3.0 toolset. |
| `--connect-flow PATH` | No | — | Amazon Connect contact flow JSON for pre-Lex greeting and attribute extraction. |
| `--grouping-json PATH` | No | — | Reviewed `<target>_grouping.json` manifest for custom N→M sub-agent consolidation. |
| `--modality MODE` | No | `audio` | Primary interaction modality (`audio` or `text`). |
| `--model MODEL` | No | `gemini-composite-v2` | Target CXAS model (e.g., `gemini-composite-v2`, `gemini-3.1-flash-live`, `gemini-3-flash`). |
| `--architecture STYLE` | No | `hub-and-spoke` | Target multi-agent topology (`hub-and-spoke` or `preserve-hierarchy`). |
| `--project-id ID` | No | `your-gcp-project` | GCP project ID written to `gecx-config.json`. |
| `--location LOC` | No | `us` | GCP CXAS location (`us` or `eu`) written to `gecx-config.json`. |
| `--preview-only` | No | `false` | Generate pre-flight HTML topology preview, grouping manifest, and IR bundle without full scaffolding. |
| `--stage STAGE` | No | `all` | Run a specific checkpoint (`all`, `stage-0`, `stage-1`, `stage-2`, `stage-3`, `lint`). |

#### Examples

**Generate a pre-flight HTML preview only:**

```bash
cxas migrate lex \
  --source ./cymbal_support_lex_v2.zip \
  --target-name "Cymbal Support" \
  --preview-only
```

**Run full migration with AWS Lambda translation:**

```bash
cxas migrate lex \
  --source ./cymbal_support_lex_v2.zip \
  --lambda-dir ./cymbal_lambdas \
  --lambda-target both \
  --target-name "Cymbal Support" \
  --project-id your-gcp-project \
  --location us
```

For the full architectural mapping and walkthrough, see [Amazon Lex to CXAS Migration](../guides/migration/lex-migration.md).

## Related Commands

- [`cxas lint`](lint.md) — Validate the generated CXAS app against 60+ structural rules.
- [`cxas pull`](pull.md) — Download a CXAS app after migration to inspect or edit it.
- [`cxas push`](push.md) — Upload the migrated app to CXAS.
