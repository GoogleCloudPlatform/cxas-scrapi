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

"""CLI tests for `cxas workspace up | list | down | cleanup`."""

from __future__ import annotations

import argparse
import datetime
import json
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from google.api_core import exceptions as gexc
from google.cloud.ces_v1beta import types

from cxas_scrapi.cli import workspace_cli
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.collab import workspace as ws

if TYPE_CHECKING:
    from pathlib import Path

APP_PREFIX = "projects/test-proj/locations/us/apps"


def test_workspace_parser_subcommands() -> None:
    parser = get_parser()

    up_args = parser.parse_args(
        [
            "workspace",
            "up",
            "--env",
            "dev",
            "--ttl-days",
            "7",
            "--no-env-file",
        ]
    )
    assert up_args.command == "workspace"
    assert up_args.workspace_command == "up"
    assert up_args.env == "dev"
    assert up_args.ttl_days == 7.0
    assert up_args.no_env_file is True

    list_args = parser.parse_args(
        ["workspace", "list", "--mine", "--include-ci", "--json"]
    )
    assert list_args.workspace_command == "list"
    assert list_args.mine is True
    assert list_args.include_ci is True
    assert list_args.json is True

    down_args = parser.parse_args(["workspace", "down", "--pr", "42", "--yes"])
    assert down_args.workspace_command == "down"
    assert down_args.pr == "42"
    assert down_args.yes is True
    assert down_args.allow_protected is False

    down_prot = parser.parse_args(
        ["workspace", "down", "--pr", "42", "--allow-protected"]
    )
    assert down_prot.allow_protected is True

    # Alias `delete` also parses cleanly
    del_args = parser.parse_args(["workspace", "delete", "ws/alice/x", "--yes"])
    assert del_args.workspace_command == "delete"

    clean_args = parser.parse_args(
        [
            "workspace",
            "cleanup",
            "--all-users",
            "--include-ci",
            "--dry-run",
            "--yes",
        ]
    )
    assert clean_args.workspace_command == "cleanup"
    assert clean_args.all_users is True
    assert clean_args.include_ci is True
    assert clean_args.dry_run is True
    assert clean_args.allow_protected is False

    clean_prot = parser.parse_args(
        ["workspace", "cleanup", "--allow-protected"]
    )
    assert clean_prot.allow_protected is True


def test_workspace_list_down_and_cleanup_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    past = ws.to_iso(ws.utc_now() - datetime.timedelta(hours=3))

    ws_app = types.App(
        name=f"{APP_PREFIX}/ws-1",
        display_name="ws/alice/feat-1",
        etag="e-ws-1",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/1"}
            ),
            "cxas.expiry": json.dumps(past),
        },
    )
    plain_app = types.App(
        name=f"{APP_PREFIX}/prod-1",
        display_name="Prod App",
        metadata={},
    )
    ci_app = types.App(
        name=f"{APP_PREFIX}/ci-42",
        display_name="[CI] PR-42",
        etag="e-ci-42",
        metadata={},
        update_time=ws.utc_now() - datetime.timedelta(hours=48),
    )

    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = [ws_app, plain_app, ci_app]
    by_name = {a.name: a for a in [ws_app, plain_app, ci_app]}
    fake_apps.get_app.side_effect = lambda app_name: by_name[app_name]

    with mock.patch(
        "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
    ):
        # 1. list --mine --json
        workspace_cli.workspace_list_cmd(
            argparse.Namespace(
                mine=True,
                team=None,
                include_ci=False,
                json=True,
                project_id="test-proj",
                location="us",
                env=None,
            )
        )
        listed = json.loads(capsys.readouterr().out)
        assert [x["display_name"] for x in listed] == ["ws/alice/feat-1"]

        # 2. down refuses plain non-workspace app
        with pytest.raises(SystemExit) as excinfo:
            workspace_cli.workspace_down_cmd(
                argparse.Namespace(
                    name="Prod App",
                    branch=None,
                    pr=None,
                    force=False,
                    yes=True,
                    project_id="test-proj",
                    location="us",
                    env=None,
                )
            )
        assert excinfo.value.code == 1
        assert "not a workspace" in capsys.readouterr().err
        fake_apps.delete_app.assert_not_called()

        # 3. cleanup --include-ci --dry-run does not delete
        workspace_cli.workspace_cleanup_cmd(
            argparse.Namespace(
                team=None,
                all_users=True,
                include_ci=True,
                ci_ttl_hours=24.0,
                dry_run=True,
                yes=True,
                project_id="test-proj",
                location="us",
                env=None,
            )
        )
        out = capsys.readouterr().out
        assert "[DRY RUN]" in out
        assert "[CI] PR-42" in out
        assert "ws/alice/feat-1" in out
        fake_apps.delete_app.assert_not_called()

        # 4. cleanup --include-ci --yes deletes both expired apps
        workspace_cli.workspace_cleanup_cmd(
            argparse.Namespace(
                team=None,
                all_users=True,
                include_ci=True,
                ci_ttl_hours=24.0,
                dry_run=False,
                yes=True,
                project_id="test-proj",
                location="us",
                env=None,
            )
        )
        assert fake_apps.delete_app.call_count == 2
        assert "deleted 2/2" in capsys.readouterr().out


