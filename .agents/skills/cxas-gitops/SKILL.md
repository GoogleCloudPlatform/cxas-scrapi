---
name: cxas-gitops
description: >-
  Developer-first GitOps workflow for CX Agent Studio (CXAS) using --target
  overlays, ephemeral feature-branch workspaces, native CES edit locks,
  stateless drift gates, snapshot evaluations, and SemVer tag promotions with
  instant rollback. Use when setting up CI/CD for CXAS agents, onboarding a
  multi-team repository, debugging drift/lock errors, or promoting/rolling back
  releases.
---

# CXAS GitOps Skill

## Core Principle

**Git is the source of truth; CES apps are deployment targets.**
Never edit tracked `app.json` or `gecx-config.json` to target a personal sandbox
or test model settings — use `.cxas/targets/*.local.yml` and `CXAS_TARGET`.

## 1. Bootstrap a GitOps Repository

```bash
cxas init-gitops \
  --provider github \   # or gitlab | ssm (GCP Secure Source Manager + Cloud Build)
  --model tags \        # or branches (adds scripts/promote.sh + weekly dev->qa workflow)
  --project-id <gcp-project> \
  --location <ces-location> \
  --agent-name <agent-slug>
```

Scaffolds `src/agent/`, `evals/contracts/`, `.cxas/targets/{dev,qa,prod}.yml`
(`protected: true` on `qa`/`prod`), `envs/*.example.json`, `CODEOWNERS`,
`.gitignore`, `docs/contracts/{README,_template}.md`, commented `cxaslint.yaml`
(opt-in `S021` contract-doc & `V107` variable-prefix rules),
`scripts/bump-version.py` (SemVer tag-bump helper), release checklist, and
provider-specific CI/CD pipelines with Conventional Commit PR/MR title linting
(SHA-pinned GitHub Actions, `.gitlab-ci.yml`, or Cloud Build `cloudbuild-*.yaml`).

CI installs cxas-scrapi from the generated `requirements-ci.txt`, pinned to
the version that ran `init-gitops`. Bump it via the Dependabot PR
(`.github/dependabot.yml`, GitHub) or Renovate (GitLab), by editing the file,
or by re-running `cxas init-gitops --force`.

Validate targets immediately:

```bash
cxas target validate --all
```

## 2. Daily Zero-Stash Developer Loop

```bash
git checkout -b feat/my-change
cxas workspace up --target dev --team <team>
export CXAS_TARGET=ws-feat-my-change.local

# Edit instructions/tools/callbacks locally, then iterate:
cxas lint --app-dir src/agent
cxas push --dry-run
cxas push
cxas run --tags smoke --snapshot --wait

# Capture ad-hoc Console tweaks into a clean Git branch:
cxas pull --target dev --branch fix/console-tweak

# Tear down sandbox when done:
cxas workspace down --yes
```

## 3. PR Gate (CI)

```bash
cxas target validate --all
cxas lint --app-dir src/agent
cxas ci-test \
  --app-dir src/agent \
  --project-id <project> \
  --location <location> \
  --display-name "[CI] PR-${PR_NUMBER}" \
  --evals-dir evals/ \
  --snapshot \
  --runs 3 \
  --min-pass-rate 0.9
```

Fork PRs get no OIDC token or secrets: the generated GitHub gate runs
title lint, `cxas target validate` and `cxas lint` for everyone, but the `evals`
job (GCP auth + `ci-test`) only runs for same-repo PRs. GitLab runs
`pr_snapshot_evals` only when the pipeline runs in the target project.

### Required GitHub Secrets (`--provider github`)

- `GCP_WORKLOAD_IDENTITY_PROVIDER` & `GCP_SERVICE_ACCOUNT`: Required for GCP OIDC auth in `cxas_ci.yml` (`evals`), `cxas_release.yml`, and `cxas_cleanup.yml` (also add both as Dependabot secrets so bump PRs pass `evals`).
- `ENV_DEV_JSON` / `ENV_JSON` (or `ENV_QA_JSON` & `ENV_PROD_JSON`): Optional JSON secrets materialized into `envs/env-{dev,qa,prod}.json` for agents that use `"$env_var"` placeholders.
- `CXAS_PROMOTE_TOKEN` (`--model branches` only): Fine-grained PAT (`Contents: Read`, `Pull requests: Read & write`) or GitHub App token so `cxas_promote.yml` opens promotion PRs that auto-trigger `cxas_ci.yml` (falls back to `GITHUB_TOKEN` with a notice if unset).

## 4. Protected Release & Instant Rollback

```bash
# Tag-driven CI release (--allow-protected or CXAS_ALLOW_PROTECTED=1 satisfies protected: true)
cxas push \
  --target prod \
  --allow-protected \
  --with-lock \
  --create-version \
  --version-name v1.2.0 \
  --fail-if-version-exists \
  --on-console-diff=fail

cxas deployments promote --target prod --allow-protected --version v1.2.0

# Instant rollback if production regresses
cxas rollback --target prod --deployment primary --version v1.1.0 --allow-protected
```

## Troubleshooting

- **Protected target blocked locally:** Pass `--allow-protected` (or set `CXAS_ALLOW_PROTECTED=1`, or preview safely with `--dry-run`).
- **Drift detected (`--on-console-diff=fail`):** Run `cxas pull --target <env> --branch fix/console-drift` to inspect and merge Console edits into Git, or pass `--on-console-diff=overwrite` to overwrite intentionally.
- **App locked by another user:** Check `cxas app-lock-status --target <env>`. Never bypass another engineer's active lock without coordinating (`cxas app-unlock --force` if truly abandoned).
