# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for cxas_scrapi.core.gitops and core.github app.json support."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from cxas_scrapi.core import gitops
from cxas_scrapi.core.github import init_github_action
from cxas_scrapi.core.gitops import scaffold_gitops_repo
from cxas_scrapi.utils.targets import load_target, validate_target

if TYPE_CHECKING:
    from pathlib import Path

_SHA_RE = re.compile(r"@[0-9a-f]{40}$")


def test_scaffold_gitops_repo_creates_valid_targets_and_pinned_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = scaffold_gitops_repo(
        tmp_path,
        project_id="my-gcp-proj",
        location="europe-west2",
        agent_name="Support Bot",
    )
    assert written

    # Core directories & files
    assert (tmp_path / "src" / "agent").is_dir()
    assert (tmp_path / "evals" / "contracts").is_dir()
    assert (tmp_path / "CODEOWNERS").is_file()
    assert (
        tmp_path / ".github" / "PULL_REQUEST_TEMPLATE" / "release.md"
    ).is_file()
    for env in ("dev", "qa", "prod"):
        assert (tmp_path / "envs" / f"env-{env}.example.json").is_file()
        assert (tmp_path / ".cxas" / "targets" / f"{env}.yml").is_file()

    # Validate all 3 targets
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    for env, expected_protected in (
        ("dev", False),
        ("qa", True),
        ("prod", True),
    ):
        prof, errors, _ = validate_target(env)
        assert errors == []
        assert prof is not None
        assert prof.protected is expected_protected
        loaded = load_target(env)
        assert loaded is not None
        assert loaded.target.project_id == "my-gcp-proj"
        assert loaded.target.location == "europe-west2"

    # Validate all 3 GitHub Actions workflows parse cleanly and follow #573
    for wf_name in ("cxas_ci.yml", "cxas_release.yml", "cxas_cleanup.yml"):
        wf_path = tmp_path / ".github" / "workflows" / wf_name
        assert wf_path.is_file()
        data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert "permissions" in data
        assert data["permissions"]["contents"] == "read"
        jobs: dict[str, Any] = data["jobs"]
        for job in jobs.values():
            for step in job.get("steps", []):
                uses = step.get("uses")
                if uses:
                    assert _SHA_RE.search(uses), (
                        f"{wf_name}: action '{uses}' is not SHA-pinned"
                    )
                    if uses.startswith("actions/checkout@"):
                        assert (
                            step.get("with", {}).get("persist-credentials")
                            is False
                        )

    # .gitignore entries are present and idempotent on second run
    gi_before = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert "*.local.*" in gi_before
    assert "envs/*.json" in gi_before
    scaffold_gitops_repo(
        tmp_path, project_id="my-gcp-proj", location="europe-west2"
    )
    gi_after = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert gi_after == gi_before


