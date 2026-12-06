# Profile-Based Build

## Overview

`cxas_scrapi.build` builds deterministic, profile- and channel-specific CES apps from one shared `core/` directory and Pydantic-validated YAML manifests. A **build profile** represents a brand, subsidiary, region, business unit, or modality variant—distinct from CES `Deployment.channelProfile` (transport types like `WEB_UI` or `GOOGLE_TELEPHONY_PLATFORM`). Builds use no LLM calls, timestamps, or generated runtime code: identical inputs yield identical output trees and ZIP archives.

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

Domain-owned profile identity, grouped `profile_variables` (persona, lexicon, URLs), and `settings` (explicit `languages` — optional, defaults to `tts_voices` keys — and TTS voice bindings):

```yaml
profile_id: profile_1
display_name: Profile One
profile_variables:
  assistant_title: Virtual Assistant
  legal_entity: Profile One Financial Inc.
  tone_guidelines: Clear, concise, and helpful.
  lexicon: { account: Checking Account }
  urls: { support: https://support.profile1.example.com }
settings:
  languages: ["en"]
  tts_voices:
    en: { voice: en-US-Standard-A, speaking_rate: 1.0 }
```

### `profiles/profile_1/channel_policy.yaml`

Platform-owned channel capabilities, entry agent, API routing, and ISO-3166 alpha-2 countries (`disabled_agents`/`disabled_tools` are accepted in the schema and fail closed until pruning is enabled):

```yaml
profile_id: profile_1
supported_countries: ["US", "CA"]
api_routing: { core_api: https://api.profile1.example.com }
channels:
  WEB: { supported_modalities: ["TEXT"], deeplink_widgets: true }
  VOICE_TELEPHONY: { entry_agent: voice_entry, supported_modalities: ["AUDIO"] }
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

Full CES `App` proto/schema linting is `cxas lint`'s responsibility. `build_app` and `build_all` validate manifest schemas, token resolution, `rootAgent` alignment (rejecting top-level `snake_case` `root_agent` and forbidden server-managed keys), shipped `profile_*` Python references, and cross-profile identity leaks. When `app:` is present, overlays apply in order (later layers win):

1. `core/app.{json,yaml,yml}` (after token rendering)
2. `envs/<env>.yaml` `app:` (tokens rendered before merging)
3. Profile-derived settings (`rootAgent` from `entry_agent`, `audioProcessingConfig.synthesizeSpeechConfigs`, `languageSettings`)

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

**YAML parsing and serialization**: every YAML file under the archive roots (`agents/`, `tools/`, `toolsets/`, `guardrails/`) and `app.{yaml,yml}`, as well as manifests, is validated with unique-key `Yaml12SafeLoader` (rejecting duplicate keys, multi-document streams, and custom tags; only `true`/`false` are booleans, so unquoted `NO`/`no`/`yes`/`on`/`off` stay strings). Unmodified YAML files stay byte-verbatim; rewritten YAML files use `yaml.safe_dump` (dropping comments/block-scalar styles). With `package_zip=True`, YAML files containing `$env_var` are re-serialized under PyYAML 1.1 rules (matching `cxas push`), so unquoted `NO` becomes `false` in the ZIP; quote such values.

## Placeholders

Tokens resolve across `.json`, `.yaml`/`.yml`, `.txt`/`.md` (under the archive roots, where `.txt` and `.md` files are rendered and modality-checked), and extensionless OpenAPI schema files, and fail fast if any `@@...@@` token remains in any shipped non-`.py` file. Quote `@@...@@` YAML scalars (e.g. `url: "@@routing.api_base@@"`).

Python (`.py`) files are **copied verbatim** without token substitution; read build-injected `profile_*` app variables at runtime instead:

```python
brand_name = context.get_variable("profile_display_name")
greeting = f"Welcome to {brand_name}"
```

The build merges typed `profile_*` entries into `variableDeclarations` (`profile_id`, `profile_display_name`, `profile_channel`, `profile_environment`, plus configured `profile_assistant_title`, `profile_legal_entity`, `profile_tone_guidelines`, `profile_lexicon_<key>`, `profile_urls_<key>`) and verifies every `profile_*` variable referenced in shipped `.py` files is declared in the built app.

- **Profile**: `@@profile.{profile_id,display_name,assistant_title,legal_entity,tone_guidelines}@@`, `@@profile.lexicon.<key>@@`, `@@profile.urls.<key>@@`
- **Global identity block**: `@@profile.identity_block@@` in `global_instruction.txt` (prepended if omitted)
- **Routing & build metadata**: `@@routing.<key>@@`, `@@build.channel@@`, `@@build.environment@@`
- **Environment templates**: `@@env.<key>@@` and `@@env.<key>:<service>@@`

## Output Artifacts

Each built app directory includes:

- `agents/` and `tools/` copied from `core/` with tokens rendered
- Updated `app.{json,yaml,yml}` (`synthesizeSpeechConfigs`, `languageSettings`, and `rootAgent` synced to `entry_agent`)
- Merged `environment.json`
- Generated `deployments/<channel-slug>.yaml` **build metadata** (`profileId`, `channelProfile`, countries, languages, modalities, `entryAgent`; local metadata excluded from ZIPs, **not** a live CES Deployment)
- `.cxas-build-manifest.json` (source, tokens, brand variables, per-file provenance)
- Optional `<profile_id>_<channel-slug>.zip` and sibling `<profile_id>_<channel-slug>.artifact.json` descriptor when `package_zip=True`
