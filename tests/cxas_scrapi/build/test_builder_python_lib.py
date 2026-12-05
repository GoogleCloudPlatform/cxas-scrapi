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

"""Integration tests for ``cxas build --bundle-python-lib``."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

from cxas_scrapi.build import builder as builder_mod
from cxas_scrapi.build.builder import (
    BuildError,
    build_all,
    build_app,
)
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BuildManifest,
    ProvenanceKind,
)
from tests.cxas_scrapi.app_fixtures import exec_isolated
from tests.cxas_scrapi.build_fixtures import write_file

_CB_REL = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"
_TOOL_REL = "tools/greet_tool/python_function/python_code.py"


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


def _zip_read(zip_path: Path | None, member: str) -> str:
    assert zip_path is not None
    with zipfile.ZipFile(zip_path) as zf:
        return zf.read(member).decode("utf-8")


def _make_python_lib_workspace(
    tmp_path: Path, *, display_name: str = "Alpha Bank"
) -> tuple[Path, Path]:
    core, manifests = tmp_path / "core", tmp_path / "manifests"
    core_files = (
        ("python_lib/__init__.py", ""),
        (
            "python_lib/branding.py",
            (
                "from __future__ import annotations\n"
                'def greet(user: str) -> str: return f"Welcome, {user}!"\n'
            ),
        ),
        (
            _CB_REL,
            (
                "from python_lib.branding import greet\n"
                'def run() -> str: return greet("Alice")\n'
            ),
        ),
        (
            _TOOL_REL,
            (
                "import python_lib.branding\n"
                'def call() -> str: return python_lib.branding.greet("Bob")\n'
            ),
        ),
        (
            "agents/root_agent/root_agent.json",
            {
                "displayName": "root_agent",
                "beforeModelCallbacks": [{"pythonCode": _CB_REL}],
            },
        ),
        ("agents/root_agent/instruction.txt", "Hi @@profile.display_name@@.\n"),
        (
            "tools/greet_tool/greet_tool.json",
            {
                "displayName": "greet_tool",
                "pythonFunction": {"pythonCode": _TOOL_REL},
            },
        ),
        ("app.json", {"displayName": "App", "rootAgent": "root_agent"}),
    )
    manifest_files = (
        (
            "profiles/brand_a/identity.yaml",
            yaml.safe_dump(
                {"profile_id": "brand_a", "display_name": display_name}
            ),
        ),
        (
            "profiles/brand_a/channel_policy.yaml",
            (
                "profile_id: brand_a\nchannels:\n"
                "  WEB:\n    supported_modalities: [TEXT]\n"
            ),
        ),
        ("envs/prod.yaml", "environment: prod\n"),
    )
    for root, entries in ((core, core_files), (manifests, manifest_files)):
        for rel, body in entries:
            write_file(root / rel, body)
    return core, manifests


def test_build_app_default_skips_bundling(tmp_path: Path) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path)
    orig_cb = (core / _CB_REL).read_text(encoding="utf-8")
    out_default = tmp_path / "dist_default"
    build_app(core, manifests, "brand_a", "WEB", "prod", out_default)
    assert (out_default / _CB_REL).read_text(encoding="utf-8") == orig_cb
    manifest = BuildManifest.load_json(out_default / BUILD_MANIFEST_FILENAME)
    assert manifest.python_lib is None


def test_build_app_bundle_python_lib_packages_and_executes_from_zip(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path)
    out = tmp_path / "dist_bundled"
    rep = build_app(
        core,
        manifests,
        "brand_a",
        "WEB",
        "prod",
        out,
        package_zip=True,
        bundle_python_lib=True,
    )
    assert rep.zip_path is not None
    with zipfile.ZipFile(rep.zip_path) as zf:
        names = set(zf.namelist())
    assert not any(
        n.startswith(("python_lib/", "agent/python_lib/")) for n in names
    )
    cb_src = _zip_read(rep.zip_path, f"agent/{_CB_REL}")
    tool_src = _zip_read(rep.zip_path, f"agent/{_TOOL_REL}")
    assert "_cxas_load_python_lib" in cb_src
    assert exec_isolated(cb_src, "run()") == "Welcome, Alice!"
    assert exec_isolated(tool_src, "call()") == "Welcome, Bob!"

    manifest = BuildManifest.load_json(out / BUILD_MANIFEST_FILENAME)
    assert manifest.python_lib == {
        "present": True,
        "entrypoints": {
            _CB_REL: len(cb_src.encode("utf-8")),
            _TOOL_REL: len(tool_src.encode("utf-8")),
        },
    }


@pytest.mark.parametrize(
    ("case", "extra_manifests", "branding_src", "match"),
    [
        (
            "leak",
            {
                "profiles/brand_b/identity.yaml": (
                    "profile_id: brand_b\ndisplay_name: Beta Bank\n"
                    "legal_entity: Beta Corp\n"
                ),
                "profiles/brand_b/channel_policy.yaml": (
                    "profile_id: brand_b\nchannels:\n"
                    "  WEB:\n    supported_modalities: [TEXT]\n"
                ),
            },
            'def greet(user: str) -> str: return "Welcome to Beta Corp"\n',
            "leaked identity value",
        ),
        (
            "undecl",
            {},
            'def greet(ctx) -> str: return ctx.get_variable("brand.missing_var")\n',
            "undeclared brand variable",
        ),
    ],
)
def test_build_app_bundle_python_lib_rejects_leak_and_undeclared_brand_var(
    tmp_path: Path,
    case: str,
    extra_manifests: dict[str, str],
    branding_src: str,
    match: str,
) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path / case)
    for rel, body in extra_manifests.items():
        write_file(manifests / rel, body)
    write_file(core / "python_lib/branding.py", branding_src)
    with pytest.raises(BuildError, match=match):
        build_app(
            core,
            manifests,
            "brand_a",
            "WEB",
            "prod",
            tmp_path / f"dist_{case}",
            bundle_python_lib=True,
        )


def test_cli_build_bundle_python_lib_e2e_and_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CXAS_EXPERIMENTAL_PROFILES", "1")
    parsed = get_parser().parse_args(
        [
            "build",
            "--core-dir",
            "c",
            "--manifests-dir",
            "m",
            "--env",
            "prod",
            "--out",
            "o",
            "--all",
            "--bundle-python-lib",
        ]
    )
    assert parsed.bundle_python_lib

    r_help = _run_build_cli(["build", "--help"])
    assert r_help.returncode == 0, r_help.stderr
    assert "--bundle-python-lib" in r_help.stdout

    core, manifests = _make_python_lib_workspace(tmp_path)
    out = tmp_path / "cli_out"
    r_build = _run_build_cli(
        [
            "build",
            "--core-dir",
            str(core),
            "--manifests-dir",
            str(manifests),
            "--profile",
            "brand_a",
            "--channel",
            "WEB",
            "--env",
            "prod",
            "--out",
            str(out),
            "--bundle-python-lib",
            "--zip",
        ]
    )
    assert r_build.returncode == 0, r_build.stderr
    zips = list(out.glob("*.zip"))
    assert len(zips) == 1
    assert "_cxas_load_python_lib" in _zip_read(zips[0], f"agent/{_CB_REL}")


def test_build_app_zip_archive_32mib_exact_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path)
    probe = build_app(
        core,
        manifests,
        "brand_a",
        "WEB",
        "prod",
        tmp_path / "probe",
        package_zip=True,
        bundle_python_lib=True,
    )
    assert probe.zip_path is not None
    with zipfile.ZipFile(probe.zip_path) as zf:
        exact_bytes = sum(info.file_size for info in zf.infolist())

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", exact_bytes)
    ok = build_app(
        core,
        manifests,
        "brand_a",
        "WEB",
        "prod",
        tmp_path / "ok",
        package_zip=True,
        bundle_python_lib=True,
    )
    assert ok.zip_path is not None
    assert ok.zip_path.is_file()

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", exact_bytes - 1)
    with pytest.raises(BuildError, match="exceeds total archive budget"):
        build_app(
            core,
            manifests,
            "brand_a",
            "WEB",
            "prod",
            tmp_path / "over",
            package_zip=True,
            bundle_python_lib=True,
        )

    monkeypatch.setattr(builder_mod, "MAX_TOTAL_ARCHIVE_BYTES", 1)
    unbundled = build_app(
        core,
        manifests,
        "brand_a",
        "WEB",
        "prod",
        tmp_path / "unbundled_zip",
        package_zip=True,
        bundle_python_lib=False,
    )
    assert unbundled.zip_path is not None
    assert unbundled.zip_path.is_file()


@pytest.mark.parametrize(
    ("case", "lib_files", "match"),
    [
        (
            "missing",
            {"python_lib/branding.py": "import python_lib.nope\n"},
            "Missing shared module",
        ),
        (
            "cycle",
            {
                "python_lib/branding.py": "import python_lib.loop\n",
                "python_lib/loop.py": "import python_lib.branding\n",
            },
            "Circular python_lib import",
        ),
        (
            "size_cap",
            {"python_lib/branding.py": f"BIG = {'a' * (70 * 1024)!r}\n"},
            "exceeds size budget",
        ),
    ],
)
def test_build_app_bundler_failure_preserves_existing_output(
    tmp_path: Path, case: str, lib_files: dict[str, str], match: str
) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path / case)
    out = tmp_path / f"out_{case}"
    build_app(
        core, manifests, "brand_a", "WEB", "prod", out, bundle_python_lib=True
    )
    before = (out / _CB_REL).read_text(encoding="utf-8")
    for rel, body in lib_files.items():
        write_file(core / rel, body)
    with pytest.raises(BuildError, match=match):
        build_app(
            core,
            manifests,
            "brand_a",
            "WEB",
            "prod",
            out,
            bundle_python_lib=True,
        )
    assert (out / _CB_REL).read_text(encoding="utf-8") == before


def test_build_all_bundle_python_lib_and_absent_lib_noop(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path / "all_ws")
    write_file(
        manifests / "profiles/brand_a/channel_policy.yaml",
        "profile_id: brand_a\nchannels:\n"
        "  WEB:\n    supported_modalities: [TEXT]\n"
        "  VOICE_TELEPHONY:\n    supported_modalities: [AUDIO]\n",
    )
    reports = build_all(
        core,
        manifests,
        tmp_path / "dist_all",
        "prod",
        package_zip=True,
        bundle_python_lib=True,
    )
    assert len(reports) == 2
    for rep in reports:
        cb = _zip_read(rep.zip_path, f"agent/{_CB_REL}")
        assert exec_isolated(cb, "run()") == "Welcome, Alice!"

    shutil.rmtree(core / "python_lib")
    out_empty = tmp_path / "dist_no_lib"
    build_app(
        core,
        manifests,
        "brand_a",
        "WEB",
        "prod",
        out_empty,
        bundle_python_lib=True,
    )
    manifest = BuildManifest.load_json(out_empty / BUILD_MANIFEST_FILENAME)
    assert manifest.python_lib == {"present": False, "entrypoints": {}}


def test_cli_build_bundle_python_lib_failure_exits_cleanly(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path / "cli_err")
    write_file(core / "python_lib/branding.py", "import python_lib.missing\n")
    res = _run_build_cli(
        [
            "build",
            "--core-dir",
            str(core),
            "--manifests-dir",
            str(manifests),
            "--profile",
            "brand_a",
            "--channel",
            "WEB",
            "--env",
            "prod",
            "--out",
            str(tmp_path / "cli_err_out"),
            "--bundle-python-lib",
        ]
    )
    assert res.returncode != 0
    assert "Traceback" not in res.stderr
    assert "Missing shared module" in res.stderr


@pytest.mark.parametrize(
    ("case", "target_rel", "content", "manifest_patch"),
    [
        (
            "bom_lib",
            "python_lib/branding.py",
            "\ufeffdef greet(ctx) -> str:\n"
            '    return ctx.get_variable("brand.missing_var")\n',
            None,
        ),
        (
            "bom_entrypoint",
            _CB_REL,
            "\ufefffrom python_lib.branding import greet\n"
            "def run(ctx) -> str:\n"
            '    return ctx.get_variable("brand.missing_var")\n',
            None,
        ),
        (
            "uppercase_py_ext",
            "agents/root_agent/CB.PY",
            "from python_lib.branding import greet\n"
            "def run(ctx) -> str:\n"
            '    return ctx.get_variable("brand.missing_var")\n',
            {
                "displayName": "root_agent",
                "beforeModelCallbacks": [
                    {"pythonCode": "agents/root_agent/CB.PY"}
                ],
            },
        ),
    ],
    ids=["bom_lib", "bom_entrypoint", "uppercase_py_ext"],
)
def test_build_app_bundle_python_lib_rejects_bom_and_uppercase_brand_vars(
    tmp_path: Path,
    case: str,
    target_rel: str,
    content: str,
    manifest_patch: dict[str, str | list[dict[str, str]]] | None,
) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path / case)
    write_file(core / target_rel, content)
    if manifest_patch is not None:
        write_file(core / "agents/root_agent/root_agent.json", manifest_patch)
    with pytest.raises(BuildError, match="undeclared brand variable"):
        build_app(
            core,
            manifests,
            "brand_a",
            "WEB",
            "prod",
            tmp_path / f"out_{case}",
            bundle_python_lib=True,
        )


def test_build_manifest_records_non_verbatim_provenance_for_bundled_entrypoints(
    tmp_path: Path,
) -> None:
    core, manifests = _make_python_lib_workspace(tmp_path / "prov")
    out = tmp_path / "out_prov"
    build_app(
        core,
        manifests,
        "brand_a",
        "WEB",
        "prod",
        out,
        bundle_python_lib=True,
    )
    manifest = BuildManifest.load_json(out / BUILD_MANIFEST_FILENAME)
    for rel in (_CB_REL, _TOOL_REL):
        assert manifest.outputs[rel] != manifest.inputs[f"core/{rel}"]
        kinds = {entry.kind for entry in manifest.provenance[rel]}
        assert kinds
        assert ProvenanceKind.VERBATIM not in kinds
