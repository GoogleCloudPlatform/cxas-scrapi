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
import contextlib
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
from google.api_core import exceptions as gexc
from google.cloud.ces_v1beta import types

from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli import lock_cli
from cxas_scrapi.cli import main as main_cli
from cxas_scrapi.collab.drift import DriftEntry, DriftReport
from cxas_scrapi.collab.metadata import AppMetadataStore
from cxas_scrapi.core.apps import Apps

APP_NAME = "projects/test-proj/locations/us/apps/test-app"


def _write_env(tmp_path: Path, name: str, data: dict) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    edir = tmp_path / "envs" / name
    edir.mkdir(parents=True, exist_ok=True)
    p = edir / "config.yaml"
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
    _write_env(
        tmp_path,
        "qa",
        {
            "gcp": {
                "project_id": "test-proj",
                "location": "us",
            },
            "app_id": "test-app",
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
                env="qa",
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
                env="qa",
                json=True,
            )
        )
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["native_locked"] is True
        assert parsed["lock"]["by"] == "alice@example.com"
        assert parsed["expected_locked"] is False
        assert parsed["lock_policy_mismatch"] is False

        lock_cli.cmd_unlock(
            argparse.Namespace(
                app=None,
                app_name=None,
                project_id=None,
                location=None,
                env="qa",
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
                env=None,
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
                env=None,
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
                env=None,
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
                env=None,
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
                env=None,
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
                env=None,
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
    _write_env(
        tmp_path,
        "prod",
        {
            "protected": True,
            "gcp": {
                "project_id": "test-proj",
                "location": "us",
            },
            "app_id": "test-app",
            "deployment_id": "voice-prod",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)

    # Blocked locally without --allow-protected
    with pytest.raises(SystemExit) as excinfo:
        lock_cli.cmd_rollback(
            argparse.Namespace(
                app_name=None,
                deployment=None,
                version="v1.0.0",
                env="prod",
                allow_protected=False,
                project_id=None,
                location=None,
            )
        )
    assert excinfo.value.code == 1
    assert "protected env" in capsys.readouterr().err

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
                env="prod",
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
                env=None,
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
        env=None,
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
                env=None,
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

    def _import_app(**kwargs: Any) -> mock.MagicMock:
        with zipfile.ZipFile(io.BytesIO(kwargs["app_content"])) as zf:
            staged = json.loads(zf.read("agent/app.json").decode("utf-8"))
        state["metadata"] = dict(staged.get("metadata") or {})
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
                env=None,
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
        "env": None,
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
    state_404 = cli_app._safe_existing_app_state(apps_404, APP_NAME)
    assert state_404.metadata == {}
    assert state_404.native_locked is False
    assert state_404.active_lock is None
    assert state_404.exists is False
    assert state_404.etag == ""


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


def test_lock_and_unlock_enforce_protected_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Important #6: app-lock and app-unlock must refuse protected envs without --allow-protected."""
    _write_env(
        tmp_path,
        "prod",
        {
            "protected": True,
            "gcp": {
                "project_id": "p",
                "location": "us",
            },
            "app_id": "a",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()
    for cmd in (
        ["app-lock", "--env", "prod"],
        ["app-unlock", "--env", "prod"],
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


def test_lock_status_json_suppresses_env_banner_on_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Minor #15: app-lock-status --env <name> --json emits pure JSON on stdout."""
    _write_env(
        tmp_path,
        "dev",
        {
            "gcp": {
                "project_id": "p",
                "location": "us",
            },
            "app_id": "a",
        },
    )
    monkeypatch.chdir(tmp_path)
    state: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}
    fake_apps = _make_stateful_apps(state)

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    args = get_parser().parse_args(
        ["app-lock-status", "--env", "dev", "--json"]
    )
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args.func(args)
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["app_name"] == "projects/p/locations/us/apps/a"
    assert parsed["native_locked"] is False
    assert parsed["expected_locked"] is False
    assert parsed["lock_policy_mismatch"] is False
    assert captured.err == ""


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
                env=None,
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


# ---------------------------------------------------------------------------
# locked: true auto-with-lock & app-lock-status policy mismatch tests
# ---------------------------------------------------------------------------


def _make_app_dir(tmp_path: Path, dirname: str = "agent") -> Path:
    app_dir = tmp_path / dirname
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    return app_dir


def test_push_env_locked_true_auto_enables_with_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """env.locked=True auto-enables --with-lock for full push (lock/unlock/relock)."""
    app_dir = _make_app_dir(tmp_path)
    _write_env(
        tmp_path,
        "prod",
        {
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")

    # 1. Existing policy-locked app (no --with-lock passed): unlocks -> pushes -> re-locks.
    state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock_policy": json.dumps("managed")},
        "etag": "e1",
    }
    locked_during_import: list[bool] = []
    fake_apps = _make_stateful_apps(state)

    def _recording_import(**_kwargs: object) -> mock.MagicMock:
        locked_during_import.append(bool(state["locked"]))
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
        return lro

    fake_apps.import_app.side_effect = _recording_import

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="prod",
                with_lock=False,
                on_console_diff="overwrite",
            )
        )

    assert locked_during_import == [False]
    assert not fake_apps.import_app.call_args.kwargs.get("ignore_app_lock")
    assert state["locked"] is True
    assert "cxas.lock" not in state["metadata"]
    assert json.loads(state["metadata"]["cxas.lock_policy"]) == "managed"

    # 2. Existing unlocked app: reconciles to locked=True after push.
    state.update({"locked": False, "metadata": {}, "etag": "e1"})
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="prod",
                with_lock=False,
                on_console_diff="overwrite",
            )
        )
    assert state["locked"] is True
    assert json.loads(state["metadata"]["cxas.lock_policy"]) == "managed"

    # 3. Import failure mid-push: finally still re-locks the app.
    state.update(
        {
            "locked": True,
            "metadata": {"cxas.lock_policy": json.dumps("managed")},
            "etag": "e1",
        }
    )
    fake_apps.import_app.side_effect = RuntimeError("simulated CES crash")
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="prod",
                with_lock=False,
                on_console_diff="overwrite",
            )
        )
    assert excinfo.value.code == 1
    assert state["locked"] is True
    assert "cxas.lock" not in state["metadata"]

    # 4. Foreign cxas.lock: still fails closed even with locked: true.
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    state.update(
        {
            "locked": True,
            "metadata": {
                "cxas.lock": json.dumps(
                    {"by": "mallory@example.com", "until": future}
                )
            },
            "etag": "e1",
        }
    )
    fake_apps.import_app.reset_mock()
    fake_apps.import_app.side_effect = _recording_import
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="prod",
                with_lock=False,
                on_console_diff="overwrite",
            )
        )
    assert excinfo.value.code == 1
    assert "mallory@example.com" in capsys.readouterr().err
    fake_apps.import_app.assert_not_called()


