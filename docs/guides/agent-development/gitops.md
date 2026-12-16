---
title: GitOps & Multi-Team Releases
description: Developer-first GitOps guide for CX Agent Studio using --target overlays, ephemeral workspaces, native locks, stateless drift gates, snapshot evals, and SemVer promotion with instant rollback.
---

# GitOps & Multi-Team Releases

This guide describes the recommended **GitOps workflow** for developing, testing, and promoting CX Agent Studio agents across `dev`, `qa`, and `prod` environments without stash tax, config collisions, or accidental overwrites.

> **Looking for basic Git branching concepts?** Start with [Team Collaboration](team-collaboration.md). This page builds on it with the full `--target`, `workspace`, `lock`, `drift`, `snapshot`, and `init-gitops` toolchain.

---

## 1. Repository Layout (`cxas init-gitops`)

Bootstrap a new or existing repository with a single command:

```bash
cxas init-gitops \
  --project-id my-gcp-project \
  --location us \
  --agent-name support-agent
```

This creates:

```text
.
├── src/agent/                              # Tracked CES app source (app.json, agents/, tools/)
├── evals/
│   └── contracts/                          # Cross-team contract evaluations
├── .cxas/targets/
│   ├── dev.yml                             # Unprotected dev target
│   ├── qa.yml                              # protected: true
│   ├── prod.yml                            # protected: true
│   └── ws-<branch-slug>.local.yml          # Gitignored branch-scoped workspace target
├── envs/
│   ├── env-dev.example.json                # Committed schema template
│   ├── env-qa.example.json
│   └── env-prod.example.json
├── docs/contracts/
│   ├── README.md                           # Sub-agent interface contract guide
│   └── _template.md                        # Contract starter template
├── scripts/
│   ├── bump-version.py                     # Conventional-Commit SemVer tag helper
│   └── promote.sh                          # (--model branches) dev->qa / qa->main helper
├── cxaslint.yaml                           # Commented opt-in governance rules
├── requirements-ci.txt                     # cxas-scrapi==<generating version> used by all CI
├── CODEOWNERS
└── .github/
    ├── dependabot.yml                      # Weekly pip (requirements-ci.txt) + Actions bumps
    ├── PULL_REQUEST_TEMPLATE/release.md
    └── workflows/
        ├── cxas_ci.yml                     # PR title lint + lint (all PRs) + snapshot ci-test (same-repo PRs)
        ├── cxas_release.yml                # SemVer tag promotion (locked + drift-gated)
        ├── cxas_cleanup.yml                # PR-close & nightly workspace sweep
        └── cxas_promote.yml                # (--model branches) weekly dev->qa PR
```

### Conventional Commits, Promotion Models & Opt-In Governance

