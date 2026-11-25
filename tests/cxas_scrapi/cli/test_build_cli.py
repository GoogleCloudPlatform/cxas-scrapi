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

"""Unit tests for `cxas build` and `cxas package` CLI commands."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from cxas_scrapi.cli.build_cli import (
    app_backport,
    app_build,
    app_drift,
    app_lock,
    app_package,
)
from cxas_scrapi.cli.main import get_parser, main
from cxas_scrapi.utils.feature_flags import (
    ENV_EXPERIMENTAL_PROFILES,
    is_profiles_enabled,
)
from tests.cxas_scrapi.build_fixtures import write_file

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _run_cli(
    args: list[str],
    *,
    env_override: str | None = "1",
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    if env_override is None:
        env.pop(ENV_EXPERIMENTAL_PROFILES, None)
    else:
        env[ENV_EXPERIMENTAL_PROFILES] = env_override
    return subprocess.run(
        [sys.executable, "-m", "cxas_scrapi.cli.main", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        check=False,
    )


def _setup_cli_workspace(tmp_path: Path) -> tuple[Path, Path]:
    core_dir = tmp_path / "core"
    write_file(
        core_dir / "app.json", {"displayName": "CLI App", "rootAgent": "root"}
    )
    write_file(core_dir / "agents/root/root.json", {"displayName": "root"})
    write_file(
        core_dir / "global_instruction.txt", "Hello @@profile.display_name@@\n"
    )

    manifests_dir = tmp_path / "manifests"
    write_file(
        manifests_dir / "profiles/profile_1/identity.yaml",
        "profile_id: profile_1\ndisplay_name: Profile One\n",
    )
    write_file(
        manifests_dir / "profiles/profile_1/channel_policy.yaml",
        "profile_id: profile_1\nchannels:\n"
        "  WEB:\n    supported_modalities: ['TEXT']\n"
        "  VOICE_TELEPHONY:\n    supported_modalities: ['AUDIO']\n",
    )
    write_file(manifests_dir / "envs/prod.yaml", "environment: prod\n")
    return core_dir, manifests_dir


def test_parser_registers_build_and_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    parser = get_parser()
    build_args = parser.parse_args(
        [
            "build",
            "--core-dir",
            "core",
            "--manifests-dir",
            "manifests",
            "--env",
            "prod",
            "--out",
            "dist",
            "--all",
            "--zip",
            "--json",
        ]
    )
    assert build_args.func is app_build
    assert (build_args.all, build_args.zip, build_args.json) == (
        True,
        True,
        True,
    )
    pkg_args = parser.parse_args(
        ["package", "--app-dir", "dist/profile_1/web", "--zip", "out.zip"]
    )
    assert pkg_args.func is app_package
    assert pkg_args.zip == "out.zip"


def test_cli_build_all_single_and_package_in_process(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core_dir, manifests_dir = _setup_cli_workspace(tmp_path)

    out_single = tmp_path / "cli_out"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cxas",
            "build",
            "--core-dir",
            str(core_dir),
            "--manifests-dir",
            str(manifests_dir),
            "--profile",
            "profile_1",
            "--channel",
            "WEB",
            "--env",
            "prod",
            "--out",
            str(out_single),
            "--zip",
            "--json",
        ],
    )
    main()
    payload = json.loads(capsys.readouterr().out)
    assert (payload["profile_id"], payload["channel"]) == ("profile_1", "WEB")
    assert Path(payload["zip_path"]).is_file()

    out_all = tmp_path / "all_out"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cxas",
            "build",
            "--core-dir",
            str(core_dir),
            "--manifests-dir",
            str(manifests_dir),
            "--env",
            "prod",
            "--out",
            str(out_all),
            "--all",
            "--json",
        ],
    )
    main()
    reports = json.loads(capsys.readouterr().out)
    assert {r["channel"] for r in reports} == {"WEB", "VOICE_TELEPHONY"}

    zip_path = tmp_path / "packaged.zip"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cxas",
            "package",
            "--app-dir",
            str(out_single),
            "--zip",
            str(zip_path),
        ],
    )
    main()
    assert zip_path.is_file()
    assert "Packaged app to" in capsys.readouterr().out
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert "agent/app.json" in zf.namelist()


def test_cli_build_and_package_error_exits(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core_dir, manifests_dir = _setup_cli_workspace(tmp_path)

    cases = [
        (
            [
                "build",
                "--core-dir",
                str(core_dir),
                "--manifests-dir",
                str(manifests_dir),
                "--env",
                "prod",
                "--out",
                str(tmp_path / "o1"),
            ],
            "--profile and --channel are required",
        ),
        (
            [
                "build",
                "--core-dir",
                str(core_dir),
                "--manifests-dir",
                str(tmp_path / "missing_manifests"),
                "--profile",
                "profile_1",
                "--channel",
                "WEB",
                "--env",
                "prod",
                "--out",
                str(tmp_path / "o2"),
            ],
            "Build Error:",
        ),
        (
            [
                "build",
                "--core-dir",
                str(core_dir),
                "--manifests-dir",
                str(manifests_dir),
                "--profile",
                "profile_1",
                "--channel",
                "API",
                "--env",
                "prod",
                "--out",
                str(tmp_path / "o3"),
            ],
            "Build Error:",
        ),
        (
            [
                "package",
                "--app-dir",
                str(tmp_path / "no_such_app"),
                "--zip",
                str(tmp_path / "nope.zip"),
            ],
            "Package Error:",
        ),
    ]
    for cli_args, expected_err in cases:
        monkeypatch.setattr(sys, "argv", ["cxas", *cli_args])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1
        assert expected_err in capsys.readouterr().err


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("no", False),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
        (" 1 ", True),
    ],
)
def test_feature_flag_is_profiles_enabled_values(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str | None,
    expected: bool,
) -> None:
    if raw_value is None:
        monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    else:
        monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, raw_value)
    assert is_profiles_enabled() is expected


def test_cli_hides_and_blocks_when_flag_disabled(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core_dir, manifests_dir = _setup_cli_workspace(tmp_path)
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)

    help_text = get_parser().format_help()
    assert ",build," not in help_text
    assert ",package," not in help_text

    expected_hint = f"Set {ENV_EXPERIMENTAL_PROFILES}=1 to enable it."
    for argv in (
        ["build"],
        ["build", "--help"],
        ["--oauth-token", "tok", "build", "--core-dir", str(core_dir)],
        ["package"],
        ["package", "--help"],
    ):
        monkeypatch.setattr(sys, "argv", ["cxas", *argv])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "invalid choice" in err
        assert "Traceback" not in err

    monkeypatch.setattr(sys, "argv", ["cxas", "--help", "build"])
    with pytest.raises(SystemExit) as exc_help:
        main()
    assert exc_help.value.code == 0
    assert "usage:" in capsys.readouterr().out

    # Direct Python handler guards
    with pytest.raises(SystemExit) as exc_b:
        app_build(
            argparse.Namespace(
                core_dir=str(core_dir),
                manifests_dir=str(manifests_dir),
                profile="profile_1",
                channel="WEB",
                env="prod",
                out=str(tmp_path / "blocked"),
                all=False,
                zip=False,
                json=False,
            )
        )
    assert exc_b.value.code == 1
    assert expected_hint in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_p:
        app_package(
            argparse.Namespace(
                app_dir=str(core_dir),
                zip=str(tmp_path / "blocked.zip"),
                env_file=None,
            )
        )
    assert exc_p.value.code == 1
    assert expected_hint in capsys.readouterr().err


def test_cli_subprocess_e2e_flag_off_and_flag_on(tmp_path: Path) -> None:
    core_dir, manifests_dir = _setup_cli_workspace(tmp_path)

    # Flag OFF: hidden from --help and rejected by argparse as invalid choice
    help_off = _run_cli(["--help"], env_override=None)
    assert help_off.returncode == 0
    assert ",build," not in help_off.stdout
    assert ",package," not in help_off.stdout

    help_before_cmd = _run_cli(["--help", "build"], env_override=None)
    assert help_before_cmd.returncode == 0
    assert "usage:" in help_before_cmd.stdout

    for cmd in ("build", "package"):
        blocked = _run_cli([cmd], env_override=None)
        assert blocked.returncode == 2
        assert "invalid choice" in blocked.stderr
        assert "Traceback" not in blocked.stderr

    # Flag ON: build --zip + package with env resolution end-to-end
    out_dir = tmp_path / "e2e_out"
    res_build = _run_cli(
        [
            "build",
            "--core-dir",
            str(core_dir),
            "--manifests-dir",
            str(manifests_dir),
            "--profile",
            "profile_1",
            "--channel",
            "WEB",
            "--env",
            "prod",
            "--out",
            str(out_dir),
            "--zip",
            "--json",
        ],
        env_override="true",
    )
    assert res_build.returncode == 0, res_build.stderr
    assert Path(json.loads(res_build.stdout)["zip_path"]).is_file()

    pkg_zip = tmp_path / "e2e_pkg.zip"
    res_pkg = _run_cli(
        ["package", "--app-dir", str(out_dir), "--zip", str(pkg_zip)],
        env_override="1",
    )
    assert res_pkg.returncode == 0, res_pkg.stderr
    with zipfile.ZipFile(pkg_zip, "r") as zf:
        assert "agent/app.json" in zf.namelist()


def test_cli_package_rejects_symlink_app_dir_and_env_file(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "real_app"
    app_dir.mkdir()
    (app_dir / "app.json").write_text("{}", encoding="utf-8")

    outside = tmp_path / "outside_secret.json"
    outside.write_text('{"secret": "leaked"}', encoding="utf-8")

    link_app = tmp_path / "link_app"
    link_app.symlink_to(app_dir)
    res_app = _run_cli(
        [
            "package",
            "--app-dir",
            str(link_app),
            "--zip",
            str(tmp_path / "from_link_app.zip"),
        ]
    )
    assert res_app.returncode != 0
    assert "Symlinks are not permitted" in res_app.stderr
    assert "Traceback" not in res_app.stderr

    link_env = tmp_path / "link_env.json"
    link_env.symlink_to(outside)
    res_env = _run_cli(
        [
            "package",
            "--app-dir",
            str(app_dir),
            "--env-file",
            str(link_env),
            "--zip",
            str(tmp_path / "from_link_env.zip"),
        ]
    )
    assert res_env.returncode != 0
    assert "Symlinks are not permitted" in res_env.stderr
    assert "Traceback" not in res_env.stderr

    # Symlinked --zip target must be rejected without modifying target
    precious = tmp_path / "precious_zip_target.txt"
    precious.write_text("keep intact", encoding="utf-8")
    link_zip = tmp_path / "link_out.zip"
    link_zip.symlink_to(precious)
    res_zip = _run_cli(
        [
            "package",
            "--app-dir",
            str(app_dir),
            "--zip",
            str(link_zip),
        ]
    )
    assert res_zip.returncode != 0
    assert "Symlinks are not permitted" in res_zip.stderr
    assert "Traceback" not in res_zip.stderr
    assert precious.read_text("utf-8") == "keep intact"


@pytest.mark.parametrize("subdir_name", ["subdir", "agents"])
def test_cli_package_relative_parent_app_dir_uses_directory_name(
    tmp_path: Path, subdir_name: str
) -> None:
    app_dir = tmp_path / "my_app"
    work_dir = app_dir / subdir_name
    work_dir.mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App"}), encoding="utf-8"
    )

    res = _run_cli(["package", "--app-dir", ".."], cwd=work_dir)
    assert res.returncode == 0, res.stderr
    expected_zip = tmp_path / "my_app.zip"
    assert expected_zip.is_file()
    assert not (tmp_path / "...zip").exists()
    with zipfile.ZipFile(expected_zip, "r") as zf:
        assert "agent/app.json" in zf.namelist()


def test_direct_lock_drift_and_backport_require_profiles_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core_dir, manifests_dir = _setup_cli_workspace(tmp_path)
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    (bundle_dir / "app.yaml").write_text(
        "displayName: Demo\nrootAgent: root_agent\n", encoding="utf-8"
    )
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    (live_dir / "app.yaml").write_text(
        "displayName: Demo\nrootAgent: root_agent\n", encoding="utf-8"
    )
    lock_out = tmp_path / "blocked.lock.json"

    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)

    with pytest.raises(SystemExit) as exc_lock:
        app_lock(
            argparse.Namespace(
                bundle=str(bundle_dir),
                lockfile=str(lock_out),
            )
        )
    assert exc_lock.value.code == 1
    assert f"{ENV_EXPERIMENTAL_PROFILES}=1" in capsys.readouterr().err
    assert not lock_out.exists()

    with pytest.raises(SystemExit) as exc_drift:
        app_drift(
            argparse.Namespace(
                app="demo_app",
                dist=str(bundle_dir),
                live=str(live_dir),
                lockfile=None,
                conflicts_dir=None,
                accept_live=[],
                force_ours=[],
                git_mirror=None,
                json=False,
            )
        )
    assert exc_drift.value.code == 1
    assert f"{ENV_EXPERIMENTAL_PROFILES}=1" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc_bp:
        app_backport(
            argparse.Namespace(
                core_dir=str(core_dir),
                manifests_dir=str(manifests_dir),
                live=str(live_dir),
                brand=None,
                channel=None,
                env=None,
                dist=None,
                lockfile=None,
                target="brand",
                scope="channel",
                conflicts_dir=None,
                force_live=[],
                no_lint=True,
                dry_run=True,
                pr_body_out=None,
                git_branch=None,
                json=False,
            )
        )
    assert exc_bp.value.code == 1
    assert f"{ENV_EXPERIMENTAL_PROFILES}=1" in capsys.readouterr().err
