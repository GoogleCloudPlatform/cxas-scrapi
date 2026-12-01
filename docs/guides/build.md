# Profile-Based Build and Packaging

> **Experimental feature:** `cxas build`, `cxas package`,
> `cxas push --archive`, and `cxas apps lock` / `cxas apps unlock` are gated
> behind the `CXAS_EXPERIMENTAL_PROFILES` environment variable (`1`, `true`,
> or `yes`):
>
> ```bash
> export CXAS_EXPERIMENTAL_PROFILES=1
> ```

## Overview

The `cxas build` command builds deterministic, profile- and channel-specific CES apps from one shared `core/` directory and Pydantic-validated YAML manifests. A **build profile** represents a brand, subsidiary, region, business unit, or modality variant—distinct from CES `Deployment.channelProfile` (transport types like `WEB_UI` or `GOOGLE_TELEPHONY_PLATFORM`). Builds use no LLM calls, timestamps, or generated runtime code: identical inputs yield identical output trees and ZIP archives.

## One App per environment

Each environment manifest (`envs/dev.yaml`, `envs/staging.yaml`, `envs/prod.yaml`) targets its own dedicated CES App and GCP project. CES Deployments are **never** used for environment promotion; each `(profile, channel)` build produces a standalone App bundle. Environment-specific App settings live under `app:` in `envs/<env>.yaml` so they stay declarative, diffable, and Git-tracked.

## Manifest Layout

```text
manifests/
  profiles/<profile_id>/{identity.yaml, channel_policy.yaml}
  envs/{prod.yaml, staging.yaml}
  locales/content_blocks.yaml  # optional
```

### `profiles/profile_1/identity.yaml`

Domain-owned profile identity, lexicon, URLs, explicit `languages` (optional; defaults to `tts_voices` keys), and TTS voice bindings:

```yaml
profile_id: profile_1
display_name: Profile One
assistant_title: Virtual Assistant
legal_entity: Profile One Financial Inc.
tone_guidelines: Clear, concise, and helpful.
lexicon: { account: Checking Account }
urls: { support: https://support.profile1.example.com }
languages: ["en"]
tts_voices:
  en: { voice: en-US-Standard-A, speaking_rate: 1.0 }
```

### `profiles/profile_1/channel_policy.yaml`

Platform-owned channel capabilities, agent/tool pruning, API routing, and supported ISO-3166 alpha-2 countries:

```yaml
profile_id: profile_1
supported_countries: ["US", "CA"]
api_routing: { core_api: https://api.profile1.example.com }
channels:
  WEB: { supported_modalities: ["TEXT"], deeplink_widgets: true }
  VOICE_TELEPHONY:
    entry_agent: voice_entry
    disabled_agents: [web_only_agent]
    disabled_tools: [rich_card_tool]
    supported_modalities: ["AUDIO"]
```

### `envs/prod.yaml`

Environment templates (`{profile}`, `{profile_slug}`, `{env}`, `{channel}`, `{service}`), `environment.json` overrides, and optional CES `App` config overrides (`app:`):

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
overrides: { endpoint_region: us-central1 }
app:
  timeZoneSettings: { timeZone: America/New_York }
  guardrails: [profile_safety_guardrail]
  audioProcessingConfig: { inactivityTimeout: 300s }