def test_workspace_up_cmd_prints_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_res = ws.WorkspaceUpResult(
        app_name=f"{APP_PREFIX}/ws-1",
        display_name="ws/alice/feat-1",
        created=True,
        owner="alice@example.com",
        branch="feat/1",
        team="core",
        expiry="2026-12-08T00:00:00Z",
        env_path=tmp_path / "envs" / ".local" / "ws-feat-1.yaml",
    )
    with mock.patch(
        "cxas_scrapi.collab.workspace.workspace_up", return_value=fake_res
    ):
        workspace_cli.workspace_up_cmd(
            argparse.Namespace(
                app_dir=None,
                project_id="test-proj",
                location="us",
                branch=None,
                name=None,
                env=None,
                team="core",
                ttl_days=14.0,
                env_file=None,
                no_env_file=False,
                no_write_env=False,
            )
        )
    out = capsys.readouterr().out
    assert "Workspace created:" in out
    assert "ws/alice/feat-1" in out
    assert "ws-feat-1.yaml" in out
    assert "export CXAS_ENV=ws-feat-1" in out


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], False),
        (["--no-write-env"], True),
    ],
)
def test_workspace_up_no_write_env_flag(
    flags: list[str], expected: bool
) -> None:
    args = get_parser().parse_args(["workspace", "up", *flags])
    assert args.no_write_env is expected


def test_workspace_up_help_shows_env_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        get_parser().parse_args(["workspace", "up", "--help"])
    out = capsys.readouterr().out
    assert "--env ENV" in out
    assert "--no-write-env" in out
    assert "envs/.local/ws-<branch>.yaml" in out