def test_push_env_locked_true_locks_newly_created_apps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """env.locked=True locks newly created apps (both import_as_new_app and 404 app_id)."""
    from google.api_core import exceptions as gexc  # noqa: PLC0415

    app_dir = _make_app_dir(tmp_path)
    _write_env(
        tmp_path,
        "brandnew",
        {
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
        },
    )
    _write_env(
        tmp_path,
        "firstid",
        {
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")

    # Case A: Brand-new app created via import_as_new_app (no app_id in env).
    state_a: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}
    fake_apps_a = _make_stateful_apps(state_a)
    new_lro = mock.MagicMock()
    new_lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
    fake_apps_a.import_as_new_app.return_value = new_lro

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps_a),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="brandnew",
                with_lock=False,
                on_console_diff="overwrite",
            )
        )
    fake_apps_a.import_as_new_app.assert_called_once()
    assert state_a["locked"] is True

    # Case B: Configured app_id does not yet exist on CES (404 before import_app).
    state_b: dict[str, Any] = {
        "exists": False,
        "locked": False,
        "metadata": {},
        "etag": "e1",
    }
    fake_apps_b = mock.MagicMock()

    def _get_b(_name: str) -> types.App:
        if not state_b["exists"]:
            raise gexc.NotFound("not created yet")
        return types.App(
            name=APP_NAME,
            locked=bool(state_b["locked"]),
            metadata=dict(state_b["metadata"]),
            etag=str(state_b["etag"]),
        )

    def _update_b(request: types.UpdateAppRequest) -> types.App:
        paths = set(request.update_mask.paths)
        if "metadata" in paths:
            state_b["metadata"] = dict(request.app.metadata)
        if "locked" in paths:
            state_b["locked"] = bool(request.app.locked)
        state_b["etag"] = f"e{int(str(state_b['etag'])[1:]) + 1}"
        return _get_b(APP_NAME)

    def _import_b(**_kwargs: object) -> mock.MagicMock:
        state_b["exists"] = True
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
        return lro

    fake_apps_b.get_app.side_effect = _get_b
    fake_apps_b.client.update_app.side_effect = _update_b
    fake_apps_b.import_app.side_effect = _import_b

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps_b),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="firstid",
                with_lock=False,
                on_console_diff="overwrite",
            )
        )
    fake_apps_b.import_app.assert_called_once()
    assert state_b["exists"] is True
    assert state_b["locked"] is True


def test_push_env_locked_true_dry_run_shows_auto_with_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--dry-run shows Locked: true (auto --with-lock) and makes no CES calls."""
    app_dir = _make_app_dir(tmp_path)
    _write_env(
        tmp_path,
        "prod",
        {
            "protected": True,
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    fake_apps = mock.MagicMock()
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        result = cli_app.app_push(
            _push_args(app_dir, to=None, env="prod", dry_run=True)
        )
    assert result is None
    out = capsys.readouterr().out
    assert "Locked    : true (auto --with-lock)" in out
    fake_apps.assert_not_called()


def test_push_env_locked_true_skipped_for_ci_test_ephemeral(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ephemeral ci-test pushes never auto-lock even when env declares locked: true."""
    app_dir = _make_app_dir(tmp_path)
    _write_env(
        tmp_path,
        "prod",
        {
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setenv("CXAS_USER", "ci@example.com")

    # 1. New ephemeral ci-test app (import_as_new_app) stays unlocked.
    state_new: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}
    fake_apps_new = _make_stateful_apps(state_new)
    new_lro = mock.MagicMock()
    new_lro.result.return_value = SimpleNamespace(
        name="projects/test-proj/locations/us/apps/ci-temp-1", warnings=[]
    )
    fake_apps_new.import_as_new_app.return_value = new_lro

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps_new),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                app_name=None,
                display_name="[CI] PR-42",
                env="prod",
                with_lock=False,
                on_console_diff="overwrite",
                _ci_test_ephemeral=True,
                _env_already_guarded=True,
            )
        )
    assert state_new["locked"] is False
    fake_apps_new.client.update_app.assert_not_called()

    # 2. Existing ephemeral ci-test app re-run (app_name set) stays unlocked.
    state_upd: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}
    fake_apps_upd = _make_stateful_apps(state_upd)
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps_upd),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                app_name="projects/test-proj/locations/us/apps/ci-temp-1",
                display_name="[CI] PR-42",
                env="prod",
                with_lock=False,
                on_console_diff="overwrite",
                _ci_test_ephemeral=True,
                _env_already_guarded=True,
            )
        )
    assert state_upd["locked"] is False
    fake_apps_upd.client.update_app.assert_not_called()
    assert not fake_apps_upd.import_app.call_args.kwargs.get("ignore_app_lock")


def test_push_patch_env_locked_true_auto_enables_with_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """push --patch with locked: true unlocks -> patches -> re-locks in finally."""
    app_dir = _make_app_dir(tmp_path)
    _write_env(
        tmp_path,
        "prod",
        {
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")

    state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock_policy": json.dumps("managed")},
        "etag": "e1",
    }
    fake_apps = _make_stateful_apps(state)
    locked_during_patch: list[bool] = []

    def _fake_hot_patch(*_a: object, **kw: Any) -> str:
        before_mutate = kw.get("before_mutate")
        cm = (
            before_mutate()
            if before_mutate is not None
            else contextlib.nullcontext()
        )
        with cm:
            locked_during_patch.append(bool(state["locked"]))
            return "patched"

    # 1. Success path: unlocked during hot-patch, re-locked afterward.
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(mock.MagicMock(), APP_NAME),
        ),
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.run_hot_patch_cli",
            side_effect=_fake_hot_patch,
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push") as mock_rec,
    ):
        res = cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="prod",
                patch=True,
                with_lock=False,
                on_console_diff="overwrite",
            )
        )
    assert res == "patched"
    assert locked_during_patch == [False]
    assert state["locked"] is True
    assert "cxas.lock" not in state["metadata"]
    assert json.loads(state["metadata"]["cxas.lock_policy"]) == "managed"
    mock_rec.assert_called_once()

    # 2. Failure path: hot-patch raises inside mutation window, finally still re-locks.
    state.update(
        {
            "locked": True,
            "metadata": {"cxas.lock_policy": json.dumps("managed")},
            "etag": "e1",
        }
    )

    def _fake_hot_patch_fail(*_a: object, **kw: Any) -> str:
        before_mutate = kw.get("before_mutate")
        cm = (
            before_mutate()
            if before_mutate is not None
            else contextlib.nullcontext()
        )
        with cm:
            raise RuntimeError("patch failed")

    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(mock.MagicMock(), APP_NAME),
        ),
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.run_hot_patch_cli",
            side_effect=_fake_hot_patch_fail,
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push") as mock_rec_fail,
        pytest.raises(RuntimeError, match="patch failed"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="prod",
                patch=True,
                with_lock=False,
                on_console_diff="overwrite",
            )
        )
    assert state["locked"] is True
    assert "cxas.lock" not in state["metadata"]
    mock_rec_fail.assert_not_called()

    # 3. Ephemeral ci-test --patch skips locked: true auto-with-lock.
    state.update({"locked": False, "metadata": {}, "etag": "e1"})
    fake_apps.client.update_app.reset_mock()
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(mock.MagicMock(), APP_NAME),
        ),
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.run_hot_patch_cli",
            return_value="patched",
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="prod",
                patch=True,
                with_lock=False,
                on_console_diff="overwrite",
                _ci_test_ephemeral=True,
                _env_already_guarded=True,
            )
        )
    assert state["locked"] is False
    fake_apps.client.update_app.assert_not_called()


