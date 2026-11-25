# Profile-Based Build and Packaging

> **Experimental feature:** `cxas build`, `cxas package`, `cxas lock`,
> `cxas drift`, and the `cxas push` drift-gate flags (`--check-drift`,
> `--live-dir`, `--drift-version-id`, `--lockfile`, `--conflicts-dir`,
> `--force-ours`) are gated behind the `CXAS_EXPERIMENTAL_PROFILES` environment
> variable (`1`, `true`, or `yes`):
>
> ```bash
> export CXAS_EXPERIMENTAL_PROFILES=1
> ```

## Overview

The `cxas build` command builds deterministic, profile- and channel-specific CES
apps from one shared `core/` app directory and a set of Pydantic-validated YAML
manifests. A **build profile** (or **app profile**) can represent a brand,
subsidiary, region, business unit, or modality variant—distinct from the CES
`Deployment.channelProfile` field, which describes the transport channel type
(such as `WEB_UI` or `GOOGLE_TELEPHONY_PLATFORM`). No LLM calls, timestamps, or
generated runtime code are involved: running `cxas build` twice on the same
inputs produces identical output trees and ZIP archives.

## One App per environment

Each environment manifest (`envs/dev.yaml`, `envs/staging.yaml`, `envs/prod.yaml`)
targets its own dedicated CES App and GCP project. CES Deployments are **never**
used for environment promotion: instead, each `(profile, channel)` build produces
a standalone App bundle deployed into that environment's dedicated CES App.
Environment-specific App settings live in the `app:` block of `envs/<env>.yaml`
so every environment's App configuration stays declarative, diffable, and
schema-validated in Git.

## Manifest Layout

```text
manifests/
  profiles/
    profile_1/
      identity.yaml
      channel_policy.yaml
    profile_2/
      identity.yaml
      channel_policy.yaml
  envs/
    prod.yaml
    staging.yaml
  locales/
    content_blocks.yaml  # optional
```

### `profiles/profile_1/identity.yaml`

Domain-owned profile identity, lexicon, URLs, explicit `languages` (optional;
defaults to `tts_voices` keys when omitted), and TTS voice bindings:

```yaml
profile_id: profile_1
display_name: Profile One
assistant_title: Virtual Assistant
legal_entity: Profile One Financial Inc.
tone_guidelines: Clear, concise, and helpful.
lexicon:
  account: Checking Account
urls:
  support: https://support.profile1.example.com
languages: ["en"]
tts_voices:
  en:
    voice: en-US-Standard-A
    speaking_rate: 1.0
forbidden_tokens:
  - LegacyProfile
```

### `profiles/profile_1/channel_policy.yaml`

Platform-owned channel capabilities, agent/tool pruning, API routing, and
supported ISO-3166 alpha-2 countries:

```yaml
profile_id: profile_1
supported_countries: ["US", "CA"]
api_routing:
  core_api: https://api.profile1.example.com
channels:
  WEB:
    supported_modalities: ["TEXT"]
    deeplink_widgets: true
  VOICE_TELEPHONY:
    entry_agent: voice_entry
    disabled_agents: [web_only_agent]
    disabled_tools: [rich_card_tool]
    supported_modalities: ["AUDIO"]
```

### `envs/prod.yaml`

Environment templates, `environment.json` overrides, and optional CES `App`
config overrides (`app:`). Template values may use `{profile}`,
`{profile_slug}`, `{env}`, `{channel}`, and `{service}`:

```yaml
environment: prod
locked: true
models:
  agent: gemini-3.5-flash
  guardrail: gemini-3.5-flash-lite
  data_store: gemini-3.5-flash-lite
templates:
  gcp_project: example-prod-{profile_slug}-{env}
  api: https://api.example.com/{env}/{service}
overrides:
  endpoint_region: us-central1
app:
  timeZoneSettings:
    timeZone: America/New_York
  guardrails:
    - profile_safety_guardrail
  audioProcessingConfig:
    inactivityTimeout: 300s
```

- **`models:`** (optional) pins explicit GA model IDs across the three slots
  CES applies (`agent` for `app.json` and agent configs, `guardrail` for LLM
  policy and prompt-security judges, and `data_store` for enabled data-store
  rewriter/summarizer configs). When `models.agent` is set, `app:` cannot set
  or null `modelSettings.model` (non-`model` subfields such as `temperature`
  remain allowed, and `models:` pins are applied last).
