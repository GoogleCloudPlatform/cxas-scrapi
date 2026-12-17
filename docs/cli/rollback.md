# cxas rollback

`cxas rollback` flips a CES deployment (`Deployment.app_version`) back to a previously created app version. It resolves version display names (e.g. `v1.1.0`), respects `protected: true` envs, prints `current -> requested`, and warns if any other deployments on the same app still point to the broken version.

## Usage

```bash
cxas rollback --version VERSION [--deployment ID] [--env ENV] [--app-name APP] [--allow-protected]
```

## Options

| Option | Required | Default | Description |
|--------|----------|---------|-------------|
| `--version VERSION` | Yes | — | Version display name to roll back to (e.g. `v1.1.0`), bare version ID, or full version resource name. |
| `--deployment ID` | No* | `--env` `deployment_id` | Deployment ID (alias `--deployment-id`) to roll back. |
| `--env ENV` | No | `$CXAS_ENV` | Runtime environment name (`envs/<name>/config.yaml` or `envs/.local/<name>.yaml`) or file path. |
| `--app-name APP` | No* | `--env` app | Full CXAS app resource name (`projects/.../locations/.../apps/...`). |
| `--allow-protected` | No | `false` | Allow rolling back an env marked `protected: true` (alternatively set `CXAS_ALLOW_PROTECTED=1`; bare `CI=true` does not bypass protection). |

*Required unless supplied by `--env` / `CXAS_ENV`.

## Example

```bash
cxas rollback \
  --env prod \
  --deployment voice-prod \
  --version v1.1.0 \
  --allow-protected
```

## Related Commands

- [`cxas app-lock`](app-lock.md) — Lock/unlock protected environments.
- [`cxas push`](push.md) — Push versioned releases with `--create-version` and `--fail-if-version-exists`.
