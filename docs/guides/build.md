# Profile-Based Build and Packaging

> **Experimental feature:** `cxas build`, `cxas package`, and
> `cxas push --archive` are gated behind the `CXAS_EXPERIMENTAL_PROFILES`
> environment variable (`1`, `true`, or `yes`):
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
templates:
  gcp_project: example-prod-{profile_slug}-{env}
  api: https://api.example.com/{env}/{service}
overrides: { endpoint_region: us-central1 }
app:
  timeZoneSettings: { timeZone: America/New_York }
  guardrails: [profile_safety_guardrail]
  audioProcessingConfig: { inactivityTimeout: 300s }
```

Full CES `App` proto/schema linting is `cxas lint`'s responsibility. `build_app` and `build_all` validate manifest schemas, token resolution, `rootAgent` alignment (rejecting top-level `snake_case` `root_agent` and forbidden server-managed keys), shipped `brand.*` Python references, and cross-profile identity leaks. When `app:` is present, overlays apply in order (later layers win):

1. `core/app.{json,yaml,yml}` (after token/conditional rendering)
2. `envs/<env>.yaml` `app:` (tokens and conditionals rendered before merging)
3. Profile-derived settings (`rootAgent` from channel `entry_agent`, `audioProcessingConfig.synthesizeSpeechConfigs`, `languageSettings`)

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
required and its SHA-256 is checked before any API call), optionally creating a
version and/or pinning a deployment to the created version (`--create-version`),
an explicit `--app-version`, or the `app_version` recorded in `.artifact.json`:

```bash
cxas push --archive dist/profile_1_web.zip --to my-ces-app [--create-version --deployment <id>]
cxas push --archive dist/profile_1_web.zip --to my-ces-app --deployment <id> --app-version <app>/versions/<version_id>
```

**YAML parsing and serialization**: `cxas build` validates every YAML file under
the archive roots (`agents/`, `tools/`, `toolsets/`, `guardrails/`) and
`app.{yaml,yml}`, as well as manifests, with unique-key `Yaml12SafeLoader`
(rejecting duplicate keys, multi-document streams, and custom tags; only
`true`/`false` are booleans, so unquoted `NO`, `no`, `yes`, `on`, and `off` stay
strings). Unmodified YAML files are copied verbatim; rewritten YAML files are
serialized with `yaml.safe_dump` (comments and block-scalar styles are not
preserved on rewritten files). `cxas package` (and `cxas build --zip` /
`package_zip=True`) copies files without `$env_var` placeholders byte-verbatim
and re-serializes `$env_var` placeholder YAML files via the existing
`utils/env_vars` PyYAML 1.1 resolvers (matching `cxas push`), so an unquoted
`NO` that stays `"NO"` in the output directory becomes `false` in the ZIP; quote
such values. Symlinks confined inside `--app-dir` and symlinked `--env-file`
paths are allowed by `cxas package`, while escaping/broken/looping/hidden
symlinks and symlinked output paths are rejected. Unlike legacy `cxas push`
(which copies archived root directories verbatim and omits `app.yml`,
`pythonEnvFiles/`, `.cxas-build-manifest.json`, and root-staged manifest
references), archives packaged for `cxas push --archive` via `cxas package` /
`cxas build --zip` (`package_app_archive`) exclude hidden
dotfiles/dot-directories (other than `.github/workflows` and
`.cxas-build-manifest.json`), `__pycache__`, and `.pyc`/`.pyo` files, reject
manifest references targeting hidden dot paths, and include `app.yml` (alongside
`app.yaml`), `pythonEnvFiles/`, `.cxas-build-manifest.json`, and
manifest-referenced files (such as OpenAPI schema files) staged at their
relative path under `agent/`. When `CXAS_EXPERIMENTAL_PROFILES` is enabled and
ordinary `cxas push` detects a `cxas build` output directory
(`.cxas-build-output`), it prints a hint to use `cxas package` +
`cxas push --archive <zip>` for deterministic packaged uploads.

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

Tokens and build-time conditional blocks resolve across `.json`, `.yaml`/`.yml`, `.txt`/`.md`, and extensionless OpenAPI schema files under archive roots (or referenced by manifests). Note that `.md` files inside archive roots (for example `agents/<id>/README.md` or `tools/<id>/README.md`) are rendered too, so avoid unescaped example `{@start...}` tags or `@@...@@` tokens inside archive-root `.md` files. Leftover `@@...@@` tokens or non-`Modality` conditional markers in any other shipped non-`.py` file fail closed. Quote `@@...@@` YAML scalars (e.g. `url: "@@routing.api_base@@"`). Tokens inside removed conditional branches are not evaluated.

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

`AgentEnabled` and `ToolEnabled` check whether the referenced resource was disabled for the channel: unknown resource names evaluate as enabled, whereas `disabled_agents` and `disabled_tools` fail closed on unmatched entries. Neither may appear inside resource identity fields (`displayName`/`name`) or `app.{json,yaml,yml}`'s `name` (use `Channel` or `Profile` conditionals there). `@@...@@` tokens are validated only inside kept branches, so an unknown token inside a removed branch only fails on channels or profiles that keep that branch.

## Output Artifacts

Each built app directory includes:

- Pruned `agents/` and `tools/` when `disabled_agents` / `disabled_tools` are configured on a channel:
  - Every `disabled_agents` / `disabled_tools` entry must match a resource under `agents/` or `tools/` (unmatched entries fail the build); `BuildManifest.pruned` records the actually removed resource IDs.
  - Channels with no disabled list for a collection skip pruning for that collection; `rootAgent` (accepting bare ID/displayName, `agents/<id>`, or same-app `<app.name>/agents/<id>` consistently across pruned and unpruned channels) is always validated against staged agents when present (and required when staged agents exist).
  - Agent configs have pruned references cleaned across `childAgents`, `transferRules`, and `tools` (`disabled_tools` targets `tools/` resources, not `toolsets[].toolIds` OpenAPI operation IDs), and `environment.json` drops pruned `agents` / `tools` entries.
  - Stale `{@AGENT: ...}` / `{@TOOL: ...}` mentions in surviving `.txt`/`.md` files and rendered JSON/YAML string values emit `BuildReport.warnings`.
  - Any remaining structural reference to a pruned agent or tool in rendered JSON/YAML files (for example `evaluations/`, `examples/`, or `agentTool.rootAgent`) fails the build closed, including qualified `projects/.../apps/<x>/{agents,tools}/<disabled>` references when `app.{json,yaml,yml}` omits `name` (because same-app vs cross-app cannot be distinguished without `app.name`).
- Updated `app.{json,yaml,yml}` (`synthesizeSpeechConfigs`, `languageSettings`, and `rootAgent` synced to any configured `entry_agent`, which must match a staged agent under `agents/`—a surviving one when agent pruning is active)
- Merged `environment.json`
- Generated `deployments/<channel-slug>.yaml` **build metadata** (`profileId`, `channelProfile`, countries, languages, modalities, `entryAgent`; local metadata excluded from ZIPs, **not** a live CES Deployment)
- `.cxas-build-manifest.json` (source, tokens, brand variables, pruned resource IDs, per-file provenance)
- Optional `<profile_id>_<channel-slug>.zip` and sibling `<profile_id>_<channel-slug>.artifact.json` descriptor when `--zip` / `package_zip=True` is passed

## Shared Python Bundler

Passing `--bundle-python-lib` to `cxas build` (or `bundle_python_lib=True` to
`build_app` / `build_all`) bundles shared modules from `python_lib/` into
staged manifest-referenced callback, guardrail, and `pythonFunction` tool `.py`
entrypoints that import `python_lib` (leaving `python_lib/` omitted from
packaged ZIPs and source files untouched).

For each entrypoint that imports `python_lib`, the bundler computes the
transitive AST closure (supporting explicit packages, implicit namespace
packages, and relative imports), preserves leading BOM/shebang/coding-cookie,
docstring, and `from __future__` headers plus CRLF line endings, and prepends a
deterministic `sys.modules` bootstrap in topological order. Missing
`python_lib.*` modules, escaping relative imports, import cycles, symlinks,
invalid syntax, and outputs exceeding `64 KiB` per entrypoint (plus a `32 MiB`
total uncompressed ZIP archive budget when `--bundle-python-lib` is combined
with `--zip`) fail the build closed.
Unreferenced entrypoints stay byte-identical, and bundling is a no-op when
`--bundle-python-lib` is omitted or `python_lib/` is absent.

## Follow-ups

- `$env_var` resolution inside `cxas package` currently uses the same YAML 1.1 parser as `cxas push`; YAML 1.2 for env resolution is tracked as a follow-up.