def test_init_github_action_reads_app_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify core/github.py infers displayName and name from app.json."""
    app_dir = tmp_path / "my_agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps(
            {
                "name": "projects/json-proj/locations/us/apps/json-app-id",
                "displayName": "JsonSupportBot",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    args = argparse.Namespace(
        app_dir=str(app_dir),
        app_name=None,
        agent_name=None,
        project_id=None,
        location=None,
        workload_identity_provider="projects/123/locations/global/workloadIdentityPools/p/providers/g",
        service_account="sa@json-proj.iam.gserviceaccount.com",
        output=str(tmp_path / ".github" / "workflows" / "test_out.yml"),
        branch="main",
        no_cleanup=True,
        install_hook=False,
        auto_create_wif=False,
        github_repo=None,
    )
    init_github_action(args)

    wf = (tmp_path / ".github" / "workflows" / "test_out.yml").read_text(
        encoding="utf-8"
    )
    assert "json-proj" in wf
    assert "Jsonsupportbot" in wf


def test_scaffold_gitops_repo_gitlab_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify --provider gitlab generates valid .gitlab-ci.yml and MR template."""
    scaffold_gitops_repo(
        tmp_path,
        provider="gitlab",
        project_id="gl-proj",
        location="europe-west2",
        agent_name="Billing Bot",
    )

    assert (tmp_path / ".gitlab-ci.yml").is_file()
    assert (
        tmp_path / ".gitlab" / "merge_request_templates" / "release.md"
    ).is_file()
    assert (tmp_path / "CODEOWNERS").is_file()
    assert not (tmp_path / ".github" / "workflows").exists()

    gl_data = yaml.safe_load(
        (tmp_path / ".gitlab-ci.yml").read_text(encoding="utf-8")
    )
    assert gl_data["stages"] == ["lint", "test", "release", "cleanup"]
    assert "lint_and_validate" in gl_data
    assert "pr_snapshot_evals" in gl_data
    assert "release_qa" in gl_data
    assert "release_prod" in gl_data
    assert "nightly_workspace_cleanup" in gl_data
    assert gl_data["nightly_workspace_cleanup"]["rules"] == [
        {"if": '$CI_PIPELINE_SOURCE == "schedule" && $CXAS_JOB == "cleanup"'}
    ]
    raw_gl = (tmp_path / ".gitlab-ci.yml").read_text(encoding="utf-8")
    assert "ENV_DEV_JSON" in raw_gl
    assert "ENV_QA_JSON" in raw_gl
    assert "ENV_PROD_JSON" in raw_gl
    assert "--on-console-diff=fail" in raw_gl
    assert "--fail-if-version-exists" in raw_gl

    # Targets validate cleanly
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    for env in ("dev", "qa", "prod"):
        _, errors, _ = validate_target(env)
        assert errors == []

    # No-overwrite behavior when force=False
    gl_path = tmp_path / ".gitlab-ci.yml"
    gl_path.write_text("# custom\n", encoding="utf-8")
    scaffold_gitops_repo(tmp_path, provider="gitlab", force=False)
    assert gl_path.read_text(encoding="utf-8") == "# custom\n"