def test_lock_status_env_locked_policy_mismatch_text_and_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """app-lock-status warns on stderr and sets JSON policy fields on mismatch."""
    _write_env(
        tmp_path,
        "prod",
        {
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    _write_env(
        tmp_path,
        "qa",
        {
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()
    state: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}
    fake_apps = _make_stateful_apps(state)

    # 1. Mismatch (locked: true, live App.locked=False) in human text mode.
    args = parser.parse_args(["app-lock-status", "--env", "prod"])
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args.func(args)
    captured = capsys.readouterr()
    assert "locked: true" in captured.err
    assert "App.locked is False" in captured.err
    assert "MISMATCH" in captured.out

    # 2. Mismatch in --json mode: stderr warns, stdout stays pure valid JSON.
    args = parser.parse_args(["app-lock-status", "--env", "prod", "--json"])
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args.func(args)
    captured = capsys.readouterr()
    assert "locked: true" in captured.err
    parsed = json.loads(captured.out)
    assert parsed["native_locked"] is False
    assert parsed["expected_locked"] is True
    assert parsed["lock_policy_mismatch"] is True

    # 3. Matching locked state (locked: true, live App.locked=True): no warning.
    state["locked"] = True
    args = parser.parse_args(["app-lock-status", "--env", "prod", "--json"])
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args.func(args)
    captured = capsys.readouterr()
    assert captured.err == ""
    parsed = json.loads(captured.out)
    assert parsed["native_locked"] is True
    assert parsed["expected_locked"] is True
    assert parsed["lock_policy_mismatch"] is False

    # 4. Env with locked: false + live App.locked=True: no policy mismatch warning.
    args = parser.parse_args(["app-lock-status", "--env", "qa", "--json"])
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args.func(args)
    captured = capsys.readouterr()
    assert captured.err == ""
    parsed = json.loads(captured.out)
    assert parsed["native_locked"] is True
    assert parsed["expected_locked"] is False
    assert parsed["lock_policy_mismatch"] is False

    # 5. Without --env: policy fields are omitted from JSON output.
    args = parser.parse_args(["app-lock-status", APP_NAME, "--json"])
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args.func(args)
    captured = capsys.readouterr()
    assert captured.err == ""
    parsed = json.loads(captured.out)
    assert "expected_locked" not in parsed
    assert "lock_policy_mismatch" not in parsed


# ---------------------------------------------------------------------------
# Red-team regression tests (C3, C4, C5, C6, C7)
# ---------------------------------------------------------------------------


def test_pull_branch_with_env_app_dir_dot_at_git_repo_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C3: pull --env --branch succeeds when env app_dir is '.' at repo root."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=repo,
        check=True,
    )
    _write_env(
        repo,
        "dev",
        {
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
            "app_dir": ".",
        },
    )
    _write_env(
        repo,
        "subnew",
        {
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
            "app_dir": "agents/new-bot",
        },
    )
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    monkeypatch.chdir(repo)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "exported_app/app.json",
            json.dumps({"displayName": "Pulled", "rootAgent": "root"}),
        )
    fake_apps = mock.MagicMock()
    lro = mock.MagicMock()
    lro.result.return_value = SimpleNamespace(app_content=buf.getvalue())
    fake_apps.export_app.return_value = lro

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()
    # 1. app_dir: . at repo root must validate git inside repo, not repo.parent.
    args = parser.parse_args(["pull", "--env", "dev", "--branch", "sync-root"])
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args.func(args)
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert branch == "sync-root"
    assert (repo / "app.json").is_file()

    # 2. Non-existent nested app_dir walks up to repo inside workspace.
    subprocess.run(["git", "add", "app.json"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "pulled"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    args2 = parser.parse_args(
        ["pull", "--env", "subnew", "--branch", "sync-nested"]
    )
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args2.func(args2)
    branch2 = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert branch2 == "sync-nested"
    assert (repo / "agents" / "new-bot" / "app.json").is_file()


def test_push_fail_if_version_exists_handles_404_new_app_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C4: --fail-if-version-exists treats 404 on new app_id as no existing versions."""
    from google.api_core import exceptions as gexc  # noqa: PLC0415

    app_dir = _make_app_dir(tmp_path)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")

    state: dict[str, Any] = {
        "exists": False,
        "locked": False,
        "metadata": {},
        "etag": "e1",
    }
    fake_apps = mock.MagicMock()

    def _get_app(_name: str) -> types.App:
        if not state["exists"]:
            raise gexc.NotFound("app does not exist yet")
        return types.App(
            name=APP_NAME,
            locked=bool(state["locked"]),
            metadata=dict(state["metadata"]),
            etag=str(state["etag"]),
        )

    def _import_app(**_kwargs: object) -> mock.MagicMock:
        state["exists"] = True
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
        return lro

    fake_apps.get_app.side_effect = _get_app
    fake_apps.import_app.side_effect = _import_app

    fake_versions = mock.MagicMock()
    fake_versions.list_versions.side_effect = gexc.NotFound("app not found")
    fake_versions.create_version.return_value = SimpleNamespace(
        name=f"{APP_NAME}/versions/1", display_name="v1.0.0"
    )

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                create_version=True,
                version_name="v1.0.0",
                fail_if_version_exists=True,
                on_console_diff="warn",
            )
        )
    fake_apps.import_app.assert_called_once()
    fake_versions.create_version.assert_called_once()

    # Non-NotFound errors from list_versions must still fail closed.
    fake_apps.import_app.reset_mock()
    fake_versions.list_versions.side_effect = gexc.PermissionDenied("denied")
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        pytest.raises(gexc.PermissionDenied),
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                create_version=True,
                version_name="v1.0.0",
                fail_if_version_exists=True,
                on_console_diff="warn",
            )
        )
    fake_apps.import_app.assert_not_called()


def test_push_create_version_by_lock_owner_without_with_lock_unlocks_and_relocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C5: lock owner pushing --create-version without --with-lock unlocks and re-locks."""
    app_dir = _make_app_dir(tmp_path)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    owner_lock = {
        "by": "alice@example.com",
        "until": future,
        "reason": "release",
    }

    # 1. Success path: unlocked during import & create_version, re-locked afterward.
    state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock": json.dumps(owner_lock)},
        "etag": "e1",
    }
    fake_apps = _make_stateful_apps(state)
    locked_during_import: list[bool] = []
    locked_during_version: list[bool] = []

    def _import_app(**_kwargs: object) -> mock.MagicMock:
        locked_during_import.append(bool(state["locked"]))
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
        return lro

    def _create_version(**_kwargs: object) -> SimpleNamespace:
        locked_during_version.append(bool(state["locked"]))
        if state["locked"]:
            raise RuntimeError("400 App is locked")
        return SimpleNamespace(
            name=f"{APP_NAME}/versions/2", display_name="v2.0.0"
        )

    fake_apps.import_app.side_effect = _import_app
    fake_versions = mock.MagicMock()
    fake_versions.create_version.side_effect = _create_version

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        mock.patch("cxas_scrapi.cli.app.record_last_push") as mock_rec,
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                with_lock=False,
                create_version=True,
                version_name="v2.0.0",
                on_console_diff="overwrite",
            )
        )

    assert locked_during_import == [False]
    assert locked_during_version == [False]
    mock_rec.assert_called_once()
    assert state["locked"] is True
    assert json.loads(state["metadata"]["cxas.lock"])["by"] == (
        "alice@example.com"
    )

    # 2. Failure path: create_version crashes, finally still restores App.locked=True.
    state.update(
        {
            "locked": True,
            "metadata": {"cxas.lock": json.dumps(owner_lock)},
            "etag": "e1",
        }
    )
    fake_versions.create_version.side_effect = RuntimeError("version boom")
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                with_lock=False,
                create_version=True,
                version_name="v2.0.1",
                on_console_diff="overwrite",
            )
        )
    assert excinfo.value.code == 1
    assert state["locked"] is True
    assert json.loads(state["metadata"]["cxas.lock"])["by"] == (
        "alice@example.com"
    )


