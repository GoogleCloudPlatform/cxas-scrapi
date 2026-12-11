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

"""CLI tests for lock, unlock, lock-status, rollback, and push/pull guardrails."""

from __future__ import annotations

import argparse
import datetime
import io
import json
import subprocess
import zipfile
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest import mock

if TYPE_CHECKING:
    from pathlib import Path

import pytest
import yaml
from google.cloud.ces_v1beta import types

from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli import lock_cli
from cxas_scrapi.cli import main as main_cli
from cxas_scrapi.collab.drift import DriftEntry, DriftReport
from cxas_scrapi.core.apps import Apps

APP_NAME = "projects/test-proj/locations/us/apps/test-app"


def _write_target(tmp_path: Path, name: str, data: dict) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    pdir = tmp_path / ".cxas" / "targets"
    pdir.mkdir(parents=True, exist_ok=True)
    p = pdir / f"{name}.yml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def test_apps_import_app_sets_ignore_app_lock() -> None:
    with mock.patch("cxas_scrapi.core.apps.AgentServiceClient"):
        apps = Apps(project_id="p", location="us")
        apps.client = mock.MagicMock()
        apps.import_app(
            app_name=APP_NAME,
            app_content=b"zipbytes",
            ignore_app_lock=True,
        )
        req = apps.client.import_app.call_args.kwargs["request"]
        assert req.ignore_app_lock is True


def test_lock_unlock_and_lock_status_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_target(
        tmp_path,
        "qa",
        {
            "target": {
                "project_id": "test-proj",
                "location": "us",
                "app_id": "test-app",
            }
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")

    state = {"metadata": {}, "locked": False, "etag": "e1"}

    def _get_app(name: str) -> types.App:
        return types.App(
            name=name,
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
        state["etag"] += "x"
        return _get_app(request.app.name)

    fake_apps = mock.MagicMock()
    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app

    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        lock_cli.cmd_lock(
            argparse.Namespace(
                app=None,
                app_name=None,
                project_id=None,
                location=None,
                target="qa",
                ttl=30,
                reason="deploy",
                force=False,
                no_native=False,
            )
        )
        assert state["locked"] is True
        assert "Locked" in capsys.readouterr().out

        lock_cli.cmd_lock_status(
            argparse.Namespace(
                app=None,
                app_name=None,
                project_id=None,
                location=None,
                target="qa",
                json=True,
            )
        )
        out = capsys.readouterr().out
        # First line is the profile banner; JSON follows
        json_str = out[out.index("{") :]
        parsed = json.loads(json_str)
        assert parsed["native_locked"] is True
        assert parsed["lock"]["by"] == "alice@example.com"

        lock_cli.cmd_unlock(
            argparse.Namespace(
                app=None,
                app_name=None,
                project_id=None,
                location=None,
                target="qa",
                force=False,
            )
        )
        assert state["locked"] is False
        assert "Unlocked" in capsys.readouterr().out


def test_push_refuses_foreign_lock_even_with_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CXAS_USER", "bob@example.com")
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    fake_apps = mock.MagicMock()
    fake_apps.get_app.return_value = types.App(
        name=APP_NAME,
        locked=True,
        metadata={
            "cxas.lock": json.dumps(
                {"by": "alice@example.com", "until": future}
            )
        },
        etag="e1",
    )

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            argparse.Namespace(
                app_dir=str(app_dir),
                to=APP_NAME,
                app_name=None,
                display_name=None,
                env_file=None,
                project_id=None,
                location=None,
                overwrite=True,
                with_lock=True,
                on_console_diff="overwrite",
                fail_if_version_exists=False,
                create_version=False,
                target=None,
                allow_protected=False,
                dry_run=False,
            )
        )

    assert excinfo.value.code == 1
    assert "alice@example.com" in capsys.readouterr().err
    fake_apps.import_app.assert_not_called()


def test_push_with_lock_relocks_even_on_import_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    state = {
        "locked": True,
        "metadata": {
            "cxas.lock": json.dumps(
                {"by": "alice@example.com", "until": future}
            )
        },
        "etag": "e1",
    }

    def _get_app(name: str) -> types.App:
        return types.App(
            name=name,
            locked=state["locked"],
            metadata=dict(state["metadata"]),
            etag=state["etag"],
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        if "metadata" in request.update_mask.paths:
            state["metadata"] = dict(request.app.metadata)
        if "locked" in request.update_mask.paths:
            state["locked"] = bool(request.app.locked)
        state["etag"] += "x"
        return _get_app(request.app.name)

    fake_apps = mock.MagicMock()
    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app
    fake_apps.import_app.side_effect = RuntimeError("simulated CES failure")

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            argparse.Namespace(
                app_dir=str(app_dir),
                to=APP_NAME,
                app_name=None,
                display_name=None,
                env_file=None,
                project_id=None,
                location=None,
                overwrite=False,
                with_lock=True,
                on_console_diff="overwrite",
                fail_if_version_exists=False,
                create_version=False,
                target=None,
                allow_protected=False,
                dry_run=False,
            )
        )

    assert excinfo.value.code == 1
    # App MUST be re-locked after the crash!
    assert state["locked"] is True


def test_push_preserves_cxas_keys_and_enforces_drift_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CXAS_USER", "alice@example.com")

    fake_apps = mock.MagicMock()
    fake_apps.get_app.return_value = types.App(
        name=APP_NAME,
        locked=False,
        metadata={
            "cxas.last_push": json.dumps({"seq": 5, "by": "alice@example.com"}),
            "cxas.workspace": "true",
        },
        etag="e1",
    )

    drift = DriftReport(
        app_name=APP_NAME,
        has_baseline=True,
        baseline_seq=5,
        entries=[
            DriftEntry(
                seq=6,
                author="console@example.com",
                action="UPDATE",
                resource_type="AGENT",
                resource=f"{APP_NAME}/agents/root",
                display_name="root",
            )
        ],
    )

    # --on-console-diff=fail blocks push
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.check_drift", return_value=drift),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            argparse.Namespace(
                app_dir=str(app_dir),
                to=APP_NAME,
                app_name=None,
                display_name=None,
                env_file=None,
                project_id=None,
                location=None,
                overwrite=False,
                with_lock=False,
                on_console_diff="fail",
                fail_if_version_exists=False,
                create_version=False,
                target=None,
                allow_protected=False,
                dry_run=False,
            )
        )
    assert excinfo.value.code == 1
    assert "Drift detected" in capsys.readouterr().err
    fake_apps.import_app.assert_not_called()

    # --on-console-diff=overwrite succeeds and preserves cxas.* metadata in zip
    lro = mock.MagicMock()
    lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
    fake_apps.import_app.return_value = lro

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push") as mock_rec,
    ):
        cli_app.app_push(
            argparse.Namespace(
                app_dir=str(app_dir),
                to=APP_NAME,
                app_name=None,
                display_name=None,
                env_file=None,
                project_id=None,
                location=None,
                overwrite=False,
                with_lock=False,
                on_console_diff="overwrite",
                fail_if_version_exists=False,
                create_version=False,
                target=None,
                allow_protected=False,
                dry_run=False,
            )
        )

    zip_bytes = fake_apps.import_app.call_args.kwargs["app_content"]
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        staged_app = json.loads(zf.read("agent/app.json").decode("utf-8"))
    assert staged_app["metadata"]["cxas.workspace"] == "true"
    mock_rec.assert_called_once()


