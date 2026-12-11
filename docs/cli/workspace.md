# cxas workspace

`cxas workspace` manages ephemeral GitOps CES workspaces tied to your feature branches — spinning up an isolated sandbox app from local source, emitting a gitignored branch-scoped `.cxas/targets/ws-<branch-slug>.local.yml` target (falling back to `ws.local.yml` when no branch is detected) so parallel branches/worktrees never collide, and sweeping expired sandboxes or orphaned `[CI] PR-*` apps automatically.

## Usage

```bash
cxas workspace up [--app-dir DIR] [--target TARGET] [--project-id ID --location LOC] [--branch BRANCH] [--name NAME] [--team TEAM] [--ttl-days DAYS] [--env-file FILE | --no-env-file] [--no-write-target] [--allow-protected]
cxas workspace list [--mine] [--team TEAM] [--include-ci] [--json] [--target TARGET | --project-id ID --location LOC]
cxas workspace down [NAME] [--branch BRANCH] [--pr NUM] [--force] [--yes] [--target TARGET | --project-id ID --location LOC]
cxas workspace cleanup [--team TEAM] [--all-users] [--include-ci] [--ci-ttl-hours HOURS] [--dry-run] [--yes] [--target TARGET | --project-id ID --location LOC]
```

## Subcommands

### `cxas workspace up`

Idempotently creates or updates an ephemeral workspace app named `ws/<user>/<branch-slug>` (or `--name`), inherits `project_id`, `location`, `app_dir`, and `overrides` from `--target` if provided, stamps `cxas.workspace` + `cxas.expiry` metadata, and writes `.cxas/targets/ws-<branch-slug>.local.yml`.

If `--env-file` is not passed, `workspace up` checks for an isolated `envs/env-ws.local.json` first; if it falls back to inheriting a shared `env_file` from `--target`, it prints a warning recommending `envs/env-ws.local.json`, `--env-file`, or `--no-env-file` so ephemeral workspaces do not accidentally write into shared `dev` backends.

Refuses shared branches (`main`, `master`, `dev`, `qa`, `uat`, `prod`, `production`) unless `--name` is passed explicitly. Refuses protected targets (`protected: true`) unless `--allow-protected` (or `CXAS_ALLOW_PROTECTED=1`) is set, and refuses to overwrite non-workspace apps or workspaces owned by another user.

| Option | Default | Description |
|--------|---------|-------------|
| `--app-dir DIR` | Target `app_dir` or `.` | Local app directory to push. |
| `--target TARGET` | `$CXAS_TARGET` | Base target to inherit target project/location, `env_file`, and overrides from. |
| `--project-id ID` | Target `project_id` | GCP Project ID (when not supplied by `--target`). |
| `--location LOC` | Target `location` | GCP Location (when not supplied by `--target`). |
| `--name NAME` | `ws/<user>/<branch>` | Explicit workspace display name. |
| `--branch BRANCH` | Current Git branch | Override detected Git branch name. |
| `--team TEAM` | — | Optional team tag recorded in `cxas.team`. |
| `--ttl-days DAYS` | `14` | Expiration TTL in days (recorded in `cxas.expiry`). |
| `--env-file FILE` | `envs/env-ws.local.json` or target `env_file` | Environment JSON file to inject. |
| `--no-env-file` | `false` | Do not inherit `env_file` from `--target`. |
| `--no-write-target` | `false` | Skip writing `.cxas/targets/ws-<branch-slug>.local.yml`. (`--no-write-profile` is a deprecated alias.) |
| `--allow-protected` | `false` | Allow creating/updating a workspace against a `protected: true` target. |

### `cxas workspace list`

Lists workspace apps in the project/location.

| Option | Default | Description |
|--------|---------|-------------|
| `--mine` | `false` | Show only workspaces owned by the current user. |
| `--team TEAM` | — | Filter by `cxas.team`. |
| `--include-ci` | `false` | Also include automated `[CI] PR-*` apps. |
| `--json` | `false` | Emit JSON output. |

### `cxas workspace down` (alias: `delete`)

Deletes a workspace app. Refuses to delete non-workspace apps (`NotAWorkspaceError`) and refuses to delete another user's workspace unless `--force` is passed.

| Option | Default | Description |
|--------|---------|-------------|
| `name` | Current branch workspace | Workspace display name or resource name. |
| `--branch BRANCH` | Current Git branch | Delete the workspace for a specific branch. |
| `--pr NUM` | — | Delete the `[CI] PR-<num>` ephemeral app. |
| `--force` | `false` | Allow deleting a workspace owned by another user. |
| `--yes`, `-y` | `false` | Skip interactive confirmation. |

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

## Examples

```bash
# Spin up a personal sandbox for your current feature branch
cxas workspace up --target dev --team payments

# Iterate with zero stash tax using the generated branch-scoped target
export CXAS_TARGET=ws-feat-payments.local
cxas push
cxas run --tags smoke --wait

# Tear down when your PR merges (automatically unlocks locked workspaces)
cxas workspace down --yes

# Nightly CI sweep of expired workspaces and orphaned PR apps
cxas workspace cleanup --all-users --include-ci --yes --project-id my-proj --location us
```

## Related Commands

- [`cxas target`](target.md) — Runtime targets (`ws-<branch-slug>.local.yml`).
- [`cxas push`](push.md) — Push local edits to your workspace or environment.
