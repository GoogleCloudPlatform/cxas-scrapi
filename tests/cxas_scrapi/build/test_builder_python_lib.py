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

"""Builder and CLI integration tests for ``python_lib/`` bundling."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

from cxas_scrapi.build import builder as builder_mod
from cxas_scrapi.build.builder import (
    MAX_TOTAL_ARCHIVE_BYTES,
    BuildError,
    BuildReport,
    build_all,
    build_app,
)
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME, BuildManifest
from cxas_scrapi.core.python_bundler import (
    BUNDLE_START_MARKER,
    bundle_python_lib,
)
from tests.cxas_scrapi.build_fixtures import write_file

PYTHON_LIB_BRAND_NAME = "Brand X"
_CB_1_REL = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"
_GUARDRAIL_PY_REL = "guardrails/pii_guard/python_code.py"


def _zip_names(zp: Path | None) -> set[str]:
    assert zp is not None
    with zipfile.ZipFile(zp, "r") as zf:
        return set(zf.namelist())


def _zip_read(zp: Path | None, member: str) -> str:
    assert zp is not None
    with zipfile.ZipFile(zp, "r") as zf:
        return zf.read(member).decode("utf-8")


def _zip_total_bytes(zp: Path | None) -> int:
    assert zp is not None
    with zipfile.ZipFile(zp, "r") as zf:
        return sum(info.file_size for info in zf.infolist())


def _run_build_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[3]
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(repo_root / "src")
    env["CXAS_EXPERIMENTAL_PROFILES"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "cxas_scrapi.cli.main", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _assert_no_python_lib_in_zip(zp: Path | None) -> set[str]:
    names = _zip_names(zp)
    assert not any(
        n.startswith(("python_lib/", "agent/python_lib/")) for n in names
    )
    return names


def _exec_bundled_run(source: str) -> Any:
    ns: Any = {}
    exec(source, ns)
    return ns["run"]()


def _build_profile(
    core: Path,
    manifests: Path,
    out: Path,
    *,
    profile: str = "brand_x",
    channel: str = "WEB",
    native_python_env: bool = False,
) -> BuildReport:
    return build_app(
        core,
        manifests,
        profile,
        channel,
        "prod",
        out,
        package_zip=True,
        native_python_env=native_python_env,
    )


def _write_ws(
    tmp_path: Path, core_files: dict[str, Any], manifest_files: dict[str, Any]
) -> tuple[Path, Path]:
    core, manifests = tmp_path / "core", tmp_path / "manifests"
    (core.parent / ".git").mkdir(parents=True, exist_ok=True)
    write_file(core.parent / "envs/prod/config.yaml", "{}\n")
    for root, files in ((core, core_files), (manifests, manifest_files)):
        for rel, body in files.items():
            write_file(root / rel, body)
    return core, manifests


def _make_python_lib_build_workspace(
    tmp_path: Path, *, display_name: str = 'O\'Brien "Café"\nLine2 — 日本語'
) -> tuple[Path, Path]:
    core_files: dict[str, Any] = {
        "python_lib/__init__.py": "",
        "python_lib/branding.py": (
            f'from __future__ import annotations\nBRAND_NAME = "{PYTHON_LIB_BRAND_NAME}"\n'
            'def greet(user: str) -> str: return f"Welcome to {BRAND_NAME}, {user}!"\n'
        ),
        "python_lib/web_only.py": 'WIDGET = "rich_card"\n',
        _CB_1_REL: (
            "from __future__ import annotations\n"
            "from python_lib.branding import greet as brand_greet\n"
            "import python_lib.web_only\n"
            'def run() -> tuple[str, str]: return (python_lib.web_only.WIDGET, brand_greet("Alice"))\n'
        ),
        "agents/root_agent/root_agent.json": {"displayName": "root_agent"},
        "agents/root_agent/instruction.txt": "Hi @@profile.display_name@@.\n",
        "app.json": {
            "displayName": "App @@profile.profile_id@@",
            "rootAgent": "root_agent",
            "variableDeclarations": [
                {
                    "name": "feature_flag",
                    "schema": {"type": "BOOLEAN", "default": "$env_var"},
                },
                {
                    "name": "api_host",
                    "schema": {"type": "STRING", "default": "$env_var"},
                },
            ],
            "loggingSettings": {
                "bigqueryExportSettings": {"enabled": "$env_var"}
            },
        },
        "environment.json": {
            "app": {
                "variableDeclarations": [
                    {"name": "feature_flag", "schema": {"default": True}},
                    {
                        "name": "api_host",
                        "schema": {"default": "api.prod.example.com"},
                    },
                ],
                "loggingSettings": {
                    "bigqueryExportSettings": {"enabled": "true"}
                },
            }
        },
    }
    manifest_files = {
        "profiles/brand_x/identity.yaml": yaml.safe_dump(
            {"profile_id": "brand_x", "display_name": display_name}
        ),
        "profiles/brand_x/channel_policy.yaml": (
            "profile_id: brand_x\nchannels:\n"
            "  WEB:\n    supported_modalities: [TEXT]\n"
            "  VOICE_TELEPHONY:\n    supported_modalities: [AUDIO]\n"
        ),
    }
    return _write_ws(tmp_path, core_files, manifest_files)


def _make_brand_a_workspace(tmp_path: Path) -> tuple[Path, Path, str]:
    entrypoint = (
        "import python_lib.guards\n"
        "def before_model_callback(cb, llm_request): return python_lib.guards.check()\n"
    )
    core_dir, manifests = _write_ws(
        tmp_path,
        {
            "python_lib/guards.py": 'PROFILE = "@@profile.profile_id@@"\ndef check(): return PROFILE\n',
            _CB_1_REL: entrypoint,
            "agents/root_agent/root_agent.json": {"displayName": "root_agent"},
            "agents/root_agent/instruction.txt": "Hi.",
            "app.json": {"displayName": "App", "rootAgent": "root_agent"},
        },
        {
            "profiles/brand_a/identity.yaml": "profile_id: brand_a\ndisplay_name: Brand A\n",
            "profiles/brand_a/channel_policy.yaml": (
                "profile_id: brand_a\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n"
            ),
        },
    )
    return core_dir, manifests, entrypoint


def _add_python_guardrail(core_dir: Path, code: str) -> None:
    write_file(
        core_dir / "guardrails/pii_guard/pii_guard.json",
        {
            "displayName": "pii_guard",
            "codeCallback": {
                "beforeModelCallback": {"pythonCode": _GUARDRAIL_PY_REL}
            },
        },
    )
    write_file(core_dir / _GUARDRAIL_PY_REL, code)


def _cli_build_profile(
    core: Path, manifests: Path, out: Path, *extra: str
) -> subprocess.CompletedProcess[str]:
    cmd = [
        "build",
        "--core-dir",
        str(core),
        "--manifests-dir",
        str(manifests),
        "--profile",
        "brand_x",
        "--channel",
        "WEB",
        "--env",
        "prod",
        "--out",
        str(out),
        *extra,
    ]
    return _run_build_cli(cmd)


def test_cli_build_native_python_env_flag_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    args = ["build", "--core-dir", "c", "--manifests-dir", "m", "--env", "prod"]
    parsed = get_parser().parse_args(
        [*args, "--out", "o", "--all", "--native-python-env"]
    )
    assert parsed.native_python_env


def test_build_app_bundles_shared_python_inline(tmp_path: Path) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    out = tmp_path / "dist_bundled"
    rep = _build_profile(core_dir, manifests, out, profile="brand_a")
    assert BUNDLE_START_MARKER in (out / _CB_1_REL).read_text("utf-8")
    _assert_no_python_lib_in_zip(rep.zip_path)
    assert BUNDLE_START_MARKER in _zip_read(rep.zip_path, f"agent/{_CB_1_REL}")


@pytest.mark.usefixtures("isolated_python_lib")
def test_build_app_bundles_python_lib_into_guardrail_callback(
    tmp_path: Path,
) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    _add_python_guardrail(
        core_dir,
        "import python_lib.guards\n"
        "def run(): return python_lib.guards.check()\n",
    )
    rep = _build_profile(
        core_dir, manifests, tmp_path / "dist", profile="brand_a"
    )
    zipped = _zip_read(rep.zip_path, f"agent/{_GUARDRAIL_PY_REL}")
    assert BUNDLE_START_MARKER in zipped
    assert _exec_bundled_run(zipped) == "@@profile.profile_id@@"


def test_build_app_rejects_unresolved_python_lib_import_in_guardrail(
    tmp_path: Path,
) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    _add_python_guardrail(
        core_dir, "import python_lib.missing_mod\ndef run(): return 1\n"
    )
    with pytest.raises(BuildError, match=r"python_lib\.missing_mod"):
        _build_profile(
            core_dir, manifests, tmp_path / "dist", profile="brand_a"
        )


def test_build_app_native_python_env_mode(tmp_path: Path) -> None:
    core_dir, manifests, entrypoint = _make_brand_a_workspace(tmp_path)
    write_file(core_dir / "pythonEnvFiles/requirements.txt", "")
    out = tmp_path / "dist_native"
    rep = _build_profile(
        core_dir, manifests, out, profile="brand_a", native_python_env=True
    )
    assert (out / _CB_1_REL).read_text("utf-8") == entrypoint
    names = _assert_no_python_lib_in_zip(rep.zip_path)
    assert not any(
        n.startswith(("pythonEnvFiles/", "agent/pythonEnvFiles/"))
        for n in names
    )
    assert _zip_read(rep.zip_path, f"agent/{_CB_1_REL}") == entrypoint
    assert (
        "pythonEnvFiles/ is not packaged into ZIP archives under "
        "--native-python-env; upload pythonEnvFiles/ separately."
    ) in rep.warnings


def test_build_app_native_python_env_requires_python_env_files(
    tmp_path: Path,
) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    with pytest.raises(BuildError, match="no pythonEnvFiles/ directory"):
        _build_profile(
            core_dir,
            manifests,
            tmp_path / "dist_native",
            profile="brand_a",
            native_python_env=True,
        )


def test_build_app_zip_archive_32mib_exact_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MAX_TOTAL_ARCHIVE_BYTES == 32 * 1024 * 1024
    core, manifests = _make_python_lib_build_workspace(tmp_path)
    probe_rep = _build_profile(core, manifests, tmp_path / "probe")
    exact_bytes = _zip_total_bytes(probe_rep.zip_path)

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", exact_bytes)
    ok_rep = _build_profile(core, manifests, tmp_path / "exact_ok")
    assert ok_rep.zip_path is not None
    assert ok_rep.zip_path.is_file()

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", exact_bytes - 1)
    with pytest.raises(BuildError, match="exceeds total archive budget"):
        _build_profile(core, manifests, tmp_path / "over_limit")


def test_build_all_distribution_zip_enforces_max_archive_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core, manifests, _entrypoint = _make_brand_a_workspace(tmp_path)
    write_file(
        tmp_path / "envs/prod/config.yaml",
        "distributions:\n"
        "  brand_a:\n"
        "    app_id: brand-a-app\n"
        "    manifests:\n"
        "      - manifests/profiles/brand_a/identity.yaml\n"
        "      - manifests/profiles/brand_a/channel_policy.yaml\n"
        "    deployments:\n"
        "      web:\n"
        "        channel: WEB\n"
        "        deployment_id: dep-web\n"
        "        modality: TEXT\n",
    )
    probe_reps = build_all(
        core,
        manifests,
        tmp_path / "probe",
        "prod",
        package_zip=True,
        project_root=tmp_path,
    )
    final_bytes = _zip_total_bytes(probe_reps[0].zip_path)

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", final_bytes)
    ok_reps = build_all(
        core,
        manifests,
        tmp_path / "exact_ok",
        "prod",
        package_zip=True,
        project_root=tmp_path,
    )
    assert ok_reps[0].zip_path is not None
    assert ok_reps[0].zip_path.is_file()

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", final_bytes - 1)
    with pytest.raises(BuildError, match="exceeds total archive budget"):
        build_all(
            core,
            manifests,
            tmp_path / "over_limit",
            "prod",
            package_zip=True,
            project_root=tmp_path,
        )


@pytest.mark.usefixtures("isolated_python_lib")
def test_build_bundles_python_lib_into_zip_entrypoint_and_executes(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path)
    out_web = tmp_path / "dist_web"
    rep_web = _build_profile(core, manifests, out_web, channel="WEB")
    rep_voice = _build_profile(
        core, manifests, tmp_path / "dist_voice", channel="VOICE_TELEPHONY"
    )
    _assert_no_python_lib_in_zip(rep_web.zip_path)
    web_cb = _zip_read(rep_web.zip_path, f"agent/{_CB_1_REL}")
    assert BUNDLE_START_MARKER in web_cb
    assert "'python_lib.web_only'" in web_cb
    assert _exec_bundled_run(web_cb) == (
        "rich_card",
        f"Welcome to {PYTHON_LIB_BRAND_NAME}, Alice!",
    )
    # Python sources are copied verbatim (no channel tree-shaking inside .py),
    # so the voice build carries the same bundle closure.
    assert _zip_read(rep_voice.zip_path, f"agent/{_CB_1_REL}") == web_cb

    manifest = BuildManifest.load_json(out_web / BUILD_MANIFEST_FILENAME)
    assert manifest.python_lib is not None
    assert (
        manifest.python_lib.present,
        manifest.python_lib.native_python_env,
        [rel for rel, _ in manifest.python_lib.entrypoints],
    ) == (True, False, [_CB_1_REL])


def test_build_zip_with_python_lib_env_var_booleans_and_determinism(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path)
    rep1 = _build_profile(core, manifests, tmp_path / "out1")
    rep2 = _build_profile(core, manifests, tmp_path / "out2")
    assert rep1.zip_path is not None
    assert rep2.zip_path is not None
    sha1 = hashlib.sha256(rep1.zip_path.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(rep2.zip_path.read_bytes()).hexdigest()
    assert sha1 == sha2

    app_cfg = json.loads(_zip_read(rep1.zip_path, "agent/app.json"))
    enabled = app_cfg["loggingSettings"]["bigqueryExportSettings"]["enabled"]
    decls = {
        d["name"]: d["schema"]["default"]
        for d in app_cfg["variableDeclarations"]
    }
    assert json.dumps(enabled) == "true"
    assert json.dumps(decls["feature_flag"]) == "true"
    assert decls["api_host"] == "api.prod.example.com"


def test_cli_build_native_python_env_zip_e2e(tmp_path: Path) -> None:
    r_help = _run_build_cli(["build", "--help"])
    assert r_help.returncode == 0, r_help.stderr
    assert "--native-python-env" in r_help.stdout

    core, manifests = _make_python_lib_build_workspace(tmp_path)
    write_file(core / "pythonEnvFiles/requirements.txt", "")
    out_native = tmp_path / "cli_native"
    r_build = _cli_build_profile(
        core, manifests, out_native, "--native-python-env", "--zip"
    )
    assert r_build.returncode == 0, r_build.stderr
    assert BUNDLE_START_MARKER not in (out_native / _CB_1_REL).read_text(
        "utf-8"
    )

    zips = list(out_native.glob("*.zip"))
    assert len(zips) == 1
    _assert_no_python_lib_in_zip(zips[0])
    assert BUNDLE_START_MARKER not in _zip_read(zips[0], f"agent/{_CB_1_REL}")


def test_build_app_rejects_symlinks_in_core_python_lib(tmp_path: Path) -> None:
    secret = tmp_path / "outside_secret.py"
    secret.write_text(
        "SECRET = 'EXFILTRATED_VIA_BUILD_APP'\n", encoding="utf-8"
    )
    core, manifests = _make_python_lib_build_workspace(tmp_path / "ws")
    os.symlink(secret, core / "python_lib" / "leak.py")
    write_file(
        core
        / "agents/root_agent/before_model_callbacks/cb_leak/python_code.py",
        "import python_lib.leak\ndef run(): return python_lib.leak.SECRET\n",
    )
    with pytest.raises(BuildError, match="Symlinks are not permitted"):
        _build_profile(core, manifests, tmp_path / "dist_leak")


def test_cli_build_non_utf8_python_lib_clean_error(tmp_path: Path) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path / "cli_enc")
    (core / "python_lib" / "bad_enc.py").write_bytes(b"\xff\xfe\x00invalid\n")
    r = _cli_build_profile(core, manifests, tmp_path / "cli_enc_out")
    assert r.returncode != 0
    assert "Traceback" not in r.stderr


@pytest.mark.parametrize(
    ("rel_mod", "bad_src", "native_env"),
    [
        ("branding.py", "def broken_native(:\n    pass\n", True),
        ("unused_broken.py", "def broken_unused(:\n    pass\n", False),
        ("branding.py", "return 1\n", False),
    ],
    ids=["native_syntax_error", "unused_syntax_error", "top_level_return"],
)
def test_build_app_rejects_invalid_python_lib_sources(
    tmp_path: Path, rel_mod: str, bad_src: str, native_env: bool
) -> None:
    core, manifests = _make_python_lib_build_workspace(tmp_path / "ws")
    (core / "python_lib" / rel_mod).write_text(bad_src, "utf-8")
    with pytest.raises(BuildError):
        _build_profile(
            core, manifests, tmp_path / "dist", native_python_env=native_env
        )


def test_build_app_rejects_cross_profile_leak_in_python_lib(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(
        tmp_path / "ws_leak", display_name="Alpha Bank"
    )
    write_file(
        manifests / "profiles/brand_y/identity.yaml",
        "profile_id: brand_y\ndisplay_name: Beta Bank\n"
        "profile_variables:\n  legal_entity: Beta Financial Corp\n",
    )
    write_file(
        manifests / "profiles/brand_y/channel_policy.yaml",
        "profile_id: brand_y\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n",
    )
    write_file(
        core / "python_lib/branding.py",
        'def greet(user: str) -> str: return "Welcome to Beta Financial Corp"\n',
    )
    with pytest.raises(BuildError, match="leaked identity value"):
        _build_profile(core, manifests, tmp_path / "dist_leak")


def test_build_app_rejects_undeclared_brand_var_in_python_lib(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(
        tmp_path / "ws_undeclared"
    )
    write_file(
        core / "python_lib/branding.py",
        "def greet(ctx) -> str:\n"
        '    return ctx.get_variable("profile_undeclared_key")\n',
    )
    with pytest.raises(BuildError, match="undeclared profile variable"):
        _build_profile(core, manifests, tmp_path / "dist_undeclared")
    write_file(
        core / "python_lib/branding.py",
        "def greet(ctx) -> str:\n"
        '    p = ctx.get_variable("profile")\n'
        '    return p["lexicon"]["missing_key"]\n',
    )
    with pytest.raises(BuildError, match=r"profile\.lexicon\.missing_key"):
        _build_profile(core, manifests, tmp_path / "dist_undeclared_nested")


def test_build_app_prebundled_without_python_lib_records_manifest_summary(
    tmp_path: Path,
) -> None:
    core_dir, manifests, _entrypoint = _make_brand_a_workspace(tmp_path / "src")
    pre_report = bundle_python_lib(core_dir)
    shutil.rmtree(core_dir / "python_lib")
    out = tmp_path / "dist_prebundled"
    _build_profile(core_dir, manifests, out, profile="brand_a")
    manifest = BuildManifest.load_json(out / BUILD_MANIFEST_FILENAME)
    assert manifest.python_lib is not None
    assert not manifest.python_lib.present
    assert not manifest.python_lib.native_python_env
    assert manifest.python_lib.entrypoints == (
        (_CB_1_REL, pre_report.bundled_bytes[_CB_1_REL]),
    )


def test_build_app_scopes_python_lib_validation_to_surviving_agents(
    tmp_path: Path,
) -> None:
    beta_cb = "agents/beta_agent/before_model_callbacks/cb_beta/python_code.py"
    core, manifests = _write_ws(
        tmp_path / "ws_pruned",
        {
            "python_lib/common.py": "def ok(): return 'ok'\n",
            "python_lib/beta_only.py": (
                'LEGAL = "Beta Financial Corp"\n'
                'def secret(ctx): return ctx.get_variable("profile_beta_only")\n'
            ),
            _CB_1_REL: "import python_lib.common\ndef run(): return python_lib.common.ok()\n",
            beta_cb: "import python_lib.beta_only\ndef run(ctx): return python_lib.beta_only.secret(ctx)\n",
            "agents/root_agent/root_agent.json": {"displayName": "root_agent"},
            "agents/root_agent/instruction.txt": "Hi.",
            "agents/beta_agent/beta_agent.json": {"displayName": "beta_agent"},
            "agents/beta_agent/instruction.txt": "Beta.",
            "app.json": {"displayName": "App", "rootAgent": "root_agent"},
        },
        {
            "profiles/brand_a/identity.yaml": "profile_id: brand_a\ndisplay_name: Alpha Bank\n",
            "profiles/brand_a/channel_policy.yaml": (
                "profile_id: brand_a\nchannels:\n"
                "  WEB:\n    supported_modalities: [TEXT]\n    disabled_agents: [beta_agent]\n"
                "  VOICE_TELEPHONY:\n    supported_modalities: [AUDIO]\n"
            ),
            "profiles/brand_b/identity.yaml": (
                "profile_id: brand_b\ndisplay_name: Beta Bank\n"
                "profile_variables:\n  legal_entity: Beta Financial Corp\n"
            ),
            "profiles/brand_b/channel_policy.yaml": (
                "profile_id: brand_b\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n"
            ),
        },
    )
    rep_a = _build_profile(
        core, manifests, tmp_path / "dist_a_web", profile="brand_a"
    )
    assert rep_a.zip_path is not None

    with pytest.raises(BuildError, match="undeclared profile variable"):
        _build_profile(
            core, manifests, tmp_path / "dist_b_web", profile="brand_b"
        )

    write_file(
        core / "python_lib/beta_only.py",
        'LEGAL = "Beta Financial Corp"\ndef secret(ctx): return LEGAL\n',
    )
    rep_a_pruned = _build_profile(
        core, manifests, tmp_path / "dist_a_web_leak_ok", profile="brand_a"
    )
    assert rep_a_pruned.zip_path is not None

    with pytest.raises(BuildError, match="leaked identity value"):
        _build_profile(
            core,
            manifests,
            tmp_path / "dist_a_voice_leak",
            profile="brand_a",
            channel="VOICE_TELEPHONY",
        )


def test_build_app_prebundled_without_python_lib_rejects_undeclared_brand_var(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_build_workspace(
        tmp_path / "ws_prebundled_var"
    )
    write_file(
        core / "python_lib/branding.py",
        "def greet(ctx) -> str:\n"
        '    return ctx.get_variable("profile_undeclared_prebundled")\n',
    )
    bundle_python_lib(core)
    shutil.rmtree(core / "python_lib")
    with pytest.raises(BuildError, match="undeclared profile variable"):
        _build_profile(core, manifests, tmp_path / "dist_prebundled_var")


@pytest.mark.parametrize(
    "leaked_value",
    ["Café Financial Corp", "O'Brien Bank"],
    ids=["non_ascii", "quote_escaped"],
)
def test_build_app_prebundled_without_python_lib_rejects_escaped_identity_leak(
    tmp_path: Path, leaked_value: str
) -> None:
    core, manifests = _make_python_lib_build_workspace(
        tmp_path / "ws_prebundled_leak", display_name="Alpha Bank"
    )
    write_file(
        manifests / "profiles/brand_y/identity.yaml",
        yaml.safe_dump(
            {
                "profile_id": "brand_y",
                "display_name": "Beta Bank",
                "profile_variables": {"legal_entity": leaked_value},
            }
        ),
    )
    write_file(
        manifests / "profiles/brand_y/channel_policy.yaml",
        "profile_id: brand_y\nchannels:\n  WEB:\n    supported_modalities: [TEXT]\n",
    )
    write_file(
        core / "python_lib/branding.py",
        f'def greet(user: str) -> str: return "Welcome to {leaked_value}"\n',
    )
    bundle_python_lib(core)
    shutil.rmtree(core / "python_lib")
    assert leaked_value not in (core / _CB_1_REL).read_text("utf-8")
    with pytest.raises(BuildError, match="leaked identity value"):
        _build_profile(core, manifests, tmp_path / "dist_prebundled_leak")