- **`locked: true`** (optional) declares governed lock policy in built
  `app.json`. When pushing a locked bundle (or pushing to an already-locked
  CES app), `cxas push` unlocks the target if needed, imports with
  `locked=false`, creates an optional version, and applies `locked=true` via
  `UpdateApp` (restoring the lock if import fails).

`cxas build` always validates the final `app.{json,yaml,yml}` config against the
CES `App` proto schema (`V001`), attributing errors to `core/app.*` or
`envs/<env>.yaml`. Canonical camelCase CES `App` field names are required (for
example `displayName`, `rootAgent`, `languageSettings`; `snake_case` keys such
as `root_agent` are rejected). When `app:` is present, overlays apply in
deterministic order (later layers win):

1. `core/app.{json,yaml,yml}` (after token/conditional rendering)
2. `envs/<env>.yaml` `app:` (tokens and conditionals inside `app:` are rendered
   before merging)
3. Profile-derived settings (`rootAgent` from channel `entry_agent`,
   `audioProcessingConfig.synthesizeSpeechConfigs`, and `languageSettings`)
4. `envs/<env>.yaml` `models:` pins (applied after `app:` overrides, preserving
   sibling `modelSettings` fields)
5. `envs/<env>.yaml` `locked:` policy (applied before final `V001` validation)

Merge semantics for `app:`:

- Nested mappings deep-merge recursively (for example, `app:` can set
  `audioProcessingConfig.inactivityTimeout` without clobbering profile-derived
  `synthesizeSpeechConfigs`).
- Lists replace wholesale (never concatenated).
- Scalars replace.
- Explicit `null` deletes the key at any depth.
- CES `App` config keys must use camelCase (for example `timeZoneSettings`,
  `audioProcessingConfig`, `rootAgent`), matching `cxas lint` rule `A006`.

Server-managed, read-only, and lock-controlled `App` fields are forbidden at the
top level of `app:` (in both camelCase and snake_case): `name`, `locked`,
`scmSettings` / `scm_settings`, `createTime` / `create_time`, `updateTime` /
`update_time`, `etag`, `deploymentCount` / `deployment_count`,
`predefinedVariableDeclarations` / `predefined_variable_declarations`, and
`validationErrors` / `validation_errors`.

### `locales/content_blocks.yaml` (Optional)

Verbatim regulated copy keyed `profile_id -> country -> language -> key`:

```yaml
blocks:
  profile_1:
    US:
      en:
        greeting: "Hello from Profile One!"
```

## Commands

Build every `(profile, channel)` pair declared in `manifests/`:

```bash
cxas build --core-dir core/ --manifests-dir manifests/ --env prod --out dist/ --all
```

Build a single `(profile, channel)` target and package it to a deterministic ZIP:

```bash
cxas build \
  --core-dir core/ \
  --manifests-dir manifests/ \
  --profile profile_1 \
  --channel WEB \
  --env prod \
  --out dist/profile_1/web \
  --zip
```

Package any CES app directory into a deterministic ZIP archive (ZIPs emitted by
`cxas build --zip` and `cxas package` place app contents under a top-level
`agent/` wrapper directory, matching `cxas push` and CES import archives):

```bash
cxas package --app-dir dist/profile_1/web --zip dist/profile_1_web.zip
```

Inject a custom `environment.json` while packaging:

```bash
cxas package \
  --app-dir dist/profile_1/web \
  --env-file envs/prod_environment.json \
  --zip dist/profile_1_web.zip
```

**YAML parsing semantics**: `cxas build`, `cxas package`, and `cxas push` of a
`cxas build` output directory (detected by its `.cxas-build-output` marker
file) parse YAML with YAML 1.2 boolean rules (only `true`/`false` are booleans;
unquoted values such as `NO`, `no`, `yes`, `on`, and `off` stay strings).
`cxas push` of any other directory and `cxas lint` keep standard YAML 1.1
parsing for backward compatibility. Copying a build output without its
dotfiles drops the marker, so `cxas push` falls back to YAML 1.1.

Lint a built profile/channel app with polymorphic rules `P001`–`P005` (requires `CXAS_EXPERIMENTAL_PROFILES=1` for `P001`–`P005` and the `--manifests-dir`, `--profile`, and `--channel` flags):

```bash
CXAS_EXPERIMENTAL_PROFILES=1 cxas lint \
  --app-dir dist/profile_1/web \
  --manifests-dir manifests/
```