def test_atomic_push_lock_relocks_on_two_step_metadata_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C6: _atomic_push_lock leaves App.locked=True if 2-step metadata write raises 503."""
    from google.api_core import exceptions as gexc  # noqa: PLC0415

    from cxas_scrapi.collab.metadata import AppMetadataStore  # noqa: PLC0415

    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock_policy": json.dumps("managed")},
        "etag": "e1",
    }
    fake_apps = _make_stateful_apps(state)
    orig_update = fake_apps.client.update_app.side_effect

    def _flaky_update(request: types.UpdateAppRequest) -> types.App:
        paths = sorted(request.update_mask.paths)
        if paths == ["locked", "metadata"]:
            raise gexc.FailedPrecondition("App is locked")
        if paths == ["metadata"]:
            raise gexc.ServiceUnavailable("503 on metadata write")
        return orig_update(request)

    fake_apps.client.update_app.side_effect = _flaky_update
    store = AppMetadataStore(
        APP_NAME,
        apps=fake_apps,
        max_retries=1,
        retry_backoff=0.0,
        user="alice@example.com",
    )

    with (
        pytest.raises(gexc.ServiceUnavailable, match="503"),
        cli_app._atomic_push_lock(
            meta_store=store,
            with_lock=True,
            was_natively_locked=True,
            active_lock=None,
            caller="alice@example.com",
        ),
    ):
        pass

    assert state["locked"] is True


def test_lock_and_rollback_refuse_explicit_selectors_when_cxas_env_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """C7: app-lock/unlock/lock-status and rollback refuse conflicting CXAS_ENV selectors."""
    _write_env(
        tmp_path,
        "alice",
        {
            "locked": True,
            "gcp": {"project_id": "alice-proj", "location": "us"},
            "app_id": "alice-app",
            "deployment_id": "voice-alice",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_ENV", "alice")

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()
    other_app = "projects/other-proj/locations/eu/apps/other-app"
    conflicting_cmds = [
        ["app-lock", other_app],
        ["app-lock", "--project-id", "other-proj"],
        ["app-unlock", "--app-name", other_app],
        ["app-lock-status", other_app, "--json"],
        ["app-lock-status", "--location", "eu", "--json"],
        ["rollback", "--app-name", other_app, "--version", "v1.0.0"],
        ["rollback", "--deployment", "voice-other", "--version", "v1.0.0"],
    ]

    fake_apps = mock.MagicMock()
    fake_versions = mock.MagicMock()
    fake_deps = mock.MagicMock()
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch(
            "cxas_scrapi.core.versions.Versions", return_value=fake_versions
        ),
        mock.patch(
            "cxas_scrapi.core.deployments.Deployments", return_value=fake_deps
        ),
    ):
        for cmd in conflicting_cmds:
            args = parser.parse_args(cmd)
            with pytest.raises(SystemExit) as excinfo:
                args.func(args)
            assert excinfo.value.code == 1
            err = capsys.readouterr().err
            assert "CXAS_ENV" in err
            assert "alice" in err

    fake_apps.assert_not_called()
    fake_versions.assert_not_called()
    fake_deps.assert_not_called()


def test_push_with_lock_create_version_strips_ephemeral_lock_and_preserves_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CreateAppVersion sees zero ephemeral cxas.lock / cxas.last_push across repeated pushes."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    app_dir = _make_app_dir(tmp_path)

    state: dict[str, Any] = {
        "locked": True,
        "metadata": {
            "cxas.team": json.dumps("payments"),
            "cxas.lock_policy": json.dumps("managed"),
        },
        "etag": "e1",
    }
    fake_apps = _make_stateful_apps(state)
    meta_snapshots_at_version: list[dict[str, str]] = []
    locked_at_version: list[bool] = []
    created_versions: list[SimpleNamespace] = []

    def _import_applies_zip(**kwargs: Any) -> mock.MagicMock:
        with zipfile.ZipFile(io.BytesIO(kwargs["app_content"])) as zf:
            staged = json.loads(zf.read("agent/app.json").decode("utf-8"))
        state["metadata"] = dict(staged.get("metadata") or {})
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(name=APP_NAME, warnings=[])
        return lro

    fake_apps.import_app.side_effect = _import_applies_zip

    def _create_version(
        display_name: str, description: str | None = None
    ) -> SimpleNamespace:
        del description
        snap_meta = dict(state["metadata"])
        meta_snapshots_at_version.append(snap_meta)
        locked_at_version.append(bool(state["locked"]))
        # Simulate CES CreateAppVersion deduplicating when App.metadata & draft match.
        if (
            len(meta_snapshots_at_version) >= 2
            and meta_snapshots_at_version[-1] == meta_snapshots_at_version[-2]
        ):
            return created_versions[-1]
        ver = SimpleNamespace(
            name=f"{APP_NAME}/versions/{len(created_versions) + 1}",
            display_name=display_name,
        )
        created_versions.append(ver)
        return ver

    fake_versions = mock.MagicMock()
    fake_versions.list_versions.side_effect = lambda: list(created_versions)
    fake_versions.create_version.side_effect = _create_version

    fake_changelogs = mock.MagicMock()
    fake_changelogs.list_changelogs.return_value = []

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        mock.patch(
            "cxas_scrapi.collab.drift._get_changelogs_client",
            return_value=fake_changelogs,
        ),
    ):
        # Push 1: creates v1.0.0 with NO ephemeral cxas.lock and NO cxas.last_push in snapshot.
        cli_app.app_push(
            _push_args(
                app_dir,
                with_lock=True,
                create_version=True,
                version_name="v1.0.0",
                fail_if_version_exists=True,
                on_console_diff="fail",
            )
        )
        assert locked_at_version == [False]
        assert meta_snapshots_at_version[0] == {
            "cxas.team": json.dumps("payments")
        }
        assert state["locked"] is True
        assert "cxas.lock" not in state["metadata"]
        assert "cxas.last_push" in state["metadata"]

        # Push 2 (unchanged content): identical App.metadata at create_version triggers CES dedup!
        with pytest.raises(SystemExit) as excinfo:
            cli_app.app_push(
                _push_args(
                    app_dir,
                    with_lock=True,
                    create_version=True,
                    version_name="v1.0.1",
                    fail_if_version_exists=True,
                    on_console_diff="fail",
                )
            )
        assert excinfo.value.code == 1
        assert "deduplicated" in capsys.readouterr().err
        assert meta_snapshots_at_version[1] == meta_snapshots_at_version[0]
        assert state["locked"] is True
        assert "cxas.lock" not in state["metadata"]
        assert "cxas.last_push" in state["metadata"]

        # Push 3 (unlocked unchanged content): identical App.metadata triggers CES dedup too!
        state["locked"] = False
        with pytest.raises(SystemExit) as excinfo:
            cli_app.app_push(
                _push_args(
                    app_dir,
                    with_lock=False,
                    create_version=True,
                    version_name="v1.0.2",
                    fail_if_version_exists=True,
                    on_console_diff="fail",
                )
            )
        assert excinfo.value.code == 1
        assert "deduplicated" in capsys.readouterr().err
        assert meta_snapshots_at_version[2] == meta_snapshots_at_version[0]
        assert "cxas.last_push" in state["metadata"]


def test_first_push_404_configured_app_id_succeeds_with_on_console_diff_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Brand-new 404 configured app_id succeeds under documented release flags with --on-console-diff=fail."""
    from google.api_core import exceptions as gexc  # noqa: PLC0415

    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    monkeypatch.delenv("CXAS_ENV", raising=False)
    app_dir = _make_app_dir(tmp_path)
    _write_env(
        tmp_path,
        "prod",
        {
            "protected": True,
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "brand-new-prod",
            "app_dir": str(app_dir.relative_to(tmp_path)),
        },
    )
    monkeypatch.chdir(tmp_path)

    brand_new_name = "projects/test-proj/locations/us/apps/brand-new-prod"
    created = False
    state: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}

    fake_apps = mock.MagicMock()

    def _get_app(_name: str) -> types.App:
        if not created:
            raise gexc.NotFound("404 app not created yet")
        return types.App(
            name=brand_new_name,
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
        return _get_app(brand_new_name)

    def _import_app(**_kwargs: Any) -> mock.MagicMock:
        nonlocal created
        created = True
        lro = mock.MagicMock()
        lro.result.return_value = SimpleNamespace(
            name=brand_new_name, warnings=[]
        )
        return lro

    fake_apps.get_app.side_effect = _get_app
    fake_apps.client.update_app.side_effect = _update_app
    fake_apps.import_app.side_effect = _import_app

    fake_versions = mock.MagicMock()
    fake_versions.list_versions.side_effect = gexc.NotFound("404 no app yet")
    fake_versions.create_version.return_value = SimpleNamespace(
        name=f"{brand_new_name}/versions/1", display_name="v1.0.0"
    )

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    args = get_parser().parse_args(
        [
            "push",
            "--env",
            "prod",
            "--allow-protected",
            "--with-lock",
            "--create-version",
            "--version-name",
            "v1.0.0",
            "--fail-if-version-exists",
            "--on-console-diff",
            "fail",
        ]
    )
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        mock.patch("cxas_scrapi.cli.app.Versions", return_value=fake_versions),
        mock.patch(
            "cxas_scrapi.cli.app.changes_since_creation"
        ) as mock_since_creation,
        mock.patch("cxas_scrapi.cli.app.record_last_push") as mock_rec,
    ):
        args.func(args)

    mock_since_creation.assert_not_called()
    fake_apps.import_app.assert_called_once()
    fake_versions.create_version.assert_called_once()
    mock_rec.assert_called_once()
    assert state["locked"] is True


