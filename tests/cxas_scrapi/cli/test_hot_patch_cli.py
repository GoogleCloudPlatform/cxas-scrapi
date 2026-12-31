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

"""CLI integration tests for ``cxas push --patch`` and ``cxas watch``."""

from __future__ import annotations

import json
import threading
import time
from typing import TYPE_CHECKING
from unittest import mock

import pytest
from google.cloud.ces_v1beta import types

from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli import hot_patch_cli
from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.core.contracts import BUILD_MARKER_FILE
from tests.cxas_scrapi.cli.cli_helpers import make_raw_core_dir

if TYPE_CHECKING:
    from pathlib import Path

APP_NAME = "projects/demo-proj/locations/us-central1/apps/support-app"
BILLING_AGENT_RES = f"{APP_NAME}/agents/billing-001"


class _CliFakeBackend:
    def __init__(self) -> None:
        self._seq = 1
        self.app = types.App(
            name=APP_NAME,
            display_name="Support App",
            global_instruction="Be helpful.",
            etag="etag-app-1",
        )
        self.agent = types.Agent(
            name=BILLING_AGENT_RES,
            display_name="Billing Agent",
            instruction="Original billing instruction.",
            etag="etag-agent-1",
        )

    def get_app(self, app_name: str) -> types.App:
        assert app_name == APP_NAME
        return types.App.deserialize(types.App.serialize(self.app))

    def list_agents(self) -> list[types.Agent]:
        return [types.Agent.deserialize(types.Agent.serialize(self.agent))]

    def get_agent(self, agent_name: str) -> types.Agent:
        assert agent_name == BILLING_AGENT_RES
        return types.Agent.deserialize(types.Agent.serialize(self.agent))

    def list_tools(self) -> list[types.Tool]:
        return []

    def list_guardrails(self) -> list[types.Guardrail]:
        return []

    def update_agent(self, *, request: types.UpdateAgentRequest) -> types.Agent:
        self._seq += 1
        if "instruction" in request.update_mask.paths:
            self.agent.instruction = request.agent.instruction
        self.agent.etag = f"etag-agent-{self._seq}"
        return types.Agent.deserialize(types.Agent.serialize(self.agent))


class _CliClientAdapter:
    def __init__(self, backend: _CliFakeBackend) -> None:
        self.backend = backend
        self.client = backend
        self.creds = object()

    def get_app(self, app_name: str) -> types.App:
        return self.backend.get_app(app_name)

    def list_agents(self) -> list[types.Agent]:
        return self.backend.list_agents()

    def get_agent(self, agent_name: str) -> types.Agent:
        return self.backend.get_agent(agent_name)

    def list_tools(self) -> list[types.Tool]:
        return self.backend.list_tools()

    def list_guardrails(self) -> list[types.Guardrail]:
        return self.backend.list_guardrails()


def _setup_cli_workspace(root: Path) -> Path:
    (root / "app.json").write_text(
        json.dumps({"displayName": "Support App"}), encoding="utf-8"
    )
    (root / "global_instruction.txt").write_text(
        "Be helpful.", encoding="utf-8"
    )
    billing_dir = root / "agents" / "billing_agent"
    billing_dir.mkdir(parents=True)
    (billing_dir / "billing_agent.json").write_text(
        json.dumps({"displayName": "Billing Agent"}), encoding="utf-8"
    )
    (billing_dir / "instruction.txt").write_text(
        "Original billing instruction.", encoding="utf-8"
    )
    return root


def test_main_parser_registers_push_patch_flags_and_watch() -> None:
    parser = cli_main.get_parser()

    push_args = parser.parse_args(
        [
            "push",
            "--patch",
            "--dry-run",
            "--force-etag",
            "--skip-lint",
            "--expected-etag",
            "etag-1",
            "--app-dir",
            "./my_app",
            "--to",
            APP_NAME,
        ]
    )
    assert push_args.patch is True
    assert push_args.dry_run is True
    assert push_args.force_etag is True
    assert push_args.skip_lint is True
    assert push_args.expected_etag == "etag-1"
    assert push_args.to == APP_NAME

    watch_args = parser.parse_args(
        [
            "watch",
            "--app-dir",
            "./my_app",
            "--to",
            APP_NAME,
            "--interval",
            "0.2",
        ]
    )
    assert watch_args.to == APP_NAME
    assert watch_args.interval == pytest.approx(0.2)