Pass `--profile` and `--channel` to override the metadata in `deployments/*.yaml`.

## Placeholders and Conditional Blocks

`cxas build` resolves tokens across `.json`, `.yaml`/`.yml`, `.txt`, and `.py`
files and fails fast if any unresolved `@@...@@` token remains. In YAML files,
quote `@@...@@` scalars (for example, `url: "@@routing.api_base@@"`) because
`@` is a reserved YAML indicator.

- **Profile**: `@@profile.profile_id@@`, `@@profile.display_name@@`,
  `@@profile.assistant_title@@`, `@@profile.legal_entity@@`,
  `@@profile.tone_guidelines@@`, `@@profile.lexicon.<key>@@`,
  `@@profile.urls.<key>@@`
- **Global identity block**: `@@profile.identity_block@@` in
  `global_instruction.txt` (prepended automatically if omitted)
- **Routing & build metadata**: `@@routing.<key>@@`, `@@build.channel@@`,
  `@@build.environment@@`
- **Environment templates**: `@@env.<key>@@` and `@@env.<key>:<service>@@`

Conditional blocks let shared prompts and Python files branch cleanly by
channel, profile, or active resource without runtime branching:

- `{@startChannel_<CHANNEL>} ... {@endChannel_<CHANNEL>}`
- `{@startProfile_<PROFILE_ID>} ... {@endProfile_<PROFILE_ID>}`
- `{@startAgentEnabled_<AGENT>} ... {@endAgentEnabled_<AGENT>}`
- `{@startToolEnabled_<TOOL>} ... {@endToolEnabled_<TOOL>}`

## Output Artifacts

Each built app directory includes:

- Pruned `agents/` and `tools/` (and cleaned `childAgents` / `tools`
  references, plus warnings for stale `{@AGENT: ...}` or `{@TOOL: ...}`
  mentions in surviving `.txt` files)
- Updated `app.json` (or `app.yaml` / `app.yml`)
  (`audioProcessingConfig.synthesizeSpeechConfigs`, `languageSettings`, and
  `rootAgent` synced to any configured `entry_agent`—which must match a
  surviving agent under `agents/`)
- Merged `environment.json`
- Generated `deployments/<channel-slug>.yaml` **build metadata** recording the
  `profileId`, CES `channelProfile`, countries, languages, modalities, and
  `entryAgent` (this is local build metadata—excluded from packaged ZIPs—and
  **not** a live CES Deployment resource)
- Optional `<profile_id>_<channel-slug>.zip` when `--zip` is passed

## Shared Python Bundler

`cxas build` automatically bundles shared Python modules from a `python_lib/`
directory into callback entrypoints (`agents/*/*_callbacks*/**/python_code.py`)
and Python tool entrypoints (`tools/*/python_function/python_code.py`).

Bundling uses AST-based topological tree-shaking inside a single self-contained
top-level `class _CXAS_SHARED_BUNDLE:` block (with full 64-character lowercase
SHA-256 `DIGEST` and per-module transitive digests, `MODULES` and `NAMESPACES`
tuples, a lazy PEP 451 `sys.meta_path` `MetaPathFinder`/`InspectLoader` with
`__file__` / `linecache` traceback support that preserves standard Python import
timing, and automatic cleanup of internal class helpers). For each entrypoint,
the bundler computes the transitive dependency closure from `python_lib/`,
validates compile-time Python syntax, enforces a `64 KiB` per-file bundle
budget (`32 MiB` total archive budget on `cxas build --zip`), preserves leading
BOM/shebang/coding-cookie/docstring/`from __future__` headers and CRLF line
endings, and emits a deterministic AST block.

Re-running bundling on an already-bundled entrypoint replaces any valid prior
`class _CXAS_SHARED_BUNDLE:` block idempotently while rejecting tampered or
malformed blocks with `BundleDigestMismatchError` (also enforced by
`inspect_shared_bundle` and lint rule `C025`).

In parallel, `pythonEnvFiles/pythonEnvFiles.yaml` and
`pythonEnvFiles/content/python_lib/*.py` are synthesized from `python_lib/`
while preserving any existing non-`python_lib/` entries declared in
`pythonEnvFiles.yaml`. Passing `--native-python-env` on `cxas build` bypasses
inline AST bundle injection and leaves `python_code.py` entrypoints untouched
for native `PythonEnvFile` imports. The matching `C025`
(`shared-python-bundle-integrity`) lint rule is also gated behind
`CXAS_EXPERIMENTAL_PROFILES=1`.

