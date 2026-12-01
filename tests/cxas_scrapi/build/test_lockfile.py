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

"""Tests for ``cxas lock`` lockfiles and CES resource normalization."""

from __future__ import annotations

import argparse
import json
import os
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.build.builder import build_all, build_app
from cxas_scrapi.build.bundle_io import BuildGateError
from cxas_scrapi.build.lockfile import (
    compute_bundle_sha256,
    extract_normalized_resources,
    read_lockfile,
    write_lockfile,
)
from cxas_scrapi.cli.build_cli import app_lock
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.python_bundler import (
    BundleDigestMismatchError,
    PythonBundlerError,
    bundle_shared_python,
    inspect_entrypoint_bundle,
)
from tests.cxas_scrapi.build_fixtures import write_file

if TYPE_CHECKING:
    from pathlib import Path

_PROFILES_FLAG = "CXAS_EXPERIMENTAL_PROFILES"
_CB_REL = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _make_simple_app(
    app_dir: Path, *, agent_instruction: str = "Hello user.\n"
) -> Path:
    write_file(
        app_dir / "app.json",
        {"displayName": "TestApp", "rootAgent": "root_agent"},
    )
    write_file(app_dir / "global_instruction.txt", "Global rules.\n")
    write_file(
        app_dir / "agents/root_agent/root_agent.json",
        {"displayName": "root_agent"},
    )
    write_file(app_dir / "agents/root_agent/instruction.txt", agent_instruction)
    return app_dir


def _make_sample_source(root: Path) -> tuple[Path, Path]:
    core = root / "core"
    write_file(
        core / "app.json",
        {
            "displayName": "@@profile.display_name@@ Assistant",
            "rootAgent": "root_agent",
        },
    )
    write_file(
        core / "global_instruction.txt",
        "You represent @@profile.display_name@@ only.\n",
    )
    write_file(
        core / "agents/root_agent/root_agent.json",
        {"displayName": "root_agent", "childAgents": ["guide_agent"]},
    )
    write_file(
        core / "agents/root_agent/instruction.txt",
        "Route questions to {@AGENT: guide_agent}.\n",
    )
    write_file(
        core / "agents/guide_agent/guide_agent.json",
        {"displayName": "guide_agent"},
    )
    write_file(core / "python_lib/__init__.py", "")
    write_file(
        core / "python_lib/helper.py",
        'TAG = "@@profile.profile_id@@"\ndef tag() -> str:\n    return TAG\n',
    )
    write_file(
        core / _CB_REL,
        "import python_lib.helper\n"
        "def before_model():\n"
        "    return python_lib.helper.tag()\n",
    )
    man = root / "manifests"
    write_file(
        man / "profiles/sample_retail/identity.yaml",
        "profile_id: sample_retail\ndisplay_name: Sample Retail\n",
    )
    write_file(
        man / "profiles/sample_retail/channel_policy.yaml",
        "profile_id: sample_retail\nchannels:\n  WEB:\n"
        "    supported_modalities: ['TEXT']\n",
    )
    write_file(man / "envs/dev.yaml", "environment: dev\n")
    return core, man


def _hashes(app_dir: Path) -> dict[str, str]:
    return {
        rid: res.sha256
        for rid, res in extract_normalized_resources(app_dir).items()
    }


# --------------------------------------------------------------------------
# Normalization parity: local source vs. what CES exports after a round trip
# --------------------------------------------------------------------------