def test_push_fail_if_version_exists_and_dedup_detection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    fake_apps = mock.MagicMock()
    fake_apps.get_app.return_value = types.App(
        name=APP_NAME, locked=False, metadata={}, etag="e1"
    )
    lro = mock.MagicMock()
    lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
    fake_apps.import_app.return_value = lro

    # 1. Existing version name rejected pre-push
    fake_versions = mock.MagicMock()
    fake_versions.list_versions.return_value = [
        SimpleNamespace(name=f"{APP_NAME}/versions/1", display_name="v1.0.0")
    ]
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            argparse.Namespace(
                app_dir=str(app_dir),
                to=APP_NAME,
                app_name=None,
                display_name=None,
                env_file=None,
                project_id=None,
                location=None,
                overwrite=False,
                with_lock=False,
                on_console_diff="overwrite",
                fail_if_version_exists=True,
                create_version=True,
                version_name="v1.0.0",
                version_description=None,
                target=None,
                allow_protected=False,
                dry_run=False,
            )
        )
    assert excinfo.value.code == 1
    assert "already exists" in capsys.readouterr().err
    fake_apps.import_app.assert_not_called()

    # 2. CES CreateAppVersion deduplication detected when display_name differs
    fake_versions.list_versions.return_value = []
    fake_versions.create_version.return_value = SimpleNamespace(
        name=f"{APP_NAME}/versions/1", display_name="v1.0.0"
    )
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            argparse.Namespace(
                app_dir=str(app_dir),
                to=APP_NAME,
                app_name=None,
                display_name=None,
                env_file=None,
                project_id=None,
                location=None,
                overwrite=False,
                with_lock=False,
                on_console_diff="overwrite",
                fail_if_version_exists=True,
                create_version=True,
                version_name="v1.0.1",
                version_description=None,
                target=None,
                allow_protected=False,
                dry_run=False,
            )
        )
    assert excinfo.value.code == 1
    assert "deduplicated" in capsys.readouterr().err