def test_cxas_push_patch_executes_surgical_rpc_without_import_app(
    tmp_path: Path,
) -> None:
    workspace = _setup_cli_workspace(tmp_path)
    backend = _CliFakeBackend()
    adapter = _CliClientAdapter(backend)

    (workspace / "agents" / "billing_agent" / "instruction.txt").write_text(
        "Hot-patched billing prompt via cxas CLI!",
        encoding="utf-8",
    )

    parser = cli_main.get_parser()
    args = parser.parse_args(
        [
            "push",
            "--patch",
            "--app-dir",
            str(workspace),
            "--to",
            APP_NAME,
        ]
    )

    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(adapter, APP_NAME),
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=_gate_apps({})),
    ):
        args.func(args)

    assert (
        backend.agent.instruction == "Hot-patched billing prompt via cxas CLI!"
    )


def test_watch_mode_detects_file_save_and_applies_patch(
    tmp_path: Path,
) -> None:
    workspace = _setup_cli_workspace(tmp_path)
    (workspace / "gecx-config.json").write_text(
        json.dumps({"app_name": APP_NAME}),
        encoding="utf-8",
    )
    backend = _CliFakeBackend()
    adapter = _CliClientAdapter(backend)

    def _modify_after_delay() -> None:
        time.sleep(0.2)
        (workspace / "agents" / "billing_agent" / "instruction.txt").write_text(
            "Live hot-reloaded via cxas watch!",
            encoding="utf-8",
        )

    writer = threading.Thread(target=_modify_after_delay, daemon=True)
    parser = cli_main.get_parser()
    args = parser.parse_args(
        [
            "watch",
            "--app-dir",
            str(workspace),
            "--interval",
            "0.1",
            "--max-events",
            "1",
        ]
    )

    with mock.patch(
        "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
        return_value=(adapter, APP_NAME),
    ):
        writer.start()
        args.func(args)
        writer.join(timeout=2.0)

    assert backend.agent.instruction == "Live hot-reloaded via cxas watch!"


def _patch_args(workspace: Path, *extra: str) -> object:
    return cli_main.get_parser().parse_args(
        [
            "push",
            "--patch",
            "--app-dir",
            str(workspace),
            "--to",
            APP_NAME,
            *extra,
        ]
    )


def _gate_apps(metadata: dict[str, str], locked: bool = False) -> mock.Mock:
    gate_apps = mock.MagicMock()
    gate_apps.get_app.return_value = types.App(
        name=APP_NAME, locked=locked, metadata=metadata, etag="e1"
    )
    return gate_apps


def _edit_billing(workspace: Path) -> None:
    (workspace / "agents" / "billing_agent" / "instruction.txt").write_text(
        "Hot-patched billing prompt via cxas CLI!", encoding="utf-8"
    )