def test_ces_roundtrip_envelope_defaults_and_ordering_normalize_identically(
    tmp_path: Path,
) -> None:
    ours = tmp_path / "ours"
    live = tmp_path / "live"
    write_file(
        ours / "app.json",
        {
            "displayName": "LocalApp",
            "rootAgent": "root_agent",
            "locked": True,
            "variableDeclarations": [
                {"name": "z_var", "description": "Z"},
                {"name": "a_var", "description": "A"},
            ],
        },
    )
    write_file(
        live / "app.json",
        {
            "name": "projects/p/locations/us/apps/00000000-0000-4000-8000-1",
            "displayName": "RemoteApp",
            "createTime": "2026-01-01T00:00:00Z",
            "updateTime": "2026-01-02T00:00:00Z",
            "rootAgent": "root_agent",
            "dataStoreSettings": {},
            "loggingSettings": {
                "conversationLoggingSettings": {"retentionWindow": "31536000s"}
            },
            "variableDeclarations": [
                {"name": "a_var", "description": "A"},
                {"name": "z_var", "description": "Z"},
            ],
        },
    )
    write_file(
        ours / "agents/root_agent/root_agent.json",
        {
            "displayName": "root_agent",
            "childAgents": ["z_agent", "a_agent"],
            "tools": ["t2", "t1"],
            "disabled": False,
        },
    )
    write_file(
        live / "agents/root_agent/root_agent.json",
        {
            "name": "11111111-1111-4111-8111-111111111111",
            "displayName": "root_agent",
            "etag": "abc",
            "childAgents": ["a_agent", "z_agent"],
            "tools": ["t1", "t2"],
        },
    )
    for d in (ours, live):
        write_file(d / "global_instruction.txt", "Be helpful.\r\n")
    assert _hashes(ours) == _hashes(live)
    assert set(_hashes(ours)) == {"app", "agents/root_agent"}

    # A non-default retention window is real content, not server noise.
    live_app = _read_json(live / "app.json")
    live_app["loggingSettings"]["conversationLoggingSettings"][
        "retentionWindow"
    ] = "86400s"
    write_file(live / "app.json", live_app)
    assert _hashes(ours)["app"] != _hashes(live)["app"]


def test_openapi_env_url_snake_case_yaml_and_python_docstring_parity(
    tmp_path: Path,
) -> None:
    ours = tmp_path / "snake_ours"
    live = tmp_path / "snake_live"
    tool_py = (
        "def fetch_rate(code: str) -> str:\n"
        '    """Look up rate.\n\n    Args:\n        code: Product code.\n    """\n'
        "    return code\n"
    )
    write_file(ours / "app.yaml", "display_name: Local\nroot_agent: r\n")
    write_file(live / "app.yaml", "display_name: Remote\nroot_agent: r\n")
    write_file(
        ours / "tools/oa_tool/oa_tool.yaml",
        "display_name: oa_tool\nopen_api_tool:\n"
        "  open_api_schema: tools/oa_tool/open_api_tool/open_api_schema.yml\n"
        "  url: https://api.example.com/v1\n",
    )
    write_file(
        ours / "tools/oa_tool/open_api_tool/open_api_schema.yml",
        "openapi: 3.0.0\nservers:\n  - url: https://api.example.com\npaths: {}\n",
    )
    write_file(
        live / "tools/oa_tool/oa_tool.yaml",
        "display_name: oa_tool\nopen_api_tool:\n"
        "  open_api_schema: tools/oa_tool/open_api_tool/open_api_schema.yml\n",
    )
    write_file(
        live / "tools/oa_tool/open_api_tool/open_api_schema.yml",
        "openapi: 3.0.0\nservers:\n  - url: $env_var\npaths: {}\n",
    )
    write_file(
        live / "environment.json",
        {
            "tools": {
                "oa_tool": {
                    "open_api_tool": {"url": "https://api.example.com/v1"}
                }
            }
        },
    )
    write_file(
        ours / "tools/py_tool/py_tool.yaml",
        "display_name: py_tool\npython_function:\n  name: fetch_rate\n"
        "  description: Look up rate.\n",
    )
    write_file(
        live / "tools/py_tool/py_tool.yaml",
        "display_name: py_tool\npython_function:\n  name: fetch_rate\n"
        "  description: |\n    Look up rate.\n\n    Args:\n"
        "      code: Product code.\n",
    )
    for d in (ours, live):
        write_file(d / "tools/py_tool/python_function/python_code.py", tool_py)

    assert _hashes(ours) == _hashes(live)
    normalized_tool = json.loads(
        extract_normalized_resources(ours)["tools/oa_tool"].normalized
    )
    assert normalized_tool["openApiTool"]["openApiSchema"].endswith(".yaml")
    assert "$env_var" in "".join(normalized_tool["_openApiSchemaLines"])


def test_directory_and_json_config_take_precedence_over_flat_yaml(
    tmp_path: Path,
) -> None:
    app_dir = _make_simple_app(tmp_path / "dup_prec")
    write_file(
        app_dir / "tools/t1/t1.json",
        {"displayName": "t1", "description": "from_dir"},
    )
    write_file(
        app_dir / "tools/t1.json",
        {"displayName": "t1", "description": "from_flat_json"},
    )
    write_file(app_dir / "tools/t1.yaml", "displayName: t1\ndescription: y\n")
    write_file(app_dir / "tools/t2.yaml", "displayName: t2\n")
    res = extract_normalized_resources(app_dir)
    assert json.loads(res["tools/t1"].normalized)["description"] == "from_dir"
    assert "tools/t2" in res


