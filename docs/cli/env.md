# cxas env

`cxas env` manages runtime environments (`envs/<name>/config.yaml` and gitignored local sandboxes under `envs/.local/`) so developers and CI pipelines can switch between personal sandboxes, `dev`, `qa`, and `prod` without modifying tracked files in Git.

## Usage

```bash
cxas env list [--json]
cxas env show [NAME] [--diff] [--json]
cxas env validate [NAME] [--all] [--json]
```

## Directory Layout

```text
envs/
  dev/
    config.yaml          # shared env config (.yaml > .yml > .json)
    environment.json     # optional sibling env_file (auto-discovered)
  prod/
    config.yaml
    environment.json
  .local/                # gitignored personal sandboxes
    alice.yaml           # or alice.local.yaml
```

## Env Discovery Order

Every env-aware command (`push`, `pull`, `delete`, `app-lock`, `app-unlock`, `app-lock-status`, `rollback`, `workspace`, `ci-test`, `run`, `evals report`, `llm-lint`, `deployments promote`) and foundry eval script resolves `--env <ref>` (or `CXAS_ENV` when `--env` is omitted) in this order:

1. **Explicit file path** when `<ref>` looks like a file path (ends in `.yaml`/`.yml`/`.json`, contains `/` or `\`, or starts with `.`/`~`) — a plain name like `dev` always resolves under `envs/` so a local file cannot shadow a named env.
2. **Named folder env** at `<project_or_repo_root>/envs/<name>/config.{yaml,yml,json}` (precedence: `.yaml` > `.yml` > `.json`; active `GECX_PROJECT` / `.active-project` root first, then workspace root). Dotfiles such as `.local` or `..` are rejected as folder env names.
3. **Local sandbox** at `<project_or_repo_root>/envs/.local/<name>.{yaml,yml,json}` (and when `<name>` does not end in `.local`, also `<name>.local.{yaml,yml,json}`).

## Env Schema

```yaml
# envs/.local/alice.yaml (gitignored)
extends: dev                          # optional single inheritance inside envs/ (cycle-checked)
protected: false                      # set true on qa / prod
locked: false                         # set true on qa / prod to auto-enforce native CES App.locked on push/--patch
description: Personal sandbox for v2 testing
gcp:
  project_id: my-sandbox-dev          # canonical; projected into gecx-config.json
  location: europe-west2
app_id: digital-assistant-v2          # or display_name: "DA - Alice v2"
deployment_id: voice-dev              # optional
app_dir: src/agent                    # optional (relative to project/repo root; workspace-contained)
env_file: environment.json            # relative to config folder first, then project root (or null to disable)
overrides:
  gecx-config.json:
    model: gemini-2.5-pro
    modality: text
    gcs_bucket: null                  # null deletes a key
  app.json:                           # applies to app.json OR app.yaml
    displayName: "DA - Alice v2"
    modelSettings:
      model: "gemini-2.5-pro"
```

When using `extends:`, a child env cannot set `protected: false` when its resolved parent is `protected: true` (raises `EnvError`).

### `env_file` Resolution

- **Explicit string `env_file:`** resolves relative to the declaring `config.yaml`'s folder first (for example `env_file: environment.json` inside `envs/dev/config.yaml` resolves to `envs/dev/environment.json`), falling back to the active project root if not present in the config folder. Inherited relative `env_file:` paths keep resolving relative to the parent config's folder. Paths must stay workspace-contained and do not expand `${ENV_VAR}`.
- **Omitted `env_file`:** for folder envs (`envs/<name>/config.*`), walks from the leaf env up its `extends:` chain (skipping `envs/.local/` files) and auto-discovers the nearest sibling `<dir>/environment.json` if present (`env_file_source: "auto"`). Files under `envs/.local/` never auto-discover `envs/.local/environment.json`, but inherit a parent folder env's sibling `environment.json` unless overridden.
- **Explicit `env_file: null`:** disables both inherited `env_file` and sibling auto-discovery.

## Guardrails

- **Protected environments (`protected: true`):** Mutating commands (`push`, `delete`, `app-lock`, `app-unlock`, `rollback`, `workspace up`, `workspace down`, `workspace cleanup`, `ci-test`, `deployments promote`, `evals report` with `--snapshot` or `--run` including goldens/`all` or `--platform-sims` with sims/`all` (skipped on `--dry-run`), `run --snapshot`, and mutating foundry scripts) refuse to run against a `protected: true` env unless `--allow-protected` is passed or `CXAS_ALLOW_PROTECTED=1` is set (bare `CI=true` does not bypass protection). Mutating commands other than `workspace` print a 1-line `Env: <name> -> <project>/<location>/<app>` banner first.
- **Declarative edit lock (`locked: true`):** When an env sets `locked: true`, `cxas push` and `cxas push --patch` automatically enable `--with-lock` (atomically unlocking before pushing and re-locking native `App.locked=true` afterward, including brand-new apps created on first push). `cxas app-lock-status --env <name>` checks live `App.locked` against the declared policy, printing a mismatch warning and reporting `expected_locked` / `lock_policy_mismatch` in `--json` output if the live app is unlocked.
- **Workspace containment & safe paths:** `extends:` is restricted to `envs/` (absolute paths and `../` traversal escaping `envs/` are rejected); `app_dir`, `env_file`, `GECX_PROJECT`, and `.active-project` must resolve inside the workspace root; `env_file` does not expand `${ENV_VAR}` references from env YAML.
- **No silent env-var hijacking:** Passing an explicit app selector (such as `--to`, `--app-name`, `--display-name`, `--app-resource-name`, `--project-id`, `--location`, or `--deployment-id`) on the CLI while an env is active only via `CXAS_ENV` fails fast so personal `app.json` overrides and `env_file` are never silently injected onto another app.
- **Canonical coordinates:** `gcp.{project_id, location}`, `app_id`, `deployment_id`, and `app_dir` are projected into `gecx-config.json` as `{gcp_project_id, location, deployed_app_id, deployment_id, app_dir}`. Duplicating those keys inside `overrides.gecx-config.json` is rejected.
- **Strict override whitelist & secret warnings:** Only `app.json`, `app.yaml`, and `gecx-config.json` are permitted under `overrides`. Secret-like keys (`api_key`, `token`, `secret`, `password`) emit warnings recommending `env_file` or Secret Manager.
- **Safe `cxas pull --env`:** Pull preserves tracked base values for keys overridden by `overrides.app.json`/`app.yaml` unless `--accept-env-overrides` is passed.

## Subcommands

### `cxas env list`

Lists all shared folder envs (`envs/<name>/config.*`) and local sandboxes (`envs/.local/*`), marking the active `CXAS_ENV` (if any) and showing `[local]`, `[protected]`, `[locked]`, `env_file` status, and `extends` inheritance.

| Option | Description |
|--------|-------------|
| `--json` | Emit machine-readable JSON output. |

### `cxas env show [NAME]`

Prints the fully resolved env (after `extends` merging), source chain, CES coordinates, paths, `env_file` source, and override keys. Defaults to `$CXAS_ENV` if `NAME` is omitted.

| Option | Description |
|--------|-------------|
| `--diff` | Display unified diffs against local `app.json`/`app.yaml` and `gecx-config.json`. |
| `--json` | Emit resolved env as JSON. |

### `cxas env validate [NAME]`

Validates env syntax, `extends` inheritance cycles, override file whitelist, duplicate reserved keys, and post-merge required app config keys.

| Option | Description |
|--------|-------------|
| `--all` | Validate every env in `envs/`. |
| `--json` | Emit validation results as JSON. |

## Examples

**Inspect all envs and preview a diff before pushing:**

```bash
cxas env list
cxas env show alice --diff
cxas push --env alice --dry-run
```

**Use `CXAS_ENV` for a zero-stash developer session:**

```bash
export CXAS_ENV=alice
cxas push
cxas run --tags smoke --wait
```

**Validate all envs in CI:**

```bash
cxas env validate --all
```

## Related Commands

- [`cxas push`](push.md) — Push with `--env`, `--dry-run`, `--with-lock`, and `--allow-protected`.
- [`cxas pull`](pull.md) — Pull safely with `--env` (preserves overridden base keys).
- [`cxas app-lock`](app-lock.md) — Acquire, release, and inspect native CES edit locks.
- [`cxas rollback`](rollback.md) — Roll back a deployment to an earlier app version.
- [`cxas workspace`](workspace.md) — Ephemeral branch-scoped sandboxes (`envs/.local/ws-<branch>.yaml`).