def test_cxas_push_patch_refuses_foreign_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """K2: --patch must honour another user's cxas.lock like a full push."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    workspace = _setup_cli_workspace(tmp_path)
    _edit_billing(workspace)
    backend = _CliFakeBackend()
    lock = json.dumps(
        {
            "by": "mallory@example.com",
            "reason": "release freeze",
            "until": "2999-01-01T00:00:00Z",
        }
    )
    args = _patch_args(workspace)
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(_CliClientAdapter(backend), APP_NAME),
        ),
        mock.patch(
            "cxas_scrapi.cli.app.Apps",
            return_value=_gate_apps({"cxas.lock": lock}, locked=True),
        ),
        pytest.raises(SystemExit) as excinfo,
    ):
        args.func(args)
    assert excinfo.value.code == 1
    assert "mallory@example.com" in capsys.readouterr().err
    assert backend.agent.instruction == "Original billing instruction."


def test_cxas_push_patch_refuses_console_diff_with_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """K2: --patch --on-console-diff=fail must stop on Console drift."""
    from cxas_scrapi.collab.drift import (  # noqa: PLC0415
        DriftEntry,
        DriftReport,
    )

    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    workspace = _setup_cli_workspace(tmp_path)
    _edit_billing(workspace)
    backend = _CliFakeBackend()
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
                resource=BILLING_AGENT_RES,
                display_name="Billing Agent",
            )
        ],
    )
    args = _patch_args(workspace, "--on-console-diff", "fail")
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(_CliClientAdapter(backend), APP_NAME),
        ),
        mock.patch(
            "cxas_scrapi.cli.app.Apps",
            return_value=_gate_apps(
                {"cxas.last_push": json.dumps({"seq": 5, "by": "a@x.com"})}
            ),
        ),
        mock.patch("cxas_scrapi.cli.app.check_drift", return_value=drift),
        pytest.raises(SystemExit) as excinfo,
    ):
        args.func(args)
    assert excinfo.value.code == 1
    assert "Drift detected" in capsys.readouterr().err
    assert backend.agent.instruction == "Original billing instruction."


def test_cxas_push_patch_refuses_protected_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """K2: --patch against a protected env needs --allow-protected."""
    import yaml  # noqa: PLC0415

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    (tmp_path / ".git").mkdir()
    qa_dir = tmp_path / "envs" / "qa"
    qa_dir.mkdir(parents=True)
    (qa_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "demo-proj",
                    "location": "us-central1",
                },
                "app_id": "support-app",
                "protected": True,
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "agent_dir_root").mkdir()
    workspace = _setup_cli_workspace(tmp_path / "agent_dir_root")
    _edit_billing(workspace)
    monkeypatch.chdir(tmp_path)
    backend = _CliFakeBackend()
    args = _patch_args(workspace, "--env", "qa")
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(_CliClientAdapter(backend), APP_NAME),
        ),
        pytest.raises(SystemExit) as excinfo,
    ):
        args.func(args)
    assert excinfo.value.code == 1
    assert "protected" in capsys.readouterr().err
    assert backend.agent.instruction == "Original billing instruction."


def test_cxas_push_patch_resolves_env_app_and_app_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`cxas push --patch --env <name>` uses env's app & app_dir."""
    import yaml  # noqa: PLC0415

    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)
    (tmp_path / ".git").mkdir()
    (tmp_path / "my_bot").mkdir()
    workspace = _setup_cli_workspace(tmp_path / "my_bot")
    _edit_billing(workspace)

    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "demo-proj",
                    "location": "us-central1",
                },
                "app_id": "support-app",
                "app_dir": "my_bot",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    backend = _CliFakeBackend()
    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()
    # Neither --app-dir nor --to is passed on CLI; both come from env.
    args = parser.parse_args(["push", "--patch", "--env", "dev"])

    captured: dict[str, object] = {}

    def _fake_resolve(
        parsed_args: object, **_kwargs: object
    ) -> tuple[object, str]:
        captured["app_dir"] = getattr(parsed_args, "app_dir", None)
        captured["app_name"] = getattr(parsed_args, "app_name", None)
        captured["project_id"] = getattr(parsed_args, "project_id", None)
        captured["location"] = getattr(parsed_args, "location", None)
        return _CliClientAdapter(backend), APP_NAME

    with mock.patch(
        "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
        side_effect=_fake_resolve,
    ):
        args.func(args)

    assert captured["app_dir"] == str(workspace)
    assert captured["app_name"] == APP_NAME
    assert captured["project_id"] == "demo-proj"
    assert captured["location"] == "us-central1"
    assert (
        backend.agent.instruction == "Hot-patched billing prompt via cxas CLI!"
    )


