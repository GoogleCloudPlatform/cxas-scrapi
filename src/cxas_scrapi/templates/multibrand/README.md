# Multi-Brand CXAS Starter Project

This project was scaffolded with `cxas init --template multibrand`.

## Layout

- `core/`: Shared CES agent application template (`app.json`, `global_instruction.txt`, `agents/`, `tools/`).
- `manifests/profiles/<profile_id>/`: Per-brand `identity.yaml`, `channel_policy.yaml`, and optional `overrides.yaml`.
- `manifests/envs/<env>.yaml`: Environment URL templates and `environment.json` overrides (`dev`, `prod`).
- `manifests/locales/content_blocks.yaml`: Regulated verbatim copy per `(brand, country, language)`.

## Quick Start

1. Build all brand and channel bundles:

   ```bash
   cxas build --core-dir core --manifests-dir manifests --env dev --out dist --all
   ```

2. Lint a built bundle:

   ```bash
   cxas lint --app-dir dist/brand_alpha/digital_app
   ```

3. Push a built bundle with optional deployment sync:

   ```bash
   cxas push --app-dir dist/brand_alpha/digital_app --to <ces-app> --sync-deployments
   ```