- **PR/MR title lint & SemVer helper:** Every provider CI pipeline validates PR/MR titles against Conventional Commits, and `scripts/bump-version.py` computes (and with `--apply`, tags) the next `vX.Y.Z` release from commit history.
- **Tag vs. branch promotion (`--model tags|branches`):** Default `--model tags` uses SemVer tag releases. Teams using long-lived `dev`/`qa`/`main` branches can pass `--model branches` to also scaffold `scripts/promote.sh` and a weekly scheduled promotion workflow (`cxas_promote.yml`, GitLab `promote-dev-to-qa`, or `cloudbuild-promote.yaml`). On GitLab, scheduled jobs key off a `CXAS_JOB` schedule variable: give the weekly promotion schedule `CXAS_JOB=promote` and the nightly cleanup schedule `CXAS_JOB=cleanup`, and add a masked `GITLAB_TOKEN` CI/CD variable (`api` scope) so `glab` can open the promotion MR. On GitHub, `cxas_promote.yml` uses `secrets.CXAS_PROMOTE_TOKEN` (a fine-grained PAT with `Contents: Read` + `Pull requests: Read and write`, or a GitHub App token) and falls back to `GITHUB_TOKEN` with a notice — set `CXAS_PROMOTE_TOKEN` so `cxas_ci.yml` triggers automatically on the promotion PR and PR creation works even when *Allow GitHub Actions to create and approve pull requests* is off.
- **Pinned CI tooling (`requirements-ci.txt`):** Every generated pipeline (GitHub Actions, GitLab CI, and Cloud Build) installs cxas-scrapi from `requirements-ci.txt`, pinned to the version that ran `cxas init-gitops` (unpinned with a warning if the version can't be detected). Upgrade by merging the weekly Dependabot PR (`.github/dependabot.yml`, GitHub only), editing the pin by hand, or re-running `cxas init-gitops --force` with a newer cxas-scrapi installed. On GitLab, use [Renovate](https://docs.renovatebot.com/) (its `pip_requirements` manager picks up `requirements-ci.txt`) to get the same bump MRs.
- **Fork PRs/MRs:** Pull requests from forks get no OIDC token or repository secrets, so the GitHub PR gate is split into a credential-free `lint` job (PR title lint, `cxas target validate`, `cxas lint`, `contents: read` only) that runs for every PR, and an `evals` job (`id-token: write`, GCP auth + `cxas ci-test` snapshot evals) that runs only when `github.event.pull_request.head.repo.full_name == github.repository`. Fork PRs get a `::notice::` explaining that a maintainer must run the authenticated evals (for example by pushing the branch to the main repo). The cleanup workflow skips fork PR closes the same way. On GitLab, `pr_snapshot_evals` only runs when the MR pipeline runs in the target project (`$CI_PROJECT_ID == $CI_MERGE_REQUEST_PROJECT_ID`), so maintainers can still [run the pipeline in the parent project](https://docs.gitlab.com/ee/ci/pipelines/merge_request_pipelines.html#run-pipelines-in-the-parent-project) for fork MRs. Dependabot PRs on GitHub only see [Dependabot secrets](https://docs.github.com/en/code-security/dependabot/troubleshooting-dependabot/troubleshooting-dependabot-on-github-actions#accessing-secrets), so add `GCP_WORKLOAD_IDENTITY_PROVIDER` / `GCP_SERVICE_ACCOUNT` there too if you rely on the default secret references.
- **Opt-in contract & variable governance:** Uncomment `require_agent_contracts: true` (rule `S021`) or `allowed_variable_prefixes` (rule `V107`) in `cxaslint.yaml` when your team is ready to enforce sub-agent contract docs or session variable naming conventions. Both rules are completely silent by default.

### Required GitHub Secrets (`--provider github`)

Add these under **Settings → Secrets and variables → Actions** (and also under **Dependabot secrets** for the two GCP secrets so Dependabot PRs pass `evals`):

| Secret | Used By | Setup / Permissions |
|--------|---------|---------------------|
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | `cxas_ci.yml` (`evals`), `cxas_release.yml`, `cxas_cleanup.yml` | GCP Workload Identity Pool OIDC provider trusting `https://token.actions.githubusercontent.com` for this repo. |
| `GCP_SERVICE_ACCOUNT` | Same as above | GCP service account with CES access bound to the Workload Identity provider (`roles/iam.workloadIdentityUser`). |
| `CXAS_PROMOTE_TOKEN` | `cxas_promote.yml` (`--model branches` only) | Fine-grained PAT (`Contents: Read`, `Pull requests: Read and write` scoped to this repo) or GitHub App token so weekly promotion PRs auto-trigger `cxas_ci.yml`. Falls back to `GITHUB_TOKEN` with a notice if unset. |

---

## 2. Zero-Stash Developer Loop (`--target` & `workspace`)

Instead of editing tracked `app.json` or `gecx-config.json` to point at a personal sandbox or experiment with a new model, create a gitignored local target or spin up an ephemeral branch workspace:

```bash
git checkout -b feat/billing-handoff
cxas workspace up --target dev --team billing
export CXAS_TARGET=ws-feat-billing-handoff.local

# Preview merged config diffs without calling CES
cxas push --dry-run

# Push to your personal workspace (tracked files stay clean!)
cxas push

# Run snapshot-pinned evals so concurrent edits never cause flakiness
cxas run --tags billing --snapshot --wait

# Tear down when finished
cxas workspace down --yes
```

### Safe Pulls & Capturing Console Tweaks

- `cxas pull --target <name>` preserves tracked base values for any keys overridden by `overrides.app.json`/`app.yaml` (unless `--accept-target-overrides` is passed).
- `cxas pull --target dev --branch fix/console-tweak` creates a clean Git branch before pulling ad-hoc Cloud Console edits so they can be reviewed in a PR.

---

## 3. Release Guardrails: Push vs. Deploy vs. Rollback

| Action | Command | What It Changes |
|--------|---------|-----------------|
| **Push draft + version** | `cxas push --target prod --allow-protected --with-lock --create-version --version-name v1.2.0 --fail-if-version-exists --on-console-diff=fail` | Updates CES draft atomically (unlock → push → re-lock), records `cxas.last_push`, and creates immutable version `v1.2.0`. |
| **Promote traffic** | `cxas deployments promote --target prod --allow-protected --version v1.2.0` | Resolves `v1.2.0` and flips `Deployment.app_version` to serve live traffic. |
| **Instant rollback** | `cxas rollback --target prod --deployment primary --version v1.1.0 --allow-protected` | Flips `Deployment.app_version` back to `v1.1.0` and warns if other deployments still point to the broken version. |

### Guardrail Guarantees

- **`protected: true`:** Mutations (`push`, `delete`, `deployments promote`, `rollback`) refuse to run against `qa`/`prod` unless `--allow-protected` or `CXAS_ALLOW_PROTECTED=1` is set (bare `CI=true` does not bypass `protected: true`).
- **Native locks (`cxas app-lock` / `--with-lock`):** Foreign edit locks are never overridden by `--force`; `--with-lock` guarantees re-locking in `finally` even if a push fails mid-flight.
- **Stateless drift gate (`--on-console-diff=fail`):** Compares live CES changelogs against `cxas.last_push` stored in `App.metadata` (ignoring lock/metadata bookkeeping) so stateless CI runners detect out-of-band Console tweaks with zero local state files.

---

## 4. Alternative CI Providers (`--provider gitlab` & `--provider ssm`)

`cxas init-gitops` defaults to `--provider github` (SHA-pinned GitHub Actions), and also scaffolds ready-to-use pipelines for GitLab CI (`--provider gitlab`) and GCP Secure Source Manager + Cloud Build (`--provider ssm`):

```bash
# GitLab CI (.gitlab-ci.yml + .gitlab/merge_request_templates/release.md)
cxas init-gitops --provider gitlab --project-id my-gcp-project --location us

# GCP Secure Source Manager + Cloud Build (cloudbuild-{ci,release,cleanup}.yaml)
cxas init-gitops --provider ssm --project-id my-gcp-project --location us
```

Reference layouts:

### GitLab CI (`.gitlab-ci.yml`)

```yaml
stages: [validate, test, release]

lint_and_targets:
  stage: validate
  image: python:3.11-slim
  script:
    - pip install -r requirements-ci.txt
    - cxas target validate --all
    - cxas lint --app-dir src/agent

pr_evals:
  stage: test
  image: python:3.11-slim
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
  script:
    - pip install -r requirements-ci.txt
    - cxas ci-test
        --app-dir src/agent
        --project-id "$PROJECT_ID"
        --location "$LOCATION"
        --display-name "[CI] PR-${CI_MERGE_REQUEST_IID}"
        --evals-dir evals/
        --snapshot
        --runs 3
        --min-pass-rate 0.9

release_tag:
  stage: release
  image: python:3.11-slim
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v[0-9]+\.[0-9]+\.[0-9]+$/'
  script:
    - pip install -r requirements-ci.txt
    - cxas push --target prod --allow-protected --with-lock --create-version --version-name "$CI_COMMIT_TAG" --fail-if-version-exists --on-console-diff=fail
    - cxas deployments promote --target prod --allow-protected --version "$CI_COMMIT_TAG"
```

### GCP Secure Source Manager / Cloud Build (`cloudbuild.yaml`)

```yaml
steps:
  - name: python:3.11-slim
    entrypoint: bash
    env:
      - TARGET_ENV=${_TARGET_ENV}
      - RELEASE_TAG=$TAG_NAME
    args:
      - -euo
      - pipefail
      - -c
      - |
        pip install --quiet -r requirements-ci.txt
        cxas target validate --all
        cxas lint --app-dir src/agent
        cxas push \
          --target "$$TARGET_ENV" \
          --allow-protected \
          --with-lock \
          --create-version \
          --version-name "$$RELEASE_TAG" \
          --fail-if-version-exists \
          --on-console-diff=fail
        cxas deployments promote \
          --target "$$TARGET_ENV" \
          --allow-protected \
          --version "$$RELEASE_TAG"
substitutions:
  _TARGET_ENV: prod
```
