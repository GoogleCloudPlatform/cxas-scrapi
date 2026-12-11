# cxas target

`cxas target` manages runtime environment targets (`.cxas/targets/*.yml`) so developers and CI pipelines can switch between personal sandboxes, `dev`, `qa`, and `prod` without modifying tracked files in Git.

## Usage

```bash
cxas target list [--json]
cxas target show [NAME] [--diff] [--json]
cxas target validate [NAME] [--all] [--json]
```

## Target Discovery Order

Every target-aware command (`push`, `pull`, `delete`, `ci-test`, `run`, `evals report`, `llm-lint`, `deployments promote`) and foundry eval script resolves targets in this order:

1. **Explicit file path** passed to `--target` when the argument looks like a file path (ends in `.yml`/`.yaml`/`.json` or contains a path separator) — a plain name like `dev` always resolves under `.cxas/targets/` so a local file cannot shadow a named target.
2. **Named target** at `<project_or_repo_root>/.cxas/targets/<name>.{yml,yaml,json}` (precedence: `.yml` > `.yaml` > `.json`) — respecting `GECX_PROJECT` and `.active-project` so sibling project targets never leak into each other.
3. **`CXAS_TARGET` environment variable** when `--target` is omitted.

## Target Schema

```yaml
# .cxas/targets/alice.local.yml (gitignored)
extends: dev                              # optional single inheritance inside .cxas/targets/ (cycle-checked)
protected: false                          # set true on qa.yml / prod.yml
description: Personal sandbox for v2 testing
target:
  project_id: my-sandbox-dev              # canonical; projected into gecx-config.json
  location: europe-west2
  app_id: digital-assistant-v2            # or display_name: "DA - Alice v2"
  deployment_id: voice-dev                # optional
app_dir: src/agent                        # optional (relative to project/repo root; workspace-contained)
env_file: .cxas/secrets/db-dev.env.json   # workspace-contained path (no ${ENV_VAR} expansion)
overrides:
  gecx-config.json:
    model: gemini-2.5-pro
    modality: text
    gcs_bucket: null                      # null deletes a key
  app.json:                               # applies to app.json OR app.yaml
    displayName: "DA - Alice v2"
    modelSettings:
      model: "gemini-2.5-pro"
```

## Guardrails

- **Protected environments (`protected: true`):** Mutating commands (`push`, `delete`, `ci-test`, `deployments promote`) refuse to run against a `protected: true` target unless `--allow-protected` is passed or `CXAS_ALLOW_PROTECTED=1` is set (bare `CI=true` does not bypass protection). Every mutation prints a 1-line banner `Target: <name> -> <project>/<location>/<app>` first.
- **Workspace containment & safe paths:** `extends:` is restricted to `.cxas/targets/` (absolute paths and `../` traversal are rejected); `app_dir`, `env_file`, `GECX_PROJECT`, and `.active-project` must resolve inside the workspace root; `env_file` does not expand `${ENV_VAR}` references from target YAML.
- **No silent env-var target hijacking:** Passing an explicit target selector (such as `--to`, `--app-name`, `--display-name`, `--app-resource-name`, `--project-id`, `--location`, or `--deployment-id`) on the CLI while a target is active only via `CXAS_TARGET` fails fast so personal `app.json` overrides and `env_file` are never silently injected onto another app.
- **Canonical `target`:** `target.{project_id, location, app_id}` is projected into `gecx-config.json` as `{gcp_project_id, location, deployed_app_id}`. Duplicating those keys inside `overrides.gecx-config.json` is rejected.
- **Strict override whitelist & secret warnings:** Only `app.json`, `app.yaml`, and `gecx-config.json` are permitted under `overrides`. Secret-like keys (`api_key`, `token`, `secret`, `password`) emit warnings recommending `env_file` or Secret Manager.
- **Safe `cxas pull --target`:** Pull preserves tracked base values for keys overridden by `overrides.app.json`/`app.yaml` unless `--accept-target-overrides` is passed.

## Subcommands

### `cxas target list`

Lists all targets discovered in `.cxas/targets/`, marking the active `CXAS_TARGET` (if any) and showing `[protected]` and `extends` inheritance.

| Option | Description |
|--------|-------------|
| `--json` | Emit machine-readable JSON output. |

### `cxas target show [NAME]`

Prints the fully resolved target (after `extends` merging), source chain, CES target, paths, and override keys. Defaults to `$CXAS_TARGET` if `NAME` is omitted.

| Option | Description |
|--------|-------------|
| `--diff` | Display unified diffs against local `app.json`/`app.yaml` and `gecx-config.json`. |
| `--json` | Emit resolved target as JSON. |

### `cxas target validate [NAME]`

Validates target syntax, `extends` inheritance cycles, override file whitelist, duplicate target keys, and post-merge required app config keys.

| Option | Description |
|--------|-------------|
| `--all` | Validate every target in `.cxas/targets/`. |
| `--json` | Emit validation results as JSON. |

## Examples

**Inspect all targets and preview a diff before pushing:**

```bash
cxas target list
cxas target show alice.local --diff
cxas push --target alice.local --dry-run
```

**Use `CXAS_TARGET` for a zero-stash developer session:**

```bash
export CXAS_TARGET=alice.local
cxas push
cxas run --tags smoke --wait
```

**Validate all targets in CI:**

```bash
cxas target validate --all
```

## Related Commands

- [`cxas push`](push.md) — Push with `--target`, `--dry-run`, and `--allow-protected`.
- [`cxas pull`](pull.md) — Pull safely with `--target` (preserves overridden base keys).
