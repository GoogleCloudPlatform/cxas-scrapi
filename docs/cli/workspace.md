# cxas workspace

`cxas workspace` manages ephemeral GitOps CES workspaces tied to your feature branches — spinning up an isolated sandbox app from local source, emitting a gitignored branch-scoped `envs/.local/ws-<branch-slug>.yaml` env (falling back to `envs/.local/ws.yaml` when no branch is detected) so parallel branches/worktrees never collide, and sweeping expired sandboxes or orphaned `[CI] PR-*` apps automatically.

## Usage

```bash
cxas workspace up [--app-dir DIR] [--env ENV] [--project-id ID --location LOC] [--branch BRANCH] [--name NAME] [--team TEAM] [--ttl-days DAYS] [--env-file FILE | --no-env-file] [--no-write-env] [--allow-protected]
cxas workspace list [--mine] [--team TEAM] [--include-ci] [--json] [--env ENV | --project-id ID --location LOC]
cxas workspace down [NAME] [--branch BRANCH] [--pr NUM] [--force] [--yes] [--allow-protected] [--env ENV | --project-id ID --location LOC]
cxas workspace cleanup [--team TEAM] [--all-users] [--include-ci] [--ci-ttl-hours HOURS] [--dry-run] [--yes] [--allow-protected] [--env ENV | --project-id ID --location LOC]
```

## Subcommands

### `cxas workspace up`

Idempotently creates or updates an ephemeral workspace app named `ws/<user>/<branch-slug>` (or `--name`), inherits `gcp.project_id`, `gcp.location`, `app_dir`, and folded `overrides` from `--env` if provided, stamps additive `cxas.workspace` (`owner`, `branch`, `created`, and `source_env` when `--env` is used) + `cxas.expiry` metadata, and writes `envs/.local/ws-<branch-slug>.yaml` (with `protected: false` and `locked: false` so ephemeral sandboxes are never locked even when based on a locked env).

If `--env-file` is not passed, `workspace up` checks per-env `envs/.local/<env>/environment.json` first, then global `envs/.local/environment.json` (warning if it overrides a base env's `env_file`), and finally falls back to the base `--env`'s `env_file` (warning so ephemeral workspaces do not accidentally write into shared `dev` backends).

Refuses shared branches (`main`, `master`, `dev`, `qa`, `uat`, `prod`, `production`) unless `--name` is passed explicitly. Refuses protected envs (`protected: true`) unless `--allow-protected` (or `CXAS_ALLOW_PROTECTED=1`) is set, and refuses to overwrite non-workspace apps or workspaces owned by another user.

| Option | Default | Description |
|--------|---------|-------------|
| `--app-dir DIR` | Env `app_dir` or `.` | Local app directory to push. |
| `--env ENV` | `$CXAS_ENV` | Base env to inherit GCP project/location, `env_file`, and overrides from. |
| `--project-id ID` | Env `gcp.project_id` | GCP Project ID (when not supplied by `--env`). |
| `--location LOC` | Env `gcp.location` | GCP Location (when not supplied by `--env`). |
| `--name NAME` | `ws/<user>/<branch>` | Explicit workspace display name. |
| `--branch BRANCH` | Current Git branch | Override detected Git branch name. |
| `--team TEAM` | — | Optional team tag recorded in `cxas.team`. |
| `--ttl-days DAYS` | `14` | Expiration TTL in days (recorded in `cxas.expiry`). |
| `--env-file FILE` | `envs/.local/environment.json` or base env `env_file` | Environment JSON file to inject. |
| `--no-env-file` | `false` | Do not inherit `env_file` from `--env`. |
| `--no-write-env` | `false` | Skip writing `envs/.local/ws-<branch-slug>.yaml`. |
| `--allow-protected` | `false` | Allow creating/updating a workspace against a `protected: true` env. |

### `cxas workspace list`

Lists workspace apps in the project/location.

| Option | Default | Description |
|--------|---------|-------------|
| `--mine` | `false` | Show only workspaces owned by the current user. |
| `--team TEAM` | — | Filter by `cxas.team`. |
| `--include-ci` | `false` | Also include automated `[CI] PR-*` apps. |
| `--json` | `false` | Emit JSON output. |

### `cxas workspace down` (alias: `delete`)

Deletes a workspace app and removes any matching generated `envs/.local/ws*.yaml` files. Refuses to delete non-workspace apps (`NotAWorkspaceError`), refuses to delete another user's workspace unless `--force` is passed, and refuses to clear foreign `cxas.lock` or untracked Cloud Console native locks unless `--force` is passed.

Workspace resolution order is `--pr NUM`, then positional `name`, then `--branch BRANCH`, then an explicit CLI local workspace env (`--env <local-ws>` pointing at `envs/.local/<name>.yaml`), then the current Git feature branch (`ws/<user>/<branch-slug>`). Shared envs (`--env dev`) and `CXAS_ENV` only supply GCP `project_id`/`location` (so `cxas workspace down --env dev --yes` tears down your current feature branch's workspace rather than `dev`'s permanent app, and a stale `CXAS_ENV` never hijacks teardown).

| Option | Default | Description |
|--------|---------|-------------|
| `name` | Current feature branch workspace | Workspace display name or resource name. |
| `--branch BRANCH` | Current Git branch | Delete the workspace for a specific branch. |
| `--pr NUM` | — | Delete the `[CI] PR-<num>` ephemeral app. |
| `--force` | `false` | Allow deleting a workspace owned by another user. |
| `--yes`, `-y` | `false` | Skip interactive confirmation. |
| `--allow-protected` | `false` | Allow deleting a workspace against a `protected: true` env. |

### `cxas workspace cleanup`

Deletes expired workspaces (and optionally orphaned `[CI] PR-*` apps older than `--ci-ttl-hours`).

| Option | Default | Description |
|--------|---------|-------------|
| `--team TEAM` | — | Restrict sweep to one team. |
| `--all-users` | `false` | Sweep expired workspaces for all owners (not just yourself). |
| `--include-ci` | `false` | Also sweep orphaned `[CI] PR-*` apps. |
| `--ci-ttl-hours HOURS` | `24` | Age threshold (in hours) for `[CI] PR-*` apps. |
| `--dry-run` | `false` | Print expired workspaces without deleting them. |
| `--yes`, `-y` | `false` | Skip interactive confirmation. |
| `--allow-protected` | `false` | Allow deleting expired workspaces against a `protected: true` env (skipped on `--dry-run`). |

## Examples

```bash
# Spin up a personal sandbox for your current feature branch
cxas workspace up --env dev --team payments

# Iterate with zero stash tax using the generated branch-scoped env
export CXAS_ENV=ws-feat-payments
cxas push
cxas run --tags smoke --wait

# Tear down when your PR merges (automatically unlocks locked workspaces)
cxas workspace down --env dev --yes

# Nightly CI sweep of expired workspaces and orphaned PR apps
cxas workspace cleanup --all-users --include-ci --yes --project-id my-proj --location us
```

## Related Commands

- [`cxas env`](env.md) — Runtime environments (`envs/<name>/config.yaml` and `envs/.local/ws-<branch-slug>.yaml`).
- [`cxas push`](push.md) — Push local edits to your workspace or environment.
