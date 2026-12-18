# CLI Reference

The `cxas` CLI puts the full power of CX Agent Studio in your terminal — you can pull apps, push changes, run evaluations, lint your configs, spin up GitHub Actions, and a whole lot more, all without touching the Cloud Console.

<figure class="diagram"><img src="../assets/diagrams/cli-flow.svg" alt="CLI Flow"></figure>

## Global Options

These options apply to every `cxas` command:

| Option | Required | Default | Description |
|--------|----------|---------|-------------|
| `--oauth-token TOKEN` | No | — | OAuth bearer token for authenticating with the CES API. If omitted, the CLI falls back to `CXAS_OAUTH_TOKEN` and then to Application Default Credentials. |

## Environment Variables

| Variable | Description |
|----------|-------------|
| `CXAS_OAUTH_TOKEN` | OAuth bearer token. Set this instead of passing `--oauth-token` on every command. |
| `GOOGLE_APPLICATION_CREDENTIALS` | Path to a service account key file. Used as a fallback when no OAuth token is present, following standard Google Cloud ADC behaviour. |

## Resource Identifier Format

Most commands that target a specific app accept either a **full resource name** or a **display name**. The full resource name follows this pattern:

```
projects/{project}/locations/{location}/apps/{app}
```

For example:

```
projects/my-gcp-project/locations/us-central1/apps/my-agent-app
```

When you pass a display name (e.g., `"My Support Agent"`) instead of a resource name, you also need to provide `--project-id` and `--location` so the CLI can look it up.

## Commands

| Command | Description |
|---------|-------------|
| [`cxas pull`](pull.md) | Export an app from CX Agent Studio to a local directory. |
| [`cxas push`](push.md) | Upload a local agent directory back to CX Agent Studio. |
| [`cxas env`](env.md) | List, inspect, and validate runtime environments (`envs/`). |
| [`cxas app-lock`](app-lock.md) | Acquire, release, or inspect native CES edit locks (`app-lock`, `app-unlock`, `app-lock-status`). |
| [`cxas rollback`](rollback.md) | Roll back a deployment to a previous app version. |
| [`cxas workspace`](workspace.md) | Create, list, tear down, and sweep ephemeral GitOps workspaces (`up`, `list`, `down`, `cleanup`). |
| [`cxas create`](create.md) | Create a brand-new app in CX Agent Studio. |
| [`cxas delete`](delete.md) | Permanently delete an app. |
| [`cxas branch`](branch.md) | Clone an existing app into a new one (pull → create → push). |
| [`cxas apps`](apps.md) | List all apps or get details about a specific one. |
| [`cxas export`](export.md) | Export an evaluation definition to a YAML or JSON file. |
| [`cxas push-eval`](push-eval.md) | Upload evaluation definitions from a YAML file to an app. |
| [`cxas run`](run.md) | Trigger evaluations and optionally wait for results. |
| [`cxas test-tools`](test-tools.md) | Run unit tests against your agent's tools. |
| [`cxas test-callbacks`](test-callbacks.md) | Run unit tests for all callbacks in an app directory. |
| [`cxas test-single-callback`](test-single-callback.md) | Run unit tests for a single, specific callback. |
| [`cxas ci-test`](ci-test.md) | Run the full CI test lifecycle against a temporary app. |
| [`cxas local-test`](local-test.md) | Run the CI test lifecycle inside a local Docker container. |
| [`cxas init-github-action`](init-github-action.md) | Generate a GitHub Actions workflow file for your agent. |
| [`cxas lint`](lint.md) | Fast, deterministic structural and configuration linter across 60+ rules. |
| [`cxas generate-stubs`](#typed-stubs-cxas-generate-stubs) | Generate typed Python stubs (`cxas_types.pyi`) for `AppState`, `TypedTools`, and callback/tool contexts. |
| [`cxas llm-lint`](llm-lint.md) | AI-driven semantic natural language prompt linter for sub-agent instructions using Gemini. |
| [`cxas help`](index.md) | Show detailed help for the CLI or any specific subcommand. |
| [`cxas init`](init.md) | Bootstrap a project with AI agent development skills. |
| [`cxas insights`](insights.md) | Manage QA scorecards via the Insights API. |
| [`cxas trace`](trace.md) | Inspect, analyze, and report on individual conversations (deployed/build/eval) — list, fetch report, merge Cloud Logs, download/analyze audio with Gemini, replay against current agent, aggregate stats, and flag platform bugs. |
| [`cxas arc`](arc.md) | Chat with Arc, the CX Agent Studio AI assistant — design contracts, build agents from PRDs, answer confirmation cards, poll evaluation runs, and manage assistant sessions. |
| [`cxas redaction`](redaction.md) | Verify logging redaction against a declarative `redaction_policy.yaml` — replay eval transcripts through the app's DLP templates or compare live sessions with their persisted, redacted conversations. |

---

## Typed Stubs (`cxas generate-stubs`)

Generate a `.pyi` stub file (`cxas_types.pyi` by default) from your exported CXAS app's `variableDeclarations`, `environment.json`, `tools/`, and `toolsets/` for IDE autocomplete, type-checking (`mypy` / `pyright`), and type-safe refactoring across callbacks and tools:

```bash
# Generate <app-dir>/cxas_types.pyi
cxas generate-stubs --app-dir ./my_agent

# Write to a custom path or print to stdout
cxas generate-stubs --app-dir ./my_agent --output ./my_agent/types.pyi
cxas generate-stubs --app-dir ./my_agent --stdout

# Verify in CI that committed stubs match the current app schema (exits 1 if out of sync)
cxas generate-stubs --app-dir ./my_agent --check
```

The generated stub exposes:
- `AppState` (`TypedDict` containing declared app/environment variables plus built-in session state keys such as `current_date: str`)
- `<PascalToolName>Args` (`TypedDict` for each tool's parameters)
- `TypedTools` (`Protocol` enforcing the CES Xbox v2 single positional dict invocation signature)
- `TypedCallbackContext` and `TypedToolContext` (`state: AppState`, `variables: AppState`, `tools: TypedTools`)

---

## Static Linting vs AI Semantic Linting

CXAS provides two complementary linting tools designed for different stages of your development workflow:

1. **`cxas lint` (Static Structural Linter)**
   - **What it does:** Runs deterministic checks against file layouts, YAML/JSON schemas, `app.yaml`/`app.json` configs, callback naming conventions, and basic instruction lengths.
   - **When to run:** Continuously while coding, inside Git pre-commit hooks, and as a fast initial gate in local/CI test pipelines.

2. **`cxas llm-lint` (AI Semantic Linter)**
   - **What it does:** Uses Gemini to review the *actual meaning, tone, persona adherence, and logical consistency* of your natural language prompts (`instruction.txt`, `global_instruction.txt`, and dynamic state instructions in `before_agent_callbacks`).
   - **When to run:** When authoring or refactoring prompt engineering instructions, conducting thorough prompt quality reviews, or preparing for high-stakes production deployments.

