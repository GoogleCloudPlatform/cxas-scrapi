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

import json
import os
import subprocess
import sys
import types
import zipfile
from pathlib import Path

import pytest

from cxas_scrapi.cli import build_parser
from cxas_scrapi.cli.build_cli import app_build, app_package
from cxas_scrapi.cli.main import get_parser, main
from cxas_scrapi.core import artifact_lock as artifact_lock_mod
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    artifact_descriptor_path,
)
from cxas_scrapi.utils.envs import ENV_ALLOW_PROTECTED_VAR, ENV_NAME_VAR
from cxas_scrapi.utils.feature_flags import (
    ENV_EXPERIMENTAL_PROFILES,
    is_profiles_enabled,
)
from tests.cxas_scrapi.build_fixtures import write_file
from tests.cxas_scrapi.cli.cli_helpers import REPO_ROOT


def _run_cli(
    args: list[str],
    *,
    env_override: str | None = "1",
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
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


def _build_argv(
    core: Path | str,
    manifests: Path | str,
    out: Path | str,
    *extra: str,
    env: str | None = "prod",
    profile: str | None = None,
    channel: str | None = None,
    prog: bool = True,
) -> list[str]:
    argv = (["cxas", "build"] if prog else ["build"]) + [
        "--core-dir",
        str(core),
        "--manifests-dir",
        str(manifests),
        "--out",
        str(out),
    ]
    if env is not None:
        argv += ["--env", env]
    if profile is not None:
        argv += ["--profile", profile]
    if channel is not None:
        argv += ["--channel", channel]
    return [*argv, *extra]


def _pkg_argv(
    app_dir: Path | str,
    zip_path: Path | str | None = None,
    *extra: str,
    prog: bool = False,
) -> list[str]:
    argv = (["cxas", "package"] if prog else ["package"]) + [
        "--app-dir",
        str(app_dir),
    ]
    if zip_path is not None:
        argv += ["--zip", str(zip_path)]
    return [*argv, *extra]


def _run_main_exit(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    monkeypatch.setattr(sys, "argv", ["cxas", *argv])
    with pytest.raises(SystemExit) as exc:
        main()
    assert isinstance(exc.value.code, int)
    return exc.value.code


def _setup_cli_workspace(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / ".git").mkdir(exist_ok=True)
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
    write_file(tmp_path / "envs/prod/config.yaml", "env_vars: {}\n")
    return core_dir, manifests_dir


def test_parser_registers_build_and_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    parser = get_parser()
    build_args = parser.parse_args(
        _build_argv(
            "core",
            "manifests",
            "dist",
            "--all",
            "--zip",
            "--json",
            "--project-root",
            "repo",
            prog=False,
        )
    )
    assert build_args.func is build_parser.app_build
    assert build_args.func.func_name == app_build.__name__
    assert (build_args.all, build_args.zip, build_args.json) == (True,) * 3
    assert build_args.project_root == "repo"
    single_args = parser.parse_args(
        _build_argv(
            "core",
            "manifests",
            "dist",
            "--deployment",
            "web_us",
            profile="p1",
            channel="WEB",
            prog=False,
        )
    )
    assert single_args.deployment == "web_us"
    pkg_args = parser.parse_args(_pkg_argv("dist/profile_1/web", "out.zip"))
    assert pkg_args.func is build_parser.app_package
    assert pkg_args.func.func_name == app_package.__name__
    assert pkg_args.zip == "out.zip"


def test_cli_build_all_single_and_package_in_process(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, manifests = _setup_cli_workspace(tmp_path)

    out_single = tmp_path / "cli_out"
    single_argv = _build_argv(
        core,
        manifests,
        out_single,
        "--zip",
        "--json",
        profile="profile_1",
        channel="WEB",
    )
    monkeypatch.setattr(sys, "argv", single_argv)
    main()
    payload = json.loads(capsys.readouterr().out)
    assert (payload["profile_id"], payload["channel"]) == ("profile_1", "WEB")
    assert Path(payload["zip_path"]).is_file()

    out_all = tmp_path / "all_out"
    monkeypatch.setattr(
        sys, "argv", _build_argv(core, manifests, out_all, "--all", "--json")
    )
    main()
    reports = json.loads(capsys.readouterr().out)
    assert {r["channel"] for r in reports} == {"WEB", "VOICE_TELEPHONY"}

    zip_path = tmp_path / "packaged.zip"
    monkeypatch.setattr(sys, "argv", _pkg_argv(out_single, zip_path, prog=True))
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
    core, manifests = _setup_cli_workspace(tmp_path)
    p1 = {"profile": "profile_1", "prog": False}
    cases = [
        (
            _build_argv(core, manifests, tmp_path / "o1", prog=False),
            "--profile and --channel are required",
        ),
        (
            _build_argv(
                core, tmp_path / "missing", tmp_path / "o2", channel="WEB", **p1
            ),
            "Build Error:",
        ),
        (
            _build_argv(core, manifests, tmp_path / "o3", channel="API", **p1),
            "Build Error:",
        ),
        (
            _pkg_argv(tmp_path / "no_app", tmp_path / "nope.zip"),
            "Package Error:",
        ),
    ]
    for cli_args, expected_err in cases:
        assert _run_main_exit(monkeypatch, cli_args) == 1
        assert expected_err in capsys.readouterr().err


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        *((v, False) for v in (None, "", "0", "false", "no")),
        *((v, True) for v in ("1", "true", "TRUE", "yes", " 1 ")),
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
    core_dir, _ = _setup_cli_workspace(tmp_path)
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
        assert _run_main_exit(monkeypatch, argv) == 2
        err = capsys.readouterr().err
        assert expected_hint in err
        assert "Traceback" not in err

    assert _run_main_exit(monkeypatch, ["--help", "build"]) == 0
    assert "usage:" in capsys.readouterr().out


def test_cli_subprocess_e2e_flag_off() -> None:
    help_off = _run_cli(["--help"], env_override=None)
    assert help_off.returncode == 0
    assert ",build," not in help_off.stdout
    assert ",package," not in help_off.stdout

    help_before_cmd = _run_cli(["--help", "build"], env_override=None)
    assert help_before_cmd.returncode == 0
    assert "usage:" in help_before_cmd.stdout

    expected_hint = f"Set {ENV_EXPERIMENTAL_PROFILES}=1 to enable it."
    for cmd in ("build", "package"):
        blocked = _run_cli([cmd], env_override=None)
        assert blocked.returncode == 2
        assert expected_hint in blocked.stderr
        assert "Traceback" not in blocked.stderr


def test_cli_subprocess_e2e_flag_on(tmp_path: Path) -> None:
    core_dir, manifests_dir = _setup_cli_workspace(tmp_path)
    out_dir = tmp_path / "e2e_out"
    res_build = _run_cli(
        _build_argv(
            core_dir,
            manifests_dir,
            out_dir,
            "--zip",
            "--json",
            profile="profile_1",
            channel="WEB",
            prog=False,
        ),
        env_override="true",
    )
    assert res_build.returncode == 0, res_build.stderr
    assert Path(json.loads(res_build.stdout)["zip_path"]).is_file()

    pkg_zip = tmp_path / "e2e_pkg.zip"
    res_pkg = _run_cli(_pkg_argv(out_dir, pkg_zip), env_override="1")
    assert res_pkg.returncode == 0, res_pkg.stderr
    with zipfile.ZipFile(pkg_zip, "r") as zf:
        assert "agent/app.json" in zf.namelist()


def _make_min_app(root: Path, name: str = "real_app") -> Path:
    app_dir = root / name
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "app.json").write_text(
        '{"displayName": "App"}\n', encoding="utf-8"
    )
    return app_dir


def test_cli_package_accepts_symlinked_app_dir_and_env_file(
    tmp_path: Path,
) -> None:
    app_dir = _make_min_app(tmp_path)
    outside = tmp_path / "outside_env.json"
    outside.write_text('{"secret": "ok"}', encoding="utf-8")

    link_app = tmp_path / "link_app"
    link_app.symlink_to(app_dir)
    zip_app = tmp_path / "from_link_app.zip"
    res_app = _run_cli(_pkg_argv(link_app, zip_app))
    assert res_app.returncode == 0, res_app.stderr
    assert zip_app.is_file()

    link_env = tmp_path / "link_env.json"
    link_env.symlink_to(outside)
    zip_env = tmp_path / "from_link_env.zip"
    res_env = _run_cli(_pkg_argv(app_dir, zip_env, "--env-file", str(link_env)))
    assert res_env.returncode == 0, res_env.stderr
    assert zip_env.is_file()


def test_cli_package_rejects_escaping_and_output_symlinks(
    tmp_path: Path,
) -> None:
    app_dir = _make_min_app(tmp_path)
    outside = tmp_path / "outside_env.json"
    outside.write_text('{"secret": "ok"}', encoding="utf-8")

    escaping_app = _make_min_app(tmp_path, "escaping_app")
    (escaping_app / "agents" / "a").mkdir(parents=True)
    (escaping_app / "agents" / "a" / "leak.txt").symlink_to(outside)
    res_escape = _run_cli(_pkg_argv(escaping_app, tmp_path / "from_escape.zip"))
    assert res_escape.returncode != 0
    assert "escapes" in res_escape.stderr
    assert "Traceback" not in res_escape.stderr

    precious = tmp_path / "precious_zip_target.txt"
    precious.write_text("keep intact", encoding="utf-8")
    link_zip = tmp_path / "link_out.zip"
    link_zip.symlink_to(precious)
    res_zip = _run_cli(_pkg_argv(app_dir, link_zip))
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


@pytest.mark.parametrize(
    ("argv", "expected_fragment"),
    [
        (["export", "--format", "build"], "--format"),
        (["apps", "package"], "invalid choice: 'package'"),
    ],
)
def test_subcommand_invalid_choice_not_hijacked_by_experimental_hint(
    argv: list[str],
    expected_fragment: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    assert _run_main_exit(monkeypatch, argv) == 2
    err = capsys.readouterr().err
    assert ENV_EXPERIMENTAL_PROFILES not in err
    assert expected_fragment in err


@pytest.mark.parametrize(
    "conflicting_args",
    [
        ["--all", "--profile", "profile_1"],
        ["--all", "--channel", "WEB"],
        ["--all", "--profile", "profile_1", "--channel", "WEB"],
    ],
    ids=["all_and_profile", "all_and_channel", "all_profile_and_channel"],
)
def test_cli_build_rejects_all_combined_with_profile_or_channel(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    conflicting_args: list[str],
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core_dir, manifests_dir = _setup_cli_workspace(tmp_path)
    out_dir = tmp_path / "conflicting_out"
    argv = _build_argv(
        core_dir, manifests_dir, out_dir, *conflicting_args, prog=False
    )
    assert _run_main_exit(monkeypatch, argv) in (1, 2)
    assert capsys.readouterr().err.strip()
    assert not out_dir.exists()


def test_cli_package_rejects_empty_zip_and_env_file_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    app_dir = _make_min_app(tmp_path, "sample_app")
    explicit_zip = tmp_path / "explicit.zip"
    for extra, absent in (
        (["--zip", ""], tmp_path / "sample_app.zip"),
        (["--env-file", "", "--zip", str(explicit_zip)], explicit_zip),
    ):
        assert _run_main_exit(
            monkeypatch, _pkg_argv(app_dir, None, *extra)
        ) in (
            1,
            2,
        )
        assert capsys.readouterr().err.strip()
        assert not absent.exists()


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root ignores chmod 000 permissions",
)
def test_cli_build_reports_unreadable_core_file_without_traceback(
    tmp_path: Path,
) -> None:
    core, manifests = _setup_cli_workspace(tmp_path)
    secret = core / "global_instruction.txt"
    os.chmod(secret, 0o000)
    try:
        res = _run_cli(
            _build_argv(
                core,
                manifests,
                tmp_path / "out",
                profile="profile_1",
                channel="WEB",
                prog=False,
            )
        )
    finally:
        os.chmod(secret, 0o644)

    assert res.returncode == 1
    assert "Build Error:" in res.stderr
    assert "Traceback" not in res.stderr


@pytest.mark.parametrize(
    "flag", ["--core-dir", "--manifests-dir", "--env", "--out"]
)
@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "whitespace"])
def test_cli_build_rejects_empty_or_whitespace_required_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    blank: str,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, manifests = _setup_cli_workspace(tmp_path)
    work_dir = tmp_path / "cwd_sandbox"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)

    vals = {
        "--core-dir": str(core),
        "--manifests-dir": str(manifests),
        "--env": "prod",
        "--out": str(tmp_path / "out"),
    }
    vals[flag] = blank
    argv = _build_argv(
        vals["--core-dir"],
        vals["--manifests-dir"],
        vals["--out"],
        "--all",
        env=vals["--env"],
        prog=False,
    )
    assert _run_main_exit(monkeypatch, argv) == 1
    err = capsys.readouterr().err
    assert flag in err
    assert "non-empty" in err
    assert list(work_dir.iterdir()) == []
    assert not (tmp_path / "out").exists()


