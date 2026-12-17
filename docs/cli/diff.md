# cxas diff

Use `cxas diff` to compare a local CX Agent Studio app directory against a live app, a specific version snapshot, or an offline exported directory — without pushing changes, modifying your working tree, or invoking any LLMs. Because it uses only read-only control-plane APIs (`ExportApp`, `ListApps`, and `ListVersions`), it runs at `$0` cost and is safe to run before every `cxas push` or automatically in CI/CD pipelines.

## Usage

```
cxas diff [--app-dir PATH] [--to TARGET] [--project-id PROJECT] [--location LOCATION] [--version-id VERSION] [--env-file PATH] [--remote-dir PATH] [-v | --verbose] [--format {text,json}] [--output PATH] [--evals {auto,include,ignore}] [--exclude GLOB] [--no-fail]
```

## Options

| Option | Required | Default | Description |
|--------|----------|---------|-------------|
| `--app-dir PATH` | No | `.` (current directory) | Path to the local app directory (or parent directory containing a single app folder with `app.json` or `app.yaml`). |
| `--to TARGET` | No* | `$CXAS_APP_ID` | Remote CX Agent Studio app to compare against. Accepts either a full resource name (`projects/{project}/locations/{location}/apps/{app}`) or a display name (e.g., `"My Support Agent"`). Mutually exclusive with `--remote-dir`. |
| `--project-id PROJECT` | No** | `$GCP_PROJECT_ID` / `$GOOGLE_CLOUD_PROJECT` | GCP project ID. Required when `--to` is a display name rather than a full resource name; inferred automatically from a full resource name. |
| `--location LOCATION` | No** | `$CXAS_LOCATION` | GCP location (e.g., `global`, `us`, `us-central1`). Required when `--to` is a display name; inferred automatically from a full resource name. |
| `--version-id VERSION` | No | Live draft | Compare against a specific app version snapshot instead of the live draft. Accepts a version display name (e.g., `'v1.0'`), bare version ID, or full version resource name. Mutually exclusive with `--remote-dir`. |
| `--env-file PATH` | No | — | Optional JSON environment file injected as `environment.json` into the temporary staged copy to resolve `"$env_var"` placeholders (matching `cxas push --env-file`). Never mutates your working tree. |
| `--remote-dir PATH` | No* | — | Compare against an offline exported app directory (such as output from `cxas pull`) with zero GCP network calls. Mutually exclusive with `--to` and `--version-id`. |
| `-v`, `--verbose` | No | `False` | Include full unified diffs in `text` output or `"diff"` fields in `json` output. |
| `--format FORMAT` | No | `text` | Output format: `text` (concise terminal summary) or `json` (machine-readable report). |
| `--output PATH` | No | — | Write the rendered output (`text` without ANSI colors, or `json`) to `PATH`. |
| `--evals MODE` | No | `auto` | Control how evaluation folders (`evaluations/`, `evaluationDatasets/`, `evaluationExpectations/`) are diffed: `auto` skips remote-only evaluations when local has none; `include` always diffs them; `ignore` always skips them. |
| `--exclude GLOB` | No | `[]` | Repeatable glob pattern to exclude matching relative paths on both sides (full relative globs like `agents/*/instruction.txt`, basenames like `*.md`, or directory prefixes like `examples/`). |
| `--no-fail` | No | `False` | Exit with code `0` even when drift is detected (errors still exit with code `2`). |

*Provide either `--to` (or `CXAS_APP_ID`) or `--remote-dir`.
**Required when `--to` is a display name rather than a full resource name.

## Environment Variables