```

- **`models:`** (optional) pins explicit model IDs across the three slots CES
  applies (`agent` for `app.json` and agent configs, `guardrail` for
  `llmPolicy` and `llmPromptSecurity.customPolicy` judges, and `data_store` for
  data-store tool rewriter and summarizer configs). When `models.agent` is
  set, `app:` cannot set or null `modelSettings.model` (non-`model` subfields
  such as `temperature` remain allowed; pins are applied last). The applied
  pins are recorded as `model_pins` in `.cxas-build-manifest.json`.
- **`locked: true|false`** (optional) declares the governed lock policy. The
  build never writes `locked` into `app.json`; it records
  `lock_policy: {"locked": ...}` in `.cxas-build-manifest.json`, and
  `cxas push --archive <zip> --governed-lock` applies it: a locked target is
  unlocked for import, the archive is uploaded verbatim, and the app is
  re-locked via `UpdateApp` (or left unlocked for `locked: false`). If the
  import fails, the previous lock is restored.

Full CES `App` proto/schema linting is `cxas lint`'s responsibility. `build_app` and `build_all` validate manifest schemas, token resolution, `rootAgent` alignment (rejecting top-level `snake_case` `root_agent` and forbidden server-managed keys), shipped `brand.*` Python references, and cross-profile identity leaks. When `app:` is present, overlays apply in order (later layers win):

1. `core/app.{json,yaml,yml}` (after token/conditional rendering)
2. `envs/<env>.yaml` `app:` (tokens and conditionals rendered before merging)
3. Profile-derived settings (`rootAgent` from channel `entry_agent`, `audioProcessingConfig.synthesizeSpeechConfigs`, `languageSettings`)
4. `envs/<env>.yaml` `models:` pins (applied after `app:` overrides, preserving sibling `modelSettings` fields)

Merge semantics for `app:`: nested mappings deep-merge recursively (so `audioProcessingConfig.inactivityTimeout` does not clobber `synthesizeSpeechConfigs`); lists replace wholesale; scalars replace; explicit `null` deletes the key at any depth; use canonical camelCase CES `App` keys (`timeZoneSettings`, `audioProcessingConfig`, `rootAgent`).

Forbidden top-level `app:` keys (camelCase and snake_case): `name`, `locked`, `etag`, `scmSettings`/`scm_settings`, `createTime`/`create_time`, `updateTime`/`update_time`, `deploymentCount`/`deployment_count`, `predefinedVariableDeclarations`/`predefined_variable_declarations`, `validationErrors`/`validation_errors`.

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

Upload a packaged archive verbatim (the sibling `.artifact.json` descriptor is
required and its SHA-256 is checked before any API call), optionally pinning a
deployment to the created version or applying the archive manifest's
`lock_policy` (`--governed-lock`):

```bash
cxas push --archive dist/profile_1_web.zip --to my-ces-app \
  [--deployment <id>] [--governed-lock]
```

Lock or unlock a CES app directly (sets `App.locked` via `UpdateApp`):

```bash
cxas apps lock my-ces-app --project-id <project> --location <location>
cxas apps unlock projects/<project>/locations/<location>/apps/<app_id>
```

**YAML parsing and serialization**: `cxas build` parses manifests and rendered
YAML files with `Yaml12SafeLoader`, which changes PyYAML 1.1 boolean rules only
(only `true`/`false` are booleans; unquoted `NO`, `no`, `yes`, `on`, and `off`
stay strings). Unmodified YAML files are copied verbatim; rewritten YAML files
are serialized with `yaml.safe_dump` (comments and block-scalar styles are not
preserved on rewritten files). `cxas package` (and `cxas build --zip` /
`package_zip=True`) copies files without `$env_var` placeholders byte-verbatim
and re-serializes `$env_var` placeholder YAML files via the existing
`utils/env_vars` PyYAML 1.1 resolvers (matching `cxas push`), so an unquoted
`NO` that stays `"NO"` in the output directory becomes `false` in the ZIP; quote
such values. Symlinks
confined inside `--app-dir` and symlinked `--env-file` paths are allowed by
`cxas package`, while escaping/broken/looping/hidden symlinks and symlinked
output paths are rejected. When ordinary `cxas push` detects a `cxas build`
output directory (`.cxas-build-output`), it prints a hint to use `cxas package`
+ `cxas push --archive <zip>` for deterministic packaged uploads.

## Python API

`build_app` builds one `(profile, channel, environment)` target and `build_all`
builds every `(profile, channel)` pair declared in `manifests/` for one
environment. Both return `BuildReport` objects:

```python
from cxas_scrapi.build.builder import build_all, build_app

