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

"""Unit tests for cxas_scrapi.collab.workspace."""

from __future__ import annotations

import datetime
import json
from typing import TYPE_CHECKING, Any
from unittest import mock

import pytest
import yaml
from google.api_core import exceptions as gexc
from google.cloud.ces_v1beta import types

from cxas_scrapi.collab import workspace as ws

if TYPE_CHECKING:
    from pathlib import Path

APP_PREFIX = "projects/test-proj/locations/us/apps"


def _make_app(
    app_id: str,
    display_name: str,
    metadata: dict[str, Any] | None = None,
    update_time: datetime.datetime | None = None,
) -> types.App:
    encoded = {
        k: (v if isinstance(v, str) else json.dumps(v))
        for k, v in (metadata or {}).items()
    }
    kwargs: dict[str, Any] = {
        "name": f"{APP_PREFIX}/{app_id}",
        "display_name": display_name,
        "metadata": encoded,
    }
    if update_time is not None:
        kwargs["update_time"] = update_time
    return types.App(**kwargs)


def test_is_workspace_recognizes_cxas_workspace_without_parent() -> None:
    # Local workspace created via `workspace up` has cxas.workspace, NO cxas.parent
    app = _make_app(
        "ws-1",
        "ws/alice/feat-x",
        metadata={
            "cxas.workspace": {"owner": "alice@example.com", "branch": "feat/x"}
        },
    )
    info = ws.workspace_info_from_app(app)
    assert info.is_workspace is True
    assert info.parent_app is None
    assert info.owner == "alice@example.com"
    assert info.branch == "feat/x"

    # Plain app is NOT a workspace
    plain = _make_app("plain-1", "Production Agent")
    assert ws.workspace_info_from_app(plain).is_workspace is False

    # [CI] PR-* app IS recognized as a CI workspace
    ci_app = _make_app("ci-1", "[CI] PR-42")
    ci_info = ws.workspace_info_from_app(ci_app)
    assert ci_info.is_ci is True
    assert ci_info.is_workspace is True


def test_delete_workspace_enforces_not_a_workspace_and_not_owner() -> None:
    apps = mock.MagicMock()

    plain = _make_app("plain-1", "Prod")
    with pytest.raises(ws.NotAWorkspaceError):
        ws.delete_workspace(apps, plain, user="alice@example.com")
    apps.delete_app.assert_not_called()

    bobs = _make_app(
        "ws-bob",
        "ws/bob/feat-y",
        metadata={"cxas.workspace": {"owner": "bob@example.com"}},
    )
    with pytest.raises(ws.NotOwnerError):
        ws.delete_workspace(apps, bobs, user="alice@example.com", force=False)
    apps.delete_app.assert_not_called()

    # Force allows deleting another user's workspace
    apps.get_app.return_value = bobs
    ws.delete_workspace(apps, bobs, user="alice@example.com", force=True)
    apps.delete_app.assert_called_once_with(
        app_name=f"{APP_PREFIX}/ws-bob", force=True
    )


def test_expired_workspaces_includes_expired_ci_pr_apps() -> None:
    now = datetime.datetime(
        2026, 11, 24, 16, 0, 0, tzinfo=datetime.timezone.utc
    )
    past = ws.to_iso(now - datetime.timedelta(hours=2))
    future = ws.to_iso(now + datetime.timedelta(days=5))

    expired_ws = _make_app(
        "ws-old",
        "ws/alice/old",
        metadata={
            "cxas.workspace": {"owner": "alice@example.com"},
            "cxas.expiry": past,
        },
    )
    fresh_ws = _make_app(
        "ws-fresh",
        "ws/alice/fresh",
        metadata={
            "cxas.workspace": {"owner": "alice@example.com"},
            "cxas.expiry": future,
        },
    )
    old_ci = _make_app(
        "ci-old",
        "[CI] PR-99",
        update_time=now - datetime.timedelta(hours=48),
    )
    new_ci = _make_app(
        "ci-new",
        "[CI] PR-100",
        update_time=now - datetime.timedelta(hours=2),
    )

    apps = mock.MagicMock()
    apps.list_apps.return_value = [expired_ws, fresh_ws, old_ci, new_ci]

    found = ws.expired_workspaces(
        apps,
        owner="alice@example.com",
        all_users=False,
        include_ci=True,
        ci_ttl_hours=24.0,
        now=now,
    )
    assert [i.display_name for i in found] == ["[CI] PR-99", "ws/alice/old"]
    assert ws.count_by_owner(found) == {"[CI]": 1, "alice@example.com": 1}

    without_ci = ws.expired_workspaces(
        apps,
        owner="alice@example.com",
        include_ci=False,
        now=now,
    )
    assert [i.display_name for i in without_ci] == ["ws/alice/old"]


def test_workspace_up_refuses_shared_branch_without_explicit_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ws.SharedBranchError, match="main"):
        ws.workspace_up(
            app_dir=str(tmp_path),
            project_id="test-proj",
            location="us",
            branch="main",
            apps=mock.MagicMock(),
            user="alice@example.com",
        )