def test_app_dir_named_after_ces_category_resolves_app_root(
    tmp_path: Path,
) -> None:
    for folder_name in ("agents", "tools"):
        app_dir = _make_simple_app(
            tmp_path / f"repo_{folder_name}" / folder_name
        )
        write_file(app_dir / "tools/t1/t1.json", {"displayName": "t1"})
        lock = read_lockfile(write_lockfile(app_dir))
        assert lock.app_id == folder_name
        assert set(lock.resources) == {"app", "agents/root_agent", "tools/t1"}


# --------------------------------------------------------------------------
# Lockfile write/read
# --------------------------------------------------------------------------


def test_write_lockfile_is_canonical_and_tracks_content_changes(
    tmp_path: Path,
) -> None:
    app_dir = _make_simple_app(tmp_path / "app")
    lock_path = write_lockfile(app_dir)
    assert lock_path == tmp_path / "app.lock.json"
    data = _read_json(lock_path)
    assert data["schema_version"] == "1.0"
    assert data["app_id"] == "app"
    assert set(data["resources"]) == {"app", "agents/root_agent"}
    assert data["bundle_sha256"] == compute_bundle_sha256(
        {rid: r["sha256"] for rid, r in data["resources"].items()}
    )
    first = lock_path.read_bytes()
    write_lockfile(app_dir)
    assert lock_path.read_bytes() == first

    custom = write_lockfile(app_dir, tmp_path / "custom.lock.json", app_id="x")
    assert read_lockfile(custom).app_id == "x"

    _make_simple_app(app_dir, agent_instruction="Changed.\n")
    changed = read_lockfile(write_lockfile(app_dir))
    assert changed.resources["app"].sha256 == data["resources"]["app"]["sha256"]
    assert (
        changed.resources["agents/root_agent"].sha256
        != (data["resources"]["agents/root_agent"]["sha256"])
    )
    assert changed.bundle_sha256 != data["bundle_sha256"]


def test_read_lockfile_backward_compat_and_validation(tmp_path: Path) -> None:
    app_dir = _make_simple_app(tmp_path / "app")
    lock_path = write_lockfile(app_dir)
    data = _read_json(lock_path)
    expected_sha = data["bundle_sha256"]

    legacy_path = tmp_path / "legacy.lock.json"
    write_file(
        legacy_path, {k: v for k, v in data.items() if k != "bundle_sha256"}
    )
    assert read_lockfile(legacy_path).bundle_sha256 == expected_sha

    bad_cases: list[tuple[str, Any]] = [
        ("corrupt.lock.json", "{bad"),
        ("wrong_ver.lock.json", {"schema_version": "99.0", "resources": {}}),
        ("missing_ver.lock.json", {"resources": {}}),
        ("missing_res.lock.json", {"schema_version": "1.0", "app_id": "app"}),
        ("list_res.lock.json", {"schema_version": "1.0", "resources": []}),
        (
            "non_hex_sha.lock.json",
            {
                "schema_version": "1.0",
                "resources": {"app": {"sha256": "nope", "normalized": "{}"}},
            },
        ),
        (
            "bad_id.lock.json",
            {
                "schema_version": "1.0",
                "resources": {
                    "../escape": {"sha256": "a" * 64, "normalized": "{}"}
                },
            },
        ),
        ("bad_bundle_sha_fmt.lock.json", {**data, "bundle_sha256": "not-hex"}),
        ("bad_bundle_sha.lock.json", {**data, "bundle_sha256": "0" * 64}),
    ]
    for fname, raw in bad_cases:
        write_file(tmp_path / fname, raw)
        with pytest.raises(BuildGateError):
            read_lockfile(tmp_path / fname)

    sym_lock = tmp_path / "sym.lock.json"
    os.symlink(lock_path, sym_lock)
    with pytest.raises(BuildGateError, match="Symlinks are not permitted"):
        write_lockfile(app_dir, lockfile_path=sym_lock)
    with pytest.raises(BuildGateError, match="Symlinks are not permitted"):
        read_lockfile(sym_lock)
    with pytest.raises(BuildGateError, match="does not exist"):
        read_lockfile(tmp_path / "missing.lock.json")


