# Multi-Brand CXAS Starter Project

Scaffolded with `cxas init --template multibrand`.

- `core/`: Shared CES app template (`app.json`, `environment.json`, `global_instruction.txt`, `agents/root_agent/`, `tools/lookup_faq/`).
- `envs/{dev,prod}/`: Environment `config.yaml` (`namespace`, `gcp`, `env_vars`, `distributions:` with `prod` extending `dev`) and sibling `environment.json`.
- `manifests/`: Per-brand `profiles/{brand_alpha,brand_beta}/{identity,channel_policy}.yaml` and `locales/content_blocks.yaml`.

```bash
export CXAS_EXPERIMENTAL_PROFILES=1
cxas build --core-dir core --manifests-dir manifests --env dev --out dist --all --zip
cxas lint --app-dir dist/brand_alpha/digital-app
cxas push --env dev --app-dir dist --sync-deployments
cxas push --archive dist/brand_alpha-digital-app.zip --env dev --create-version --deployment dep-alpha-digital
```