def test_scaffold_gitops_repo_ssm_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify --provider ssm generates valid Cloud Build YAML + release checklist."""
    scaffold_gitops_repo(
        tmp_path,
        provider="ssm",
        project_id="ssm-proj",
        location="us",
        agent_name="Support Bot",
    )

    assert (tmp_path / "docs" / "release-checklist.md").is_file()
    assert (tmp_path / "CODEOWNERS").is_file()
    assert not (tmp_path / ".github" / "workflows").exists()
    assert not (tmp_path / ".gitlab-ci.yml").exists()

    for fname in (
        "cloudbuild-ci.yaml",
        "cloudbuild-release.yaml",
        "cloudbuild-cleanup.yaml",
    ):
        p = tmp_path / fname
        assert p.is_file()
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        assert "steps" in data
        assert "substitutions" in data

    ci_raw = (tmp_path / "cloudbuild-ci.yaml").read_text(encoding="utf-8")
    ci_data = yaml.safe_load(ci_raw)
    # availableSecrets is commented/opt-in so builds don't hard-fail before Step 0.
    assert "availableSecrets" not in ci_data
    assert "--env-file envs/env-dev.json" in ci_raw
    assert "$$ENV_DEV_JSON" in ci_raw
    assert "$${ENV_DEV_JSON:-}" in ci_raw

    rel_raw = (tmp_path / "cloudbuild-release.yaml").read_text(encoding="utf-8")
    rel_data = yaml.safe_load(rel_raw)
    assert "availableSecrets" not in rel_data
    assert rel_data["substitutions"]["_TAG_NAME"] == ""
    assert "BUILT_IN_TAG=$TAG_NAME" in rel_raw
    assert "ENV_QA_JSON" in rel_raw
    assert "ENV_PROD_JSON" in rel_raw
    assert "--allow-protected" in rel_raw
    assert "--with-lock" in rel_raw
    assert "--on-console-diff=fail" in rel_raw
    assert "--fail-if-version-exists" in rel_raw

    # Targets validate cleanly
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    for env in ("dev", "qa", "prod"):
        _, errors, _ = validate_target(env)
        assert errors == []


def test_scaffold_gitops_repo_rejects_unknown_provider(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported provider"):
        scaffold_gitops_repo(tmp_path, provider="bitbucket")


def test_scaffold_gitops_repo_rejects_unknown_model(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unsupported model"):
        scaffold_gitops_repo(tmp_path, model="gitflow")


def test_scaffold_gitops_repo_day1_extras_default_tags_model(
    tmp_path: Path,
) -> None:
    """Verify PR title lint, bump-version.py, contracts docs, and cxaslint.yaml."""
    scaffold_gitops_repo(
        tmp_path,
        provider="github",
        model="tags",
        project_id="my-proj",
        location="us",
    )

    # Contracts starter & commented cxaslint.yaml
    assert (tmp_path / "docs" / "contracts" / "README.md").is_file()
    assert (tmp_path / "docs" / "contracts" / "_template.md").is_file()
    lint_cfg_path = tmp_path / "cxaslint.yaml"
    assert lint_cfg_path.is_file()
    lint_data = yaml.safe_load(lint_cfg_path.read_text(encoding="utf-8"))
    assert lint_data["app_dir"] == "src/agent"
    assert not lint_data.get("require_agent_contracts")
    assert not lint_data.get("allowed_variable_prefixes")

    # bump-version.py is executable; promote.sh / cxas_promote.yml absent in tags
    bump = tmp_path / "scripts" / "bump-version.py"
    assert bump.is_file()
    assert os.access(bump, os.X_OK)
    assert not (tmp_path / "scripts" / "promote.sh").exists()
    assert not (
        tmp_path / ".github" / "workflows" / "cxas_promote.yml"
    ).exists()

    # PR title lint job present in cxas_ci.yml
    ci_data = yaml.safe_load(
        (tmp_path / ".github" / "workflows" / "cxas_ci.yml").read_text(
            encoding="utf-8"
        )
    )
    assert "pr-title-lint" in ci_data["jobs"]
    assert ci_data["jobs"]["pr-title-lint"]["permissions"] == {
        "contents": "read"
    }


def test_scaffold_gitops_repo_branches_model_all_providers(
    tmp_path: Path,
) -> None:
    """Verify --model branches scaffolds promote.sh + weekly workflow per provider."""
    # 1. GitHub
    gh_dir = tmp_path / "gh"
    scaffold_gitops_repo(gh_dir, provider="github", model="branches")
    promote_sh = gh_dir / "scripts" / "promote.sh"
    assert promote_sh.is_file()
    assert os.access(promote_sh, os.X_OK)
    syntax = subprocess.run(
        ["bash", "-n", str(promote_sh)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert syntax.returncode == 0, syntax.stderr

    wf_path = gh_dir / ".github" / "workflows" / "cxas_promote.yml"
    assert wf_path.is_file()
    wf_data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    assert wf_data["permissions"] == {
        "contents": "read",
        "pull-requests": "write",
    }
    on_block = wf_data.get("on", wf_data.get(True))
    assert on_block["schedule"] == [{"cron": "0 9 * * 1"}]
    for step in wf_data["jobs"]["promote"]["steps"]:
        uses = step.get("uses")
        if uses:
            assert _SHA_RE.search(uses), f"Action not SHA-pinned: {uses}"
            if uses.startswith("actions/checkout@"):
                assert step.get("with", {}).get("persist-credentials") is False
    assert "gh pr create" in wf_path.read_text(encoding="utf-8")

    # 2. GitLab
    gl_dir = tmp_path / "gl"
    scaffold_gitops_repo(gl_dir, provider="gitlab", model="branches")
    assert (gl_dir / "scripts" / "promote.sh").is_file()
    gl_data = yaml.safe_load(
        (gl_dir / ".gitlab-ci.yml").read_text(encoding="utf-8")
    )
    assert "mr-title-lint" in gl_data
    assert "promote-dev-to-qa" in gl_data
    promote = gl_data["promote-dev-to-qa"]
    assert promote["stage"] == "release"
    assert promote["rules"] == [
        {"if": '$CI_PIPELINE_SOURCE == "schedule" && $CXAS_JOB == "promote"'}
    ]
    assert "python" not in promote["image"]
    assert any(
        "git" in cmd and "glab" in cmd for cmd in promote["before_script"]
    )
    assert promote["variables"]["GIT_DEPTH"] == "0"
    assert (
        gl_data["nightly_workspace_cleanup"]["rules"][0]["if"]
        != promote["rules"][0]["if"]
    )

    # 3. SSM / Cloud Build
    ssm_dir = tmp_path / "ssm"
    scaffold_gitops_repo(ssm_dir, provider="ssm", model="branches")
    assert (ssm_dir / "scripts" / "promote.sh").is_file()
    cb_ci = yaml.safe_load(
        (ssm_dir / "cloudbuild-ci.yaml").read_text(encoding="utf-8")
    )
    assert "_PR_TITLE" in cb_ci["substitutions"]
    assert any(s.get("id") == "pr-title-lint" for s in cb_ci["steps"])

    cb_promote_path = ssm_dir / "cloudbuild-promote.yaml"
    assert cb_promote_path.is_file()
    cb_promote_raw = cb_promote_path.read_text(encoding="utf-8")
    cb_promote = yaml.safe_load(cb_promote_raw)
    assert cb_promote["substitutions"]["_SOURCE_BRANCH"] == "dev"
    assert cb_promote["substitutions"]["_TARGET_BRANCH"] == "qa"
    assert "$${SRC}" in cb_promote_raw
    assert "$${DST}" in cb_promote_raw


def test_bump_version_script_patch_minor_major_and_apply(
    tmp_path: Path,
) -> None:
    """Run generated scripts/bump-version.py against a real temp git repo."""
    scaffold_gitops_repo(tmp_path, provider="github")
    script = tmp_path / "scripts" / "bump-version.py"

    def _git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip()

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test User")
    (tmp_path / "README.md").write_text("init\n", encoding="utf-8")
    _git("add", "README.md")
    _git("commit", "-m", "fix: initial setup")

    # Patch bump from 0.0.0 -> v0.0.1 and apply tag
    out = subprocess.run(
        [sys.executable, str(script), "--apply"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == "v0.0.1"
    assert _git("tag", "-l", "v0.0.1") == "v0.0.1"

    # Minor bump on feat:
    (tmp_path / "README.md").write_text("feat\n", encoding="utf-8")
    _git("add", "README.md")
    _git("commit", "-m", "feat(billing): add refund flow")
    out = subprocess.run(
        [sys.executable, str(script), "--apply"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == "v0.1.0"
    assert _git("tag", "-l", "v0.1.0") == "v0.1.0"

    # Major bump on feat!:
    (tmp_path / "README.md").write_text("breaking\n", encoding="utf-8")
    _git("add", "README.md")
    _git("commit", "-m", "feat!: remove legacy v1 handoff")
    out = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == "v1.0.0"


# --- Fork-PR guards & pinned cxas-scrapi install (requirements-ci.txt) ---

_ALL_COMBOS = [
    (p, m) for p in ("github", "gitlab", "ssm") for m in ("tags", "branches")
]
_BARE_INSTALL_RE = re.compile(
    r"(uv tool install|pip install)(\s+--?\S+)*\s+cxas-scrapi\b"
)


def _pipeline_files(root: Path) -> list[Path]:
    files = sorted((root / ".github" / "workflows").glob("*.yml"))
    files += sorted(root.glob("cloudbuild-*.yaml"))
    if (root / ".gitlab-ci.yml").exists():
        files.append(root / ".gitlab-ci.yml")
    return files


@pytest.fixture
def mock_cxas_version(monkeypatch: pytest.MonkeyPatch) -> str:
    version = "9.8.7"

    def _fake_version(name: str) -> str:
        assert name == "cxas-scrapi"
        return version

    monkeypatch.setattr(gitops.importlib_metadata, "version", _fake_version)
    return version


def test_github_pr_gate_splits_lint_and_same_repo_evals(
    tmp_path: Path, mock_cxas_version: str
) -> None:
    scaffold_gitops_repo(tmp_path, provider="github")
    raw = (tmp_path / ".github" / "workflows" / "cxas_ci.yml").read_text(
        encoding="utf-8"
    )
    data = yaml.safe_load(raw)

    # Least privilege: no workflow-wide id-token; only the evals job gets it.
    assert data["permissions"] == {"contents": "read"}
    # No paths filter on pull_request so pr-title-lint never stalls required
    # checks and cxaslint.yaml / docs/contracts/** / requirements-ci.txt all run.
    on_block = data.get("on", data.get(True))
    assert "paths" not in on_block["pull_request"]
    jobs = data["jobs"]
    assert set(jobs) == {"pr-title-lint", "lint", "evals"}
    assert jobs["lint"]["permissions"] == {"contents": "read"}
    assert "id-token" not in jobs["pr-title-lint"]["permissions"]
    assert jobs["evals"]["permissions"] == {
        "contents": "read",
        "id-token": "write",
    }

    # Lint job is credential-free and runs for forks too.
    lint_steps = jobs["lint"]["steps"]
    assert "if" not in jobs["lint"]
    assert not any(
        "google-github-actions/auth" in s.get("uses", "") for s in lint_steps
    )
    assert not any("ci-test" in s.get("run", "") for s in lint_steps)
    assert any("cxas lint" in s.get("run", "") for s in lint_steps)
    notice = next(s for s in lint_steps if s["name"] == "Fork PR notice")
    assert notice["if"] == gitops.GH_FORK_PR
    assert "::notice::Fork PR" in notice["run"]

    # Evals job: same-repo guard, after lint, holds auth + ci-test.
    evals = jobs["evals"]
    assert evals["if"] == gitops.GH_SAME_REPO_PR
    assert (
        evals["if"]
        == "github.event.pull_request.head.repo.full_name == github.repository"
    )
    assert evals["needs"] == "lint"
    uses = [s.get("uses", "") for s in evals["steps"]]
    assert any(u.startswith("google-github-actions/auth@") for u in uses)
    assert any("cxas ci-test" in s.get("run", "") for s in evals["steps"])


def test_github_cleanup_skips_fork_pr_close(
    tmp_path: Path, mock_cxas_version: str
) -> None:
    scaffold_gitops_repo(tmp_path, provider="github")
    data = yaml.safe_load(
        (tmp_path / ".github" / "workflows" / "cxas_cleanup.yml").read_text(
            encoding="utf-8"
        )
    )
    assert data["permissions"] == {"contents": "read"}
    job = data["jobs"]["cleanup"]
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    cond = job["if"]
    assert "github.event_name != 'pull_request'" in cond
    assert gitops.GH_SAME_REPO_PR in cond


def test_gitlab_snapshot_evals_guarded_against_fork_pipelines(
    tmp_path: Path, mock_cxas_version: str
) -> None:
    scaffold_gitops_repo(tmp_path, provider="gitlab")
    gl = yaml.safe_load(
        (tmp_path / ".gitlab-ci.yml").read_text(encoding="utf-8")
    )
    evals_rule = gl["pr_snapshot_evals"]["rules"][0]["if"]
    assert "merge_request_event" in evals_rule
    assert gitops.GL_IN_TARGET_PROJECT in evals_rule
    notice_rule = gl["fork_mr_notice"]["rules"][0]["if"]
    assert gitops.GL_IN_FORK_PROJECT in notice_rule
    # Credential-free lint still runs for every MR.
    assert gl["lint_and_validate"]["rules"][0]["if"] == (
        '$CI_PIPELINE_SOURCE == "merge_request_event"'
    )


@pytest.mark.parametrize(("provider", "model"), _ALL_COMBOS)
def test_all_pipelines_install_pinned_requirements(
    tmp_path: Path, mock_cxas_version: str, provider: str, model: str
) -> None:
    scaffold_gitops_repo(tmp_path, provider=provider, model=model)

    req = (tmp_path / "requirements-ci.txt").read_text(encoding="utf-8")
    pins = [
        ln for ln in req.splitlines() if ln and not ln.lstrip().startswith("#")
    ]
    assert pins == [f"cxas-scrapi=={mock_cxas_version}"]

    files = _pipeline_files(tmp_path)
    assert files
    installs = 0
    for path in files:
        raw = path.read_text(encoding="utf-8")
        assert isinstance(yaml.safe_load(raw), dict), path
        assert not _BARE_INSTALL_RE.search(raw), (
            f"{path.name}: unpinned cxas-scrapi install"
        )
        installs += raw.count("-r requirements-ci.txt")
    assert installs >= 1

    dependabot = tmp_path / ".github" / "dependabot.yml"
    if provider == "github":
        dep = yaml.safe_load(dependabot.read_text(encoding="utf-8"))
        assert dep["version"] == 2
        ecosystems = {u["package-ecosystem"]: u for u in dep["updates"]}
        assert set(ecosystems) == {"pip", "github-actions"}
        assert ecosystems["pip"]["directory"] == "/"
        assert ecosystems["pip"]["schedule"]["interval"] == "weekly"
    else:
        assert not dependabot.exists()


def test_every_install_step_reads_requirements_ci(
    tmp_path: Path, mock_cxas_version: str
) -> None:
    """Each GitHub job / GitLab anchor / Cloud Build step uses the pin file."""
    for provider in ("github", "gitlab", "ssm"):
        root = tmp_path / provider
        scaffold_gitops_repo(root, provider=provider)
        for path in _pipeline_files(root):
            raw = path.read_text(encoding="utf-8")
            n_install = len(re.findall(r"\b(?:uv |)pip install\b", raw))
            n_pinned = raw.count("-r requirements-ci.txt")
            assert n_install == n_pinned, path.name

    gh = (tmp_path / "github" / ".github" / "workflows").glob("*.yml")
    counts = {
        p.name: p.read_text(encoding="utf-8").count(gitops.GH_INSTALL_CMD)
        for p in gh
    }
    assert counts == {
        "cxas_ci.yml": 2,
        "cxas_release.yml": 1,
        "cxas_cleanup.yml": 1,
    }


def test_requirements_ci_respects_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gitops.importlib_metadata, "version", lambda _name: "1.0.0"
    )
    scaffold_gitops_repo(tmp_path, provider="gitlab")
    req = tmp_path / "requirements-ci.txt"
    assert "cxas-scrapi==1.0.0" in req.read_text(encoding="utf-8")

    monkeypatch.setattr(
        gitops.importlib_metadata, "version", lambda _name: "2.0.0"
    )
    scaffold_gitops_repo(tmp_path, provider="gitlab")
    assert "cxas-scrapi==1.0.0" in req.read_text(encoding="utf-8")

    scaffold_gitops_repo(tmp_path, provider="gitlab", force=True)
    assert "cxas-scrapi==2.0.0" in req.read_text(encoding="utf-8")


def test_resolve_version_strips_local_segment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gitops.importlib_metadata, "version", lambda _name: "1.11.0+g1234"
    )
    assert gitops.resolve_cxas_scrapi_version() == "1.11.0"


def test_unknown_version_falls_back_unpinned_with_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _missing(name: str) -> str:
        raise gitops.importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(gitops.importlib_metadata, "version", _missing)
    monkeypatch.delattr("cxas_scrapi.__version__", raising=False)
    with pytest.warns(UserWarning, match="unpinned"):
        scaffold_gitops_repo(tmp_path, provider="ssm")
    req = (tmp_path / "requirements-ci.txt").read_text(encoding="utf-8")
    pins = [ln for ln in req.splitlines() if ln and not ln.startswith("#")]
    assert pins == ["cxas-scrapi"]


def test_unknown_metadata_uses_package_dunder_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cxas_scrapi  # noqa: PLC0415

    def _missing(name: str) -> str:
        raise gitops.importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(gitops.importlib_metadata, "version", _missing)
    monkeypatch.setattr(cxas_scrapi, "__version__", "3.2.1", raising=False)
    assert gitops.resolve_cxas_scrapi_version() == "3.2.1"


def test_github_promote_workflow_prefers_custom_token_with_fallback(
    tmp_path: Path,
    mock_cxas_version: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """cxas_promote.yml prefers CXAS_PROMOTE_TOKEN so cxas_ci.yml triggers."""
    scaffold_gitops_repo(tmp_path, provider="github", model="branches")
    wf_raw = (
        tmp_path / ".github" / "workflows" / "cxas_promote.yml"
    ).read_text(encoding="utf-8")
    wf_data = yaml.safe_load(wf_raw)
    step = next(
        s
        for s in wf_data["jobs"]["promote"]["steps"]
        if s["name"] == "Open promotion PR"
    )
    assert (
        step["env"]["GH_TOKEN"]
        == "${{ secrets.CXAS_PROMOTE_TOKEN || secrets.GITHUB_TOKEN }}"
    )
    assert (
        step["env"]["USING_CUSTOM_TOKEN"]
        == "${{ secrets.CXAS_PROMOTE_TOKEN != '' }}"
    )
    assert "::notice::CXAS_PROMOTE_TOKEN is not set" in step["run"]
    assert "git fetch" not in step["run"]
    assert "gh api" in step["run"]

    # Default qa/prod deployment_id satisfies CES 5-36 char resource ID regex.
    deploy_id_re = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9-_]{4,35}$")
    for env in ("qa", "prod"):
        prof_data = yaml.safe_load(
            (tmp_path / ".cxas" / "targets" / f"{env}.yml").read_text(
                encoding="utf-8"
            )
        )
        dep_id = prof_data["target"]["deployment_id"]
        assert deploy_id_re.match(dep_id), (
            f"Invalid CES deployment_id: {dep_id}"
        )

    # cxas_ci.yml re-runs on PR title edits so pr-title-lint updates.
    ci_data = yaml.safe_load(
        (tmp_path / ".github" / "workflows" / "cxas_ci.yml").read_text(
            encoding="utf-8"
        )
    )
    on_block = ci_data.get("on", ci_data.get(True))
    assert "edited" in on_block["pull_request"]["types"]

    # CLI output mentions CXAS_PROMOTE_TOKEN only for github + branches.
    gitops.init_gitops(
        argparse.Namespace(
            target_dir=str(tmp_path / "cli-branches"),
            provider="github",
            model="branches",
        )
    )
    out_branches = capsys.readouterr().out
    assert "CXAS_PROMOTE_TOKEN" in out_branches

    gitops.init_gitops(
        argparse.Namespace(
            target_dir=str(tmp_path / "cli-tags"),
            provider="github",
            model="tags",
        )
    )
    out_tags = capsys.readouterr().out
    assert "CXAS_PROMOTE_TOKEN" not in out_tags


@pytest.mark.parametrize(("provider", "model"), _ALL_COMBOS)
def test_generated_ci_templates_pass_provider_schema_invariants(
    tmp_path: Path, mock_cxas_version: str, provider: str, model: str
) -> None:
    """Validate generated CI YAML beyond yaml.safe_load() for provider schemas."""
    scaffold_gitops_repo(tmp_path, provider=provider, model=model)

    if provider == "github":
        for wf_path in sorted(
            (tmp_path / ".github" / "workflows").glob("*.yml")
        ):
            data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
            top_env = data.get("env") or {}
            for k, v in top_env.items():
                assert "${{ secrets." not in str(v), (
                    f"{wf_path.name}: top-level env.{k} uses forbidden secrets context"
                )
        rel_raw = (
            tmp_path / ".github" / "workflows" / "cxas_release.yml"
        ).read_text(encoding="utf-8")
        assert "--allow-protected" in rel_raw
        assert "ENV_JSON" in rel_raw
        ci_raw = (tmp_path / ".github" / "workflows" / "cxas_ci.yml").read_text(
            encoding="utf-8"
        )
        assert "ENV_DEV_JSON" in ci_raw
        assert "--env-file envs/env-dev.json" in ci_raw

    elif provider == "gitlab":
        gl_raw = (tmp_path / ".gitlab-ci.yml").read_text(encoding="utf-8")
        gl_data = yaml.safe_load(gl_raw)
        for job_name, job_cfg in gl_data.items():
            if not isinstance(job_cfg, dict):
                continue
            if "rules" in job_cfg:
                assert "when" not in job_cfg, (
                    f".gitlab-ci.yml job '{job_name}' mixes job-level 'when' with 'rules'"
                )
        assert gl_data["release_prod"]["rules"][0]["when"] == "manual"
        assert "--allow-protected" in gl_raw
        assert "--env-file envs/env-dev.json" in gl_raw

    elif provider == "ssm":
        for cb_path in sorted(tmp_path.glob("cloudbuild-*.yaml")):
            cb_data = yaml.safe_load(cb_path.read_text(encoding="utf-8"))
            for step in cb_data.get("steps", []):
                if step.get("entrypoint") == "bash":
                    for arg in step.get("args", []):
                        assert "${_" not in str(arg), (
                            f"{cb_path.name} step {step.get('id')}: unescaped "
                            "Cloud Build substitution inside bash -c"
                        )


def test_bump_version_handles_zero_commits_rc_tags_and_prose_body(
    tmp_path: Path,
) -> None:
    """bump-version.py handles 0 new commits, non-SemVer tags, and prose body."""
    scaffold_gitops_repo(tmp_path, provider="github")
    script = tmp_path / "scripts" / "bump-version.py"

    def _git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip()

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test User")
    (tmp_path / "README.md").write_text("v1\n", encoding="utf-8")
    _git("add", "README.md")
    _git("commit", "-m", "fix: initial")
    _git("tag", "-a", "v1.0.0", "-m", "Release v1.0.0")
    # Non-SemVer tag on same commit must not crash bump-version.py
    _git("tag", "-a", "v1.0.0-rc.1", "-m", "RC")

    # 0 commits since v1.0.0 returns v1.0.0 without bumping
    out0 = subprocess.run(
        [sys.executable, str(script), "--apply"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out0.stdout.strip() == "v1.0.0"

    # Mentioning "BREAKING CHANGE" in body prose (not footer) is a patch bump
    (tmp_path / "README.md").write_text("v2\n", encoding="utf-8")
    _git("add", "README.md")
    _git(
        "commit",
        "-m",
        "fix: clarify docs",
        "-m",
        "Note: this is not a BREAKING CHANGE in the API.",
    )
    out_prose = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out_prose.stdout.strip() == "v1.0.1"

    # Real footer "BREAKING CHANGE: ..." triggers major bump
    (tmp_path / "README.md").write_text("v3\n", encoding="utf-8")
    _git("add", "README.md")
    _git(
        "commit",
        "-m",
        "refactor: drop old endpoint",
        "-m",
        "BREAKING CHANGE: removed /v1 endpoint",
    )
    out_major = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out_major.stdout.strip() == "v2.0.0"


def test_scaffold_second_run_returns_empty_written_list(tmp_path: Path) -> None:
    """Second scaffold with force=False must not report unchanged .gitignore."""
    first = scaffold_gitops_repo(tmp_path, provider="github")
    assert first
    second = scaffold_gitops_repo(tmp_path, provider="github", force=False)
    assert second == []


def test_promote_script_uses_explicit_refspecs_and_gitlab_guards(
    tmp_path: Path,
) -> None:
    """scripts/promote.sh uses explicit fetch refspecs and glab --yes/idempotency."""
    scaffold_gitops_repo(tmp_path, provider="gitlab", model="branches")
    raw = (tmp_path / "scripts" / "promote.sh").read_text(encoding="utf-8")
    assert (
        "+refs/heads/${SOURCE_BRANCH}:refs/remotes/origin/${SOURCE_BRANCH}"
        in raw
    )
    assert "git fetch origin --" in raw
    assert "glab mr list" in raw
    assert "glab mr list --state" not in raw
    assert "glab mr create --yes" in raw
    assert "git remote get-url origin" in raw