def test_cli_build_and_package_use_windows_lock_backend(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without fcntl (Windows), build/package lock via msvcrt sibling files."""
    fcntl = pytest.importorskip("fcntl")

    def _locking(fd: int, mode: int, nbytes: int) -> None:
        assert nbytes == 1
        fcntl.flock(fd, fcntl.LOCK_EX if mode == 1 else fcntl.LOCK_UN)

    fake_msvcrt = types.SimpleNamespace(LK_LOCK=1, LK_UNLCK=0, locking=_locking)
    monkeypatch.setattr(artifact_lock_mod, "_fcntl", None)
    monkeypatch.setattr(
        artifact_lock_mod, "_msvcrt", fake_msvcrt, raising=False
    )
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, manifests = _setup_cli_workspace(tmp_path)

    out_dir = tmp_path / "win_out"
    monkeypatch.setattr(
        sys,
        "argv",
        _build_argv(
            core,
            manifests,
            out_dir,
            "--zip",
            profile="profile_1",
            channel="WEB",
        ),
    )
    main()
    assert "Built profile_1 WEB" in capsys.readouterr().out
    assert (out_dir / "app.json").is_file()

    zip_path = tmp_path / "win_packaged.zip"
    monkeypatch.setattr(sys, "argv", _pkg_argv(out_dir, zip_path, prog=True))
    main()
    assert zip_path.is_file()
    assert (tmp_path / "win_packaged.artifact.json").is_file()


def test_cli_build_all_distributions_emits_deduped_zip_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, manifests = _setup_cli_workspace(tmp_path)
    write_file(
        tmp_path / "envs/prod/config.yaml",
        {
            "namespace": "acme-prod",
            "env_vars": {},
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-profile-1",
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        "web": {
                            "deployment_id": "dep-web",
                            "channel": "WEB",
                            "modality": "TEXT",
                        },
                        "voice": {
                            "deployment_id": "dep-voice",
                            "channel": "VOICE_TELEPHONY",
                            "modality": "AUDIO",
                        },
                    },
                }
            },
        },
    )

    out_root = tmp_path / "deduped_out"
    monkeypatch.setattr(
        sys,
        "argv",
        _build_argv(core, manifests, out_root, "--all", "--zip", "--json"),
    )
    main()
    reports = json.loads(capsys.readouterr().out)
    assert len(reports) == 2
    assert all(r["deduped"] is True for r in reports)
    shared_zip = out_root / "profile_1.zip"
    assert shared_zip.is_file()
    assert all(Path(r["zip_path"]) == shared_zip for r in reports)


def test_cli_build_requires_env_or_cxas_env(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.delenv(ENV_NAME_VAR, raising=False)
    core, manifests = _setup_cli_workspace(tmp_path)
    out_dir = tmp_path / "missing_env_out"

    argv = _build_argv(core, manifests, out_dir, "--all", env=None, prog=False)
    assert _run_main_exit(monkeypatch, argv) == 1
    err = capsys.readouterr().err
    assert "--env" in err
    assert ENV_NAME_VAR in err
    assert not out_dir.exists()


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "whitespace"])
def test_cli_build_rejects_blank_env_even_when_cxas_env_set(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    blank: str,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.setenv(ENV_NAME_VAR, "prod")
    core, manifests = _setup_cli_workspace(tmp_path)
    out_dir = tmp_path / "blank_env_out"

    argv = _build_argv(core, manifests, out_dir, "--all", env=blank, prog=False)
    assert _run_main_exit(monkeypatch, argv) == 1
    err = capsys.readouterr().err
    assert "--env" in err
    assert "non-empty" in err
    assert not out_dir.exists()


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_cli_build_falls_back_to_cxas_env_from_another_cwd(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    as_json: bool,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.setenv(ENV_NAME_VAR, "prod")
    ws_dir = tmp_path / "workspace"
    ws_dir.mkdir()
    core, manifests = _setup_cli_workspace(ws_dir)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    out_dir = ws_dir / "cxas_env_out"
    extra = ("--json",) if as_json else ()
    argv = _build_argv(
        core,
        manifests,
        out_dir,
        *extra,
        env=None,
        profile="profile_1",
        channel="WEB",
    )
    monkeypatch.setattr(sys, "argv", argv)
    main()
    captured = capsys.readouterr()
    if as_json:
        payload = json.loads(captured.out)
        assert payload["environment"] == "prod"
        assert "Env:" not in captured.out
    else:
        assert "Env: prod ->" in captured.out
        assert "Built profile_1 WEB" in captured.out
    assert (out_dir / "app.json").is_file()


def test_cli_build_allows_protected_env_locally_without_override(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.delenv(ENV_NAME_VAR, raising=False)
    monkeypatch.delenv(ENV_ALLOW_PROTECTED_VAR, raising=False)
    core, manifests = _setup_cli_workspace(tmp_path)
    write_file(
        tmp_path / "envs/prod/config.yaml",
        {
            "protected": True,
            "gcp": {"project_id": "prod-proj", "location": "us"},
            "app_id": "prod-app",
            "env_vars": {},
        },
    )

    out_dir = tmp_path / "protected_out"
    argv = _build_argv(
        core,
        manifests,
        out_dir,
        env="prod",
        profile="profile_1",
        channel="WEB",
    )
    monkeypatch.setattr(sys, "argv", argv)
    main()
    out = capsys.readouterr().out
    assert "Env: prod -> prod-proj/us/prod-app" in out
    assert "Built profile_1 WEB" in out
    assert (out_dir / "app.json").is_file()


def test_cli_build_env_warnings_go_to_stderr_keeping_json_stdout_clean(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.delenv(ENV_NAME_VAR, raising=False)
    core, manifests = _setup_cli_workspace(tmp_path)
    write_file(
        tmp_path / "envs/prod/config.yaml",
        {"env_vars": {"api_token": "not-a-real-secret"}},
    )

    out_dir = tmp_path / "warn_json_out"
    argv = _build_argv(
        core,
        manifests,
        out_dir,
        "--json",
        env="prod",
        profile="profile_1",
        channel="WEB",
    )
    monkeypatch.setattr(sys, "argv", argv)
    main()
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["profile_id"] == "profile_1"
    assert "Warning:" in captured.err
    assert "api_token" in captured.err


def test_cli_build_explicit_env_overrides_cxas_env(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    monkeypatch.setenv(ENV_NAME_VAR, "prod")
    core, manifests = _setup_cli_workspace(tmp_path)
    write_file(
        tmp_path / "envs/dev/config.yaml",
        {"env_vars": {"tier": "dev-tier"}},
    )
    write_file(
        core / "global_instruction.txt",
        "Env=@@build.environment@@ tier=@@env.tier@@\n",
    )

    out_dir = tmp_path / "override_env_out"
    argv = _build_argv(
        core,
        manifests,
        out_dir,
        "--json",
        env="dev",
        profile="profile_1",
        channel="WEB",
    )
    monkeypatch.setattr(sys, "argv", argv)
    main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["environment"] == "dev"
    assert "Env=dev tier=dev-tier" in (
        out_dir / "global_instruction.txt"
    ).read_text(encoding="utf-8")


def test_cli_build_all_resolves_parent_repo_env_from_nested_subdir(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    nested = repo / "agents" / "sub"
    core = nested / "core"
    write_file(
        core / "app.json", {"displayName": "Nested App", "rootAgent": "root"}
    )
    write_file(core / "agents/root/root.json", {"displayName": "root"})
    write_file(
        core / "global_instruction.txt",
        "Tier=@@env.tier@@ Profile=@@profile.display_name@@\n",
    )
    manifests = nested / "manifests"
    write_file(
        manifests / "profiles/profile_1/identity.yaml",
        "profile_id: profile_1\ndisplay_name: Profile One\n",
    )
    write_file(
        manifests / "profiles/profile_1/channel_policy.yaml",
        "profile_id: profile_1\nchannels:\n"
        "  WEB:\n    supported_modalities: ['TEXT']\n"
        "  VOICE_TELEPHONY:\n    supported_modalities: ['AUDIO']\n",
    )
    write_file(
        repo / "envs/prod/config.yaml",
        {"env_vars": {"tier": "repo-prod"}},
    )

    out_all = nested / "dist"
    monkeypatch.setattr(
        sys,
        "argv",
        _build_argv(core, manifests, out_all, "--all", "--json"),
    )
    main()
    reports = json.loads(capsys.readouterr().out)
    assert {r["channel"] for r in reports} == {"WEB", "VOICE_TELEPHONY"}
    assert "Tier=repo-prod" in (
        out_all / "profile_1" / "web" / "global_instruction.txt"
    ).read_text(encoding="utf-8")


def _write_multi_deployment_web_env(root: Path) -> None:
    write_file(
        root / "envs/prod/config.yaml",
        {
            "namespace": "acme-prod",
            "env_vars": {"tier": "pinned-prod"},
            "distributions": {
                "profile_1": {
                    "app_id": "${namespace}-profile-1",
                    "manifests": [
                        "manifests/profiles/profile_1/identity.yaml",
                        "manifests/profiles/profile_1/channel_policy.yaml",
                    ],
                    "deployments": {
                        "web_us": {
                            "deployment_id": "dep-web-us",
                            "channel": "WEB",
                            "modality": "TEXT",
                            "model_settings": {"model": "gemini-2.5-flash"},
                        },
                        "web_eu": {
                            "deployment_id": "dep-web-eu",
                            "channel": "WEB",
                            "modality": "TEXT",
                            "model_settings": {"model": "gemini-2.5-pro"},
                        },
                    },
                }
            },
        },
    )


def test_cli_build_deployment_disambiguates_same_channel_distribution(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, manifests = _setup_cli_workspace(tmp_path)
    _write_multi_deployment_web_env(tmp_path)

    ambiguous_out = tmp_path / "ambiguous_out"
    assert (
        _run_main_exit(
            monkeypatch,
            _build_argv(
                core,
                manifests,
                ambiguous_out,
                profile="profile_1",
                channel="WEB",
                prog=False,
            ),
        )
        == 1
    )
    assert "Build Error:" in capsys.readouterr().err

    out_eu = tmp_path / "eu_out"
    monkeypatch.setattr(
        sys,
        "argv",
        _build_argv(
            core,
            manifests,
            out_eu,
            "--deployment",
            "web_eu",
            "--json",
            profile="profile_1",
            channel="WEB",
        ),
    )
    main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile_id"] == "profile_1"
    manifest = json.loads(
        (out_eu / ".cxas-build-manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["member"]["deployment_id"] == "dep-web-eu"
    app_data = json.loads((out_eu / "app.json").read_text(encoding="utf-8"))
    assert app_data["modelSettings"]["model"] == "gemini-2.5-pro"


def test_cli_build_project_root_resolves_external_envs_for_single_and_all(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    source_root = tmp_path / "source_tree"
    source_root.mkdir()
    core, manifests = _setup_cli_workspace(source_root)
    (source_root / "envs" / "prod" / "config.yaml").unlink()
    write_file(
        core / "global_instruction.txt",
        "Tier=@@env.tier@@ Profile=@@profile.display_name@@\n",
    )

    pinned_root = tmp_path / "pinned_project"
    pinned_root.mkdir()
    write_file(
        pinned_root / "envs/prod/config.yaml",
        {"env_vars": {"tier": "from-project-root"}},
    )

    out_single = tmp_path / "single_root_out"
    monkeypatch.setattr(
        sys,
        "argv",
        _build_argv(
            core,
            manifests,
            out_single,
            "--project-root",
            str(pinned_root),
            "--json",
            profile="profile_1",
            channel="WEB",
        ),
    )
    main()
    assert json.loads(capsys.readouterr().out)["profile_id"] == "profile_1"
    assert "Tier=from-project-root" in (
        out_single / "global_instruction.txt"
    ).read_text(encoding="utf-8")

    out_all = tmp_path / "all_root_out"
    monkeypatch.setattr(
        sys,
        "argv",
        _build_argv(
            core,
            manifests,
            out_all,
            "--all",
            "--project-root",
            str(pinned_root),
            "--json",
        ),
    )
    main()
    reports = json.loads(capsys.readouterr().out)
    assert {r["channel"] for r in reports} == {"WEB", "VOICE_TELEPHONY"}
    assert "Tier=from-project-root" in (
        out_all / "profile_1" / "web" / "global_instruction.txt"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("extra", "expected_err"),
    [
        pytest.param(
            ["--all", "--deployment", "web_us"],
            "--all cannot be combined with --deployment",
            id="all_with_deployment",
        ),
        pytest.param(
            ["--profile", "profile_1", "--channel", "WEB", "--deployment", ""],
            "--deployment must be a non-empty value",
            id="empty_deployment",
        ),
        pytest.param(
            [
                "--profile",
                "profile_1",
                "--channel",
                "WEB",
                "--deployment",
                "   ",
            ],
            "--deployment must be a non-empty value",
            id="whitespace_deployment",
        ),
        pytest.param(
            ["--all", "--project-root", ""],
            "--project-root must be a non-empty value",
            id="empty_project_root",
        ),
        pytest.param(
            ["--all", "--project-root", "   "],
            "--project-root must be a non-empty value",
            id="whitespace_project_root",
        ),
    ],
)
def test_cli_build_rejects_invalid_deployment_and_project_root_flags(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    extra: list[str],
    expected_err: str,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, manifests = _setup_cli_workspace(tmp_path)
    out_dir = tmp_path / "invalid_flag_out"
    argv = _build_argv(core, manifests, out_dir, *extra, prog=False)
    assert _run_main_exit(monkeypatch, argv) == 1
    assert expected_err in capsys.readouterr().err
    assert not out_dir.exists()


def test_cli_build_and_package_catch_artifact_lock_runtime_error_cleanly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, manifests = _setup_cli_workspace(tmp_path)
    app_dir = _make_min_app(tmp_path, "lock_fail_app")
    monkeypatch.setattr(artifact_lock_mod, "_fcntl", None)
    monkeypatch.setattr(artifact_lock_mod, "_msvcrt", None, raising=False)

    assert (
        _run_main_exit(
            monkeypatch,
            _build_argv(
                core,
                manifests,
                tmp_path / "lock_out",
                profile="profile_1",
                channel="WEB",
                prog=False,
            ),
        )
        == 1
    )
    build_err = capsys.readouterr().err
    assert "Build Error:" in build_err
    assert "OS file locking requires" in build_err
    assert "Traceback" not in build_err

    assert (
        _run_main_exit(
            monkeypatch,
            _pkg_argv(app_dir, tmp_path / "lock_fail.zip"),
        )
        == 1
    )
    pkg_err = capsys.readouterr().err
    assert "Package Error:" in pkg_err
    assert "OS file locking requires" in pkg_err
    assert "Traceback" not in pkg_err


@pytest.mark.parametrize(
    ("env_ref", "expected_env_name"),
    [
        pytest.param("envs/prod/config.yaml", "prod", id="explicit_path"),
        pytest.param("dev", "dev.local", id="local_sandbox"),
    ],
)
def test_cli_build_records_canonical_resolved_env_name(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_ref: str,
    expected_env_name: str,
) -> None:
    """Single and --all builds record canonical resolved_env.name in reports and artifacts."""
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")
    core, manifests = _setup_cli_workspace(tmp_path)
    write_file(
        core / "global_instruction.txt",
        "Env=@@build.environment@@\n",
    )
    write_file(tmp_path / "envs/.local/dev.local.yaml", "env_vars: {}\n")
    monkeypatch.chdir(tmp_path)

    out_single = tmp_path / "single_out"
    monkeypatch.setattr(
        sys,
        "argv",
        _build_argv(
            core,
            manifests,
            out_single,
            "--zip",
            "--json",
            env=env_ref,
            profile="profile_1",
            channel="WEB",
        ),
    )
    main()
    single_report = json.loads(capsys.readouterr().out)
    assert single_report["environment"] == expected_env_name
    assert f"Env={expected_env_name}\n" in (
        out_single / "global_instruction.txt"
    ).read_text(encoding="utf-8")
    single_desc = ArtifactDescriptor.load_json(
        artifact_descriptor_path(single_report["zip_path"])
    )
    assert single_desc.member is not None
    assert single_desc.member.environment == expected_env_name
    single_manifest = json.loads(
        (out_single / BUILD_MANIFEST_FILENAME).read_text(encoding="utf-8")
    )
    assert single_manifest["member"]["environment"] == expected_env_name

    out_all = tmp_path / "all_out"
    monkeypatch.setattr(
        sys,
        "argv",
        _build_argv(
            core,
            manifests,
            out_all,
            "--all",
            "--zip",
            "--json",
            env=env_ref,
        ),
    )
    main()
    all_reports = json.loads(capsys.readouterr().out)
    assert all_reports
    for report in all_reports:
        assert report["environment"] == expected_env_name
        desc = ArtifactDescriptor.load_json(
            artifact_descriptor_path(report["zip_path"])
        )
        assert desc.member is not None
        assert desc.member.environment == expected_env_name