def test_lockfile_rejects_unsafe_inputs(tmp_path: Path) -> None:
    app_dir = _make_simple_app(tmp_path / "app")
    outside = tmp_path / "outside.json"
    write_file(outside, {"displayName": "x"})
    os.symlink(outside, app_dir / "agents/root_agent/extra.json")
    with pytest.raises(BuildGateError, match="Symlinks"):
        write_lockfile(app_dir)

    lock_dir = tmp_path / "lock_dir"
    lock_dir.mkdir()
    with pytest.raises(BuildGateError, match="directory"):
        write_lockfile(_make_simple_app(tmp_path / "ok"), lock_dir)
    with pytest.raises(BuildGateError, match="app_id"):
        write_lockfile(tmp_path / "ok", app_id="../escape")
    with pytest.raises(BuildGateError, match="does not exist"):
        write_lockfile(tmp_path / "nope")

    yaml_mixed = tmp_path / "yaml_mixed"
    write_file(
        yaml_mixed / "app.yaml", "displayName: M\nmetadata:\n  200: ok\n"
    )
    with pytest.raises(BuildGateError, match="Non-string YAML key"):
        extract_normalized_resources(yaml_mixed)
    yaml_date = tmp_path / "yaml_date"
    write_file(
        yaml_date / "app.yaml", "displayName: D\nreleaseDate: 2026-01-15\n"
    )
    app_norm = extract_normalized_resources(yaml_date)["app"].normalized
    assert json.loads(app_norm)["releaseDate"] == "2026-01-15"


# --------------------------------------------------------------------------
# Shared Python bundler inspection & native-python-env parity
# --------------------------------------------------------------------------


def test_bundled_vs_native_python_env_lock_identically(tmp_path: Path) -> None:
    core, man = _make_sample_source(tmp_path / "src")
    out_bundled = tmp_path / "dist_bundled"
    out_native = tmp_path / "dist_native"
    rep_b = build_app(
        core, man, "sample_retail", "WEB", "dev", out_bundled, write_locks=True
    )
    rep_n = build_app(
        core,
        man,
        "sample_retail",
        "WEB",
        "dev",
        out_native,
        native_python_env=True,
        write_locks=True,
    )
    assert rep_b.lockfile_path == tmp_path / "dist_bundled.lock.json"
    assert rep_n.lockfile_path == tmp_path / "dist_native.lock.json"

    bundled_py = (out_bundled / _CB_REL).read_text(encoding="utf-8")
    native_py = (out_native / _CB_REL).read_text(encoding="utf-8")
    assert "_CXAS_SHARED_BUNDLE" in bundled_py
    assert "_CXAS_SHARED_BUNDLE" not in native_py

    ins_b = inspect_entrypoint_bundle(bundled_py, out_bundled / _CB_REL)
    ins_n = inspect_entrypoint_bundle(
        native_py, out_native / _CB_REL, app_dir=out_native
    )
    assert ins_b.clean_source == ins_n.clean_source == native_py
    assert ins_b.digest == ins_n.digest is not None
    assert ins_b.modules == ins_n.modules
    assert set(ins_b.modules) == {"python_lib.helper", "python_lib"}
    assert ins_b.packages == ins_n.packages == frozenset({"python_lib"})

    lock_b = read_lockfile(rep_b.lockfile_path)
    lock_n = read_lockfile(rep_n.lockfile_path)
    assert lock_b.bundle_sha256 == lock_n.bundle_sha256
    agent = json.loads(lock_b.resources["agents/root_agent"].normalized)
    assert agent["_sharedBundleDigests"] == {
        "before_model_callbacks/cb_1/python_code.py": ins_b.digest
    }