def test_lock_and_rollback_resolve_partial_app_id_envs_via_gecx_config_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Partial app_id-only envs work in app-lock/unlock/lock-status and rollback via gecx-config.json or CLI flags."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    monkeypatch.delenv("CXAS_ENV", raising=False)
    _write_env(tmp_path, "partial", {"app_id": "partial-app"})
    _write_env(
        tmp_path,
        "fullnodep",
        {
            "gcp": {"project_id": "full-proj", "location": "us"},
            "app_id": "full-app",
        },
    )
    (tmp_path / "gecx-config.json").write_text(
        json.dumps(
            {
                "gcp_project_id": "cfg-proj",
                "location": "eu",
                "deployment_id": "live-from-gecx",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()

    # 1. Partial env + gecx-config.json -> app-lock-status resolves full resource name.
    cfg_app = "projects/cfg-proj/locations/eu/apps/partial-app"
    fake_apps = _make_stateful_apps(
        {"locked": False, "metadata": {}, "etag": "e1"}
    )
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args = parser.parse_args(
            ["app-lock-status", "--env", "partial", "--json"]
        )
        args.func(args)
    payload = json.loads(capsys.readouterr().out)
    assert payload["app_name"] == cfg_app

    # 2. Partial env + explicit CLI --project-id/--location -> app-lock & app-unlock resolve.
    cli_app_name = "projects/cli-proj/locations/us/apps/partial-app"
    lock_state: dict[str, Any] = {"locked": False, "metadata": {}, "etag": "e1"}
    fake_cli_apps = _make_stateful_apps(lock_state)
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_cli_apps):
        args_lock = parser.parse_args(
            [
                "app-lock",
                "--env",
                "partial",
                "--project-id",
                "cli-proj",
                "--location",
                "us",
            ]
        )
        args_lock.func(args_lock)
        assert lock_state["locked"] is True
        assert cli_app_name in capsys.readouterr().out

        args_unlock = parser.parse_args(
            [
                "app-unlock",
                "--env",
                "partial",
                "--project-id",
                "cli-proj",
                "--location",
                "us",
            ]
        )
        args_unlock.func(args_unlock)
        assert lock_state["locked"] is False
        assert cli_app_name in capsys.readouterr().out

    # 3. Partial env + CLI --project-id/--location -> rollback resolves app & inherits deployment from gecx-config.json.
    fake_versions = mock.MagicMock()
    fake_versions.resolve_version_name.return_value = (
        f"{cli_app_name}/versions/1"
    )
    fake_deps = mock.MagicMock()
    fake_deps.get_deployment.return_value = SimpleNamespace(
        name=f"{cli_app_name}/deployments/live-from-gecx",
        app_version=f"{cli_app_name}/versions/2",
    )
    fake_deps.list_deployments.return_value = []
    with (
        mock.patch(
            "cxas_scrapi.core.versions.Versions", return_value=fake_versions
        ) as mock_ver_cls,
        mock.patch(
            "cxas_scrapi.core.deployments.Deployments", return_value=fake_deps
        ) as mock_dep_cls,
    ):
        args_rb = parser.parse_args(
            [
                "rollback",
                "--env",
                "partial",
                "--project-id",
                "cli-proj",
                "--location",
                "us",
                "--version",
                "v1",
            ]
        )
        args_rb.func(args_rb)
    mock_ver_cls.assert_called_once_with(app_name=cli_app_name)
    mock_dep_cls.assert_called_once_with(app_name=cli_app_name)
    fake_deps.update_deployment.assert_called_once_with(
        deployment_id="live-from-gecx",
        app_version=f"{cli_app_name}/versions/1",
    )

    # 4. Full env without deployment_id inherits deployment_id from gecx-config.json.
    full_app_name = "projects/full-proj/locations/us/apps/full-app"
    fake_versions2 = mock.MagicMock()
    fake_versions2.resolve_version_name.return_value = (
        f"{full_app_name}/versions/1"
    )
    fake_deps2 = mock.MagicMock()
    fake_deps2.get_deployment.return_value = SimpleNamespace(
        name=f"{full_app_name}/deployments/live-from-gecx",
        app_version=f"{full_app_name}/versions/2",
    )
    fake_deps2.list_deployments.return_value = []
    with (
        mock.patch(
            "cxas_scrapi.core.versions.Versions", return_value=fake_versions2
        ),
        mock.patch(
            "cxas_scrapi.core.deployments.Deployments", return_value=fake_deps2
        ),
    ):
        args_rb2 = parser.parse_args(
            ["rollback", "--env", "fullnodep", "--version", "v1"]
        )
        args_rb2.func(args_rb2)
    fake_deps2.update_deployment.assert_called_once_with(
        deployment_id="live-from-gecx",
        app_version=f"{full_app_name}/versions/1",
    )


def test_atomic_push_lock_edge_cases_ignore_app_lock_and_emergency_unlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#634-X1: always yield ignore_app_lock=False, CAS-unlock owner path, never resurrect emergency unlock."""
    from cxas_scrapi.collab.metadata import (  # noqa: PLC0415
        AppMetadataStore,
        LockHeldError,
    )

    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(minutes=30)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    alice_lock = {"by": "alice@example.com", "until": future, "reason": "work"}

    # 1. Owner push without --with-lock and without --create-version:
    #    runs CAS check+unlock, yields ignore_app_lock=False, and refuses if stolen before enter.
    stolen_state: dict[str, Any] = {
        "locked": True,
        "metadata": {
            "cxas.lock": json.dumps(
                {"by": "ops@example.com", "until": future, "reason": "incident"}
            )
        },
        "etag": "e2",
    }
    stolen_store = AppMetadataStore(
        APP_NAME,
        apps=_make_stateful_apps(stolen_state),
        retry_backoff=0.0,
        user="alice@example.com",
    )
    with (
        pytest.raises(LockHeldError, match=r"ops@example\.com"),
        cli_app._atomic_push_lock(
            meta_store=stolen_store,
            with_lock=False,
            was_natively_locked=True,
            active_lock=alice_lock,
            caller="alice@example.com",
        ),
    ):
        pass
    assert stolen_state["locked"] is True

    # 2. Emergency `cxas app-unlock --force` mid-push during owner push is NOT resurrected in finally.
    owner_state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock": json.dumps(alice_lock)},
        "etag": "e1",
    }
    owner_store = AppMetadataStore(
        APP_NAME,
        apps=_make_stateful_apps(owner_state),
        retry_backoff=0.0,
        user="alice@example.com",
    )
    with cli_app._atomic_push_lock(
        meta_store=owner_store,
        with_lock=False,
        was_natively_locked=True,
        active_lock=alice_lock,
        caller="alice@example.com",
    ) as (ignore_app_lock, _held, _clear):
        assert ignore_app_lock is False
        assert owner_state["locked"] is False
        # Simulate emergency `cxas app-unlock --force` mid-push.
        owner_state["metadata"].pop("cxas.lock", None)
        owner_state["locked"] = False
        owner_state["etag"] = "e99"

    assert owner_state["locked"] is False
    assert "cxas.lock" not in owner_state["metadata"]

    # 3. Emergency `cxas app-unlock --force` mid-push during `--with-lock` is NOT resurrected.
    wl_state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock_policy": json.dumps("managed")},
        "etag": "e1",
    }
    wl_store = AppMetadataStore(
        APP_NAME,
        apps=_make_stateful_apps(wl_state),
        retry_backoff=0.0,
        user="alice@example.com",
    )
    with cli_app._atomic_push_lock(
        meta_store=wl_store,
        with_lock=True,
        was_natively_locked=True,
        active_lock=None,
        caller="alice@example.com",
    ) as (ignore_app_lock, _held, _clear):
        assert ignore_app_lock is False
        assert wl_state["locked"] is False
        assert "cxas.lock" in wl_state["metadata"]
        # Simulate emergency `cxas app-unlock --force` mid-push.
        wl_state["metadata"].pop("cxas.lock", None)
        wl_state["locked"] = False
        wl_state["etag"] = "e99"

    assert wl_state["locked"] is False
    assert "cxas.lock" not in wl_state["metadata"]
    assert "cxas.lock_policy" not in wl_state["metadata"]

    # 4. Emergency `cxas app-unlock --force` BEFORE `clear_ephemeral_lock()` in `--with-lock --create-version`
    #    is NOT resurrected either.
    wl_ver_state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock_policy": json.dumps("managed")},
        "etag": "e1",
    }
    wl_ver_store = AppMetadataStore(
        APP_NAME,
        apps=_make_stateful_apps(wl_ver_state),
        retry_backoff=0.0,
        user="alice@example.com",
    )
    with cli_app._atomic_push_lock(
        meta_store=wl_ver_store,
        with_lock=True,
        was_natively_locked=True,
        active_lock=None,
        caller="alice@example.com",
    ) as (_ignore, _held, clear_ephemeral):
        wl_ver_state["metadata"].pop("cxas.lock", None)
        wl_ver_state["locked"] = False
        wl_ver_state["etag"] = "e99"
        clear_ephemeral()

    assert wl_ver_state["locked"] is False
    assert "cxas.lock_policy" not in wl_ver_state["metadata"]

    # 5. Normal `--with-lock --create-version` (with clear_ephemeral_lock()) DOES re-lock with policy marker!
    normal_ver_state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock_policy": json.dumps("managed")},
        "etag": "e1",
    }
    normal_ver_store = AppMetadataStore(
        APP_NAME,
        apps=_make_stateful_apps(normal_ver_state),
        retry_backoff=0.0,
        user="alice@example.com",
    )
    with cli_app._atomic_push_lock(
        meta_store=normal_ver_store,
        with_lock=True,
        was_natively_locked=True,
        active_lock=None,
        caller="alice@example.com",
    ) as (ignore_app_lock, _held, clear_ephemeral):
        assert ignore_app_lock is False
        clear_ephemeral()
        assert "cxas.lock" not in normal_ver_state["metadata"]
        assert "cxas.lock_policy" not in normal_ver_state["metadata"]

    assert normal_ver_state["locked"] is True
    assert (
        json.loads(normal_ver_state["metadata"]["cxas.lock_policy"])
        == "managed"
    )
    del tmp_path