def test_rollback_resolves_version_and_warns_other_deployments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_target(
        tmp_path,
        "prod",
        {
            "protected": True,
            "target": {
                "project_id": "test-proj",
                "location": "us",
                "app_id": "test-app",
                "deployment_id": "voice-prod",
            },
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CI", raising=False)

    # Blocked locally without --allow-protected
    with pytest.raises(SystemExit) as excinfo:
        lock_cli.cmd_rollback(
            argparse.Namespace(
                app_name=None,
                deployment=None,
                version="v1.0.0",
                target="prod",
                allow_protected=False,
                project_id=None,
                location=None,
            )
        )
    assert excinfo.value.code == 1
    assert "protected target" in capsys.readouterr().err

    # Allowed with --allow-protected
    fake_versions = mock.MagicMock()
    fake_versions.resolve_version_name.return_value = f"{APP_NAME}/versions/1"

    fake_deps = mock.MagicMock()
    fake_deps.get_deployment.return_value = SimpleNamespace(
        name=f"{APP_NAME}/deployments/voice-prod",
        app_version=f"{APP_NAME}/versions/2",
    )
    fake_deps.list_deployments.return_value = [
        SimpleNamespace(
            name=f"{APP_NAME}/deployments/voice-prod",
            app_version=f"{APP_NAME}/versions/1",
        ),
        SimpleNamespace(
            name=f"{APP_NAME}/deployments/chat-prod",
            app_version=f"{APP_NAME}/versions/2",
        ),
    ]

    with (
        mock.patch(
            "cxas_scrapi.core.versions.Versions", return_value=fake_versions
        ),
        mock.patch(
            "cxas_scrapi.core.deployments.Deployments", return_value=fake_deps
        ),
    ):
        lock_cli.cmd_rollback(
            argparse.Namespace(
                app_name=None,
                deployment=None,
                version="v1.0.0",
                target="prod",
                allow_protected=True,
                project_id=None,
                location=None,
            )
        )

    fake_deps.update_deployment.assert_called_once_with(
        deployment_id="voice-prod",
        app_version=f"{APP_NAME}/versions/1",
    )
    captured = capsys.readouterr()
    assert f"{APP_NAME}/versions/2 -> {APP_NAME}/versions/1" in captured.out
    assert "chat-prod" in captured.err


def test_deployments_promote_resolves_version_display_name() -> None:
    fake_versions = mock.MagicMock()
    fake_versions.resolve_version_name.return_value = f"{APP_NAME}/versions/42"
    fake_deps = mock.MagicMock()

    with (
        mock.patch(
            "cxas_scrapi.core.versions.Versions", return_value=fake_versions
        ),
        mock.patch(
            "cxas_scrapi.core.deployments.Deployments", return_value=fake_deps
        ),
    ):
        main_cli.deployments_promote(
            argparse.Namespace(
                app_name=APP_NAME,
                app_resource_name=None,
                deployment_id="live",
                version="v1.2.0",
                traffic_split=None,
                target=None,
                allow_protected=False,
            )
        )

    fake_versions.resolve_version_name.assert_called_once_with("v1.2.0")
    fake_deps.update_deployment.assert_called_once_with(
        deployment_id="live",
        app_version=f"{APP_NAME}/versions/42",
    )


def _promote_args(version: str) -> argparse.Namespace:
    return argparse.Namespace(
        app_name=APP_NAME,
        app_resource_name=None,
        deployment_id="live",
        version=version,
        traffic_split=None,
        target=None,
        allow_protected=False,
    )


@pytest.mark.parametrize(
    "version",
    [
        "3947e789-0000-4000-8000-000000000001",
        "projects/my-project/locations/us/apps/a/versions/abc",
    ],
)
def test_deployments_promote_passes_unresolved_id_through(version: str) -> None:
    fake_versions = mock.MagicMock()
    fake_versions.resolve_version_name.side_effect = ValueError("not found")
    fake_deps = mock.MagicMock()

    with (
        mock.patch(
            "cxas_scrapi.core.versions.Versions", return_value=fake_versions
        ),
        mock.patch(
            "cxas_scrapi.core.deployments.Deployments", return_value=fake_deps
        ),
    ):
        main_cli.deployments_promote(_promote_args(version))

    fake_deps.update_deployment.assert_called_once_with(
        deployment_id="live", app_version=version
    )


def test_deployments_promote_unknown_display_name_still_fails() -> None:
    fake_versions = mock.MagicMock()
    fake_versions.resolve_version_name.side_effect = ValueError("not found")
    fake_deps = mock.MagicMock()

    with (
        mock.patch(
            "cxas_scrapi.core.versions.Versions", return_value=fake_versions
        ),
        mock.patch(
            "cxas_scrapi.core.deployments.Deployments", return_value=fake_deps
        ),
        pytest.raises(SystemExit) as exc,
    ):
        main_cli.deployments_promote(_promote_args("v9.9.9"))

    assert exc.value.code == 1
    fake_deps.update_deployment.assert_not_called()


def test_pull_branch_creates_git_branch_and_rejects_dirty_tree(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    subprocess.run(
        ["git", "init"], cwd=tmp_path, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=tmp_path, check=True
    )
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    # Dirty tree rejected
    (tmp_path / "README.md").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(SystemExit) as excinfo:
        cli_app._prepare_pull_branch("fix/console", cwd=str(tmp_path))
    assert excinfo.value.code == 1
    assert "uncommitted changes" in capsys.readouterr().err

    # Clean tree creates and switches branch
    subprocess.run(
        ["git", "checkout", "--", "README.md"], cwd=tmp_path, check=True
    )
    cli_app._prepare_pull_branch("fix/console", cwd=str(tmp_path))
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert branch == "fix/console"

    # Non-existent --target-dir falls back to cwd cleanly
    subprocess.run(
        ["git", "checkout", "-"], cwd=tmp_path, check=True, capture_output=True
    )
    with mock.patch("os.getcwd", return_value=str(tmp_path)):
        cli_app._prepare_pull_branch(
            "fix/new-dir", cwd=str(tmp_path / "does-not-exist-yet")
        )
    branch2 = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert branch2 == "fix/new-dir"


def test_push_with_lock_on_initially_unlocked_app_injects_and_clears_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--with-lock without pre-lock injects cxas.lock in zip & clears lease on exit."""
    import io  # noqa: PLC0415
    import zipfile  # noqa: PLC0415

    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    state: dict = {"locked": False, "metadata": {}, "etag": "e1"}
    staged_app_json: dict = {}

    def _get_app(name: str) -> types.App:
        return types.App(
            name=name,
            locked=state["locked"],
            metadata=dict(state["metadata"]),
            etag=state["etag"],
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        if "metadata" in request.update_mask.paths:
            state["metadata"] = dict(request.app.metadata)
        if "locked" in request.update_mask.paths:
            state["locked"] = bool(request.app.locked)
        state["etag"] += "x"
        return _get_app(request.app.name)

    def _import_app(**kwargs: object) -> mock.MagicMock:
        raw_zip = kwargs["app_content"]
        assert isinstance(raw_zip, bytes)
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            staged_app_json.update(json.loads(zf.read("agent/app.json")))
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
        return lro

    fake_apps = mock.MagicMock()
    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app
    fake_apps.import_app.side_effect = _import_app

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            argparse.Namespace(
                app_dir=str(app_dir),
                to=APP_NAME,
                app_name=None,
                display_name=None,
                env_file=None,
                project_id=None,
                location=None,
                overwrite=False,
                with_lock=True,
                on_console_diff="overwrite",
                fail_if_version_exists=False,
                create_version=False,
                target=None,
                allow_protected=False,
                dry_run=False,
            )
        )

    # (a) Staged zip preserved cxas.lock during import_app window
    assert "cxas.lock" in staged_app_json.get("metadata", {})
    assert (
        json.loads(staged_app_json["metadata"]["cxas.lock"])["by"]
        == "alice@example.com"
    )
    # (b) After exit: App.locked=True, but temporary cxas.lock lease is cleared
    assert state["locked"] is True
    assert "cxas.lock" not in state["metadata"]


def test_push_with_lock_preserves_preowned_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--with-lock with a pre-owned lock preserves that lock in finally."""
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    existing_lock = {
        "by": "alice@example.com",
        "since": "2026-11-26T00:00:00Z",
        "until": "2099-11-26T01:00:00Z",
        "reason": "manual release lock",
    }
    state: dict = {
        "locked": True,
        "metadata": {"cxas.lock": json.dumps(existing_lock)},
        "etag": "e1",
    }

    def _get_app(name: str) -> types.App:
        return types.App(
            name=name,
            locked=state["locked"],
            metadata=dict(state["metadata"]),
            etag=state["etag"],
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        if "metadata" in request.update_mask.paths:
            state["metadata"] = dict(request.app.metadata)
        if "locked" in request.update_mask.paths:
            state["locked"] = bool(request.app.locked)
        state["etag"] += "x"
        return _get_app(request.app.name)

    def _import_app(**_kwargs: object) -> mock.MagicMock:
        state["metadata"] = {}
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
        return lro

    fake_apps = mock.MagicMock()
    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app
    fake_apps.import_app.side_effect = _import_app

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            argparse.Namespace(
                app_dir=str(app_dir),
                to=APP_NAME,
                app_name=None,
                display_name=None,
                env_file=None,
                project_id=None,
                location=None,
                overwrite=False,
                with_lock=True,
                on_console_diff="overwrite",
                fail_if_version_exists=False,
                create_version=False,
                target=None,
                allow_protected=False,
                dry_run=False,
            )
        )

    assert state["locked"] is True
    assert "cxas.lock" in state["metadata"]
    assert (
        json.loads(state["metadata"]["cxas.lock"])["reason"]
        == "manual release lock"
    )


def test_strip_cxas_metadata_on_pull_json_and_yaml(tmp_path: Path) -> None:
    """_strip_cxas_metadata_on_pull removes cxas.* keys and keeps user metadata."""
    import io  # noqa: PLC0415
    import zipfile  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    # 1. Pull zip with mixed cxas.* + user metadata in app.json
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "my_agent/app.json",
            json.dumps(
                {
                    "displayName": "My Agent",
                    "metadata": {
                        "cxas.lock": '{"by":"a"}',
                        "cxas.last_push": '{"by":"a"}',
                        "cxas.workspace": "true",
                        "cxas.expiry": "2026-12-01T00:00:00Z",
                        "team": "billing",
                    },
                }
            ),
        )
    fake_apps = mock.MagicMock()
    lro = mock.MagicMock()
    lro.result.return_value = SimpleNamespace(app_content=buf.getvalue())
    fake_apps.export_app.return_value = lro

    out_dir = tmp_path / "pulled"
    cli_app._app_pull(fake_apps, APP_NAME, str(out_dir))
    pulled_json = json.loads(
        (out_dir / "my_agent" / "app.json").read_text(encoding="utf-8")
    )
    assert pulled_json["metadata"] == {"team": "billing"}

    # 2. app.yaml with ONLY cxas.* metadata -> removes metadata key entirely
    yaml_dir = tmp_path / "yaml_app"
    yaml_dir.mkdir()
    (yaml_dir / "app.yaml").write_text(
        yaml.safe_dump(
            {
                "displayName": "Yaml Agent",
                "metadata": {
                    "cxas.last_push": '{"by":"bob"}',
                    "cxas.lock": '{"by":"bob"}',
                },
            }
        ),
        encoding="utf-8",
    )
    stripped = cli_app._strip_cxas_metadata_on_pull(yaml_dir)
    assert set(stripped) == {"cxas.last_push", "cxas.lock"}
    pulled_yaml = yaml.safe_load(
        (yaml_dir / "app.yaml").read_text(encoding="utf-8")
    )
    assert "metadata" not in pulled_yaml


def _push_args(app_dir: Path, **overrides: object) -> argparse.Namespace:
    base = {
        "app_dir": str(app_dir),
        "to": APP_NAME,
        "app_name": None,
        "display_name": None,
        "env_file": None,
        "project_id": None,
        "location": None,
        "overwrite": False,
        "with_lock": False,
        "on_console_diff": "warn",
        "fail_if_version_exists": False,
        "create_version": False,
        "target": None,
        "allow_protected": False,
        "dry_run": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _baselined_app_dir_and_apps(tmp_path: Path) -> tuple[Path, mock.MagicMock]:
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    fake_apps = mock.MagicMock()
    fake_apps.get_app.return_value = types.App(
        name=APP_NAME,
        locked=False,
        metadata={"cxas.last_push": json.dumps({"seq": 5, "by": "a@x.com"})},
        etag="e1",
    )
    lro = mock.MagicMock()
    lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
    fake_apps.import_app.return_value = lro
    return app_dir, fake_apps


def test_push_drift_check_error_fails_closed_with_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """K3: a check_drift error must not let --on-console-diff=fail through."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    app_dir, fake_apps = _baselined_app_dir_and_apps(tmp_path)
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch(
            "cxas_scrapi.cli.app.check_drift",
            side_effect=RuntimeError("403 PERMISSION_DENIED changelogs"),
        ),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(_push_args(app_dir, on_console_diff="fail"))
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "Console-diff check failed" in err
    assert "PERMISSION_DENIED" in err
    fake_apps.import_app.assert_not_called()


def test_push_drift_check_error_warns_visibly_with_warn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """K3: with warn, a check_drift error is surfaced, then the push runs."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    app_dir, fake_apps = _baselined_app_dir_and_apps(tmp_path)
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch(
            "cxas_scrapi.cli.app.check_drift",
            side_effect=RuntimeError("503 UNAVAILABLE"),
        ),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(_push_args(app_dir, on_console_diff="warn"))
    err = capsys.readouterr().err
    assert "Console-diff check skipped: 503 UNAVAILABLE" in err
    fake_apps.import_app.assert_called_once()


def _unbaselined_apps() -> mock.MagicMock:
    fake_apps = mock.MagicMock()
    fake_apps.get_app.return_value = types.App(
        name=APP_NAME, locked=False, metadata={}, etag="e1"
    )
    lro = mock.MagicMock()
    lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
    fake_apps.import_app.return_value = lro
    return fake_apps


def _changelog(seq: int, action: str, description: str) -> SimpleNamespace:
    return SimpleNamespace(
        sequence_number=seq,
        action=action,
        resource_type="App",
        resource=APP_NAME,
        display_name="test-app",
        author="console@example.com",
        description=description,
        create_time=None,
    )


def test_push_without_baseline_fail_blocks_console_edits_since_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """K4: no cxas.last_push + Console edit + fail must not push silently."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    app_dir, _ = _baselined_app_dir_and_apps(tmp_path)
    fake_apps = _unbaselined_apps()
    cl_client = mock.MagicMock()
    cl_client.list_changelogs.return_value = [
        _changelog(2, "Update", "Update App fields: description"),
        _changelog(1, "Create", "Create App"),
    ]
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch(
            "cxas_scrapi.collab.drift._get_changelogs_client",
            return_value=cl_client,
        ),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(_push_args(app_dir, on_console_diff="fail"))
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "since the app was created" in err
    assert "Update App fields: description" in err
    fake_apps.import_app.assert_not_called()


def test_push_without_baseline_fail_allows_freshly_created_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """K4: the first push to an unedited new app still works under fail."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    app_dir, _ = _baselined_app_dir_and_apps(tmp_path)
    fake_apps = _unbaselined_apps()
    cl_client = mock.MagicMock()
    cl_client.list_changelogs.return_value = [
        _changelog(1, "Create", "Create App"),
    ]
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch(
            "cxas_scrapi.collab.drift._get_changelogs_client",
            return_value=cl_client,
        ),
        mock.patch("cxas_scrapi.cli.app.record_last_push") as mock_rec,
    ):
        cli_app.app_push(_push_args(app_dir, on_console_diff="fail"))
    fake_apps.import_app.assert_called_once()
    mock_rec.assert_called_once()


def _make_stateful_apps(state: dict[str, Any]) -> mock.MagicMock:
    """Create a stateful mock Apps client backed by ``state``."""
    fake_apps = mock.MagicMock()

    def _get_app(_name: str) -> types.App:
        return types.App(
            name=APP_NAME,
            locked=bool(state["locked"]),
            metadata=dict(state["metadata"]),
            etag=str(state["etag"]),
        )

    def _update_app(request: types.UpdateAppRequest) -> types.App:
        paths = set(request.update_mask.paths)
        if "metadata" in paths:
            state["metadata"] = dict(request.app.metadata)
        if "locked" in paths:
            state["locked"] = bool(request.app.locked)
        state["etag"] = f"e{int(str(state['etag'])[1:]) + 1}"
        return _get_app(APP_NAME)

    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app
    lro = mock.MagicMock()
    lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
    fake_apps.import_app.return_value = lro
    return fake_apps


def test_atomic_push_lock_refuses_concurrent_forced_lock_and_preserves_in_finally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocking #1: CAS acquire+unlock refuses foreign lock and finally never clobbers forced lock."""
    from cxas_scrapi.collab.metadata import (  # noqa: PLC0415
        AppMetadataStore,
        LockHeldError,
    )

    monkeypatch.setenv("CXAS_USER", "alice")
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. If another operator forces a lock before _atomic_push_lock enters, fail closed.
    state: dict[str, Any] = {
        "locked": True,
        "metadata": {
            "cxas.lock": json.dumps({"by": "mallory", "until": future})
        },
        "etag": "e1",
    }
    fake_apps = _make_stateful_apps(state)
    store = AppMetadataStore(
        APP_NAME, apps=fake_apps, retry_backoff=0.0, user="alice"
    )
    with (
        pytest.raises(LockHeldError, match="mallory"),
        cli_app._atomic_push_lock(
            meta_store=store,
            with_lock=True,
            was_natively_locked=False,
            active_lock=None,
            caller="alice",
        ),
    ):
        pass
    assert state["locked"] is True

    # 2. If another operator forces a lock mid-push, finally must NOT erase it.
    state2: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}
    fake_apps2 = _make_stateful_apps(state2)
    store2 = AppMetadataStore(
        APP_NAME, apps=fake_apps2, retry_backoff=0.0, user="alice"
    )
    with cli_app._atomic_push_lock(
        meta_store=store2,
        with_lock=True,
        was_natively_locked=False,
        active_lock=None,
        caller="alice",
    ):
        # Simulate another operator forcing a lock while import_app runs.
        state2["metadata"]["cxas.lock"] = json.dumps(
            {"by": "ops@example.com", "until": future, "reason": "incident"}
        )
        state2["locked"] = True
        state2["etag"] = "e99"

    assert (
        json.loads(state2["metadata"]["cxas.lock"])["by"] == "ops@example.com"
    )


def test_safe_existing_app_state_fails_closed_on_non_not_found_error() -> None:
    """Blocking #2: transient 503/403 errors must fail closed, not return empty state."""
    from google.api_core import exceptions as gexc  # noqa: PLC0415

    apps_503 = mock.MagicMock()
    apps_503.get_app.side_effect = gexc.ServiceUnavailable("503")
    with pytest.raises(gexc.ServiceUnavailable):
        cli_app._safe_existing_app_state(apps_503, APP_NAME)

    apps_404 = mock.MagicMock()
    apps_404.get_app.side_effect = gexc.NotFound("404")
    assert cli_app._safe_existing_app_state(apps_404, APP_NAME) == (
        {},
        False,
        None,
    )


def test_push_without_with_lock_as_lock_owner_restores_native_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocking #3: pushing without --with-lock as lock owner restores App.locked=True."""
    monkeypatch.setenv("CXAS_USER", "alice")
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    state: dict[str, Any] = {
        "locked": True,
        "metadata": {
            "cxas.lock": json.dumps(
                {"by": "alice", "until": future, "reason": "my work"}
            )
        },
        "etag": "e1",
    }
    fake_apps = _make_stateful_apps(state)

    def _import_clears_native(**_kwargs: Any) -> Any:
        # Simulate CES import_app(ignore_app_lock=True) resetting App.locked=False.
        state["locked"] = False
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
        return lro

    fake_apps.import_app.side_effect = _import_clears_native
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Test", "rootAgent": "root"}),
        encoding="utf-8",
    )
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(_push_args(app_dir, with_lock=False))
    assert state["locked"] is True
    assert json.loads(state["metadata"]["cxas.lock"])["by"] == "alice"