def test_cxas_push_patch_fails_on_app_json_delta_with_env_overrides_and_warns_env_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--patch` fails cleanly if app.json changed under an env with app_overrides."""
    import json as json_mod  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    from cxas_scrapi.core.hot_patch import (  # noqa: PLC0415
        StateManifest,
        scan_workspace_hashes,
    )

    monkeypatch.delenv("CXAS_ENV", raising=False)
    (tmp_path / ".git").mkdir()
    (tmp_path / "my_bot").mkdir()
    workspace = _setup_cli_workspace(tmp_path / "my_bot")
    env_path = tmp_path / "dev.env.json"
    env_path.write_text("{}", encoding="utf-8")

    # Save a synced StateManifest, then mutate app.json so it has a delta.
    StateManifest(
        app_name=APP_NAME, files=scan_workspace_hashes(workspace)
    ).save(workspace)
    app_json = workspace / "app.json"
    app_data = json_mod.loads(app_json.read_text(encoding="utf-8"))
    app_data["description"] = "Changed locally"
    app_json.write_text(json_mod.dumps(app_data), encoding="utf-8")

    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "demo-proj",
                    "location": "us-central1",
                },
                "app_id": "support-app",
                "app_dir": "my_bot",
                "env_file": "dev.env.json",
                "overrides": {"app.json": {"displayName": "Dev Override"}},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()
    args = parser.parse_args(["push", "--patch", "--env", "dev"])

    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.run_hot_patch_cli"
        ) as mock_hot_patch,
        pytest.raises(SystemExit) as excinfo,
    ):
        args.func(args)

    assert excinfo.value.code == 1
    mock_hot_patch.assert_not_called()
    err = capsys.readouterr().err
    assert "env_file" in err
    assert "app.json" in err
    assert "overrides.app.json" in err


def test_cxas_push_patch_cold_display_name_env_blocks_app_config_delta_but_allows_prompt_patch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cold / display_name --patch fails closed on APP_CONFIG deltas under app_overrides, allows prompt edits."""
    import yaml  # noqa: PLC0415

    monkeypatch.delenv("CXAS_ENV", raising=False)
    (tmp_path / ".git").mkdir()
    nested = tmp_path / "cxas_app"
    nested.mkdir()
    workspace = _setup_cli_workspace(nested)
    (tmp_path / "gecx-config.json").write_text(
        json.dumps({"app_dir": "cxas_app"}), encoding="utf-8"
    )
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "demo-proj",
                    "location": "us-central1",
                },
                "display_name": "Support App",
                "overrides": {"app.json": {"displayName": "Dev Override"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    from cxas_scrapi.cli.main import get_parser  # noqa: PLC0415

    parser = get_parser()

    # 1. Cold run where ONLY agent instruction changed -> SUCCEEDS (no APP_CONFIG delta).
    backend_ok = _CliFakeBackend()
    (workspace / "agents" / "billing_agent" / "instruction.txt").write_text(
        "Prompt-only cold edit!", encoding="utf-8"
    )
    args_ok = parser.parse_args(["push", "--patch", "--env", "dev"])
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(_CliClientAdapter(backend_ok), APP_NAME),
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=_gate_apps({})),
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
    ):
        args_ok.func(args_ok)
    assert backend_ok.agent.instruction == "Prompt-only cold edit!"

    # 2. Cold run with an APP_CONFIG delta (guardrails mismatch) -> FAILS CLOSED (0 write RPCs).
    (workspace / ".cxas" / "state_manifest.json").unlink()
    (workspace / "app.json").write_text(
        json.dumps({"displayName": "Support App", "guardrails": ["new-gr"]}),
        encoding="utf-8",
    )
    backend_blocked = _CliFakeBackend()
    args_blocked = parser.parse_args(["push", "--patch", "--env", "dev"])
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(_CliClientAdapter(backend_blocked), APP_NAME),
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=_gate_apps({})),
        pytest.raises(SystemExit) as excinfo,
    ):
        args_blocked.func(args_blocked)
    assert excinfo.value.code == 1
    assert "overrides.app.json" in capsys.readouterr().err


def test_cxas_push_patch_records_last_push_and_honours_with_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Important #10: --patch honours --with-lock and updates cxas.last_push."""
    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    workspace = _setup_cli_workspace(tmp_path)
    _edit_billing(workspace)
    backend = _CliFakeBackend()

    state: dict[str, object] = {
        "locked": True,
        "metadata": {"cxas.lock_policy": json.dumps("managed")},
        "etag": "e1",
    }
    gate_apps = mock.MagicMock()

    def _get_app(_name: str) -> types.App:
        return types.App(
            name=APP_NAME,
            locked=bool(state["locked"]),
            metadata=dict(state["metadata"]),  # type: ignore[arg-type]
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

    gate_apps.get_app.side_effect = _get_app
    gate_apps.client.update_app.side_effect = _update_app

    args = _patch_args(workspace, "--with-lock")
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(_CliClientAdapter(backend), APP_NAME),
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=gate_apps),
        mock.patch("cxas_scrapi.cli.app.record_last_push") as mock_rec,
    ):
        args.func(args)

    assert (
        backend.agent.instruction == "Hot-patched billing prompt via cxas CLI!"
    )
    mock_rec.assert_called_once()
    # Native lock was restored in finally.
    assert state["locked"] is True


class _StatefulSharedEtagBackend(_CliFakeBackend):
    """Fake CES backend where BOTH hot-patch and collab UpdateApp rotate App.etag."""

    def __init__(self, *, locked: bool = False) -> None:
        super().__init__()
        self._app_seq = 1
        self.app.locked = locked
        if locked:
            self.app.metadata = {"cxas.lock_policy": json.dumps("managed")}
        self.app.etag = "etag-app-1"

    def update_app(self, *, request: types.UpdateAppRequest) -> types.App:
        from google.api_core import exceptions as gexc  # noqa: PLC0415

        if request.app.etag and request.app.etag != self.app.etag:
            raise gexc.FailedPrecondition(
                f"Etag mismatch: sent {request.app.etag!r}, "
                f"live {self.app.etag!r}"
            )
        paths = set(request.update_mask.paths)
        if "global_instruction" in paths:
            self.app.global_instruction = request.app.global_instruction
        if "description" in paths:
            self.app.description = request.app.description
        if "metadata" in paths:
            self.app.metadata = dict(request.app.metadata)
        if "locked" in paths:
            self.app.locked = bool(request.app.locked)
        self._app_seq += 1
        self.app.etag = f"etag-app-{self._app_seq}"
        return self.get_app(APP_NAME)


def test_cxas_push_patch_syncs_manifest_etag_across_consecutive_unlocked_and_locked_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consecutive `--patch` edits to global_instruction succeed without `--force-etag`."""
    from cxas_scrapi.core.hot_patch import StateManifest  # noqa: PLC0415

    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    fake_changelogs = mock.MagicMock()
    fake_changelogs.list_changelogs.return_value = []

    # 1. Unlocked app: Run 1 writes manifest + record_last_push rotates App.etag;
    #    Run 2 editing global_instruction.txt must succeed without --force-etag.
    (tmp_path / "unlocked").mkdir()
    ws_unlocked = _setup_cli_workspace(tmp_path / "unlocked")
    backend_u = _StatefulSharedEtagBackend(locked=False)
    adapter_u = _CliClientAdapter(backend_u)

    (ws_unlocked / "global_instruction.txt").write_text(
        "Global v2.", encoding="utf-8"
    )
    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(adapter_u, APP_NAME),
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=adapter_u),
        mock.patch(
            "cxas_scrapi.collab.drift._get_changelogs_client",
            return_value=fake_changelogs,
        ),
    ):
        args1 = _patch_args(ws_unlocked)
        args1.func(args1)

        manifest_after_1 = StateManifest.load(ws_unlocked, APP_NAME)
        assert manifest_after_1 is not None
        assert manifest_after_1.app_etag == backend_u.app.etag
        assert backend_u.app.global_instruction == "Global v2."

        (ws_unlocked / "global_instruction.txt").write_text(
            "Global v3.", encoding="utf-8"
        )
        args2 = _patch_args(ws_unlocked)
        args2.func(args2)

    assert backend_u.app.global_instruction == "Global v3."
    manifest_after_2 = StateManifest.load(ws_unlocked, APP_NAME)
    assert manifest_after_2 is not None
    assert manifest_after_2.app_etag == backend_u.app.etag

    # 2. Locked app with warm manifest: `--patch --with-lock` unlocks (rotating
    #    App.etag), patches global_instruction.txt, records last_push, re-locks,
    #    and keeps manifest app_etag synced for the next warm `--patch --with-lock`.
    (tmp_path / "locked").mkdir()
    ws_locked = _setup_cli_workspace(tmp_path / "locked")
    backend_l = _StatefulSharedEtagBackend(locked=True)
    adapter_l = _CliClientAdapter(backend_l)

    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(adapter_l, APP_NAME),
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=adapter_l),
        mock.patch(
            "cxas_scrapi.collab.drift._get_changelogs_client",
            return_value=fake_changelogs,
        ),
    ):
        # Warm up manifest on Run 1.
        (ws_locked / "global_instruction.txt").write_text(
            "Locked global v2.", encoding="utf-8"
        )
        l_args1 = _patch_args(ws_locked, "--with-lock")
        l_args1.func(l_args1)
        assert backend_l.app.locked is True
        assert backend_l.app.global_instruction == "Locked global v2."
        m1 = StateManifest.load(ws_locked, APP_NAME)
        assert m1 is not None
        assert m1.app_etag == backend_l.app.etag

        # Warm Run 2 edits global_instruction.txt again without --force-etag.
        (ws_locked / "global_instruction.txt").write_text(
            "Locked global v3.", encoding="utf-8"
        )
        l_args2 = _patch_args(ws_locked, "--with-lock")
        l_args2.func(l_args2)
        assert backend_l.app.locked is True
        assert backend_l.app.global_instruction == "Locked global v3."
        m2 = StateManifest.load(ws_locked, APP_NAME)
        assert m2 is not None
        assert m2.app_etag == backend_l.app.etag

        # 3. Genuine out-of-band Console edit before Run 3 STILL triggers EtagConflictError!
        backend_l.app.global_instruction = "Console edited!"
        backend_l.app.etag = "etag-console-99"
        (ws_locked / "global_instruction.txt").write_text(
            "Locked global v4.", encoding="utf-8"
        )
        l_args3 = _patch_args(ws_locked, "--with-lock")
        with pytest.raises(SystemExit) as excinfo:
            l_args3.func(l_args3)
        assert excinfo.value.code == 1
        assert backend_l.app.global_instruction == "Console edited!"
        assert backend_l.app.locked is True


def test_cxas_push_patch_noop_skips_lock_churn_and_preserves_console_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#634-X3: noop --patch does 0 lock/metadata writes so Console drift stays detectable."""
    from cxas_scrapi.core.hot_patch import StateManifest  # noqa: PLC0415

    monkeypatch.setenv("CXAS_USER", "alice@example.com")
    ws = _setup_cli_workspace(tmp_path)
    backend = _StatefulSharedEtagBackend(locked=True)
    adapter = _CliClientAdapter(backend)
    fake_changelogs = mock.MagicMock()
    fake_changelogs.list_changelogs.return_value = []

    with (
        mock.patch(
            "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target",
            return_value=(adapter, APP_NAME),
        ),
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=adapter),
        mock.patch(
            "cxas_scrapi.collab.drift._get_changelogs_client",
            return_value=fake_changelogs,
        ),
    ):
        # 1. Warm up state_manifest.json with a real edit.
        (ws / "global_instruction.txt").write_text(
            "Global v2.", encoding="utf-8"
        )
        args1 = _patch_args(ws, "--with-lock")
        args1.func(args1)
        m_before = StateManifest.load(ws, APP_NAME)
        assert m_before is not None
        etag_before = backend.app.etag
        seq_before = backend._app_seq

        # 2. Simulate an out-of-band Console edit (rotating live App.etag).
        backend.app.global_instruction = "Console hotfix!"
        backend.app.etag = "etag-console-drift"

        # 3. Run `--patch --with-lock` with ZERO local deltas (noop):
        #    must NOT unlock/relock, must NOT call record_last_push, and must NOT advance manifest app_etag!
        with mock.patch("cxas_scrapi.cli.app.record_last_push") as mock_rec:
            args_noop = _patch_args(ws, "--with-lock")
            args_noop.func(args_noop)
        mock_rec.assert_not_called()
        assert (
            backend._app_seq == seq_before
        )  # 0 UpdateApp RPCs (0 lock churn!)
        assert backend.app.locked is True
        assert backend.app.etag == "etag-console-drift"
        m_after_noop = StateManifest.load(ws, APP_NAME)
        assert m_after_noop is not None
        assert m_after_noop.app_etag == m_before.app_etag == etag_before

        # 4. Next local edit STILL triggers EtagConflictError because Console drift was preserved!
        (ws / "global_instruction.txt").write_text(
            "Global v3.", encoding="utf-8"
        )
        args_conflict = _patch_args(ws, "--with-lock")
        with pytest.raises(SystemExit) as excinfo:
            args_conflict.func(args_conflict)
        assert excinfo.value.code == 1
        assert backend.app.global_instruction == "Console hotfix!"
        assert backend.app.locked is True


def _run_hot_guard(mode: str, app_dir: Path, *extra: str) -> None:
    if mode == "watch":
        w_argv = ["watch", "--app-dir", str(app_dir), "--to", APP_NAME, *extra]
        hot_patch_cli.run_watch_cli(cli_main.get_parser().parse_args(w_argv))
        return
    p_args = _patch_args(app_dir, *extra)
    if mode == "app_push":
        cli_app.app_push(p_args)
    else:
        hot_patch_cli.run_hot_patch_cli(p_args)


@pytest.mark.parametrize("mode", ["patch", "watch"])
def test_hot_patch_and_watch_raw_core_guard_force_and_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    ws = _setup_cli_workspace(make_raw_core_dir(tmp_path))
    if mode == "patch":
        _edit_billing(ws)
    cmd = "cxas push --patch" if mode == "patch" else "cxas watch"
    res_t = "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target"
    with mock.patch(res_t) as m_r, pytest.raises(SystemExit) as exc:
        _run_hot_guard(mode, ws)
    err = capsys.readouterr().err
    assert exc.value.code == 1
    assert all(t in err for t in (cmd, "cxas build", "--force"))
    m_r.assert_not_called()
    sleep_t = "cxas_scrapi.cli.hot_patch_cli.time.sleep"
    want = "Hot-patched billing prompt via cxas CLI!"
    for use_mk in (False, True):
        if use_mk:
            (ws / BUILD_MARKER_FILE).write_text("compiled\n", "utf-8")
            (ws / ".cxas/state_manifest.json").unlink(missing_ok=True)
        bk, extra = _CliFakeBackend(), (() if use_mk else ("--force",))
        ret = (_CliClientAdapter(bk), APP_NAME)
        with (
            mock.patch(res_t, return_value=ret) as m_ok,
            mock.patch(sleep_t, side_effect=KeyboardInterrupt),
        ):
            _run_hot_guard(mode, ws, *extra)
        m_ok.assert_called_once()
        if mode == "patch":
            assert bk.agent.instruction == want


@pytest.mark.parametrize("mode", ["app_push", "patch", "watch"])
def test_hot_patch_and_watch_guard_uses_resolved_app_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    res_t = "cxas_scrapi.cli.hot_patch_cli.resolve_patch_target"
    proj_bad = tmp_path / "proj_bad"
    _setup_cli_workspace(make_raw_core_dir(proj_bad, with_token=False))
    with (
        mock.patch(res_t) as m_r,
        mock.patch("cxas_scrapi.cli.app.Apps") as m_apps,
        pytest.raises(SystemExit) as exc,
    ):
        _run_hot_guard(mode, proj_bad)
    err = capsys.readouterr().err
    assert (exc.value.code, "raw profile source" in err) == (1, True)
    m_r.assert_not_called()
    m_apps.assert_not_called()
    proj_ok = tmp_path / "proj_ok"
    make_raw_core_dir(proj_ok, with_token=True)
    built = proj_ok / "dist/brand/web"
    built.mkdir(parents=True)
    _setup_cli_workspace(built)
    (built / BUILD_MARKER_FILE).write_text("compiled\n", "utf-8")
    cfg = {"app_dir": "dist/brand/web", "app_name": APP_NAME}
    (proj_ok / "gecx-config.json").write_text(json.dumps(cfg), "utf-8")
    if mode != "watch":
        _edit_billing(built)
    bk, sleep_t = _CliFakeBackend(), "cxas_scrapi.cli.hot_patch_cli.time.sleep"
    extra_ctx = (
        mock.patch(sleep_t, side_effect=KeyboardInterrupt)
        if mode == "watch"
        else mock.patch("cxas_scrapi.cli.app.record_last_push")
    )
    ret = (_CliClientAdapter(bk), APP_NAME)
    with (
        mock.patch(res_t, return_value=ret) as m_ok,
        mock.patch("cxas_scrapi.cli.app.Apps", return_value=_gate_apps({})),
        extra_ctx,
    ):
        _run_hot_guard(mode, proj_ok)
    assert m_ok.call_count == (2 if mode == "app_push" else 1)
    if mode != "watch":
        assert (
            bk.agent.instruction == "Hot-patched billing prompt via cxas CLI!"
        )