def test_policy_locked_status_unlock_and_untracked_console_lock_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#634-X2: policy-locked apps report managed status & unlock cleanly; Console locks block push --with-lock."""
    app_dir = _make_app_dir(tmp_path)
    _write_env(
        tmp_path,
        "prod",
        {
            "protected": True,
            "locked": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setenv("CXAS_USER", "alice@example.com")

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()

    # 1. Policy-locked resting state after `cxas push --env prod` -> status shows Policy-locked
    #    and `cxas app-unlock --env prod --allow-protected` works WITHOUT --force.
    state: dict[str, Any] = {
        "locked": True,
        "metadata": {"cxas.lock_policy": json.dumps("managed")},
        "etag": "e1",
    }
    fake_apps = _make_stateful_apps(state)
    with mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps):
        args_st = parser.parse_args(["app-lock-status", "--env", "prod"])
        args_st.func(args_st)
        out = capsys.readouterr().out
        assert "Policy-locked by cxas" in out
        assert "outside cxas" not in out

        args_st_json = parser.parse_args(
            ["app-lock-status", "--env", "prod", "--json"]
        )
        args_st_json.func(args_st_json)
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["policy_locked"] is True
        assert parsed["native_locked"] is True

        args_unlock = parser.parse_args(
            ["app-unlock", "--env", "prod", "--allow-protected"]
        )
        args_unlock.func(args_unlock)
        assert state["locked"] is False
        assert "cxas.lock_policy" not in state["metadata"]

        # Mismatch warning for protected env includes --allow-protected hint.
        args_mm = parser.parse_args(["app-lock-status", "--env", "prod"])
        args_mm.func(args_mm)
        err = capsys.readouterr().err
        assert "--allow-protected" in err

    # 2. Untracked Cloud Console native lock (App.locked=True, no cxas.lock, no cxas.lock_policy)
    #    MUST block `cxas push --env prod --allow-protected` (even though locked: true auto-enables --with-lock).
    console_state: dict[str, Any] = {
        "locked": True,
        "metadata": {},
        "etag": "e1",
    }
    console_apps = _make_stateful_apps(console_state)
    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=console_apps),
        pytest.raises(SystemExit) as excinfo,
    ):
        cli_app.app_push(
            _push_args(
                app_dir,
                to=None,
                env="prod",
                allow_protected=True,
                with_lock=True,
                on_console_diff="overwrite",
            )
        )
    assert excinfo.value.code == 1
    assert "natively locked outside cxas" in capsys.readouterr().err
    console_apps.import_app.assert_not_called()
    assert console_state["locked"] is True