def test_inspect_entrypoint_bundle_edge_cases_and_syntax_errors(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    write_file(app_dir / "python_lib/sub/mod.py", "VAL = 7\n")
    write_file(app_dir / "python_lib/a.py", "import python_lib.b\nA = 1\n")
    write_file(app_dir / "python_lib/b.py", "import python_lib.a\nB = 2\n")
    write_file(
        app_dir / "python_lib/typing_only.py",
        "import nonexistent_pkg\nclass T:\n    pass\n",
    )
    ep_orig = (
        "from __future__ import annotations; import python_lib.sub.mod\n"
        "from typing import TYPE_CHECKING\n"
        "import python_lib.a\n"
        "if TYPE_CHECKING:\n"
        "    from python_lib.typing_only import T\n"
        "def cb(x: T | None = None):\n"
        "    return python_lib.sub.mod.VAL + python_lib.a.A\n"
    )
    ep = app_dir / _CB_REL
    write_file(ep, ep_orig)

    unb = inspect_entrypoint_bundle(ep_orig, ep, app_dir=app_dir)
    assert unb.clean_source == ep_orig
    assert unb.digest is not None
    assert {"python_lib.sub.mod", "python_lib.a", "python_lib.b"} <= set(
        unb.modules
    )
    assert "python_lib.typing_only" not in unb.modules
    # Without ``app_dir`` an unbundled entrypoint reports no bundle.
    assert inspect_entrypoint_bundle(ep_orig, ep).digest is None

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    bun = inspect_entrypoint_bundle(bundled, ep, app_dir=app_dir)
    assert bun.digest == unb.digest
    assert set(bun.modules) == set(unb.modules)
    assert bun.clean_source == ep_orig.replace(
        "from __future__ import annotations; ",
        "from __future__ import annotations\n",
        1,
    )

    tampered = bundled.replace("VAL = 7", "VAL = 999", 1)
    with pytest.raises(BundleDigestMismatchError):
        inspect_entrypoint_bundle(tampered, ep, app_dir=app_dir)
    write_file(ep, tampered)
    with pytest.raises(BuildGateError, match="digest mismatch"):
        write_lockfile(app_dir)

    for bad_code in (
        "import python_lib.a\ndef broken(:\n    pass\n",
        "import python_lib.a\nx = 1\x00\n",
    ):
        with pytest.raises(PythonBundlerError, match="not valid Python"):
            inspect_entrypoint_bundle(bad_code, ep, app_dir=app_dir)


# --------------------------------------------------------------------------
# CLI: ``cxas lock`` and ``cxas build --write-locks``
# --------------------------------------------------------------------------


def test_build_all_write_locks_emits_one_lockfile_per_member(
    tmp_path: Path,
) -> None:
    core, man = _make_sample_source(tmp_path / "src")
    write_file(
        man / "profiles/sample_retail/channel_policy.yaml",
        "profile_id: sample_retail\nchannels:\n  VOICE_TELEPHONY: {}\n  WEB: {}\n",
    )
    out_root = tmp_path / "dist"
    reports = build_all(core, man, out_root, "dev", write_locks=True)
    assert [r.lockfile_path for r in reports] == [
        out_root / "sample_retail/voice_telephony.lock.json",
        out_root / "sample_retail/web.lock.json",
    ]
    for report in reports:
        assert read_lockfile(report.lockfile_path).app_id == report.out_dir.name
    assert all(
        r.lockfile_path is None for r in build_all(core, man, out_root, "dev")
    )


def test_app_lock_cli_writes_lockfile_and_reports_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    app_dir = _make_simple_app(tmp_path / "valid_app")
    app_lock(argparse.Namespace(app_dir=str(app_dir), lockfile=None))
    assert "LOCKED valid_app ->" in capsys.readouterr().out
    assert (tmp_path / "valid_app.lock.json").is_file()

    lock_dir = tmp_path / "lock_dir"
    lock_dir.mkdir()
    for bad_target in (str(lock_dir), ""):
        with pytest.raises(SystemExit) as exc:
            app_lock(
                argparse.Namespace(app_dir=str(app_dir), lockfile=bad_target)
            )
        assert exc.value.code == 1
        assert "Lock Error:" in capsys.readouterr().err


def test_lock_command_and_write_locks_flag_are_feature_gated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(_PROFILES_FLAG, raising=False)
    with pytest.raises(SystemExit):
        get_parser().parse_args(["lock", "--app-dir", "x"])
    assert "'lock' is an experimental command" in capsys.readouterr().err

    monkeypatch.setenv(_PROFILES_FLAG, "1")
    parsed = get_parser().parse_args(
        ["lock", "--app-dir", "x", "--lockfile", "y.lock.json"]
    )
    assert (parsed.app_dir, parsed.lockfile) == ("x", "y.lock.json")
    build_args = get_parser().parse_args(
        [
            "build",
            "--core-dir",
            "c",
            "--manifests-dir",
            "m",
            "--env",
            "dev",
            "--out",
            "o",
            "--all",
            "--write-locks",
        ]
    )
    assert build_args.write_locks is True