def test_workspace_down_uses_current_branch_not_shared_env_or_stale_cxas_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`workspace down --env dev` and stale `CXAS_ENV` still delete the current feature branch."""
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    dev_cfg = dev_dir / "config.yaml"
    dev_cfg.write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "test-proj", "location": "us"},
                "app_id": "dev-permanent",
                "display_name": "Dev Permanent",
            }
        ),
        encoding="utf-8",
    )
    local_dir = tmp_path / "envs" / ".local"
    local_dir.mkdir(parents=True)
    old_env = local_dir / "ws-feat-old.yaml"
    old_env.write_text(
        yaml.safe_dump(
            {
                "protected": False,
                "locked": False,
                "gcp": {"project_id": "test-proj", "location": "us"},
                "app_id": "ws-old",
                "display_name": "ws/alice/feat-old",
            }
        ),
        encoding="utf-8",
    )
    pay_env = local_dir / "ws-feat-pay.yaml"
    pay_env.write_text(
        yaml.safe_dump(
            {
                "protected": False,
                "locked": False,
                "gcp": {"project_id": "test-proj", "location": "us"},
                "app_id": "ws-pay",
                "display_name": "ws/alice/feat-pay",
            }
        ),
        encoding="utf-8",
    )
    new_env = local_dir / "ws-feat-new.yaml"
    new_env.write_text(
        yaml.safe_dump(
            {
                "protected": False,
                "locked": False,
                "gcp": {"project_id": "test-proj", "location": "us"},
                "app_id": "ws-new",
                "display_name": "ws/alice/feat-new",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    monkeypatch.delenv("CXAS_ENV", raising=False)

    dev_app = types.App(
        name=f"{APP_PREFIX}/dev-permanent",
        display_name="Dev Permanent",
        metadata={},
    )
    old_app = types.App(
        name=f"{APP_PREFIX}/ws-old",
        display_name="ws/alice/feat-old",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/old"}
            )
        },
    )
    pay_app = types.App(
        name=f"{APP_PREFIX}/ws-pay",
        display_name="ws/alice/feat-pay",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/pay"}
            )
        },
    )
    new_app = types.App(
        name=f"{APP_PREFIX}/ws-new",
        display_name="ws/alice/feat-new",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/new"}
            )
        },
    )
    all_apps = [dev_app, old_app, pay_app, new_app]
    by_name = {a.name: a for a in all_apps}
    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = all_apps
    fake_apps.get_app.side_effect = lambda app_name: by_name[app_name]

    # 1. On feat/pay with --env dev -> deletes ws/alice/feat-pay (NOT Dev Permanent)
    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ),
        mock.patch(
            "cxas_scrapi.collab.workspace.current_git_branch",
            return_value="feat/pay",
        ),
    ):
        workspace_cli.workspace_down_cmd(
            argparse.Namespace(
                name=None,
                branch=None,
                pr=None,
                force=False,
                yes=True,
                project_id=None,
                location=None,
                env="dev",
            )
        )

    fake_apps.delete_app.assert_called_once_with(
        app_name=pay_app.name, force=True
    )
    assert not pay_env.exists()
    assert dev_cfg.is_file()
    assert old_env.is_file()

    # 2. On feat/new with stale CXAS_ENV=ws-feat-old -> deletes ws/alice/feat-new
    fake_apps.delete_app.reset_mock()
    monkeypatch.setenv("CXAS_ENV", "ws-feat-old")
    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ),
        mock.patch(
            "cxas_scrapi.collab.workspace.current_git_branch",
            return_value="feat/new",
        ),
    ):
        workspace_cli.workspace_down_cmd(
            argparse.Namespace(
                name=None,
                branch=None,
                pr=None,
                force=False,
                yes=True,
                project_id=None,
                location=None,
                env=None,
            )
        )

    fake_apps.delete_app.assert_called_once_with(
        app_name=new_app.name, force=True
    )
    assert not new_env.exists()
    assert old_env.is_file()

    # 3. On active feature branch feat/active with explicit CLI --env ws-feat-old ->
    #    deletes ws/alice/feat-old (NOT feat/active!).
    active_env = local_dir / "ws-feat-active.yaml"
    active_env.write_text(
        yaml.safe_dump(
            {
                "protected": False,
                "locked": False,
                "gcp": {"project_id": "test-proj", "location": "us"},
                "app_id": "ws-active",
                "display_name": "ws/alice/feat-active",
            }
        ),
        encoding="utf-8",
    )
    active_app = types.App(
        name=f"{APP_PREFIX}/ws-active",
        display_name="ws/alice/feat-active",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/active"}
            )
        },
    )
    all_apps.append(active_app)
    by_name[active_app.name] = active_app
    fake_apps.list_apps.return_value = all_apps
    fake_apps.delete_app.reset_mock()
    monkeypatch.delenv("CXAS_ENV", raising=False)
    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ),
        mock.patch(
            "cxas_scrapi.collab.workspace.current_git_branch",
            return_value="feat/active",
        ),
    ):
        workspace_cli.workspace_down_cmd(
            argparse.Namespace(
                name=None,
                branch=None,
                pr=None,
                force=False,
                yes=True,
                project_id=None,
                location=None,
                env="ws-feat-old",
            )
        )

    fake_apps.delete_app.assert_called_once_with(
        app_name=old_app.name, force=True
    )
    assert not old_env.exists()
    assert active_env.is_file()


@pytest.mark.parametrize("current_branch", ["main", None])
def test_workspace_down_local_cli_env_fallback_on_shared_or_detached_branch(
    current_branch: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """On main/detached HEAD, only explicit CLI `--env <local>` falls back; shared env and CXAS_ENV refuse."""
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "test-proj", "location": "us"},
                "app_id": "dev-permanent",
                "display_name": "Dev Permanent",
            }
        ),
        encoding="utf-8",
    )
    local_dir = tmp_path / "envs" / ".local"
    local_dir.mkdir(parents=True)
    custom_env = local_dir / "ws-custom.yaml"
    custom_env.write_text(
        yaml.safe_dump(
            {
                "protected": False,
                "locked": False,
                "gcp": {"project_id": "test-proj", "location": "us"},
                "app_id": "ws-custom-id",
                "display_name": "custom-sandbox",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    monkeypatch.delenv("CXAS_ENV", raising=False)

    custom_app = types.App(
        name=f"{APP_PREFIX}/ws-custom-id",
        display_name="custom-sandbox",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/custom"}
            )
        },
    )
    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = [custom_app]
    fake_apps.get_app.return_value = custom_app

    # 1. Shared CLI `--env dev` refuses (does not select permanent app)
    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ),
        mock.patch(
            "cxas_scrapi.collab.workspace.current_git_branch",
            return_value=current_branch,
        ),
        pytest.raises(SystemExit) as excinfo,
    ):
        workspace_cli.workspace_down_cmd(
            argparse.Namespace(
                name=None,
                branch=None,
                pr=None,
                force=False,
                yes=True,
                project_id=None,
                location=None,
                env="dev",
            )
        )
    assert excinfo.value.code == 1
    assert "Could not determine workspace" in capsys.readouterr().err
    fake_apps.delete_app.assert_not_called()

    # 2. Stale `CXAS_ENV=ws-custom` refuses (env var never falls back)
    monkeypatch.setenv("CXAS_ENV", "ws-custom")
    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ),
        mock.patch(
            "cxas_scrapi.collab.workspace.current_git_branch",
            return_value=current_branch,
        ),
        pytest.raises(SystemExit) as excinfo,
    ):
        workspace_cli.workspace_down_cmd(
            argparse.Namespace(
                name=None,
                branch=None,
                pr=None,
                force=False,
                yes=True,
                project_id=None,
                location=None,
                env=None,
            )
        )
    assert excinfo.value.code == 1
    assert "Could not determine workspace" in capsys.readouterr().err
    fake_apps.delete_app.assert_not_called()

    # 3. Explicit CLI `--env ws-custom` falls back and deletes + cleans local file
    monkeypatch.delenv("CXAS_ENV", raising=False)
    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ),
        mock.patch(
            "cxas_scrapi.collab.workspace.current_git_branch",
            return_value=current_branch,
        ),
    ):
        workspace_cli.workspace_down_cmd(
            argparse.Namespace(
                name=None,
                branch=None,
                pr=None,
                force=False,
                yes=True,
                project_id=None,
                location=None,
                env="ws-custom",
            )
        )
    fake_apps.delete_app.assert_called_once_with(
        app_name=custom_app.name, force=True
    )
    assert not custom_env.exists()


def test_workspace_cli_refuses_explicit_project_or_location_when_cxas_env_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When CXAS_ENV is active, explicit --project-id / --location fail fast."""
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    alice_dir = tmp_path / "envs" / "alice"
    alice_dir.mkdir(parents=True)
    (alice_dir / "config.yaml").write_text(
        yaml.safe_dump({"gcp": {"project_id": "alice-proj", "location": "us"}}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_ENV", "alice")

    with mock.patch("cxas_scrapi.cli.workspace_cli.Apps") as mock_apps:
        for fn, ns in [
            (
                workspace_cli.workspace_list_cmd,
                argparse.Namespace(
                    mine=False,
                    team=None,
                    include_ci=False,
                    json=False,
                    project_id="other-proj",
                    location="eu",
                    env=None,
                ),
            ),
            (
                workspace_cli.workspace_down_cmd,
                argparse.Namespace(
                    name="ws/alice/feat-1",
                    branch=None,
                    pr=None,
                    force=False,
                    yes=True,
                    project_id="other-proj",
                    location="eu",
                    env=None,
                ),
            ),
            (
                workspace_cli.workspace_cleanup_cmd,
                argparse.Namespace(
                    team=None,
                    all_users=False,
                    include_ci=False,
                    ci_ttl_hours=24.0,
                    dry_run=True,
                    yes=True,
                    project_id="other-proj",
                    location="eu",
                    env=None,
                ),
            ),
        ]:
            with pytest.raises(SystemExit) as excinfo:
                fn(ns)
            assert excinfo.value.code == 1
            err = capsys.readouterr().err
            assert "CXAS_ENV" in err
        mock_apps.assert_not_called()


def test_workspace_down_pr_matches_agent_suffix_and_cleanup_exits_nonzero_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Follow-ups: `--pr` matches `[CI] PR-<num> <agent>` and cleanup exits 1 on deletion failure."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    ci_app = types.App(
        name=f"{APP_PREFIX}/ci-42",
        display_name="[CI] PR-42 billing-agent",
        etag="e-ci-42",
        metadata={},
        update_time=ws.utc_now() - datetime.timedelta(hours=48),
    )
    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = [ci_app]
    fake_apps.get_app.return_value = ci_app

    with mock.patch(
        "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
    ):
        workspace_cli.workspace_down_cmd(
            argparse.Namespace(
                name=None,
                branch=None,
                pr="42",
                force=False,
                yes=True,
                project_id="test-proj",
                location="us",
                env=None,
            )
        )
    fake_apps.delete_app.assert_called_once_with(
        app_name=ci_app.name, force=True
    )

    # Cleanup exits non-zero when a deletion fails
    fake_apps.delete_app.side_effect = RuntimeError("permission denied")
    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ),
        pytest.raises(SystemExit) as excinfo,
    ):
        workspace_cli.workspace_cleanup_cmd(
            argparse.Namespace(
                team=None,
                all_users=True,
                include_ci=True,
                ci_ttl_hours=24.0,
                dry_run=False,
                yes=True,
                project_id="test-proj",
                location="us",
                env=None,
            )
        )
    assert excinfo.value.code == 1


