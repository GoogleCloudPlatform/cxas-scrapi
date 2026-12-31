# Profile-Based Build and Packaging

> **Experimental feature:** `cxas build`, `cxas package`, and
> `cxas push --archive` are gated behind the `CXAS_EXPERIMENTAL_PROFILES`
> environment variable (`1`, `true`, or `yes`):
>
> ```bash
> export CXAS_EXPERIMENTAL_PROFILES=1
> ```

## Overview

The `cxas build` command builds deterministic, profile- and channel-specific CES apps from one shared `core/` directory, profile manifests, and `envs/<name>/config.yaml` environment configs. A **build profile** represents a brand, subsidiary, region, business unit, or modality variant—distinct from CES `Deployment.channelProfile` (transport types like `WEB_UI` or `GOOGLE_TELEPHONY_PLATFORM`). Builds use no LLM calls or timestamps, and the only generated runtime code is the deterministic [shared Python bundle](#shared-python-bundler): identical inputs yield identical output trees and ZIP archives.

## Environment & Distribution Layout

Environment configuration lives in `envs/<name>/config.yaml` (with optional sibling `envs/<name>/environment.json` and inheritance via `extends:`). Shared profiles and regulated copy live under `manifests/`:

```text
envs/
  prod/
    config.yaml          # namespace, env_vars, models, overrides, distributions
    environment.json     # optional sibling env var defaults
manifests/
  profiles/<brand>/{identity.yaml, channel_policy.yaml}
  locales/content_blocks.yaml  # optional
```

### `profiles/<brand>/identity.yaml`

Domain-owned profile identity, grouped `profile_variables` (persona, lexicon, URLs), `settings` (explicit `languages` — optional, defaults to `tts_voices` keys — and TTS voice bindings), and optional `lint` settings (`forbidden_tokens` and opt-in `enforce_runtime_guardrail: true`):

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
lint:
  forbidden_tokens: ["Rival Brand"]
  enforce_runtime_guardrail: false  # set true to synthesize a contentFilter guardrail
```

When `lint.enforce_runtime_guardrail: true` is set with non-empty `lint.forbidden_tokens`, `cxas build` synthesizes `guardrails/profile_forbidden_tokens/profile_forbidden_tokens.json` (`contentFilter` with `matchType: WORD_BOUNDARY_STRING_MATCH` and `bannedContentsInAgentResponse`) and appends `profile_forbidden_tokens` to `app.{json,yaml,yml}` `guardrails`. Both the build's cross-profile leak check and `cxas lint` `P001` exempt that synthesized guardrail file only when `enforce_runtime_guardrail: true`. Setting `enforce_runtime_guardrail: true` when `core/guardrails/profile_forbidden_tokens/` already exists fails closed.

### `profiles/<brand>/channel_policy.yaml`

Platform-owned channel capabilities, optional per-channel `deployment_id`, agent/tool pruning, API routing, and supported ISO-3166 alpha-2 countries:

```yaml
profile_id: profile_1
supported_countries: ["US", "CA"]
api_routing: { core_api: https://api.profile1.example.com }
channels:
  WEB: { supported_modalities: ["TEXT"], deeplink_widgets: true }
  VOICE_TELEPHONY:
    entry_agent: voice_entry
    deployment_id: dep-voice
    disabled_agents: [web_only_agent]
    disabled_tools: [rich_card_tool]
    supported_modalities: ["AUDIO"]
```

When `deployment_id` is set on a channel policy (or on a `distributions.<brand>.deployments.<key>` entry, which takes precedence), `cxas build` records it in `member.deployment_id` inside `.cxas-build-manifest.json` and `.artifact.json`. On `cxas push --archive ... --deployment <id>`, the CLI cross-checks `--deployment` against `descriptor.member.deployment_id` and fails closed before upload if they disagree.

### `envs/<name>/config.yaml`

Environment configs declare `namespace`, optional `locked: true|false` governance policy, `env_vars` (merged into `environment.json` and exposed as `@@env.<key>@@` / `@@env.<key>:<service>@@` templates), `models.{agent,guardrail,data_store}` pins (and/or `models.default.{agent,guardrail,data_store}` soft defaults), `overrides.app.json` overlays, and `distributions.<brand>` targets:

```yaml
namespace: acme-prod
locked: true
gcp:
  project_id: example-prod-project
  location: us-central1
env_vars:
  api: https://api.example.com/{env}/{service}
  endpoint_region: us-central1
models:
  agent: gemini-2.5-flash       # pins app.{json,yaml,yml} without stamping agents/*/*
  guardrail: gemini-2.5-flash-lite
  data_store: gemini-2.5-flash
  default:                      # optional soft defaults; default.agent.model stamps agents/*/*
    agent: { temperature: 0.2 } # prefer models.agent above so Deployment.model_settings isn't shadowed
    guardrail: { model: gemini-2.5-flash-lite }
    data_store: { model: gemini-2.5-flash }
overrides:
  app.json:
    timeZoneSettings: { timeZone: America/New_York }
    guardrails: [profile_safety_guardrail]
    audioProcessingConfig: { inactivityTimeout: 300s }
distributions:
  profile_1:
    app_id: "${namespace}-profile-1"
    draft_member: web
    gcp: { project_id: profile1-prod-project, location: us }
    env_vars: { brand_tier: enterprise }
    manifests:
      - manifests/profiles/profile_1/identity.yaml
      - manifests/profiles/profile_1/channel_policy.yaml
      - manifests/locales/content_blocks.yaml
    deployments:
      web:
        deployment_id: dep-web
        channel: WEB
        modality: TEXT
      voice:
        deployment_id: dep-voice
        channel: VOICE_TELEPHONY
        modality: AUDIO
        model_settings: { model: gemini-live-2.5-flash }
```

Full CES `App` proto/schema linting is `cxas lint`'s responsibility. `build_app` and `build_all` validate manifest schemas, token resolution, `rootAgent` alignment (rejecting top-level `snake_case` `root_agent` and forbidden server-managed keys), shipped `profile` (and legacy `profile_*`) Python references, and cross-profile identity leaks. When `overrides.app.json` / `overrides.app.yaml` is present, overlays apply in order (later layers win):

1. `core/app.{json,yaml,yml}` (after token/conditional rendering)
2. `envs/<name>/config.yaml` `overrides.app.{json,yaml}` (tokens and conditionals rendered before merging; cannot set `modelSettings.model` or `modelSettings: null` when `models.agent` is pinned)
3. Profile-derived settings (`rootAgent` from channel `entry_agent`, `audioProcessingConfig.synthesizeSpeechConfigs`, `languageSettings`), opt-in `profile_forbidden_tokens` guardrail attachment, packed `profile` variable declaration, and `deployment.model_settings`
4. Per-environment `models.{agent,guardrail,data_store}` pins: `models.agent` pins `app.{json,yaml,yml}` `modelSettings.model` without stamping `agents/*/*` (preserving per-agent overrides and never clobbering an explicit `deployment.model_settings.model`); `models.guardrail` pins `llmPolicy` and `llmPromptSecurity.customPolicy` guardrails (skipping `contentFilter`); `models.data_store` pins enabled `rewriterConfig` / `summarizationConfig` entries under `dataStoreTool.modalityConfigs` (skipping `disabled: true`).

`app.{json,yaml,yml}` always remains **channel-neutral**: `defaultChannelProfile` is never baked into `app.json`, so deployments that produce identical staged trees share a single `AppVersion` bundle.

Merge semantics for `overrides.app.json`: nested mappings deep-merge recursively (so `audioProcessingConfig.inactivityTimeout` does not clobber `synthesizeSpeechConfigs`); lists replace wholesale; scalars replace; explicit `null` deletes the key at any depth; use canonical camelCase CES `App` keys (`timeZoneSettings`, `audioProcessingConfig`, `rootAgent`).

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

Build every `(profile, channel)` pair (or distribution) declared for an environment (`--env` falls back to `CXAS_ENV` when omitted; `cxas build` is local-only and does not require `--allow-protected` for `protected: true` environments):

```bash
cxas build --core-dir core/ --manifests-dir manifests/ --env prod --out dist/ --all
```

Build a single `(profile, channel)` target and package it to a deterministic ZIP (pass `--deployment <key>` when a distribution declares multiple deployments on the same channel, and `--project-root <dir>` when `envs/` lives outside the parent of `--manifests-dir`):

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
  --env-file envs/prod/environment.json \
  --zip dist/profile_1_web.zip
```

Upload a packaged archive verbatim (the sibling `.artifact.json` descriptor is
required and its SHA-256 is checked before any API call), optionally creating a
version and/or pinning a deployment to the created version (`--create-version`),
an explicit `--app-version`, or the `app_version` recorded in `.artifact.json`.
Only `--create-version` writes the new `app_version` back into `.artifact.json`;
explicit `--app-version` pins leave `.artifact.json` untouched so read-only CI
artifact directories work cleanly:

```bash
cxas push --archive dist/profile_1_web.zip --to my-ces-app [--create-version --deployment <id>]
cxas push --archive dist/profile_1_web.zip --env prod --allow-protected --with-lock --on-console-diff=fail --create-version --deployment <id>
cxas push --archive dist/profile_1_web.zip --env prod --allow-protected --governed-lock --create-version --deployment <id>
cxas push --archive dist/profile_1_web.zip --to my-ces-app --deployment <id> --app-version <app>/versions/<version_id>
```

`cxas push --archive` supports `--env` / `CXAS_ENV` target resolution, `--allow-protected` / `CXAS_ALLOW_PROTECTED`, `--with-lock` (including `locked: true` environments), `--governed-lock`, and `--on-console-diff`, while preserving server-side `App.metadata["cxas.*"]` collaboration/workspace metadata across `ImportApp` and updating the `cxas.last_push` drift baseline. When `envs/<name>/config.yaml` declares `locked: true|false`, `cxas build` records `lock_policy: {"locked": true|false}` in `.cxas-build-manifest.json`; passing `--governed-lock` enforces that manifest policy during push (CAS-unlocking managed resting locks for import and locking or leaving unlocked to match the declared policy; when `locked: false` runs against an app where the caller holds an explicit `cxas app-lock` lease, the lease and its native lock are preserved with a printed note; cannot be combined with `--with-lock`). For manual lock administration outside push, use `cxas app-lock`, `cxas app-unlock`, and `cxas app-lock-status`. When `--env` defines `distributions:` with no top-level `app_id` and no explicit `--to`/`--app-name`/`--display-name` is passed, target resolution looks up `distributions.<member.profile_id>` (combining `--project-id`/`--location`, `distribution.gcp`, and `env.gcp`, without falling back to `gecx-config.json`) and fails closed if the archive lacks `member` metadata, was built for a different environment, is missing from `distributions:`, or lacks GCP coordinates. Because the archive bytes are uploaded verbatim, auto-resolved `environment.json` and `app_dir` from `--env` are ignored. Local-source and incompatible push flags (`--app-dir`, `--env-file`, `--lint`, `--dry-run`, `--patch`, `--fail-if-version-exists`) are rejected with `--archive`.

## Python API & SHA-Dedupe Packaging

`build_app` builds one `(profile, channel, environment)` target and `build_all` builds every distribution (or `(profile, channel)` pair) for one environment. Both return `BuildReport` objects:

```python
from cxas_scrapi.build.builder import build_all, build_app

report = build_app("core", "manifests", "profile_1", "WEB", "prod", "dist/prod/profile_1/web", package_zip=True)
reports = build_all("core", "manifests", "dist/prod", "prod", package_zip=True)
```

When `build_all` compiles `distributions:` with `package_zip=True`:

- Each `(brand, ch)` deployment is staged and packaged into a deterministic ZIP and its `zip_sha256` is computed.
- If all deployments for `<brand>` produce the **same `zip_sha256`**, `build_all` emits a single deduplicated `<out_root>/<brand>.zip` (e.g. `dist/<env>/<brand>.zip`).
- If `zip_sha256` differs across deployments, `build_all` emits `<out_root>/<brand>-<ch>.zip` for each deployment. Differences can come from `entry_agent`, `disabled_agents`/`disabled_tools`, `@@build.channel@@`, `deployment.model_settings`, or build-time blocks (`{@startChannel_*}`, `{@startAgentEnabled_*}`, `{@startToolEnabled_*}`).
- The builder validates `{@startModality_*}` and `{@endModality_*}` tags and leaves them unchanged. These tags alone don't split the ZIP by channel.
- Each member's `.cxas-build-manifest.json` records `deduped`, `bundle_sha256`, `artifact_path`, and `deployments`.

Output is staged and swapped atomically (including distribution ZIPs/descriptors staged before directory swaps) so failed builds never leave half-written targets or partially updated ZIPs, and non-build directories are never overwritten. After swapping all targets, `build_all` prunes stale `<profile>/<channel>` dirs carrying a `.cxas-build-output` marker whose name matches a known `BuildChannel` dir (`voice_telephony` or hyphenated `voice-telephony`) or whose `.cxas-build-manifest.json` records a distribution `deployment_id` for that profile—as well as stale `<brand>.zip` / `<brand>-<slug>.zip` (and `.artifact.json`) files for the current `distributions:` or `artifact_path`s recorded in prior built members' `.cxas-build-manifest.json` (including removed brands/deployments)—never touching custom dirs, unrelated user `.zip`/`.artifact.json` files (e.g. `<brand>-backup.zip`), or symlinks.

`distributions` brand keys and `deployments` keys become output path components, so they must start with a letter or digit and contain only letters, digits, `-` or `_`. Deployment keys whose slugs collide (e.g. `web_us` and `web-us`) are rejected.

## Placeholders and Conditional Blocks

Tokens and build-time conditional blocks resolve across `.json`, `.yaml`/`.yml`, `.txt`/`.md`, and extensionless OpenAPI schema files under archive roots (or referenced by manifests). Note that `.md` files inside archive roots (for example `agents/<id>/README.md` or `tools/<id>/README.md`) are rendered too, so avoid unescaped example `{@start...}` tags or `@@...@@` tokens inside archive-root `.md` files. Leftover `@@...@@` tokens or non-`Modality` conditional markers in any other shipped non-`.py` file fail closed. Quote `@@...@@` YAML scalars (e.g. `url: "@@routing.api_base@@"`). Tokens inside removed conditional branches are not evaluated.

Python (`.py`) files are **copied verbatim** without token substitution or conditional block stripping, except that entrypoints importing `python_lib` get an embedded [shared Python bundle](#shared-python-bundler). Read the build-injected `profile` `OBJECT` app variable at runtime instead (packing all runtime profile fields into **1** `variableDeclarations` slot so apps stay well below the CES 100-variable cap):

```python
profile = context.get_variable("profile") or {}
brand_name = profile["display_name"]
account_term = profile["lexicon"]["account"]
greeting = f"Welcome to {brand_name}"
```

The `profile` object always includes `id`, `display_name`, `environment`, `lexicon`, and `urls`; it includes `channel` on single-target builds (omitted on channel-neutral `distributions:` builds) and `assistant_title`, `legal_entity`, and `tone_guidelines` when set. The variable name `"profile"` is reserved for this build-injected `OBJECT` variable: declaring a custom app variable named `"profile"` fails the build. `cxas build` statically checks Python lookups against `profile` (validating chained and locally bound string-literal keys while allowing dynamic keys) and rejects legacy undeclared flat `profile_*` variable references.

- **Profile**: `@@profile.{profile_id,display_name,assistant_title,legal_entity,tone_guidelines}@@`, `@@profile.lexicon.<key>@@`, `@@profile.urls.<key>@@`
- **Global identity block**: `@@profile.identity_block@@` in `global_instruction.txt` (prepended if omitted)
- **Routing & build metadata**: `@@routing.<key>@@`, `@@build.channel@@`, `@@build.environment@@`
- **Environment templates**: `@@env.<key>@@` and `@@env.<key>:<service>@@` (from `env_vars:` string templates supporting `{profile}`, `{profile_slug}`, `{env}`, `{channel}`, `{service}`); string values from a sibling `envs/<name>/environment.json` are exposed verbatim as `@@env.<key>@@` (literal `{...}` braces allowed) unless `env_vars` overrides or tombstones the key (a tombstoned key makes `@@env.<key>@@` unresolved and fails the build)
- `models.{agent,guardrail,data_store}`, `models.default.*`, and `deployment.model_settings` values are token-rendered too. `models.agent` pins `app.{json,yaml,yml}` `modelSettings.model` (leaving per-agent overrides untouched), `models.guardrail` pins `llmPolicy` and `llmPromptSecurity.customPolicy` guardrails, and `models.data_store` pins enabled `rewriterConfig` / `summarizationConfig` entries under `dataStoreTool.modalityConfigs`. `models.default.agent` applies soft defaults to `agents/<name>/<name>.{json,yaml,yml}` manifests, `models.default.guardrail` to `llmPolicy` guardrails, and `models.default.data_store` to enabled `rewriterConfig` / `summarizationConfig` entries (since CES `DataStoreTool` has no top-level `modelSettings` field)

Conditional blocks let shared prompts and config files branch cleanly by
channel, profile, or active resource without runtime branching:

- `{@startChannel_<CHANNEL>} ... {@endChannel_<CHANNEL>}`
- `{@startProfile_<PROFILE_ID>} ... {@endProfile_<PROFILE_ID>}`
- `{@startAgentEnabled_<AGENT>} ... {@endAgentEnabled_<AGENT>}`
- `{@startToolEnabled_<TOOL>} ... {@endToolEnabled_<TOOL>}`

`AgentEnabled` and `ToolEnabled` check whether the referenced resource was disabled for the channel: unknown resource names evaluate as enabled, whereas `disabled_agents` and `disabled_tools` fail closed on unmatched entries. Neither may appear inside mapping keys, resource identity fields (`displayName`/`name`), or `app.{json,yaml,yml}`'s `name` (use `Channel` or `Profile` conditionals there). `@@...@@` tokens are validated only inside kept branches, so an unknown token inside a removed branch only fails on channels or profiles that keep that branch.

## Output Artifacts

Each built app directory includes:

- Pruned `agents/` and `tools/` when `disabled_agents` / `disabled_tools` are configured on a channel:
  - Every `disabled_agents` / `disabled_tools` entry must match a resource under `agents/` or `tools/` (unmatched entries fail the build).
  - Channels with no disabled list for a collection skip pruning for that collection; `rootAgent` (accepting bare ID/displayName, `agents/<id>`, or same-app `<app.name>/agents/<id>` consistently across pruned and unpruned channels) is always validated against staged agents when present (and required when staged agents exist).
  - Agent configs have pruned references cleaned across `childAgents`, `transferRules`, and `tools` (`disabled_tools` targets `tools/` resources, not `toolsets[].toolIds` OpenAPI operation IDs), and `environment.json` drops pruned `agents` / `tools` entries.
  - Stale `{@AGENT: ...}` / `{@TOOL: ...}` mentions in surviving `.txt`/`.md` files and rendered JSON/YAML string values emit `BuildReport.warnings`.
  - The build fails if rendered JSON/YAML still references a pruned resource in a field such as an example's `entryAgent`, an evaluation's `toolCall.tool`, or `agentTool.rootAgent`. Without `app.name`, the builder can't distinguish same-app from cross-app references, so it also rejects `projects/.../apps/<x>/{agents,tools}/<disabled>`. Conditional blocks don't omit whole files. Include channel-specific examples and evaluations only in the inputs for compatible channels.
- Channel-neutral `app.{json,yaml,yml}` (`synthesizeSpeechConfigs`, `languageSettings`, and `rootAgent` synced to any configured `entry_agent`, which must match a staged agent under `agents/`—a surviving one when agent pruning is active—without `defaultChannelProfile`)
- Merged `environment.json` (merge order: `core/environment.json` -> sibling `envs/<name>/environment.json` -> `env_vars` -> `distribution.env_vars`; later layers win and explicit `null` deletes the key from earlier layers, including `core/environment.json`; pruned `agents`/`tools` entries are dropped)
- Generated `deployments/<channel-slug>.yaml` **build metadata** (`profileId`, `channelProfile`, countries, languages, modalities, `entryAgent`; local metadata excluded from ZIPs, **not** a live CES Deployment)
- `.cxas-build-manifest.json` (schema version, member metadata, optional SHA-dedupe `deduped`, `bundle_sha256`, `artifact_path`, `deployments`, `python_lib` bundle summary, `model_pins`, and `lock_policy` when configured)
- `<out_root>/<brand>.zip` (deduplicated) or `<out_root>/<brand>-<ch>.zip` (per-deployment) when `package_zip=True` (or `<profile_id>_<channel-slug>.zip` and `.artifact.json` for single-target builds)

## Shared Python Bundler

`cxas build` bundles shared Python modules from a core `python_lib/` directory
into every Python entrypoint: any `python_code.py` under `agents/`,
`guardrails/`, or `tools/`, plus any `.py` file referenced from an agent,
guardrail, or tool manifest (for example `codeCallback.*.pythonCode`).

For each entrypoint, the bundler walks runtime `import python_lib...` /
`from python_lib... import ...` statements (skipping `if TYPE_CHECKING:` blocks;
imports guarded by `try: ... except ImportError:` are bundled when the module
exists and ignored when it does not), computes the transitive closure of
`python_lib/` modules (relative imports inside `python_lib/` are followed; every
directory is a package), and embeds their sources as a self-installing block
directly after the module docstring and `from __future__` imports:

```python
# >>> CXAS BUNDLE (generated by `cxas build`; do not edit)
def _cxas_install_bundle():
    import importlib.abc, importlib.util, sys, threading
    _modules = {
        'python_lib': ('', True),
        'python_lib.helpers': ('def greet(): ...\n', False),
    }
    class _Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        ...  # serves ``_modules`` from memory via ``sys.meta_path``
    # ... (abridged; lock-guarded install and stale sys.modules eviction)
_cxas_install_bundle()
del _cxas_install_bundle
# <<< CXAS BUNDLE
```

The block is stdlib-only, deterministic, and replaced in place when an
already-bundled entrypoint is rebuilt. Builds fail with a clear error on
unresolved `python_lib` imports, syntax errors or null bytes in `python_lib/`
or entrypoints, a `foo.py` next to a `foo/` package in `python_lib/`, symlinks
at or under `python_lib/`, the entrypoint roots, or manifest-referenced `.py`
paths, and bundles larger than `64 KiB` per file (`32 MiB` total archive budget on
`cxas build --zip`). `python_lib/` itself is never packaged into the archive.
The `.cxas-build-manifest.json` `python_lib` entry records
`{"present", "native_python_env", "entrypoints": {<rel path>: <bundle bytes>}}`.

Passing `--native-python-env` on `cxas build` validates `python_lib/` and
entrypoint imports and strips any existing embedded bundle block instead of
embedding one, for apps that ship shared code through CES `pythonEnvFiles/`.
You maintain `pythonEnvFiles/` yourself (`cxas build` does not generate it),
and the build fails when an entrypoint imports `python_lib` but no
`pythonEnvFiles/` directory exists. `pythonEnvFiles/` is **not** packaged into
`--zip` archives and must be uploaded separately (combining
`--native-python-env` with `--zip` emits a build warning).

Without a `python_lib/` directory, only entrypoints that mention `python_lib` or
contain a bundle marker are checked:
imports must resolve from the block already embedded in the entrypoint,
or, with `--native-python-env`, are left to `pythonEnvFiles/`.

The matching `C025` (`shared-python-bundle-integrity`) lint rule re-checks
built apps for missing, stale, or malformed bundle blocks and is gated behind
`CXAS_EXPERIMENTAL_PROFILES=1`. `C019` (`sandbox-typing-and-imports`) also
lints `python_lib/` source files directly and inspects bundled `_modules`
inside `CXAS BUNDLE` blocks in callbacks and Python tools.

When running local callback tests against raw source (`cxas test-callbacks --app-dir core/`), `CallbackEvals` temporarily puts `<app_dir>` on `sys.path` when `<app_dir>/python_lib/` exists and restores `sys.path` and `sys.modules["python_lib*"]` afterward.

## Syncing Deployments (`--sync-deployments`)

> Experimental: `--sync-deployments` and `cxas init --template` / `--no-input` require `CXAS_EXPERIMENTAL_PROFILES=1`.

CES `ExportApp` / `ImportApp` ZIPs omit `Deployment` resources (`deployments/` is never packed into `ImportApp` ZIPs). Pass `--sync-deployments` on `cxas pull` or `cxas push` to sync deployments via the Deployments API:

```bash
cxas pull my-ces-app --target-dir ./pulled --sync-deployments
cxas push --app-dir ./pulled/my-ces-app --to my-ces-app --sync-deployments
cxas push --env prod --app-dir dist/prod --sync-deployments
cxas push --archive dist/prod/profile_1.zip --env prod --create-version --sync-deployments
```

- `cxas pull --sync-deployments` exports live deployments to `deployments/<id>.yaml` (stripping volatile `name`/`createTime`/`updateTime`/`etag`) while preserving `cxas build` channel-metadata YAMLs.
- `cxas push --env <env> --app-dir <dist> --sync-deployments` (with `distributions:`) verifies all archive SHA-256 digests and fans out concrete immutable `AppVersion`s (never `versions/-`), deduplicating identical SHAs and uploading `draft_member` last.
- `cxas push --archive <brand>.zip --env <env> --create-version --sync-deployments` (or concrete `--app-version`) preflights full brand coverage (incompatible with `--deployment`) and pins every brand deployment.
- Plain `cxas push --app-dir <dir> --sync-deployments` syncs `deployments/*.yaml` via `create_deployment` / `update_deployment`, skipping build-metadata YAMLs (incompatible with `--patch`).

## Raw Core Source Guards (`--force`)

`cxas pull --overwrite`, `cxas push --patch`, `cxas watch`, and `cxas workspace up` fail closed before API calls or disk edits if the target lacks a regular `.cxas-build-output` marker and sits beside `manifests/profiles/` or contains unresolved `@@...@@` / `{@start...}` template markers. Run `cxas build` first or pass `--force`.

## Starter Onboarding (`cxas init --template multibrand`)

Scaffolds a ready-to-build two-brand (`brand_alpha`, `brand_beta`) workspace (`core/`, `envs/{dev,prod}/`, `manifests/`, `README.md`):

```bash
cxas init --template multibrand --target-dir ./my-multibrand-app
cxas build --core-dir ./my-multibrand-app/core --manifests-dir ./my-multibrand-app/manifests --env dev --out ./my-multibrand-app/dist --all --zip
cxas lint --app-dir ./my-multibrand-app/dist/brand_alpha/digital-app
cxas push --env dev --app-dir ./my-multibrand-app/dist --sync-deployments
```

Pass `--force` to overwrite existing files or `--no-input` in CI to fail instead of prompting.
