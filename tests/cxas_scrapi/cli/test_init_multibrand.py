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

"""Tests for `cxas init --template multibrand` and full offline E2E pipeline."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from typing import TYPE_CHECKING

import pytest

from cxas_scrapi.build.builder import build_all
from cxas_scrapi.build.manifests import load_manifests
from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli.init_multibrand import init_multibrand_template
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.utils import linter
from cxas_scrapi.utils.envs import load_env
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES
from tests.cxas_scrapi.cli.cli_helpers import run_cxas_cli

if TYPE_CHECKING:
    from pathlib import Path

_EXP = {"CXAS_EXPERIMENTAL_PROFILES": "1"}
_FILES = (
    "README.md",
    "core/app.json",
    "core/global_instruction.txt",
    "manifests/profiles/brand_alpha/identity.yaml",
    "manifests/profiles/brand_beta/identity.yaml",
    "manifests/locales/content_blocks.yaml",
    "envs/dev/config.yaml",
    "envs/dev/environment.json",
    "envs/prod/config.yaml",
    "envs/prod/environment.json",
)


def _lint(bundle: Path) -> linter.LintReport:
    cfg = linter.LintConfig.load(bundle)
    disc = linter.Discovery(bundle / cfg.app_dir, bundle / cfg.evals_dir)
    rep = linter.LintReport()
    ctx = linter.build_context(bundle, cfg, disc)
    linter.run_rules(linter.build_registry(), cfg, ctx, disc, rep)
    return rep


def _init_ns(
    target: Path, tpl: str = "default", force: bool = False
) -> argparse.Namespace:
    kw = {"target_dir": str(target), "template": tpl, "force": force}
    return argparse.Namespace(**kw, no_input=True)


def _run_init(proj: Path, *extra: str) -> tuple[int, str, str]:
    argv = ["init", "--template", "multibrand", "--target-dir", str(proj)]
    p = run_cxas_cli([*argv, "--no-input", *extra], env=_EXP)
    return p.returncode, p.stdout, p.stderr


def test_init_default_template_preserves_skills(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CXAS_EXPERIMENTAL_PROFILES", raising=False)
    sroot = tmp_path / "prefix/share/cxas-scrapi/skills"
    sroot.mkdir(parents=True)
    (sroot / "AGENTS.md").write_text("# Skills\n", "utf-8")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "prefix"))
    for kind in ("real", "sym"):
        real = tmp_path / f"dir_{kind}"
        real.mkdir()
        target = tmp_path / f"link_{kind}" if kind == "sym" else real
        if kind == "sym":
            target.symlink_to(real)
        cli_app.app_init(_init_ns(target))
        assert (real / "AGENTS.md").read_text("utf-8") == "# Skills\n"
        assert not (real / "manifests").exists()


def test_init_multibrand_cli_overwrite_and_guards(tmp_path: Path) -> None:
    proj = tmp_path / "starter"
    rc, out, err = _run_init(proj)
    assert rc == 0, out + err
    assert all((proj / r).is_file() for r in _FILES)
    assert not (proj / "manifests/envs").exists()
    rm = (proj / "README.md").read_text("utf-8")
    assert "manifests/envs" not in rm
    assert "overrides.yaml" not in rm
    assert "envs/" in rm
    m = load_manifests(proj / "manifests")
    assert sorted(m.profiles) == ["brand_alpha", "brand_beta"]
    assert m.content_blocks is not None
    for b in m.profiles:
        for c in m.policy(b).supported_countries:
            for lang in m.profile(b).settings.languages:
                assert m.content_blocks.blocks_for(b, c, lang)
    cases = (
        ("dev", "multibrand-dev", False, False),
        ("prod", "multibrand-prod", True, True),
    )
    for name, ns, prot, lock in cases:
        e = load_env(name, project_root=proj)
        assert e is not None
        assert (e.namespace, e.protected, e.locked) == (ns, prot, lock)
        assert e.env_file == (proj / f"envs/{name}/environment.json").resolve()
        assert sorted(e.distributions) == ["brand_alpha", "brand_beta"]
        for b in ("brand_alpha", "brand_beta"):
            got = (e.distributions[b].app_id, e.distributions[b].draft_member)
            assert got == (f"{ns}-{b.replace('_', '-')}", "digital_app")
    pe = load_env("prod", project_root=proj)
    assert pe is not None
    assert (pe.gcp.project_id, pe.gcp.location) == ("example-project", "us")
    (proj / "README.md").write_text("custom\n", "utf-8")
    rc, _, err = _run_init(proj)
    assert rc == 1
    assert "already exists" in err
    assert (proj / "README.md").read_text() == "custom\n"
    rc, out, err = _run_init(proj, "--force")
    assert rc == 0, out + err
    assert "cxas init --template multibrand" in (proj / "README.md").read_text()
    sym = tmp_path / "sym"
    sym.symlink_to(proj)
    with pytest.raises(SystemExit) as exc:
        cli_app.app_init(_init_ns(sym, "multibrand", True))
    assert exc.value.code == 1


def test_init_multibrand_helper_lifecycle_and_symlink_entry(
    tmp_path: Path,
) -> None:
    proj, fn = tmp_path / "direct", init_multibrand_template
    assert fn(proj, force=False, no_input=True) == 0
    assert (proj / "envs/dev/config.yaml").is_file()
    assert not (proj / "manifests/envs").exists()
    (proj / "README.md").write_text("keep\n", "utf-8")
    assert fn(proj, force=False, no_input=True) == 1
    assert (proj / "README.md").read_text("utf-8") == "keep\n"
    assert fn(proj, force=True, no_input=True) == 0
    assert "cxas init --template multibrand" in (proj / "README.md").read_text()
    sp, out = tmp_path / "sym_p", tmp_path / "out.md"
    sp.mkdir()
    out.write_text("x\n", "utf-8")
    (sp / "README.md").symlink_to(out)
    assert fn(sp, force=True, no_input=True) == 1


def test_init_multibrand_full_offline_e2e_pipeline(tmp_path: Path) -> None:
    cases = (
        ("dev", "https://dev.api.example.com/"),
        ("prod", "https://api.example.com/"),
    )
    for env_name, prefix in cases:
        proj = tmp_path / f"e2e_{env_name}"
        assert init_multibrand_template(proj, force=False, no_input=True) == 0
        dist = proj / f"dist_{env_name}"
        kw = {"package_zip": True, "project_root": proj}
        reps = build_all(
            proj / "core", proj / "manifests", dist, env_name, **kw
        )
        assert len(reps) == 4
        for r in reps:
            assert r.zip_path is not None
            assert r.zip_path.is_file()
            assert r.zip_sha256 is not None
            env_d = json.loads((r.out_dir / "environment.json").read_text())
            url = env_d["tools"]["lookup_faq"]["openApiTool"]["url"]
            assert url == f"{prefix}{r.profile_id.replace('_', '-')}/faq"
            lr = _lint(r.out_dir)
            assert (lr.errors, lr.warnings) == ([], [])
        assert (dist / "brand_alpha/digital-app/agents").is_dir()
        assert (dist / "brand_beta/voice-telephony/agents").is_dir()


def test_multibrand_readme_build_command_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "starter"
    assert init_multibrand_template(proj, force=False, no_input=True) == 0
    lines = (proj / "README.md").read_text("utf-8").splitlines()
    build_cmd = next(ln.strip() for ln in lines if ln.startswith("cxas build "))
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.chdir(proj)
    args = get_parser().parse_args(shlex.split(build_cmd)[1:])
    args.func(args)
    assert (proj / "dist/brand_alpha/digital-app/app.json").is_file()


def test_multibrand_starter_push_sync_discovers_env_without_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "starter"
    assert init_multibrand_template(proj, force=False, no_input=True) == 0
    build_all(
        proj / "core",
        proj / "manifests",
        proj / "dist",
        "dev",
        package_zip=True,
        project_root=proj,
    )
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.delenv("CXAS_ENV", raising=False)
    seen: list[str] = []
    monkeypatch.setattr(
        cli_app,
        "_dispatch_distribution_sync_push",
        lambda _a, pe, **_kw: seen.append(pe.env.name),
    )
    for cwd, app_dir in ((proj, "dist"), (tmp_path, "./starter/dist")):
        monkeypatch.chdir(cwd)
        argv = [
            "push",
            "--env",
            "dev",
            "--app-dir",
            app_dir,
            "--sync-deployments",
        ]
        assert cli_app.app_push(get_parser().parse_args(argv)) is None
    assert seen == ["dev", "dev"]


def test_global_no_input_preserved_for_init_when_profiles_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    parser = get_parser()
    for argv in (
        ["--no-input", "init"],
        [
            "--no-input",
            "init",
            "--template",
            "multibrand",
            "--target-dir",
            str(tmp_path),
        ],
    ):
        assert parser.parse_args(argv).no_input is True