def test_confirm_handles_eof_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    with mock.patch("builtins.input", side_effect=EOFError):
        assert workspace_cli._confirm("Delete?", assume_yes=False) is False


def _setup_protected_prod_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()
    env_dir = tmp_path / "envs" / "prod"
    env_dir.mkdir(parents=True)
    (env_dir / "config.yaml").write_text(
        "protected: true\ngcp:\n  project_id: test-proj\n  location: us\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")


def test_workspace_down_enforces_protected_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_protected_prod_env(tmp_path, monkeypatch)
    ws_app = types.App(
        name=f"{APP_PREFIX}/ws-1",
        display_name="ws/alice/feat-1",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/1"}
            )
        },
    )
    fake_apps = mock.MagicMock()

    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ) as mock_apps_cls,
        mock.patch.object(ws, "find_app", return_value=ws_app),
        mock.patch.object(ws, "delete_workspace") as mock_delete,
    ):
        with pytest.raises(SystemExit) as excinfo:
            workspace_cli.workspace_down_cmd(
                argparse.Namespace(
                    name="ws/alice/feat-1",
                    branch=None,
                    pr=None,
                    force=False,
                    yes=True,
                    project_id=None,
                    location=None,
                    env="prod",
                    allow_protected=False,
                )
            )
        assert excinfo.value.code == 1
        assert "protected env" in capsys.readouterr().err
        mock_apps_cls.assert_not_called()
        mock_delete.assert_not_called()

        workspace_cli.workspace_down_cmd(
            argparse.Namespace(
                name="ws/alice/feat-1",
                branch=None,
                pr=None,
                force=False,
                yes=True,
                project_id=None,
                location=None,
                env="prod",
                allow_protected=True,
            )
        )
        mock_apps_cls.assert_called_once()
        mock_delete.assert_called_once_with(fake_apps, ws_app, force=False)