report = build_app("core", "manifests", "profile_1", "WEB", "prod", "dist/profile_1/web", package_zip=True)
reports = build_all("core", "manifests", "dist", "prod")
```

Output is staged and swapped atomically so failed builds never leave half-written targets and non-build directories are never overwritten. After swapping all targets, `build_all` prunes stale `<profile>/<channel>` dirs matching a known `BuildChannel` slug with a `.cxas-build-output` marker—never touching custom dirs, user files, or symlinks—and logs any cleanup `OSError` as a warning. `package_zip=True` produces a deterministic ZIP under `agent/`.

## Placeholders and Conditional Blocks

Tokens resolve across `.json`, `.yaml`/`.yml`, `.txt`/`.md`, and extensionless OpenAPI schema files and fail fast if any `@@...@@` token remains in any shipped non-`.py` file. Quote `@@...@@` YAML scalars (e.g. `url: "@@routing.api_base@@"`).

Python (`.py`) files are **copied verbatim** without token substitution or conditional block stripping; read build-injected `brand.*` app variables at runtime instead:

```python
brand_name = context.get_variable("brand.display_name")
greeting = f"Welcome to {brand_name}"
```

The build merges typed `brand.*` entries into `variableDeclarations` (`brand.profile_id`, `brand.display_name`, `brand.channel`, `brand.environment`, plus configured `brand.assistant_title`, `brand.legal_entity`, `brand.tone_guidelines`, `brand.lexicon.<key>`, `brand.urls.<key>`) and verifies every `brand.*` variable referenced in shipped `.py` files is declared in the built app.

- **Profile**: `@@profile.{profile_id,display_name,assistant_title,legal_entity,tone_guidelines}@@`, `@@profile.lexicon.<key>@@`, `@@profile.urls.<key>@@`
- **Global identity block**: `@@profile.identity_block@@` in `global_instruction.txt` (prepended if omitted)
- **Routing & build metadata**: `@@routing.<key>@@`, `@@build.channel@@`, `@@build.environment@@`
- **Environment templates**: `@@env.<key>@@` and `@@env.<key>:<service>@@`

Conditional blocks let shared prompts and config files branch cleanly by
channel, profile, or active resource without runtime branching:

- `{@startChannel_<CHANNEL>} ... {@endChannel_<CHANNEL>}`
- `{@startProfile_<PROFILE_ID>} ... {@endProfile_<PROFILE_ID>}`
- `{@startAgentEnabled_<AGENT>} ... {@endAgentEnabled_<AGENT>}`
- `{@startToolEnabled_<TOOL>} ... {@endToolEnabled_<TOOL>}`

## Output Artifacts

Each built app directory includes:

- Pruned `agents/` and `tools/` (and cleaned `childAgents` / `tools` references, plus warnings for stale `{@AGENT: ...}` or `{@TOOL: ...}` mentions in surviving `.txt` files)
- Updated `app.{json,yaml,yml}` (`synthesizeSpeechConfigs`, `languageSettings`, and `rootAgent` synced to any configured `entry_agent`—which must match a surviving agent under `agents/`)
- Merged `environment.json`
- Generated `deployments/<channel-slug>.yaml` **build metadata** (`profileId`, `channelProfile`, countries, languages, modalities, `entryAgent`; local metadata excluded from ZIPs, **not** a live CES Deployment)
- `.cxas-build-manifest.json` (source, tokens, brand variables, per-file provenance)
- Optional `<profile_id>_<channel-slug>.zip` and sibling `<profile_id>_<channel-slug>.artifact.json` descriptor when `--zip` / `package_zip=True` is passed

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

## Follow-ups

- `$env_var` resolution inside `cxas package` currently uses the same YAML 1.1 parser as `cxas push`; YAML 1.2 for env resolution is tracked as a follow-up.

## Syncing Deployments (`--sync-deployments`)

> Experimental: `--sync-deployments` and `cxas init --template` / `--no-input`
> are only registered when `CXAS_EXPERIMENTAL_PROFILES` is set.

CES `ExportApp` and `ImportApp` ZIP archives intentionally omit `Deployment`
resources (`deployments/` is never packed into `ImportApp` ZIPs). Pass
`--sync-deployments` on `cxas pull` or `cxas push` to synchronize live CES
deployments via the Deployments API alongside the app bundle:

```bash
cxas pull my-ces-app --target-dir ./pulled --sync-deployments
cxas push --app-dir ./pulled/my-ces-app --to my-ces-app --sync-deployments
```

- On `cxas pull --sync-deployments`, live deployments are written to
  `deployments/<deployment_id>.yaml` with volatile fields (`name`, `createTime`,
  `updateTime`, `etag`) stripped, without removing existing `cxas build`
  channel-metadata YAMLs.
- On `cxas push --sync-deployments`, local `deployments/*.yaml` files are synced
  via `create_deployment` / `update_deployment` while `cxas build`
  channel-metadata YAMLs (containing `profileId` without `deploymentId`,
  `appVersion`, or `experimentConfig`) are automatically skipped.

## Starter Onboarding (`cxas init --template multibrand`)

Scaffold a ready-to-build, lint-clean two-brand (`brand_alpha`, `brand_beta`)
starter workspace containing `core/`, `manifests/`, and `README.md`:

```bash
cxas init --template multibrand --target-dir ./my-multibrand-app
cxas build --core-dir ./my-multibrand-app/core \
  --manifests-dir ./my-multibrand-app/manifests --env dev \
  --out ./my-multibrand-app/dist --all
cxas lint --app-dir ./my-multibrand-app/dist/brand_alpha/digital_app
```

Pass `--force` to overwrite existing files or `--no-input` in CI environments to
fail cleanly rather than prompting interactively.