def test_create_version_runs_before_record_last_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Important #5: create_version must run BEFORE record_last_push."""
    monkeypatch.setenv("CXAS_USER", "alice")
    call_order: list[str] = []
    app_dir, fake_apps = _baselined_app_dir_and_apps(tmp_path)
    fake_versions = mock.MagicMock()
    fake_versions.list_versions.return_value = []

    def _create_ver(**_kwargs: Any) -> Any:
        call_order.append("create_version")
        return SimpleNamespace(
            name=f"{APP_NAME}/versions/v2", display_name="v2"
        )

    fake_versions.create_version.side_effect = _create_ver

    def _rec(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        call_order.append("record_last_push")
        return {"seq": 10}

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        mock.patch("cxas_scrapi.cli.app.record_last_push", side_effect=_rec),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                create_version=True,
                version_name="v2",
                on_console_diff="overwrite",
            )
        )
    assert call_order == ["create_version", "record_last_push"]


def test_lock_and_unlock_enforce_protected_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Important #6: app-lock and app-unlock must refuse protected targets without --allow-protected."""
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    targets = tmp_path / ".cxas" / "targets"
    targets.mkdir(parents=True)
    (targets / "prod.yml").write_text(
        yaml.safe_dump(
            {
                "protected": True,
                "target": {
                    "project_id": "p",
                    "location": "us",
                    "app_id": "a",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()
    for cmd in (
        ["app-lock", "--target", "prod"],
        ["app-unlock", "--target", "prod"],
    ):
        args = parser.parse_args(cmd)
        with pytest.raises(SystemExit) as excinfo:
            args.func(args)
        assert excinfo.value.code == 1
        assert "protected" in capsys.readouterr().err


def test_corrupted_last_push_fails_closed_under_on_console_diff_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Important #9: malformed cxas.last_push fails closed under --on-console-diff=fail."""
    monkeypatch.setenv("CXAS_USER", "alice")
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "Test", "rootAgent": "root"}),
        encoding="utf-8",
    )
    state: dict[str, Any] = {
        "locked": False,
        "metadata": {"cxas.last_push": "corrupted-not-json"},
        "etag": "e1",
    }
    fake_apps = _make_stateful_apps(state)
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(_push_args(app_dir, on_console_diff="fail"))
    assert excinfo.value.code == 1
    assert "Corrupted cxas.last_push" in capsys.readouterr().err
    fake_apps.import_app.assert_not_called()


def test_inject_preserved_cxas_metadata_strips_stale_local_keys_when_server_has_none(
    tmp_path: Path,
) -> None:
    """Minor #14: stale local cxas.* keys are stripped even when server has no cxas.* keys."""
    app_json = tmp_path / "app.json"
    app_json.write_text(
        json.dumps(
            {
                "displayName": "Bot",
                "metadata": {
                    "cxas.lock": '{"by":"stale"}',
                    "user_key": "keep",
                },
            }
        ),
        encoding="utf-8",
    )
    cli_app._inject_preserved_cxas_metadata(str(tmp_path), {})
    data = json.loads(app_json.read_text(encoding="utf-8"))
    assert data["metadata"] == {"user_key": "keep"}


def test_lock_status_json_suppresses_target_banner_on_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Minor #15: app-lock-status --target <name> --json emits pure JSON on stdout."""
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    targets = tmp_path / ".cxas" / "targets"
    targets.mkdir(parents=True)
    (targets / "dev.yml").write_text(
        yaml.safe_dump(
            {
                "target": {
                    "project_id": "p",
                    "location": "us",
                    "app_id": "a",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    state: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}
    fake_apps = _make_stateful_apps(state)

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    args = get_parser().parse_args(
        ["app-lock-status", "--target", "dev", "--json"]
    )
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args.func(args)
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["app_name"] == "projects/p/locations/us/apps/a"
    assert parsed["native_locked"] is False


def test_rollback_supports_display_name_with_project_and_location(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Minor #18b: rollback resolves display names using --project-id and --location."""
    fake_versions = mock.MagicMock()
    fake_versions.resolve_version_name.return_value = f"{APP_NAME}/versions/v1"
    fake_deps = mock.MagicMock()
    fake_deps.get_deployment.return_value = SimpleNamespace(
        app_version=f"{APP_NAME}/versions/v2"
    )
    fake_deps.list_deployments.return_value = []

    with (
        mock.patch(
            "cxas_scrapi.cli.app._resolve_app_args",
            return_value=(mock.MagicMock(), APP_NAME, "My Bot"),
        ) as mock_resolve,
        mock.patch(
            "cxas_scrapi.core.versions.Versions", return_value=fake_versions
        ),
        mock.patch(
            "cxas_scrapi.core.deployments.Deployments", return_value=fake_deps
        ),
    ):
        lock_cli.cmd_rollback(
            argparse.Namespace(
                app_name="My Bot",
                deployment="live",
                version="v1",
                target=None,
                allow_protected=False,
                project_id="p",
                location="us",
            )
        )
    mock_resolve.assert_called_once()
    fake_deps.update_deployment.assert_called_once_with(
        deployment_id="live", app_version=f"{APP_NAME}/versions/v1"
    )
    assert "Successfully rolled back" in capsys.readouterr().out