def test_workspace_cleanup_enforces_protected_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_protected_prod_env(tmp_path, monkeypatch)
    fake_apps = mock.MagicMock()

    with (
        mock.patch(
            "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
        ) as mock_apps_cls,
        mock.patch.object(
            ws, "expired_workspaces", return_value=[]
        ) as mock_expired,
    ):
        with pytest.raises(SystemExit) as excinfo:
            workspace_cli.workspace_cleanup_cmd(
                argparse.Namespace(
                    team=None,
                    all_users=False,
                    include_ci=False,
                    ci_ttl_hours=24.0,
                    dry_run=False,
                    yes=True,
                    project_id=None,
                    location=None,
                    env="prod",
                    allow_protected=False,
                )
            )
        assert excinfo.value.code == 1
        assert "protected env" in capsys.readouterr().err
        mock_apps_cls.assert_not_called()
        mock_expired.assert_not_called()

        workspace_cli.workspace_cleanup_cmd(
            argparse.Namespace(
                team=None,
                all_users=False,
                include_ci=False,
                ci_ttl_hours=24.0,
                dry_run=False,
                yes=True,
                project_id=None,
                location=None,
                env="prod",
                allow_protected=True,
            )
        )
        assert mock_apps_cls.call_count == 1
        assert mock_expired.call_count == 1

        workspace_cli.workspace_cleanup_cmd(
            argparse.Namespace(
                team=None,
                all_users=False,
                include_ci=False,
                ci_ttl_hours=24.0,
                dry_run=True,
                yes=True,
                project_id=None,
                location=None,
                env="prod",
                allow_protected=False,
            )
        )
        assert mock_apps_cls.call_count == 2
        assert mock_expired.call_count == 2