def test_run_and_evals_report_snapshot_guard_protected_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`cxas run --snapshot` and `cxas evals report --snapshot` enforce protected: true."""
    _write_env(
        tmp_path,
        "prod",
        {
            "protected": True,
            "gcp": {"project_id": "test-proj", "location": "us"},
            "app_id": "test-app",
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()
    # 1. `cxas run --env prod --snapshot` refuses without --allow-protected.
    args_run = parser.parse_args(
        ["run", "--env", "prod", "--eval-type", "goldens", "--snapshot"]
    )
    with pytest.raises(SystemExit) as excinfo:
        args_run.func(args_run)
    assert excinfo.value.code == 1
    assert "protected" in capsys.readouterr().err.lower()

    # 2. `cxas evals report --env prod --include scenarios --snapshot` refuses without --allow-protected.
    args_rep = parser.parse_args(
        [
            "evals",
            "report",
            "--env",
            "prod",
            "--output-dir",
            str(tmp_path / "out"),
            "--include",
            "scenarios",
            "--snapshot",
        ]
    )
    with pytest.raises(SystemExit) as excinfo2:
        args_rep.func(args_rep)
    assert excinfo2.value.code == 1
    assert "protected" in capsys.readouterr().err.lower()


def test_enforce_push_gates_expired_cxas_lock_vs_untracked_native_lock(
    capsys: pytest.CaptureFixture[str],
) -> None:
    past = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(hours=1)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    expired_meta = {
        "cxas.lock": json.dumps(
            {"by": "bob@example.com", "until": past, "reason": "stale"}
        )
    }

    # Expired cxas.lock with --with-lock passes (not misclassified as outside cxas).
    cli_app._enforce_push_gates(
        app_name=APP_NAME,
        meta_store=None,
        existing_meta=expired_meta,
        is_natively_locked=True,
        active_lock=None,
        caller="alice@example.com",
        with_lock=True,
        on_console_diff="overwrite",
    )

    # Expired cxas.lock without --with-lock asks for --with-lock, not outside cxas.
    with pytest.raises(SystemExit) as exc_expired:
        cli_app._enforce_push_gates(
            app_name=APP_NAME,
            meta_store=None,
            existing_meta=expired_meta,
            is_natively_locked=True,
            active_lock=None,
            caller="alice@example.com",
            with_lock=False,
            on_console_diff="overwrite",
        )
    assert exc_expired.value.code == 1
    err_expired = capsys.readouterr().err
    assert "Pass --with-lock" in err_expired
    assert "outside cxas" not in err_expired

    # No cxas.lock and no cxas.lock_policy still fails as natively locked outside cxas.
    with pytest.raises(SystemExit) as exc_untracked:
        cli_app._enforce_push_gates(
            app_name=APP_NAME,
            meta_store=None,
            existing_meta={},
            is_natively_locked=True,
            active_lock=None,
            caller="alice@example.com",
            with_lock=True,
            on_console_diff="overwrite",
        )
    assert exc_untracked.value.code == 1
    assert "natively locked outside cxas" in capsys.readouterr().err


@pytest.mark.parametrize(
    "api_error",
    [
        gexc.PermissionDenied("denied"),
        gexc.ServiceUnavailable("unavailable"),
    ],
)
def test_push_and_patch_exit_cleanly_on_existing_app_state_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_error: Exception,
) -> None:
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json.dumps({"displayName": "My App", "rootAgent": "root"}),
        encoding="utf-8",
    )
    fake_apps = mock.MagicMock()
    fake_apps.get_app.side_effect = api_error

    with (
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        pytest.raises(SystemExit) as exc_push,
    ):
        cli_app.app_push(_push_args(app_dir))
    assert exc_push.value.code == 1
    assert "Failed to read existing app state" in capsys.readouterr().err
    fake_apps.import_app.assert_not_called()

    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(mock.MagicMock(), APP_NAME),
        ),
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.run_hot_patch_cli"
        ) as mock_patch_cli,
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=fake_apps),
        pytest.raises(SystemExit) as exc_patch,
    ):
        cli_app.app_push(_push_args(app_dir, to=None, patch=True))
    assert exc_patch.value.code == 1
    assert "Failed to read existing app state" in capsys.readouterr().err
    mock_patch_cli.assert_not_called()


@pytest.mark.parametrize(
    "raw_lock", ["", "{}", "false", "bad", '{"by":"bob","until":"bad"}']
)
@pytest.mark.parametrize("changed_before_acquire", [False, True])
def test_push_refuses_unverifiable_native_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_lock: str,
    changed_before_acquire: bool,
) -> None:
    """Only a verifiable lease or managed policy can explain a native lock."""
    monkeypatch.setenv("CXAS_USER", "alice")
    app_dir = _make_app_dir(tmp_path)
    state = {"locked": True, "metadata": {"cxas.lock": raw_lock}, "etag": "e2"}
    apps = _make_stateful_apps(state)
    if changed_before_acquire:
        live = apps.get_app.side_effect
        initial = types.App(name=APP_NAME, locked=False, etag="e1")
        apps.get_app.side_effect = lambda name: (
            initial if apps.get_app.call_count == 1 else live(name)
        )
    with (
        mock.patch.object(cli_app, "Apps", return_value=apps),
        mock.patch.object(cli_app, "record_last_push"),
        pytest.raises(SystemExit) as exc,
    ):
        cli_app.app_push(_push_args(app_dir, with_lock=True))
    assert exc.value.code == 1
    captured = capsys.readouterr()
    diagnostic = captured.err + captured.out
    assert "outside cxas" in diagnostic
    assert "cxas.lock" in diagnostic
    assert "invalid" in diagnostic
    assert "Traceback" not in diagnostic
    apps.client.update_app.assert_not_called()
    apps.import_app.assert_not_called()


@pytest.mark.parametrize("phase", ["diff", "acquire"])
def test_patch_exits_cleanly_if_get_app_fails_after_initial_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str,
) -> None:
    monkeypatch.setenv("CXAS_USER", "alice")
    app_dir = _make_app_dir(tmp_path)
    (app_dir / "global_instruction.txt").write_text("updated", encoding="utf-8")
    live = types.App(name=APP_NAME, display_name="My App", etag="e1")
    apps = mock.MagicMock()
    apps.get_app.return_value = live
    client = mock.MagicMock()
    if phase == "diff":
        client.get_app.side_effect = gexc.PermissionDenied("denied")
    else:
        client.get_app.return_value = live
        apps.get_app.side_effect = [live, gexc.ServiceUnavailable("busy")]
    with (
        mock.patch.object(cli_app, "Apps", return_value=apps),
        mock.patch(
            "cxas_scrapi.core.hot_patch.DirectCesControlPlane",
            return_value=client,
        ),
        pytest.raises(SystemExit) as exc,
    ):
        cli_app.app_push(
            _push_args(app_dir, patch=True, with_lock=True, skip_lint=True)
        )
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Error:" in err
    assert ("403 denied" if phase == "diff" else "503 busy") in err
    assert "Traceback" not in err
    apps.client.update_app.assert_not_called()
    client.client.update_app.assert_not_called()


def test_patch_with_lock_exits_cleanly_on_concurrent_modification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CXAS_USER", "alice")
    app_dir = _make_app_dir(tmp_path)
    (app_dir / "global_instruction.txt").write_text("updated", encoding="utf-8")
    live = types.App(name=APP_NAME, display_name="My App", etag="e1")
    apps = mock.MagicMock()
    apps.get_app.return_value = live
    apps.client.update_app.side_effect = gexc.Aborted("etag conflict")
    client = mock.MagicMock()
    client.get_app.return_value = live

    orig_init = AppMetadataStore.__init__

    def _fast_init(self: AppMetadataStore, *args: Any, **kwargs: Any) -> None:
        kwargs["retry_backoff"] = 0.0
        kwargs["max_retries"] = 2
        orig_init(self, *args, **kwargs)

    with (
        mock.patch.object(AppMetadataStore, "__init__", _fast_init),
        mock.patch.object(cli_app, "Apps", return_value=apps),
        mock.patch(
            "cxas_scrapi.core.hot_patch.DirectCesControlPlane",
            return_value=client,
        ),
        pytest.raises(SystemExit) as exc,
    ):
        cli_app.app_push(
            _push_args(app_dir, patch=True, with_lock=True, skip_lint=True)
        )
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Error:" in err
    assert "Could not update metadata" in err
    assert "Traceback" not in err
    client.client.update_app.assert_not_called()


@pytest.mark.parametrize(
    "lease",
    [
        {"by": "alice"},
        {"by": "alice", "until": None},
        {"by": "alice", "until": ""},
        {"by": "alice", "until": "2099-06-01T12:00:00"},
    ],
    ids=["missing-until", "null-until", "empty-until", "naive-future"],
)
def test_push_preserves_existing_owner_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lease: dict[str, Any]
) -> None:
    monkeypatch.setenv("CXAS_USER", "alice")
    state = {
        "locked": True,
        "metadata": {"cxas.lock": json.dumps(lease)},
        "etag": "e1",
    }
    apps = _make_stateful_apps(state)
    with (
        mock.patch.object(cli_app, "Apps", return_value=apps),
        mock.patch.object(cli_app, "record_last_push"),
    ):
        cli_app.app_push(_push_args(_make_app_dir(tmp_path), with_lock=True))
    apps.import_app.assert_called_once()
    assert state["locked"] is True
    assert json.loads(state["metadata"]["cxas.lock"]) == lease
