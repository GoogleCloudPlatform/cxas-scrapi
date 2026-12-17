# cxas app-lock / app-unlock / app-lock-status

Manage native CES edit locks (`App.locked`) backed by CAS-safe `cxas.lock` TTL metadata in `App.metadata`. Locking prevents concurrent pushes and accidental Cloud Console edits on shared environments like `qa` and `prod`.

## Usage

```bash
cxas app-lock [APP] [--env ENV] [--ttl MINUTES] [--reason TEXT] [--force] [--no-native] [--allow-protected]
cxas app-unlock [APP] [--env ENV] [--force] [--allow-protected]
cxas app-lock-status [APP] [--env ENV] [--json]
```

## Options

### `cxas app-lock`

| Option | Default | Description |
|--------|---------|-------------|
| `app` / `--app-name` | `--env` app | App resource name or display name. |
| `--env ENV` | `$CXAS_ENV` | Runtime environment name (`envs/<name>/config.yaml` or `envs/.local/<name>.yaml`) or file path. |
| `--ttl MINUTES` | `60` | Lock expiration window in minutes. |
| `--reason TEXT` | — | Optional reason recorded in `cxas.lock`. |
| `--force` | `false` | Steal an active lock held by another user. |
| `--no-native` | `false` | Record `cxas.lock` metadata without setting `App.locked`. |
| `--allow-protected` | `false` | Allow mutating an env marked `protected: true` (alternatively set `CXAS_ALLOW_PROTECTED=1`; bare `CI=true` does not bypass protection). |

### `cxas app-unlock`

| Option | Default | Description |
|--------|---------|-------------|
| `app` / `--app-name` | `--env` app | App resource name or display name. |
| `--env ENV` | `$CXAS_ENV` | Runtime environment name (`envs/<name>/config.yaml` or `envs/.local/<name>.yaml`) or file path. |
| `--force` | `false` | Force-release a lock held by another user. |
| `--allow-protected` | `false` | Allow mutating an env marked `protected: true` (alternatively set `CXAS_ALLOW_PROTECTED=1`; bare `CI=true` does not bypass protection). |

### `cxas app-lock-status`

| Option | Default | Description |
|--------|---------|-------------|
| `app` / `--app-name` | `--env` app | App resource name or display name. |
| `--env ENV` | `$CXAS_ENV` | Runtime environment name (`envs/<name>/config.yaml` or `envs/.local/<name>.yaml`) or file path. |
| `--json` | `false` | Emit JSON lock status (`lock`, `native_locked`, `stale`, `policy_locked`, plus `expected_locked` and `lock_policy_mismatch` when `--env` / `$CXAS_ENV` is loaded). |

When an env config declares `locked: true` and live CES `App.locked` is `False`, `cxas app-lock-status` emits a policy-mismatch warning on `stderr` (keeping `--json` `stdout` pure JSON) and sets `"lock_policy_mismatch": true` in JSON output. Resting locks placed by `locked: true` / `--with-lock` record `cxas.lock_policy = "managed"` so `cxas app-lock-status` reports `Policy-locked by cxas (managed resting lock)` (and `cxas app-lock`/`app-unlock` work without `--force`), while untracked Cloud Console native locks still require `--force` on `app-lock`/`app-unlock` and block `push --with-lock`.

## Atomic Locked Releases

Pair `cxas app-lock` (or `locked: true` in `envs/<name>/config.yaml`) with `cxas push` in CI release workflows:

```bash
cxas push \
  --env prod \
  --with-lock \
  --create-version \
  --version-name v1.2.0 \
  --fail-if-version-exists \
  --on-console-diff=fail
```

`--with-lock` atomically unlocks `App.locked` (while keeping `cxas.lock` held by the caller), runs the push, and re-locks `App.locked` inside a `finally` block so a failed push never leaves a protected environment unlocked. Setting `locked: true` in `envs/<name>/config.yaml` automatically enables `--with-lock` on both full `cxas push` and `cxas push --patch` (skipped for ephemeral `cxas ci-test` pushes).

## Related Commands

- [`cxas push`](push.md) — Push with `--with-lock`, `--on-console-diff`, and `--fail-if-version-exists`.
- [`cxas rollback`](rollback.md) — Roll back a deployment to a previous version.