def test_workspace_cleanup_skips_workspace_extended_after_listing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cleanup skips workspaces whose TTL was extended after listing."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    past = ws.to_iso(ws.utc_now() - datetime.timedelta(hours=3))
    future = ws.to_iso(ws.utc_now() + datetime.timedelta(days=7))

    ws_renewed_stale = types.App(
        name=f"{APP_PREFIX}/ws-1",
        display_name="ws/alice/feat-renewed",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/renewed"}
            ),
            "cxas.expiry": json.dumps(past),
        },
    )
    ws_renewed_fresh = types.App(
        name=f"{APP_PREFIX}/ws-1",
        display_name="ws/alice/feat-renewed",
        locked=True,
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/renewed"}
            ),
            "cxas.expiry": json.dumps(future),
            "cxas.lock": json.dumps(
                {"by": "alice@example.com", "until": "2099-01-01T00:00:00Z"}
            ),
        },
    )
    ws_expired = types.App(
        name=f"{APP_PREFIX}/ws-2",
        display_name="ws/alice/feat-expired",
        etag="e-ws-2",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/expired"}
            ),
            "cxas.expiry": json.dumps(past),
        },
    )

    fresh_by_name = {
        ws_renewed_fresh.name: ws_renewed_fresh,
        ws_expired.name: ws_expired,
    }
    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = [ws_renewed_stale, ws_expired]
    fake_apps.get_app.side_effect = lambda app_name: fresh_by_name[app_name]

    with mock.patch(
        "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
    ):
        workspace_cli.workspace_cleanup_cmd(
            argparse.Namespace(
                team=None,
                all_users=False,
                include_ci=False,
                ci_ttl_hours=24.0,
                dry_run=False,
                yes=True,
                project_id="test-proj",
                location="us",
                env=None,
            )
        )

    out = capsys.readouterr().out
    assert "Skipped: Workspace 'ws/alice/feat-renewed'" in out
    assert "is no longer expired" in out
    assert "skipping deletion" not in out
    assert "deleted 1/2 workspace(s) (1 skipped)" in out
    fake_apps.client.update_app.assert_not_called()
    fake_apps.delete_app.assert_called_once_with(
        app_name=ws_expired.name, force=True, etag="e-ws-2"
    )


def test_workspace_cleanup_skips_etag_conflict_after_concurrent_renewal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cleanup skips cleanly (exit 0) when DeleteApp etag conflict is due to renewal."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    past = ws.to_iso(ws.utc_now() - datetime.timedelta(hours=3))
    future = ws.to_iso(ws.utc_now() + datetime.timedelta(days=7))
    app_name = f"{APP_PREFIX}/ws-race"

    ws_expired = types.App(
        name=app_name,
        display_name="ws/alice/feat-race",
        etag="e1",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/race"}
            ),
            "cxas.expiry": json.dumps(past),
        },
    )
    ws_renewed = types.App(
        name=app_name,
        display_name="ws/alice/feat-race",
        etag="e2",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/race"}
            ),
            "cxas.expiry": json.dumps(future),
        },
    )

    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = [ws_expired]
    fake_apps.get_app.side_effect = [ws_expired, ws_renewed]
    fake_apps.delete_app.side_effect = gexc.Aborted("etag mismatch")

    with mock.patch(
        "cxas_scrapi.cli.workspace_cli.Apps", return_value=fake_apps
    ):
        workspace_cli.workspace_cleanup_cmd(
            argparse.Namespace(
                team=None,
                all_users=False,
                include_ci=False,
                ci_ttl_hours=24.0,
                dry_run=False,
                yes=True,
                project_id="test-proj",
                location="us",
                env=None,
            )
        )

    out = capsys.readouterr().out
    assert "Skipped: Workspace 'ws/alice/feat-race'" in out
    assert "deleted 0/1 workspace(s) (1 skipped)" in out
