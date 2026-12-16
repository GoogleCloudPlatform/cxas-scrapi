# cxas pull

Use `cxas pull` to download a CX Agent Studio app to your local machine — it's your starting point any time you want to edit an app's configuration, instructions, or tools in code.

## Usage

```
cxas pull [app] [--target TARGET] [--accept-target-overrides]
          [--target-dir DIR] [--app-dir-name NAME] [--version-id VERSION]
          [--project-id PROJECT] [--location LOCATION] [--overwrite]
```

## Arguments

| Argument | Required | Description |
|----------|----------|-------------|
| `app` | No* | The app to pull. Accepts either a full resource name (`projects/{project}/locations/{location}/apps/{app}`) or a display name (e.g., `"My Support Agent"`). When using a display name you must also provide `--project-id` and `--location`. Optional when `--target` or `CXAS_TARGET` supplies the app. |

## Options

| Option | Required | Default | Description |
|--------|----------|---------|-------------|
| `--target TARGET` | No | `$CXAS_TARGET` | Runtime target name (`.cxas/targets/<name>.yml`) or file path. Supplies the app resource, project/location, and default destination `app_dir`, while preserving tracked base values for keys overridden by `overrides.app.json`/`app.yaml`. |
| `--accept-target-overrides` | No | `False` | When pulling with `--target`, allow remote values to overwrite keys managed by `overrides.app.json` / `app.yaml` instead of preserving local tracked values. |
| `--target-dir DIR` | No | Target `app_dir` parent, else `.` | The local directory to extract the app into. The directory is created if it does not exist. With `--target`, defaults to the target's `app_dir` (unless `--target-dir` or `--app-dir-name` is passed). |
| `--app-dir-name NAME` | No | Exported app folder name | Override the top-level folder name created inside `--target-dir`. Useful when pulling multiple dev or staging apps into a single shared local directory. |
| `--version-id VERSION` | No | — | Optional. Export a specific app version instead of the live app. Can be a version display name (e.g., `'v1.0'`), a bare version ID (e.g., `'001'`), or a full resource name (`projects/.../locations/.../apps/.../versions/001`). |
| `--project-id PROJECT` | No* | — | GCP project ID. Required when `app` is a display name rather than a full resource name. |
| `--location LOCATION` | No* | — | GCP location (e.g., `global`, `us-central1`). Required when `app` is a display name. |
| `--overwrite` | No | `False` | Remove local resource files missing from the export after extraction. |
| `--branch NAME` | No | — | Create and switch to a clean Git branch before pulling remote Console tweaks (fails if working tree is dirty). |

*`app` is required unless `--target` or `CXAS_TARGET` is set; `--project-id` and `--location` are required when `app` is specified as a display name.

## What Gets Downloaded

The pull command exports the app as a ZIP archive and extracts it locally, using JSON by default. The exported app directory is created inside `--target-dir`. The resulting directory layout looks like this:

```
my-agent/<AppName>/
├── app.json
├── global_instruction.txt
├── environment.json
├── agents/
│   └── pilot/
│       ├── pilot.json
│       └── instruction.txt
├── tools/
├── guardrails/
├── toolsets/
├── evaluations/
└── evaluationExpectations/
```

This structure is what `cxas push` expects when you upload changes back. Point `--app-dir` at the exported app directory containing `app.json`.

If the destination directory already contains `"$env_var"` placeholders in `app.json` / `app.yaml` `variableDeclarations` (`"default": "$env_var"`) or in `tools/` / `toolsets/` manifests (such as `connectorToolset.connection`, `mcpToolset.serverAddress`, `oauthConfig.clientId`, or `remoteAgentTool` URLs), `cxas pull` preserves the `"$env_var"` placeholders locally and writes the exported values into `environment.json` under `app.variableDeclarations`, `tools.<key>`, and `toolsets.<key>`.

## Examples

**Pull an app by display name under a folder called `my-agent`:**

```bash
cxas pull "My Support Agent" \
  --target-dir ./my-agent \
  --project-id my-gcp-project \
  --location us-central1
```

**Pull using the full resource name (no `--project-id` or `--location` needed):**

```bash
cxas pull projects/my-gcp-project/locations/us-central1/apps/abc123 \
  --target-dir ./my-agent
```

**Pull into the current directory:**

```bash
cxas pull projects/my-gcp-project/locations/global/apps/abc123
```

**Pull a specific version snapshot:**

```bash
cxas pull "My Support Agent" \
  --version-id "v1.0" \
  --target-dir ./my-agent \
  --project-id my-gcp-project \
  --location us-central1
```

**Pull into a custom directory name (e.g., sharing one local folder across dev apps):**

```bash
cxas pull "my-support-agent-dev" \
  --target-dir ./cxas_app \
  --app-dir-name support_agent \
  --project-id my-gcp-project \
  --location us-central1 \
  --overwrite
```

**Pull using a runtime target (preserves tracked values for target-overridden keys):**

```bash
cxas pull --target alice.local
```

To accept the remote values for keys managed by `overrides.app.json` / `app.yaml` instead of restoring the local tracked values:

```bash
cxas pull --target alice.local --accept-target-overrides
```

## Related Commands

- [`cxas target`](target.md) — Manage environment targets (`.cxas/targets/`) for zero-stash pulling and pushing.
- [`cxas push`](push.md) — Upload local changes back to CX Agent Studio.
- [`cxas branch`](branch.md) — Clone an app into a new one without touching your local filesystem.
- [`cxas apps`](apps.md) — List apps to find the resource name you need.