def test_workspace_up_idempotent_creates_updates_and_writes_local_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "src" / "agent"
    app_dir.mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Base App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "dev-proj",
                    "location": "europe-west2",
                },
                "app_id": "shared-dev",
                "app_dir": "src/agent",
                "overrides": {
                    "app.json": {"displayName": "Shared Dev"},
                },
            }
        ),
        encoding="utf-8",
    )
    local_dir = tmp_path / "envs" / ".local"
    monkeypatch.chdir(tmp_path)

    state: dict[str, Any] = {"exists": False, "metadata": {}, "etag": "e1"}
    ws_app_name = "projects/dev-proj/locations/europe-west2/apps/ws-123"

    fake_apps = mock.MagicMock()

    def _list_apps() -> list[types.App]:
        if state["exists"]:
            return [
                types.App(
                    name=ws_app_name,
                    display_name="ws/alice/feat-my-feature",
                    metadata=dict(state["metadata"]),
                    etag=state["etag"],
                )
            ]
        return []

    def _get_app(name: str) -> types.App:
        return types.App(
            name=name,
            metadata=dict(state["metadata"]),
            locked=False,
            etag=state["etag"],
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        state["metadata"] = dict(request.app.metadata)
        state["etag"] += "x"
        return _get_app(request.app.name)

    fake_apps.list_apps.side_effect = _list_apps
    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app

    def _fake_push(**_kwargs: Any) -> str:
        state["exists"] = True
        return ws_app_name

    with mock.patch("cxas_scrapi.cli.app._app_push", side_effect=_fake_push):
        # First call creates workspace and writes envs/.local/ws-<branch>.yaml
        res1 = ws.workspace_up(
            env="dev",
            branch="feat/my-feature",
            team="payments",
            ttl_days=7,
            apps=fake_apps,
            user="alice@example.com",
        )
        assert res1.created is True
        assert res1.display_name == "ws/alice/feat-my-feature"
        assert res1.env_path == local_dir / "ws-feat-my-feature.yaml"
        assert res1.env_path.is_file()

        written = yaml.safe_load(res1.env_path.read_text(encoding="utf-8"))
        assert written["protected"] is False
        assert written["locked"] is False
        assert written["gcp"]["project_id"] == "dev-proj"
        assert written["gcp"]["location"] == "europe-west2"
        assert written["app_id"] == "ws-123"
        assert written["display_name"] == "ws/alice/feat-my-feature"
        assert written["overrides"]["app.json"]["displayName"] == (
            "ws/alice/feat-my-feature"
        )
        assert "cxas.workspace" in state["metadata"]
        assert "cxas.expiry" in state["metadata"]
        assert json.loads(state["metadata"]["cxas.team"]) == "payments"

        # Second call is idempotent (updates existing app)
        res2 = ws.workspace_up(
            env="dev",
            branch="feat/my-feature",
            apps=fake_apps,
            user="alice@example.com",
        )
        assert res2.created is False
        assert res2.app_name == ws_app_name


def test_no_merge_engine_exported() -> None:
    assert not hasattr(ws, "merge_workspace")
    assert not hasattr(ws, "MergePlan")
    assert not hasattr(ws, "MergeResult")


def test_workspace_up_without_env_pins_display_name_and_respects_cxas_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With env=None, staging & ws-*.yaml must still pin displayName;
    with CXAS_ENV set, workspace_up must inherit it."""
    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Base Tracked Name", "rootAgent": "root"}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    ws_app_name = "projects/p1/locations/us/apps/ws-999"
    state: dict[str, Any] = {"metadata": {}, "etag": "e1"}
    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name,
        metadata=dict(state["metadata"]),
        locked=False,
        etag=state["etag"],
    )

    def _update(request: types.UpdateAppRequest) -> types.App:
        state["metadata"] = dict(request.app.metadata)
        state["etag"] += "x"
        return fake_apps.get_app(request.app.name)

    fake_apps.client.update_app.side_effect = _update

    captured_envs: list[Any] = []

    def _fake_push(**kwargs: Any) -> str:
        captured_envs.append(kwargs.get("env"))
        return ws_app_name

    with mock.patch(
        "cxas_scrapi.cli.app._app_push", autospec=True, side_effect=_fake_push
    ):
        res = ws.workspace_up(
            app_dir=str(app_dir),
            project_id="p1",
            location="us",
            name="ws-custom",
            env=None,
            apps=fake_apps,
            user="alice@example.com",
        )

    assert captured_envs[0] is not None
    assert captured_envs[0].app_overrides["displayName"] == "ws-custom"
    assert res.env_path is not None
    written = yaml.safe_load(res.env_path.read_text(encoding="utf-8"))
    assert written["overrides"]["app.json"]["displayName"] == "ws-custom"

    # Now set CXAS_ENV=envdev and omit env= arg; project/location come from it
    envdev_dir = tmp_path / "envs" / "envdev"
    envdev_dir.mkdir(parents=True)
    (envdev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "env-proj",
                    "location": "europe-west2",
                },
                "app_dir": "agent",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CXAS_ENV", "envdev")
    with mock.patch("cxas_scrapi.cli.app._app_push", side_effect=_fake_push):
        res_env = ws.workspace_up(
            name="ws-from-env",
            env=None,
            apps=fake_apps,
            user="alice@example.com",
        )
    assert res_env.env_path is not None
    written_env = yaml.safe_load(res_env.env_path.read_text(encoding="utf-8"))
    assert written_env["gcp"]["project_id"] == "env-proj"
    assert written_env["gcp"]["location"] == "europe-west2"


def test_apps_delete_app_waits_for_lro() -> None:
    """Apps.delete_app waits on the DeleteApp LRO .result() before returning."""
    from cxas_scrapi.core.apps import Apps  # noqa: PLC0415

    apps_inst = Apps.__new__(Apps)
    fake_lro = mock.MagicMock()
    fake_client = mock.MagicMock()
    fake_client.delete_app.return_value = fake_lro
    apps_inst.client = fake_client

    apps_inst.delete_app("projects/p/locations/us/apps/ws-1")
    fake_client.delete_app.assert_called_once()
    fake_lro.result.assert_called_once()


def test_delete_workspace_unlocks_locked_app_before_delete() -> None:
    """delete_workspace unlocks natively locked workspace apps before DeleteApp."""
    app_name = "projects/p/locations/us/apps/ws-locked"
    state: dict[str, Any] = {
        "locked": True,
        "etag": "e1",
        "metadata": {
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/x"}
            ),
            "cxas.lock": json.dumps(
                {"by": "alice@example.com", "until": "2099-01-01T00:00:00Z"}
            ),
        },
    }
    call_order: list[str] = []

    def _get_app(app_name: str) -> types.App:
        return types.App(
            name=app_name,
            display_name="ws/alice/feat-x",
            locked=state["locked"],
            metadata=dict(state["metadata"]),
            etag=state["etag"],
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        call_order.append("unlock")
        if "metadata" in request.update_mask.paths:
            state["metadata"] = dict(request.app.metadata)
        if "locked" in request.update_mask.paths:
            state["locked"] = bool(request.app.locked)
        state["etag"] += "x"
        return _get_app(request.app.name)

    def _delete_app(app_name: str, force: bool = False) -> None:
        del app_name, force
        call_order.append("delete")
        assert state["locked"] is False
        assert "cxas.lock" not in state["metadata"]

    fake_apps = mock.MagicMock()
    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app
    fake_apps.delete_app.side_effect = _delete_app

    # Passing WorkspaceInfo (like cleanup does) fetches full app and unlocks
    info = ws.workspace_info_from_app(_get_app(app_name))
    ws.delete_workspace(fake_apps, info, user="alice@example.com")
    assert call_order == ["unlock", "delete"]

    # Passing a ListApps App proto (where CES omits locked -> False) must ALSO
    # fetch GetApp (locked=True) and unlock before DeleteApp.
    state["locked"] = True
    state["metadata"]["cxas.lock"] = json.dumps(
        {"by": "alice@example.com", "until": "2099-01-01T00:00:00Z"}
    )
    call_order.clear()
    stale_list_app = types.App(
        name=app_name,
        display_name="ws/alice/feat-x",
        locked=False,
        metadata=dict(state["metadata"]),
        etag=state["etag"],
    )
    ws.delete_workspace(fake_apps, stale_list_app, user="alice@example.com")
    assert call_order == ["unlock", "delete"]


def test_workspace_up_env_file_isolation_and_parallel_branches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify branch-scoped envs, shared env_file warning, --no-env-file, and envs/.local/environment.json."""
    from cxas_scrapi.utils.envs import load_env  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "src" / "agent"
    app_dir.mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Shared Dev"}), encoding="utf-8"
    )
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    dev_env = dev_dir / "environment.json"
    dev_env.write_text("{}", encoding="utf-8")
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "p1", "location": "us"},
                "app_dir": "src/agent",
            }
        ),
        encoding="utf-8",
    )
    local_dir = tmp_path / "envs" / ".local"
    monkeypatch.chdir(tmp_path)

    state: dict[str, Any] = {"metadata": {}, "etag": "e1"}
    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name,
        metadata=dict(state["metadata"]),
        locked=False,
        etag=state["etag"],
    )
    fake_apps.client.update_app.side_effect = lambda request: types.App(
        name=request.app.name,
        metadata=dict(request.app.metadata),
        locked=False,
        etag="e2",
    )

    seen_env_files: list[str | None] = []

    def _fake_push(**kwargs: Any) -> str:
        seen_env_files.append(kwargs.get("env_file"))
        return "projects/p1/locations/us/apps/ws-1"

    with mock.patch("cxas_scrapi.cli.app._app_push", side_effect=_fake_push):
        # 1. Inheriting shared dev env_file warns on stderr & writes branch-scoped env
        res_a = ws.workspace_up(
            env="dev",
            branch="feat/branch-a",
            apps=fake_apps,
            user="alice@example.com",
        )
        err_a = capsys.readouterr().err
        assert "inheriting shared env_file" in err_a
        assert "envs/.local/environment.json" in err_a
        assert res_a.env_path == local_dir / "ws-feat-branch-a.yaml"
        assert seen_env_files[-1] == str(dev_env.resolve())

        # 2. --no-env-file skips base env's env_file with no warning & separate branch env
        res_b = ws.workspace_up(
            env="dev",
            branch="feat/branch-b",
            use_base_env_file=False,
            apps=fake_apps,
            user="alice@example.com",
        )
        err_b = capsys.readouterr().err
        assert err_b == ""
        assert res_b.env_path == local_dir / "ws-feat-branch-b.yaml"
        assert res_a.env_path.is_file()
        assert res_b.env_path.is_file()
        assert seen_env_files[-1] is None

        # 3. Global envs/.local/environment.json overrides shared dev env_file with a warning
        ws_env = local_dir / "environment.json"
        ws_env.write_text("{}", encoding="utf-8")
        res_c = ws.workspace_up(
            env="dev",
            branch="feat/branch-c",
            apps=fake_apps,
            user="alice@example.com",
        )
        err_c = capsys.readouterr().err
        assert "overriding env 'dev' env_file" in err_c
        assert "envs/.local/dev/environment.json" in err_c
        assert seen_env_files[-1] == str(ws_env.resolve())
        assert res_c.env_path is not None

        # 4. Per-env envs/.local/dev/environment.json wins over global with ZERO warning
        #    and is NOT misdetected as an env by list_envs().
        per_env_file = local_dir / "dev" / "environment.json"
        per_env_file.parent.mkdir(parents=True, exist_ok=True)
        per_env_file.write_text('{"isolated": true}', encoding="utf-8")
        res_d = ws.workspace_up(
            env="dev",
            branch="feat/branch-d",
            apps=fake_apps,
            user="alice@example.com",
        )
        assert capsys.readouterr().err == ""
        assert seen_env_files[-1] == str(per_env_file.resolve())
        assert res_d.env_path is not None

        from cxas_scrapi.utils.envs import list_envs  # noqa: PLC0415

        listed_names = [s.name for s in list_envs()]
        assert "environment" not in listed_names
        assert "dev.environment" not in listed_names

        # Reloading branch-b stays None (no auto-discovery for envs/.local/);
        # reloading branch-c resolves to envs/.local/environment.json;
        # reloading branch-d resolves to envs/.local/dev/environment.json.
        reloaded_b = load_env(res_b.env_path.stem)
        reloaded_c = load_env(res_c.env_path.stem)
        reloaded_d = load_env(res_d.env_path.stem)
        assert reloaded_b is not None
        assert reloaded_b.env_file is None
        assert reloaded_c is not None
        assert reloaded_c.env_file == ws_env.resolve()
        assert reloaded_d is not None
        assert reloaded_d.env_file == per_env_file.resolve()