In addition to the [global authentication variables](index.md#environment-variables), `cxas diff` supports these target fallbacks:

| Variable | Description |
|----------|-------------|
| `CXAS_APP_ID` | Default remote target app when `--to` is omitted. Ignored when `--remote-dir` is explicitly provided. |
| `GCP_PROJECT_ID` | Default GCP project ID when `--project-id` is omitted and `--to` is not a full resource name. |
| `GOOGLE_CLOUD_PROJECT` | Secondary fallback for GCP project ID if `GCP_PROJECT_ID` is unset. |
| `CXAS_LOCATION` | Default GCP location when `--location` is omitted and `--to` is not a full resource name. |

## How It Works

`cxas diff` treats the **remote environment** as the baseline (`--- remote/<path>`) and your **local directory** as the candidate to push (`+++ local/<path>`), matching `git diff` and `kubectl diff`:

- **Only in local (`+`)** — Files that exist locally and would be added if pushed.
- **Only in remote (`-`)** — Files present remotely that are missing locally.
- **Modified (`~`)** — Files present in both trees whose normalized contents differ.

By default (`--format text` without `-v`), `cxas diff` prints a concise summary showing the repo-relative `App file` (`app.json` or `app.yaml`), per-file `+lines/-lines, +chars/-chars` deltas, and deterministic symbol-level changes — Python AST functions/methods/classes/constants (`.py`) and JSON/YAML keys and `variable:<name>` entries (`.json`, `.yaml`, `.yml`). Pass `-v` / `--verbose` for full unified diffs.

### Normalization Behavior

`cxas diff` stages both sides in temporary directories (never mutating your working tree or `--remote-dir`) and removes harmless export artifacts so a freshly pushed app diffs cleanly (`NO DRIFT`, exit `0`):

1. **JSON and YAML canonicalization:** Parses and re-serializes JSON and resource YAML manifests with sorted keys, normalizes line endings (`CRLF`/`CR` → `LF`), and preserves human-readable OpenAPI YAML formatting while checking semantic equality first.
2. **Per-environment UUID `"name"` stripping:** Strips bare UUIDs and CES resource names ending in a UUID in `"name"` fields so cross-environment diffs have zero UUID noise while genuine non-UUID renames still surface.
3. **`"default": null` schema stripping:** Strips explicit `"default": null` entries inside `variableDeclarations[].schema` (which CES omits on export), while preserving real defaults like `""`, `0`, or `false`.
4. **`"$env_var"` resolution & `--env-file` parity:** Runs the same resolution pipeline as `cxas push` (`app.variableDeclarations`, protobuf booleans, `tools/`, and `toolsets/`) on both staged local and remote copies, stripping client-side-only `environment.json` entries while keeping native CES bindings (OpenAPI URLs, connectors, MCP endpoints) so real endpoint mismatches always surface.
5. **CES `valid_roots` scoping:** Scopes local scanning to standard CXAS roots (`app.json`, `app.yaml`, `global_instruction.txt`, `environment.json`, `agents/`, `tools/`, `examples/`, `guardrails/`, `toolsets/`, `evaluations/`, `evaluationDatasets/`, `evaluationExpectations/`, `pythonEnvFiles/`) unioned with top-level remote entries, ignoring repo scaffolding like `README.md`, `tests/`, or `deploy/`.
6. **Evaluations and exclusions:** `--evals auto` skips remote-only eval folders when local tracks none (noting the skipped count); `--exclude GLOB` filters paths on both sides.

### Exit Codes

| Exit Code | Meaning |
|-----------|---------|
| `0` | No drift detected (or drift detected with `--no-fail`). |
| `1` | Drift detected between local source and remote target. |
| `2` | Execution error (invalid arguments, missing directory/manifest/`--env-file`, app or version not found, authentication/API error, or unsafe archive). Details are written to `stderr`. |

## Examples

**Concise diff against a live app by display name:**

```bash
cxas diff --app-dir ./my-agent \
  --to "My Support Agent" \
  --project-id my-gcp-project \
  --location us-central1
```

**Verbose diff with full unified hunks:**

```bash
cxas diff --app-dir ./my-agent \
  --to projects/my-gcp-project/locations/us-central1/apps/abc123 \
  -v
```

**Diff local files against a specific app version snapshot:**

```bash
cxas diff --app-dir ./my-agent \
  --to "My Support Agent" \
  --version-id "v1.2.0" \
  --project-id my-gcp-project \
  --location us-central1
```

**Diff with a stage-specific environment file:**

```bash
cxas diff --app-dir ./my-agent \
  --to projects/my-gcp-project/locations/us-central1/apps/abc123 \
  --env-file ./config/env-staging.json
```

**Offline diff against a previously pulled directory (zero GCP calls):**

```bash
cxas diff --app-dir ./my-agent --remote-dir ./backups/my-agent-prod
```

**Emit JSON reports or save output to a file:**

```bash
# Machine-readable JSON
cxas diff --app-dir ./my-agent --to projects/my-gcp-project/locations/us-central1/apps/abc123 --format json --no-fail | jq '.summary'

# Save verbose diff to a file
cxas diff --app-dir ./my-agent --to projects/my-gcp-project/locations/us-central1/apps/abc123 -v --output ./reports/diff.txt
```

## CI/CD Integration

Because `cxas diff` separates **no drift (`0`)**, **drift detected (`1`)**, and **errors (`2`)**, CI jobs can flag drift without confusing it with auth or config failures.

**GitHub Actions:**

```yaml
- name: Run cxas diff
  run: |
    set +e
    cxas diff --app-dir ./my-agent \
      --to "${{ vars.CXAS_STAGING_APP }}" \
      --env-file ./config/env-staging.json \
      --output diff.txt
    code=$?
    [ -f diff.txt ] && cat diff.txt
    [ "$code" -eq 2 ] && exit 2
```

**GitLab CI** (shows a yellow warning badge on drift `1`, fails red on errors `2`):

```yaml
cxas_diff_check:
  stage: test
  script:
    - cxas diff --app-dir ./my-agent --to "$CXAS_APP_ID" --env-file ./config/env-prod.json --format json -v --output gl-cxas-diff.json
  allow_failure:
    exit_codes: [1]
  artifacts:
    when: always
    paths: [gl-cxas-diff.json]
```

## Related Commands

- [`cxas pull`](pull.md) — Export an app from CX Agent Studio to a local directory.
- [`cxas push`](push.md) — Upload local changes back to CX Agent Studio (uses the same `--env-file` and `"$env_var"` resolution rules).
- [`cxas lint`](lint.md) — Run fast, deterministic structural, schema, and configuration checks before pushing.
- [`cxas branch`](branch.md) — Clone an existing app into a new one in the cloud.
