# Profile-Based Build and Packaging

> **Experimental feature:** `cxas build`, `cxas package`, and
> `cxas push --archive` (including `--deployment`, `--app-version`, and
> `--governed-lock`) are gated behind the `CXAS_EXPERIMENTAL_PROFILES`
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

Full CES `App` proto/schema linting is `cxas lint`'s responsibility. `build_app` and `build_all` validate manifest schemas, token resolution, `rootAgent` alignment (rejecting top-level `snake_case` `root_agent` and forbidden server-managed keys), shipped `profile_*` Python references, and cross-profile identity leaks. When `app:` is present, overlays apply in order (later layers win):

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
required and its SHA-256 is checked before any API call), optionally creating a
version, pinning a deployment to the created version (`--create-version`), an
explicit `--app-version`, or the `app_version` recorded in `.artifact.json`, or
applying the archive manifest's `lock_policy` (`--governed-lock`):

```bash
cxas push --archive dist/profile_1_web.zip --to my-ces-app [--create-version --deployment <id>] [--governed-lock]
cxas push --archive dist/profile_1_web.zip --to my-ces-app --deployment <id> --app-version <app>/versions/<version_id>
```

Lock or unlock a CES app directly (sets `App.locked` via `UpdateApp`; available
without `CXAS_EXPERIMENTAL_PROFILES`):

```bash
cxas apps lock my-ces-app --project-id <project> --location <location>
cxas apps unlock projects/<project>/locations/<location>/apps/<app_id>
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

## Placeholders and Conditional Blocks

Tokens and build-time conditional blocks resolve across `.json`, `.yaml`/`.yml`, `.txt`/`.md`, and extensionless OpenAPI schema files under archive roots (or referenced by manifests). Note that `.md` files inside archive roots (for example `agents/<id>/README.md` or `tools/<id>/README.md`) are rendered too, so avoid unescaped example `{@start...}` tags or `@@...@@` tokens inside archive-root `.md` files. Leftover `@@...@@` tokens or non-`Modality` conditional markers in any other shipped non-`.py` file fail closed. Quote `@@...@@` YAML scalars (e.g. `url: "@@routing.api_base@@"`). Tokens inside removed conditional branches are not evaluated.

Python (`.py`) files are **copied verbatim** without token substitution or conditional block stripping; read build-injected `profile_*` app variables at runtime instead:

```python
brand_name = context.get_variable("profile_display_name")
greeting = f"Welcome to {brand_name}"
```

The build merges typed `profile_*` entries into `variableDeclarations` (`profile_id`, `profile_display_name`, `profile_channel`, `profile_environment`, plus configured `profile_assistant_title`, `profile_legal_entity`, `profile_tone_guidelines`, `profile_lexicon_<key>`, `profile_urls_<key>`) and verifies every `profile_*` variable referenced in shipped `.py` files is declared in the built app.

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
  - Every `disabled_agents` / `disabled_tools` entry must match a resource under `agents/` or `tools/` (unmatched entries fail the build).
  - Channels with no disabled list for a collection skip pruning for that collection; `rootAgent` (accepting bare ID/displayName, `agents/<id>`, or same-app `<app.name>/agents/<id>` consistently across pruned and unpruned channels) is always validated against staged agents when present (and required when staged agents exist).
  - Agent configs have pruned references cleaned across `childAgents`, `transferRules`, and `tools` (`disabled_tools` targets `tools/` resources, not `toolsets[].toolIds` OpenAPI operation IDs), and `environment.json` drops pruned `agents` / `tools` entries.
  - Stale `{@AGENT: ...}` / `{@TOOL: ...}` mentions in surviving `.txt`/`.md` files and rendered JSON/YAML string values emit `BuildReport.warnings`.
  - Any remaining structural reference to a pruned agent or tool in rendered JSON/YAML files (for example `evaluations/`, `examples/`, or `agentTool.rootAgent`) fails the build closed, including qualified `projects/.../apps/<x>/{agents,tools}/<disabled>` references when `app.{json,yaml,yml}` omits `name` (because same-app vs cross-app cannot be distinguished without `app.name`).
- Updated `app.{json,yaml,yml}` (`synthesizeSpeechConfigs`, `languageSettings`, and `rootAgent` synced to any configured `entry_agent`, which must match a staged agent under `agents/`—a surviving one when agent pruning is active)
- Merged `environment.json`
- Generated `deployments/<channel-slug>.yaml` **build metadata** (`profileId`, `channelProfile`, countries, languages, modalities, `entryAgent`; local metadata excluded from ZIPs, **not** a live CES Deployment)
- `.cxas-build-manifest.json` (schema version, target member identity, and `python_lib` bundle summary when present)
- Optional `<profile_id>_<channel-slug>.zip` and sibling `<profile_id>_<channel-slug>.artifact.json` descriptor when `package_zip=True`

## Shared Python Bundler

`cxas build` bundles shared Python modules from a core `python_lib/` directory
into every Python entrypoint: any `python_code.py` under `agents/`,
`guardrails/`, or `tools/`, plus any `.py` file referenced from an agent,
guardrail, or tool manifest (for example `codeCallback.*.pythonCode`).

For each entrypoint, the bundler walks runtime `import python_lib...` /
`from python_lib... import ...` statements (skipping `if TYPE_CHECKING:` blocks
and `try: ... except ImportError:` optional imports), computes the transitive
closure of `python_lib/` modules (relative imports inside `python_lib/` are
followed; every directory is a package), and embeds their sources as a
self-installing block directly after the module docstring and `from __future__`
imports:

```python
# >>> CXAS BUNDLE (generated by `cxas build`; do not edit)
def _cxas_install_bundle():
    import importlib.abc, importlib.util, sys
    _modules = {
        'python_lib': ('', True),
        'python_lib.helpers': ('def greet(): ...\n', False),
    }
    class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        ...  # serves ``_modules`` from memory via ``sys.meta_path``
    sys.meta_path.insert(0, _Finder())
_cxas_install_bundle()
del _cxas_install_bundle
# <<< CXAS BUNDLE
```

The block is stdlib-only, deterministic, and replaced in place when an
already-bundled entrypoint is rebuilt. Builds fail with a clear error on
unresolved `python_lib` imports, syntax errors or null bytes in `python_lib/`
or entrypoints, symlinks under `python_lib/` or the entrypoint roots, and
bundles larger than `64 KiB` per file (`32 MiB` total archive budget on
`cxas build --zip`). `python_lib/` itself is never packaged into the archive.
The `.cxas-build-manifest.json` `python_lib` entry records
`{"present", "native_python_env", "entrypoints": {<rel path>: <bundle bytes>}}`.

Passing `--native-python-env` on `cxas build` still validates `python_lib/`
and entrypoint imports but strips any existing bundle block instead of
embedding one, for apps that ship `python_lib/` through CES `pythonEnvFiles`.
The `pythonEnvFiles/` directory is maintained by hand (the generator was
intentionally removed), and the build fails when an entrypoint imports
`python_lib` but no `pythonEnvFiles/` directory exists.

The matching `C025` (`shared-python-bundle-integrity`) lint rule re-checks
built apps for missing, stale, or malformed bundle blocks and is gated behind
`CXAS_EXPERIMENTAL_PROFILES=1`.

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