## Lockfiles and 3-Way Drift Detection

All lockfile and drift commands (`cxas lock`, `cxas drift`,
`cxas build --write-locks`, and the `cxas push` drift-gate flags) require
`CXAS_EXPERIMENTAL_PROFILES=1`.

To detect out-of-band Console edits before overwriting a live CES app, generate
canonical SHA-256 lockfiles (`<app>.lock.json`) next to built bundles and run
3-way (`base` vs. `ours` vs. `live`) drift checks:

- **Per-member bundle hashes (`bundle_sha256`)**: Every `BuildReport` emitted
  by `cxas build` (and every `<app>.lock.json`) includes a deterministic
  `bundle_sha256` computed over sorted `"<resource_id>:<sha256>\n"` lines across
  normalized bundle resources, so any change to `core/` or `envs/<env>.yaml`
  `app:` settings produces a verifiable hash change.
- **Emit lockfiles during build**: Pass `--write-locks` to `cxas build` to
  write `<out_dir>.lock.json` as a sibling of each built app directory (never
  inside the app bundle itself).
- **Generate a standalone lockfile**:

  ```bash
  cxas lock --bundle dist/profile_1/web
  ```

- **Run a 3-way drift check** (offline with `--live` or directly against a
  remote CES app with `--to` and optional `--version-id`):

  ```bash
  # Offline against a pre-exported directory
  cxas drift \
    --app profile_1-web \
    --dist dist/profile_1/web \
    --live live_export/ \
    --lockfile dist/profile_1/web.lock.json \
    --conflicts-dir conflicts/profile_1-web

  # Remote export against a live CES app or pinned version UUID / resource name
  cxas drift \
    --app profile_1-web \
    --dist dist/profile_1/web \
    --to my-ces-app \
    --project-id my-gcp-project \
    --location us \
    --version-id 3947e789-0000-4000-8000-000000000001 \
    --lockfile dist/profile_1/web.lock.json
  ```

  `--version-id` accepts a bare version UUID, display name, or full version
  resource name (`projects/<num_or_id>/locations/.../apps/.../versions/<uuid>`);
  full resource paths normalize to their trailing version ID so project-number
  vs. project-ID differences do not break lookup.

  Normalization handles CES round-trip export rewrites so an unchanged round
  trip reports `CLEAN` across both camelCase JSON and snake_case YAML:

  - Volatile envelope fields (`uuid`, `uid`, `etag`, `createTime`/`create_time`,
    `updateTime`/`update_time`) and control-plane keys (`displayName`/
    `display_name`, `locked`, resource `name`).
  - Proto3 defaults (`false`, `null`, `[]`, `{}`, including empty
    `dataStoreSettings`/`data_store_settings` and omitted `tools: []` /
    `required: []`) and unmodified server defaults (`loggingSettings`/
    `logging_settings` 1-year retention window).
  - Order-insensitive reference lists (`tools`, `childAgents`/`child_agents`,
    `guardrails`, `toolsets`, `variableDeclarations`/`variable_declarations`).
  - OpenAPI `open_api_schema.{yaml,yml}` `$env_var` URL extraction from
    `environment.json` (`openApiTool`/`open_api_tool`).
  - Server-expanded `pythonFunction.description` / `python_function.description`
    docstrings derived from the tool's `python_code.py` (while genuine
    divergent description edits or code edits still report `DRIFT`).

  Non-clean resources are classified as `DRIFT`, `ORPHAN`, or `CONFLICT`
  (writing 3-way `.diff` conflict markers into `--conflicts-dir`) and can be
  explicitly resolved via `--accept-live` or `--force-ours`.

- **Gate `cxas push` on drift**:

  ```bash
  cxas push \
    --app-dir dist/profile_1/web \
    --to my-ces-app \
    --check-drift \
    --drift-version-id 3947e789-0000-4000-8000-000000000001 \
    --lockfile dist/profile_1/web.lock.json
  ```

  Without `--live-dir`, `cxas push --check-drift` exports the live target app
  (or the specific version named by `--drift-version-id`) to a temporary
  directory and aborts before `import_app` if any unresolved `DRIFT`, `ORPHAN`,
  or `CONFLICT` resource is detected. Pass `--live-dir` for offline checks or
  `--force-ours <resource_id>` to intentionally override a specific resource.