def test_workspace_up_refuses_non_workspace_foreign_owner_and_protected_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """workspace_up must never overwrite non-workspaces, foreign workspaces, or protected envs."""
    from cxas_scrapi.utils.envs import ProtectedEnvError  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    prod_dir = tmp_path / "envs" / "prod"
    prod_dir.mkdir(parents=True)
    (prod_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "protected": True,
                "gcp": {"project_id": "prod-proj", "location": "us"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)

    fake_apps = mock.MagicMock()
    with (
        mock.patch("cxas_scrapi.cli.app._app_push") as mock_push,
        pytest.raises(ProtectedEnvError),
    ):
        ws.workspace_up(
            env="prod",
            name="Prod App",
            apps=fake_apps,
            user="alice@example.com",
        )
    mock_push.assert_not_called()

    # Non-workspace existing app -> NotAWorkspaceError before push
    plain = _make_app("prod-1", "Shared Dev")
    fake_apps.list_apps.return_value = [plain]
    with (
        mock.patch("cxas_scrapi.cli.app._app_push") as mock_push,
        pytest.raises(ws.NotAWorkspaceError),
    ):
        ws.workspace_up(
            app_dir=str(tmp_path),
            project_id="dev-proj",
            location="us",
            name="Shared Dev",
            apps=fake_apps,
            user="alice@example.com",
        )
    mock_push.assert_not_called()

    # Foreign-owned existing workspace -> NotOwnerError before push
    bobs = _make_app(
        "ws-bob",
        "ws/bob/shared",
        metadata={"cxas.workspace": {"owner": "bob@example.com"}},
    )
    fake_apps.list_apps.return_value = [bobs]
    with (
        mock.patch("cxas_scrapi.cli.app._app_push") as mock_push,
        pytest.raises(ws.NotOwnerError),
    ):
        ws.workspace_up(
            app_dir=str(tmp_path),
            project_id="dev-proj",
            location="us",
            name="ws/bob/shared",
            apps=fake_apps,
            user="alice@example.com",
        )
    mock_push.assert_not_called()


def test_user_matches_rejects_cross_domain_emails() -> None:
    """Blocking #3: full emails on different domains must not match."""
    assert ws._user_matches("alice@google.com", "alice@google.com") is True
    assert ws._user_matches("alice@vendor-a.com", "alice@google.com") is False
    assert (
        ws._user_matches(
            "ci@proj-a.iam.gserviceaccount.com",
            "ci@proj-b.iam.gserviceaccount.com",
        )
        is False
    )
    # Bare username fallback still works
    assert ws._user_matches("alice@google.com", "alice") is True
    assert ws._user_matches("alice", "alice@google.com") is True


def test_workspace_up_from_subdirectory_serializes_project_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running workspace_up from a subdirectory writes project_root-relative paths."""
    from cxas_scrapi.utils.envs import load_env  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    sub = tmp_path / "agents" / "billing"
    sub.mkdir(parents=True)
    (sub / "app.json").write_text(
        json.dumps({"displayName": "Billing"}), encoding="utf-8"
    )
    env_file = sub / "local-env.json"
    env_file.write_text("{}", encoding="utf-8")
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump({"gcp": {"project_id": "p1", "location": "us"}}),
        encoding="utf-8",
    )

    monkeypatch.chdir(sub)

    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name, metadata={}, locked=False, etag="e1"
    )
    fake_apps.client.update_app.side_effect = lambda request: types.App(
        name=request.app.name,
        metadata=dict(request.app.metadata),
        locked=False,
        etag="e2",
    )

    with mock.patch(
        "cxas_scrapi.cli.app._app_push",
        return_value="projects/p1/locations/us/apps/ws-sub",
    ):
        res = ws.workspace_up(
            app_dir=".",
            env="dev",
            branch="feat/sub-dir",
            env_file="local-env.json",
            apps=fake_apps,
            user="alice@example.com",
        )

    assert res.env_path is not None
    written = yaml.safe_load(res.env_path.read_text(encoding="utf-8"))
    assert written["app_dir"] == "agents/billing"
    assert written["env_file"] == "agents/billing/local-env.json"

    # Reloading via load_env from project root resolves to exact subpaths
    monkeypatch.chdir(tmp_path)
    reloaded = load_env(res.env_path.stem)
    assert reloaded is not None
    assert reloaded.app_dir == sub.resolve()
    assert reloaded.env_file == env_file.resolve()


def test_delete_workspace_respects_foreign_lock_and_propagates_get_app_error() -> (
    None
):
    """Blocking #5: delete_workspace checks foreign locks when force=False and propagates get_app errors."""
    from cxas_scrapi.collab.metadata import LockHeldError  # noqa: PLC0415

    app_name = f"{APP_PREFIX}/ws-locked-foreign"
    locked_app = types.App(
        name=app_name,
        display_name="ws/alice/feat-z",
        locked=True,
        etag="e1",
        metadata={
            "cxas.workspace": json.dumps({"owner": "alice@example.com"}),
            "cxas.lock": json.dumps(
                {"by": "bob@example.com", "until": "2099-01-01T00:00:00Z"}
            ),
        },
    )

    fake_apps = mock.MagicMock()
    fake_apps.get_app.return_value = locked_app

    with pytest.raises(LockHeldError):
        ws.delete_workspace(
            fake_apps, locked_app, user="alice@example.com", force=False
        )
    fake_apps.delete_app.assert_not_called()

    # Propagates get_app errors instead of swallowing
    fake_apps.get_app.side_effect = RuntimeError("CES unavailable")
    with pytest.raises(RuntimeError, match="CES unavailable"):
        ws.delete_workspace(
            fake_apps, locked_app, user="alice@example.com", force=True
        )
    fake_apps.delete_app.assert_not_called()


def test_pin_display_name_handles_wrapped_app_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wrapped {'app': {...}} overrides keep workspace displayName after merge."""
    from cxas_scrapi.utils.envs import merge_app_config_data  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "p1", "location": "us"},
                "overrides": {
                    "app.json": {
                        "app": {
                            "displayName": "Shared Dev",
                            "description": "Dev desc",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name, metadata={}, locked=False, etag="e1"
    )
    fake_apps.client.update_app.side_effect = lambda request: types.App(
        name=request.app.name,
        metadata=dict(request.app.metadata),
        locked=False,
        etag="e2",
    )
    captured: list[Any] = []

    def _fake_push(**kwargs: Any) -> str:
        captured.append(kwargs["env"])
        return "projects/p1/locations/us/apps/ws-wrap"

    with mock.patch(
        "cxas_scrapi.cli.app._app_push", autospec=True, side_effect=_fake_push
    ):
        res = ws.workspace_up(
            env="dev",
            branch="feat/wrapped",
            apps=fake_apps,
            user="alice@example.com",
        )

    merged_stage = merge_app_config_data(
        {"displayName": "Base"}, captured[0].app_overrides
    )
    assert merged_stage["displayName"] == "ws/alice/feat-wrapped"
    assert res.env_path is not None
    written = yaml.safe_load(res.env_path.read_text(encoding="utf-8"))
    assert written["overrides"]["app.json"]["app"]["displayName"] == (
        "ws/alice/feat-wrapped"
    )
    assert "displayName" not in written["overrides"]["app.json"]


def test_slug_truncation_hash_and_ci_pr_patterns_and_ttl_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-ups: long branch collision resistance, CI PR regex, TTL validation, and metadata hardening."""
    b1 = "feat/" + "a" * 45 + "-one"
    b2 = "feat/" + "a" * 45 + "-two"
    assert ws._slug(b1, max_len=40) != ws._slug(b2, max_len=40)
    assert len(ws._slug(b1, max_len=40)) <= 40

    # CI PR app name matching
    assert ws.is_ci_pr_app_name("[CI] PR-42") is True
    assert ws.is_ci_pr_app_name("[CI] PR-42 my-agent") is True
    assert ws.is_ci_pr_app_name("[CI] PR Test a1b2c3d4") is True
    assert ws.is_ci_pr_app_name("[CI] PR-foo") is False

    # Malformed non-string JSON fields & legacy "true" marker
    weird = _make_app(
        "ws-weird",
        "ws/weird",
        metadata={
            "cxas.workspace": "true",
            "cxas.team": json.dumps(["not-a-str"]),
        },
    )
    info = ws.workspace_info_from_app(weird)
    assert info.is_workspace is True
    assert info.team is None

    # Naive datetime handling
    naive_now = datetime.datetime(2026, 11, 24, 16, 0, 0)
    assert ws.to_iso(naive_now) == "2026-11-24T16:00:00Z"
    exp_info = ws.WorkspaceInfo(
        name="n", display_name="d", owner="a", expiry="2026-11-24T15:00:00Z"
    )
    assert exp_info.is_expired(now=naive_now) is True

    # Invalid TTL & whitespace branch/blank name fail BEFORE push
    monkeypatch.chdir(tmp_path)
    with mock.patch("cxas_scrapi.cli.app._app_push") as mock_push:
        for bad_ttl in (float("nan"), float("inf"), 0, -5, 1e9):
            with pytest.raises(ValueError, match="ttl_days"):
                ws.workspace_up(
                    project_id="p1",
                    location="us",
                    branch="feat/ok",
                    ttl_days=bad_ttl,
                    apps=mock.MagicMock(),
                    user="alice@example.com",
                )
        with pytest.raises(ws.SharedBranchError):
            ws.workspace_up(
                project_id="p1",
                location="us",
                branch="  main  ",
                apps=mock.MagicMock(),
                user="alice@example.com",
            )
        with pytest.raises(ValueError, match="blank"):
            ws.workspace_up(
                project_id="p1",
                location="us",
                name="   ",
                apps=mock.MagicMock(),
                user="alice@example.com",
            )
    mock_push.assert_not_called()


def test_workspace_up_refuses_duplicate_display_names_and_uses_name_for_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate display names fail fast; --name derives its own local env filename."""
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    dup1 = _make_app(
        "a1",
        "ws/alice/feat-dup",
        metadata={"cxas.workspace": {"owner": "alice@example.com"}},
    )
    dup2 = _make_app(
        "a2",
        "ws/alice/feat-dup",
        metadata={"cxas.workspace": {"owner": "alice@example.com"}},
    )
    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = [dup1, dup2]
    with (
        mock.patch("cxas_scrapi.cli.app._app_push") as mock_push,
        pytest.raises(RuntimeError, match="2 existing apps"),
    ):
        ws.workspace_up(
            project_id="p1",
            location="us",
            branch="feat/dup",
            apps=fake_apps,
            user="alice@example.com",
        )
    mock_push.assert_not_called()

    # Explicit --name creates distinct local env filename instead of clobbering branch file
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name, metadata={}, locked=False, etag="e1"
    )
    fake_apps.client.update_app.side_effect = lambda request: types.App(
        name=request.app.name,
        metadata=dict(request.app.metadata),
        locked=False,
        etag="e2",
    )
    with mock.patch(
        "cxas_scrapi.cli.app._app_push",
        return_value="projects/p1/locations/us/apps/ws-n1",
    ):
        res1 = ws.workspace_up(
            project_id="p1",
            location="us",
            branch="feat/same",
            name="custom-alpha",
            apps=fake_apps,
            user="alice@example.com",
        )
        res2 = ws.workspace_up(
            project_id="p1",
            location="us",
            branch="feat/same",
            name="custom-beta",
            apps=fake_apps,
            user="alice@example.com",
        )
    assert res1.env_path != res2.env_path
    assert res1.env_path is not None
    assert res1.env_path.name == "ws-custom-alpha.yaml"
    assert res2.env_path is not None
    assert res2.env_path.name == "ws-custom-beta.yaml"


def test_workspace_up_from_locked_protected_prod_env_never_locks_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """workspace up --env prod --allow-protected clears locked/protected on staging env."""
    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "src" / "agent"
    app_dir.mkdir(parents=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Prod App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    prod_dir = tmp_path / "envs" / "prod"
    prod_dir.mkdir(parents=True)
    (prod_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "protected": True,
                "locked": True,
                "gcp": {"project_id": "prod-proj", "location": "us"},
                "app_id": "prod-app-id",
                "app_dir": "src/agent",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    ws_app_name = "projects/prod-proj/locations/us/apps/ws-from-prod"
    state: dict[str, Any] = {
        "exists": False,
        "locked": False,
        "lock_calls": [],
        "metadata": {},
        "etag": "e1",
    }

    fake_apps = mock.MagicMock()
    fake_apps.creds = None

    def _list_apps() -> list[types.App]:
        if state["exists"]:
            return [
                types.App(
                    name=ws_app_name,
                    display_name="ws/alice/feat-hotfix",
                    metadata=dict(state["metadata"]),
                    locked=state["locked"],
                    etag=state["etag"],
                )
            ]
        return []

    def _get_app(app_name: str = "", name: str = "") -> types.App:
        resolved_name = app_name or name
        return types.App(
            name=resolved_name,
            display_name="ws/alice/feat-hotfix",
            metadata=dict(state["metadata"]),
            locked=state["locked"],
            etag=state["etag"],
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        paths = list(request.update_mask.paths)
        if "metadata" in paths:
            state["metadata"] = dict(request.app.metadata)
        if "locked" in paths:
            state["locked"] = bool(request.app.locked)
            state["lock_calls"].append(bool(request.app.locked))
        state["etag"] += "x"
        return _get_app(request.app.name)

    def _import_new(
        display_name: str, app_content: bytes
    ) -> types.ImportAppResponse:
        del display_name, app_content
        state["exists"] = True
        return types.ImportAppResponse(name=ws_app_name)

    def _import_existing(**kwargs: Any) -> types.ImportAppResponse:
        return types.ImportAppResponse(name=kwargs["app_name"])

    fake_apps.list_apps.side_effect = _list_apps
    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app
    fake_apps.import_as_new_app.side_effect = _import_new
    fake_apps.import_app.side_effect = _import_existing

    with mock.patch("cxas_scrapi.cli.app.record_last_push"):
        # 1. Create workspace from locked+protected prod env (real _app_push runs!)
        res_create = ws.workspace_up(
            env="prod",
            branch="feat/hotfix",
            allow_protected=True,
            apps=fake_apps,
            user="alice@example.com",
        )
        assert res_create.created is True
        assert state["locked"] is False
        assert state["lock_calls"] == []
        assert res_create.env_path is not None
        written = yaml.safe_load(
            res_create.env_path.read_text(encoding="utf-8")
        )
        assert written["protected"] is False
        assert written["locked"] is False

        # 2. Idempotent update of existing workspace also never locks it
        res_update = ws.workspace_up(
            env="prod",
            branch="feat/hotfix",
            allow_protected=True,
            apps=fake_apps,
            user="alice@example.com",
        )
        assert res_update.created is False
        assert state["locked"] is False
        assert state["lock_calls"] == []


def test_cleanup_local_env_files_flattened_schema_and_guards(
    tmp_path: Path,
) -> None:
    """cleanup_local_env_files removes matching envs/.local/*.yaml and never touches shared envs or environment.json."""
    local_dir = tmp_path / "envs" / ".local"
    local_dir.mkdir(parents=True)
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)

    matching_id = local_dir / "ws-feat-one.yaml"
    matching_id.write_text(
        yaml.safe_dump(
            {
                "protected": False,
                "locked": False,
                "gcp": {"project_id": "p1", "location": "us"},
                "app_id": "ws-1",
                "display_name": "ws/alice/other-label",
            }
        ),
        encoding="utf-8",
    )
    matching_display = local_dir / "ws-feat-two.yml"
    matching_display.write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "p1", "location": "us"},
                "app_id": "stale-id",
                "display_name": "ws/alice/feat-one",
            }
        ),
        encoding="utf-8",
    )
    other_proj = local_dir / "ws-other-proj.yaml"
    other_proj.write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "other-proj", "location": "us"},
                "app_id": "ws-1",
                "display_name": "ws/alice/feat-one",
            }
        ),
        encoding="utf-8",
    )
    shared_env = dev_dir / "config.yaml"
    shared_env.write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "p1", "location": "us"},
                "app_id": "ws-1",
                "display_name": "ws/alice/feat-one",
            }
        ),
        encoding="utf-8",
    )
    local_env_json = local_dir / "environment.json"
    local_env_json.write_text(
        json.dumps(
            {
                "gcp": {"project_id": "p1", "location": "us"},
                "app_id": "ws-1",
                "display_name": "ws/alice/feat-one",
            }
        ),
        encoding="utf-8",
    )
    symlink_escape = local_dir / "ws-link.yaml"
    symlink_escape.symlink_to(shared_env)

    # First pass with shared_env as extra_path must NEVER delete shared_env
    removed = ws.cleanup_local_env_files(
        app_name="projects/p1/locations/us/apps/ws-1",
        display_name="ws/alice/feat-one",
        project_root=tmp_path,
        extra_path=shared_env,
    )
    assert set(removed) == {matching_id, matching_display}
    assert not matching_id.exists()
    assert not matching_display.exists()
    assert other_proj.is_file()
    assert shared_env.is_file()
    assert local_env_json.is_file()
    assert symlink_escape.is_symlink()

    # Second pass with envs/.local/environment.json as extra_path must NEVER delete it
    removed_json = ws.cleanup_local_env_files(
        app_name="projects/p1/locations/us/apps/ws-1",
        display_name="ws/alice/feat-one",
        project_root=tmp_path,
        extra_path=local_env_json,
    )
    assert removed_json == []
    assert local_env_json.is_file()


def test_warn_if_not_gitignored_recommends_envs_local(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """_warn_if_not_gitignored recommends adding 'envs/.local/' to .gitignore."""
    env_path = tmp_path / "envs" / ".local" / "ws-feat.yaml"
    fake_proc = mock.MagicMock(returncode=1)
    with mock.patch(
        "cxas_scrapi.collab.workspace.subprocess.run", return_value=fake_proc
    ):
        ws._warn_if_not_gitignored(env_path, tmp_path)
    err = capsys.readouterr().err
    assert "envs/.local/" in err
    assert ".gitignore" in err


def test_workspace_up_env_file_collision_with_local_environment_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit project-root environment.json reloads correctly even when envs/.local/environment.json exists."""
    from cxas_scrapi.utils.envs import load_env  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    root_env_json = tmp_path / "environment.json"
    root_env_json.write_text('{"origin": "root"}', encoding="utf-8")
    local_dir = tmp_path / "envs" / ".local"
    local_dir.mkdir(parents=True)
    (local_dir / "environment.json").write_text(
        '{"origin": "local"}', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name, metadata={}, locked=False, etag="e1"
    )
    fake_apps.client.update_app.side_effect = lambda request: types.App(
        name=request.app.name,
        metadata=dict(request.app.metadata),
        locked=False,
        etag="e2",
    )

    with mock.patch(
        "cxas_scrapi.cli.app._app_push",
        return_value="projects/p1/locations/us/apps/ws-col",
    ):
        res = ws.workspace_up(
            project_id="p1",
            location="us",
            branch="feat/collision",
            env_file=str(root_env_json),
            apps=fake_apps,
            user="alice@example.com",
        )

    assert res.env_path is not None
    reloaded = load_env(res.env_path.stem)
    assert reloaded is not None
    assert reloaded.env_file == root_env_json.resolve()


def test_workspace_up_refuses_explicit_project_or_location_when_cxas_env_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When CXAS_ENV is active, workspace_up fails fast on explicit project_id/location."""
    from cxas_scrapi.utils.envs import EnvError  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    alice_dir = tmp_path / "envs" / "alice"
    alice_dir.mkdir(parents=True)
    (alice_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "alice-proj", "location": "us"},
                "overrides": {"app.json": {"description": "Alice override"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_ENV", "alice")

    fake_apps = mock.MagicMock()
    with (
        mock.patch("cxas_scrapi.cli.app._app_push") as mock_push,
        pytest.raises(EnvError, match="CXAS_ENV"),
    ):
        ws.workspace_up(
            project_id="other-proj",
            location="eu",
            branch="feat/conflict",
            apps=fake_apps,
            user="alice@example.com",
        )
    mock_push.assert_not_called()

    # Explicit CLI env="alice" with project_id override is still allowed
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name, metadata={}, locked=False, etag="e1"
    )
    fake_apps.client.update_app.side_effect = lambda request: types.App(
        name=request.app.name,
        metadata=dict(request.app.metadata),
        locked=False,
        etag="e2",
    )
    with mock.patch(
        "cxas_scrapi.cli.app._app_push",
        return_value="projects/override-proj/locations/eu/apps/ws-ok",
    ):
        res = ws.workspace_up(
            env="alice",
            project_id="override-proj",
            location="eu",
            branch="feat/explicit-override",
            apps=fake_apps,
            user="alice@example.com",
        )
    assert res.env_path is not None
    written = yaml.safe_load(res.env_path.read_text(encoding="utf-8"))
    assert written["gcp"]["project_id"] == "override-proj"
    assert written["gcp"]["location"] == "eu"


def test_workspace_up_external_env_file_and_app_dir_omitted_for_containment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """External --env-file and --app-dir are omitted from envs/.local/ws-*.yaml so load_env/validate_env pass."""
    from cxas_scrapi.utils.envs import load_env, validate_env  # noqa: PLC0415

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "app.json").write_text(
        json.dumps({"displayName": "Repo App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    dev_dir = repo / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump({"gcp": {"project_id": "p1", "location": "us"}}),
        encoding="utf-8",
    )

    ext_secret = tmp_path / "external-secrets.json"
    ext_secret.write_text('{"secret": "ok"}', encoding="utf-8")

    ext_agent = tmp_path / "external-agent"
    ext_agent.mkdir()
    (ext_agent / "app.json").write_text(
        json.dumps({"displayName": "External App", "rootAgent": "root"}),
        encoding="utf-8",
    )

    monkeypatch.chdir(repo)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name, metadata={}, locked=False, etag="e1"
    )
    fake_apps.client.update_app.side_effect = lambda request: types.App(
        name=request.app.name,
        metadata=dict(request.app.metadata),
        locked=False,
        etag="e2",
    )

    seen_calls: list[dict[str, Any]] = []

    def _fake_push(**kwargs: Any) -> str:
        seen_calls.append(kwargs)
        return "projects/p1/locations/us/apps/ws-ext"

    with mock.patch("cxas_scrapi.cli.app._app_push", side_effect=_fake_push):
        # 1. External --env-file: used during push, omitted from generated YAML with stderr warning
        res_secret = ws.workspace_up(
            app_dir=str(repo),
            project_id="p1",
            location="us",
            branch="feat/ext-secret",
            env_file=str(ext_secret),
            apps=fake_apps,
            user="alice@example.com",
        )
        err_secret = capsys.readouterr().err
        assert seen_calls[-1]["env_file"] == str(ext_secret.resolve())
        assert "outside workspace root" in err_secret
        assert "envs/.local/environment.json" in err_secret
        assert res_secret.env_path is not None
        raw_secret = yaml.safe_load(
            res_secret.env_path.read_text(encoding="utf-8")
        )
        assert "env_file" not in raw_secret

        reloaded_secret = load_env(res_secret.env_path.stem)
        assert reloaded_secret is not None
        assert reloaded_secret.env_file is None
        validated_env, val_errors, _ = validate_env(res_secret.env_path.stem)
        assert validated_env is not None
        assert val_errors == []

        # 2. External --app-dir with repo env="dev": pushed from ext_agent, omitted from YAML with warning
        res_dir = ws.workspace_up(
            app_dir=str(ext_agent),
            env="dev",
            branch="feat/ext-dir",
            apps=fake_apps,
            user="alice@example.com",
        )
        err_dir = capsys.readouterr().err
        assert seen_calls[-1]["app_dir"] == str(ext_agent.resolve())
        assert "--app-dir" in err_dir
        assert "outside workspace root" in err_dir
        assert res_dir.env_path is not None
        raw_dir = yaml.safe_load(res_dir.env_path.read_text(encoding="utf-8"))
        assert "app_dir" not in raw_dir

        reloaded_dir = load_env(res_dir.env_path.stem)
        assert reloaded_dir is not None
        assert reloaded_dir.app_dir is None
        validated_dir, dir_errors, _ = validate_env(res_dir.env_path.stem)
        assert validated_dir is not None
        assert dir_errors == []


def test_delete_workspace_refuses_console_native_lock_without_force() -> None:
    """#635-X1: delete_workspace refuses untracked Cloud Console native locks without --force."""
    from cxas_scrapi.collab.metadata import LockHeldError  # noqa: PLC0415

    app_name = "projects/p/locations/us/apps/ws-console-locked"
    state: dict[str, Any] = {
        "locked": True,
        "etag": "e1",
        "metadata": {
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/x"}
            )
        },
    }

    def _get_app(app_name: str) -> types.App:
        return types.App(
            name=app_name,
            display_name="ws/alice/feat-x",
            locked=state["locked"],
            metadata=dict(state["metadata"]),
            etag=state["etag"],
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        paths = set(request.update_mask.paths)
        if "metadata" in paths:
            state["metadata"] = dict(request.app.metadata)
        if "locked" in paths:
            state["locked"] = bool(request.app.locked)
        state["etag"] += "x"
        return _get_app(request.app.name)

    apps = mock.MagicMock()
    apps.get_app.side_effect = _get_app
    apps.client.update_app.side_effect = _update_app

    # Without --force: refused!
    with pytest.raises(LockHeldError, match="natively locked outside cxas"):
        ws.delete_workspace(
            apps, _get_app(app_name), user="alice@example.com", force=False
        )
    apps.delete_app.assert_not_called()
    assert state["locked"] is True

    # With --force: unlocks and deletes cleanly.
    ws.delete_workspace(
        apps, _get_app(app_name), user="alice@example.com", force=True
    )
    assert state["locked"] is False
    apps.delete_app.assert_called_once_with(app_name=app_name, force=True)


def test_write_ws_local_env_preserves_extends_app_yaml_vs_app_json_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#635-X2: parent app.yaml override never clobbers child app.json in generated ws-*.yaml."""
    from cxas_scrapi.utils.envs import (  # noqa: PLC0415
        load_env,
        merge_app_config_data,
    )

    (tmp_path / ".git").mkdir()
    base_dir = tmp_path / "envs" / "base"
    base_dir.mkdir(parents=True)
    (base_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "p1", "location": "us"},
                "overrides": {
                    "app.yaml": {
                        "modelSettings": {"model": "parent-yaml-model"},
                        "loggingSettings": {"enabled": True},
                    },
                    "gecx-config.json": {"modality": "audio"},
                },
            }
        ),
        encoding="utf-8",
    )
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "extends": "base",
                "overrides": {
                    "app.json": {
                        "modelSettings": {"model": "child-json-model"},
                        "loggingSettings": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    fake_apps = mock.MagicMock()
    fake_apps.list_apps.return_value = []
    fake_apps.get_app.side_effect = lambda name: types.App(
        name=name, metadata={}, locked=False, etag="e1"
    )
    fake_apps.client.update_app.side_effect = lambda request: types.App(
        name=request.app.name,
        metadata=dict(request.app.metadata),
        locked=False,
        etag="e2",
    )

    with mock.patch(
        "cxas_scrapi.cli.app._app_push",
        return_value="projects/p1/locations/us/apps/ws-prec",
    ):
        res = ws.workspace_up(
            env="dev",
            branch="feat/prec",
            apps=fake_apps,
            user="alice@example.com",
        )

    assert res.env_path is not None
    written = yaml.safe_load(res.env_path.read_text(encoding="utf-8"))
    # Serialized folded app_overrides under app.json only (no separate app.yaml key).
    assert "app.yaml" not in written["overrides"]
    assert written["overrides"]["gecx-config.json"] == {"modality": "audio"}

    reloaded = load_env(res.env_path.stem)
    assert reloaded is not None
    merged = merge_app_config_data(
        {"displayName": "Tracked", "loggingSettings": {"enabled": False}},
        reloaded.app_overrides,
    )
    assert merged["displayName"] == "ws/alice/feat-prec"
    assert merged["modelSettings"]["model"] == "child-json-model"
    assert "loggingSettings" not in merged


def test_workspace_up_stamps_source_env_and_preserves_additive_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#635-X3: cxas.workspace stamps source_env and preserves additive phase-2 keys like dist."""
    (tmp_path / ".git").mkdir()
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump({"gcp": {"project_id": "p1", "location": "us"}}),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    app_name = "projects/p1/locations/us/apps/ws-add"
    state: dict[str, Any] = {
        "locked": False,
        "etag": "e1",
        "metadata": {
            "cxas.workspace": json.dumps(
                {
                    "owner": "alice@example.com",
                    "branch": "feat/add",
                    "created": "2026-12-01T00:00:00Z",
                    "dist": "brand-a",
                }
            )
        },
    }

    def _get_app(_name: str) -> types.App:
        return types.App(
            name=app_name,
            display_name="ws/alice/feat-add",
            locked=state["locked"],
            metadata=dict(state["metadata"]),
            etag=state["etag"],
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        if "metadata" in request.update_mask.paths:
            state["metadata"] = dict(request.app.metadata)
        state["etag"] += "x"
        return _get_app(app_name)

    fake_apps = mock.MagicMock()
    fake_apps.list_apps.side_effect = lambda: [_get_app(app_name)]
    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app

    with mock.patch("cxas_scrapi.cli.app._app_push", return_value=app_name):
        ws.workspace_up(
            env="dev",
            branch="feat/add",
            apps=fake_apps,
            user="alice@example.com",
        )

    stamped = json.loads(state["metadata"]["cxas.workspace"])
    assert stamped["owner"] == "alice@example.com"
    assert stamped["branch"] == "feat/add"
    assert stamped["created"] == "2026-12-01T00:00:00Z"
    assert stamped["source_env"] == "dev"
    assert stamped["dist"] == "brand-a"

    info = ws.workspace_info_from_app(_get_app(app_name))
    assert info.source_env == "dev"


def test_delete_workspace_require_expired_refuses_renewed_app() -> None:
    """require_expired=True refuses to unlock or delete a renewed workspace."""
    now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    past = ws.to_iso(now - datetime.timedelta(hours=2))
    future = ws.to_iso(now + datetime.timedelta(days=7))
    app_name = "projects/p/locations/us/apps/ws-renewed"

    stale_app = types.App(
        name=app_name,
        display_name="ws/alice/feat-renewed",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/renewed"}
            ),
            "cxas.expiry": json.dumps(past),
        },
    )
    fresh_app = types.App(
        name=app_name,
        display_name="ws/alice/feat-renewed",
        locked=True,
        etag="e2",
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
    fake_apps = mock.MagicMock()
    fake_apps.get_app.return_value = fresh_app

    stale_info = ws.workspace_info_from_app(stale_app)
    with pytest.raises(ws.WorkspaceNotExpiredError, match="no longer expired"):
        ws.delete_workspace(
            fake_apps,
            stale_info,
            user="alice@example.com",
            require_expired=True,
            now=now,
        )

    fake_apps.client.update_app.assert_not_called()
    fake_apps.delete_app.assert_not_called()


def test_delete_workspace_require_expired_deletes_still_expired_app() -> None:
    """require_expired=True succeeds when the fresh GetApp view is still expired."""
    now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    past = ws.to_iso(now - datetime.timedelta(hours=2))
    app_name = "projects/p/locations/us/apps/ws-expired"

    expired_app = types.App(
        name=app_name,
        display_name="ws/alice/feat-expired",
        locked=False,
        etag="e1",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/expired"}
            ),
            "cxas.expiry": json.dumps(past),
        },
    )
    fake_apps = mock.MagicMock()
    fake_apps.get_app.return_value = expired_app

    info = ws.workspace_info_from_app(expired_app)
    result = ws.delete_workspace(
        fake_apps,
        info,
        user="alice@example.com",
        require_expired=True,
        now=now,
    )

    assert result.name == app_name
    fake_apps.delete_app.assert_called_once_with(
        app_name=app_name, force=True, etag="e1"
    )


def test_delete_workspace_require_expired_validates_inside_release_lock() -> (
    None
):
    """require_expired=True validates inside release_lock CAS and uses post-unlock etag."""
    now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    past = ws.to_iso(now - datetime.timedelta(hours=2))
    future = ws.to_iso(now + datetime.timedelta(days=7))
    app_name = "projects/p/locations/us/apps/ws-locked-expired"

    locked_expired = types.App(
        name=app_name,
        display_name="ws/alice/feat-locked",
        locked=True,
        etag="e1",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/locked"}
            ),
            "cxas.expiry": json.dumps(past),
            "cxas.lock": json.dumps(
                {"by": "alice@example.com", "until": "2099-01-01T00:00:00Z"}
            ),
        },
    )
    locked_renewed = types.App(
        name=app_name,
        display_name="ws/alice/feat-locked",
        locked=True,
        etag="e2",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/locked"}
            ),
            "cxas.expiry": json.dumps(future),
            "cxas.lock": json.dumps(
                {"by": "alice@example.com", "until": "2099-01-01T00:00:00Z"}
            ),
        },
    )
    unlocked_still_expired = types.App(
        name=app_name,
        display_name="ws/alice/feat-locked",
        locked=False,
        etag="e2",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/locked"}
            ),
            "cxas.expiry": json.dumps(past),
        },
    )

    # Case 1: renewed before release_lock(force=True) -> raises inside CAS
    # with zero update_app / delete_app calls (lock preserved!)
    fake_apps_renewed = mock.MagicMock()
    fake_apps_renewed.get_app.side_effect = [
        locked_expired,  # delete_workspace initial GetApp
        locked_renewed,  # release_lock internal GetApp sees renewal
    ]

    info = ws.workspace_info_from_app(locked_expired)
    with pytest.raises(ws.WorkspaceNotExpiredError, match="no longer expired"):
        ws.delete_workspace(
            fake_apps_renewed,
            info,
            user="bob@example.com",
            force=True,
            require_expired=True,
            now=now,
        )
    fake_apps_renewed.client.update_app.assert_not_called()
    fake_apps_renewed.delete_app.assert_not_called()

    # Case 2: still expired -> unlocks and forwards post-unlock etag from UpdateApp
    fake_apps_expired = mock.MagicMock()
    fake_apps_expired.get_app.side_effect = [
        locked_expired,  # delete_workspace initial GetApp
        locked_expired,  # release_lock internal GetApp
    ]
    fake_apps_expired.client.update_app.return_value = unlocked_still_expired

    result = ws.delete_workspace(
        fake_apps_expired,
        info,
        user="alice@example.com",
        require_expired=True,
        now=now,
    )
    assert result.name == app_name
    fake_apps_expired.delete_app.assert_called_once_with(
        app_name=app_name, force=True, etag="e2"
    )


def test_delete_workspace_require_expired_unlocks_and_deletes_locked_ci_pr_app() -> (
    None
):
    """Locked [CI] PR-* app without cxas.expiry is deleted even when UpdateApp bumps update_time."""
    now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    old_update = now - datetime.timedelta(hours=48)
    app_name = "projects/p/locations/us/apps/ci-42"

    locked_ci = types.App(
        name=app_name,
        display_name="[CI] PR-42",
        locked=True,
        etag="e1",
        update_time=old_update,
        metadata={
            "cxas.lock": json.dumps(
                {"by": "ci-bot@example.com", "until": "2099-01-01T00:00:00Z"}
            )
        },
    )
    # Simulate CES bumping update_time to `now` on UpdateApp
    unlocked_ci_bumped = types.App(
        name=app_name,
        display_name="[CI] PR-42",
        locked=False,
        etag="e2",
        update_time=now,
        metadata={},
    )

    fake_apps = mock.MagicMock()
    fake_apps.get_app.side_effect = [locked_ci, locked_ci]
    fake_apps.client.update_app.return_value = unlocked_ci_bumped

    info = ws.workspace_info_from_app(locked_ci)
    result = ws.delete_workspace(
        fake_apps,
        info,
        user="alice@example.com",
        force=True,
        require_expired=True,
        ci_ttl_hours=24.0,
        now=now,
    )
    assert result.name == app_name
    fake_apps.delete_app.assert_called_once_with(
        app_name=app_name, force=True, etag="e2"
    )

    # Fail closed when UpdateApp returns an App without an etag: must NOT
    # refetch via GetApp or call delete_app.
    unlocked_no_etag = types.App(
        name=app_name,
        display_name="[CI] PR-42",
        locked=False,
        etag="",
        update_time=now,
        metadata={},
    )
    fake_apps_no_etag = mock.MagicMock()
    fake_apps_no_etag.get_app.side_effect = [locked_ci, locked_ci]
    fake_apps_no_etag.client.update_app.return_value = unlocked_no_etag

    with pytest.raises(RuntimeError, match="Missing etag"):
        ws.delete_workspace(
            fake_apps_no_etag,
            info,
            user="alice@example.com",
            force=True,
            require_expired=True,
            ci_ttl_hours=24.0,
            now=now,
        )
    fake_apps_no_etag.delete_app.assert_not_called()
    assert fake_apps_no_etag.get_app.call_count == 2


def test_delete_workspace_require_expired_propagates_non_etag_failed_precondition_on_ci_pr_app() -> (
    None
):
    """Non-etag FailedPrecondition after CI unlock must propagate instead of WorkspaceNotExpiredError."""
    now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    old_update = now - datetime.timedelta(hours=48)
    app_name = "projects/p/locations/us/apps/ci-99"

    locked_ci = types.App(
        name=app_name,
        display_name="[CI] PR-99",
        locked=True,
        etag="e1",
        update_time=old_update,
        metadata={
            "cxas.lock": json.dumps(
                {"by": "ci-bot@example.com", "until": "2099-01-01T00:00:00Z"}
            )
        },
    )
    unlocked_ci_bumped = types.App(
        name=app_name,
        display_name="[CI] PR-99",
        locked=False,
        etag="e2",
        update_time=now,
        metadata={},
    )

    fake_apps = mock.MagicMock()
    fake_apps.get_app.side_effect = [
        locked_ci,  # delete_workspace initial GetApp
        locked_ci,  # release_lock internal GetApp
        unlocked_ci_bumped,  # post-error GetApp still has etag="e2"
    ]
    fake_apps.client.update_app.return_value = unlocked_ci_bumped
    fake_apps.delete_app.side_effect = gexc.FailedPrecondition(
        "app has active deployments"
    )

    info = ws.workspace_info_from_app(locked_ci)
    with pytest.raises(
        gexc.FailedPrecondition, match="app has active deployments"
    ):
        ws.delete_workspace(
            fake_apps,
            info,
            user="alice@example.com",
            force=True,
            require_expired=True,
            ci_ttl_hours=24.0,
            now=now,
        )
    fake_apps.delete_app.assert_called_once_with(
        app_name=app_name, force=True, etag="e2"
    )


@pytest.mark.parametrize(
    "conflict_exc",
    [
        gexc.Aborted("etag mismatch"),
        gexc.FailedPrecondition("etag mismatch"),
    ],
    ids=["aborted", "failed-precondition"],
)
def test_delete_workspace_require_expired_etag_conflict_after_renewal(
    conflict_exc: Exception,
) -> None:
    """DeleteApp etag conflict translates to WorkspaceNotExpiredError if concurrently renewed."""
    now = datetime.datetime(2026, 6, 1, 12, 0, tzinfo=datetime.timezone.utc)
    past = ws.to_iso(now - datetime.timedelta(hours=2))
    future = ws.to_iso(now + datetime.timedelta(days=7))
    app_name = "projects/p/locations/us/apps/ws-race"

    expired_app = types.App(
        name=app_name,
        display_name="ws/alice/feat-race",
        locked=False,
        etag="e1",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/race"}
            ),
            "cxas.expiry": json.dumps(past),
        },
    )
    renewed_app = types.App(
        name=app_name,
        display_name="ws/alice/feat-race",
        locked=False,
        etag="e2",
        metadata={
            "cxas.workspace": json.dumps(
                {"owner": "alice@example.com", "branch": "feat/race"}
            ),
            "cxas.expiry": json.dumps(future),
        },
    )

    # Case 1: concurrently renewed -> raises WorkspaceNotExpiredError
    fake_apps_renewed = mock.MagicMock()
    fake_apps_renewed.get_app.side_effect = [expired_app, renewed_app]
    fake_apps_renewed.delete_app.side_effect = conflict_exc

    with pytest.raises(ws.WorkspaceNotExpiredError, match="no longer expired"):
        ws.delete_workspace(
            fake_apps_renewed,
            ws.workspace_info_from_app(expired_app),
            user="alice@example.com",
            require_expired=True,
            now=now,
        )

    # Case 2: still expired on re-fetch -> re-raises original conflict error
    fake_apps_still_expired = mock.MagicMock()
    fake_apps_still_expired.get_app.side_effect = [expired_app, expired_app]
    fake_apps_still_expired.delete_app.side_effect = conflict_exc

    with pytest.raises(type(conflict_exc)):
        ws.delete_workspace(
            fake_apps_still_expired,
            ws.workspace_info_from_app(expired_app),
            user="alice@example.com",
            require_expired=True,
            now=now,
        )
