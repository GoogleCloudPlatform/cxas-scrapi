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

"""Unit tests for the `cxas push` 3-way drift gate."""

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from cxas_scrapi.build import BuildGateError, build_app, write_lockfile
from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.cli.app import (
    _app_push,
    _export_live_app_to_dir,
    _maybe_run_pre_push_gate,
)
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
_REPO_ROOT = Path(__file__).resolve().parents[3]
TARGET_APP_NAME = "projects/test-proj/locations/us/apps/cymbal-retail-digital"
_DRIFT_PUSH_FLAGS = (
    "--check-drift",
    "--live-dir",
    "--drift-version-id",
    "--lockfile",
    "--conflicts-dir",
    "--force-ours",
)


@pytest.fixture(autouse=True)
def _enable_experimental_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable profile drift flags by default; gating tests explicitly unset."""
    monkeypatch.setenv(ENV_EXPERIMENTAL_PROFILES, "1")


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _write_build_source(root: Path) -> tuple[Path, Path]:
    """Minimal core/ + manifests/ for the drift-gate fixtures."""
    core = root / "core"
    _write_json(
        core / "app.json",
        {
            "name": "cymbal-retail-digital",
            "displayName": "@@profile.display_name@@ Conversational Banking",
            "rootAgent": "root_agent",
            "toolExecutionMode": "SEQUENTIAL",
        },
    )
    (core / "global_instruction.txt").write_text(
        "You assist @@profile.display_name@@ customers.\n", encoding="utf-8"
    )
    agents = {
        "root_agent": (
            "Route card questions to {@AGENT: credit_cards_agent} and "
            "escalations to {@AGENT: human_interaction_agent}.\n"
        ),
        "credit_cards_agent": "Handle @@profile.display_name@@ card requests.\n",
        "human_interaction_agent": "Escalate to a live advisor.\n",
    }
    for name, instr in agents.items():
        data: dict[str, Any] = {
            "displayName": name,
            "description": f"{name} for @@profile.display_name@@",
            "instruction": f"agents/{name}/instruction.txt",
            "tools": ["end_session"] if name == "root_agent" else [],
        }
        if name == "root_agent":
            data["childAgents"] = [
                "credit_cards_agent",
                "human_interaction_agent",
            ]
        _write_json(core / "agents" / name / f"{name}.json", data)
        (core / "agents" / name / "instruction.txt").write_text(
            instr, encoding="utf-8"
        )
    man = root / "manifests"
    (man / "profiles" / "cymbal_retail").mkdir(parents=True)
    (man / "profiles" / "cymbal_retail" / "identity.yaml").write_text(
        "profile_id: cymbal_retail\ndisplay_name: Cymbal Retail Bank\n",
        encoding="utf-8",
    )
    (man / "profiles" / "cymbal_retail" / "channel_policy.yaml").write_text(
        "profile_id: cymbal_retail\nchannels:\n  WEB: {}\n", encoding="utf-8"
    )
    (man / "envs").mkdir(parents=True)
    (man / "envs" / "dev.yaml").write_text(
        "environment: dev\n", encoding="utf-8"
    )
    return core, man


def _build_bundle(dist_dir: Path, *, write_locks: bool = False) -> Path:
    core, man = _write_build_source(dist_dir.parent / "build_src")
    bundle = dist_dir / "cymbal_retail-digital"
    build_app(
        core, man, "cymbal_retail", "WEB", "dev", bundle, write_lock=write_locks
    )
    return bundle


def _materialize_live_snapshot(
    built_bundle_dir: Path,
    target_live_dir: Path,
    overlay_dir: Path | None = None,
) -> Path:
    if target_live_dir.exists():
        shutil.rmtree(target_live_dir)
    shutil.copytree(built_bundle_dir, target_live_dir)

    volatile_root = FIXTURES_DIR / "live_volatile_overlay"
    app_volatile = _read_json(volatile_root / "app.json")
    res_template = _read_json(volatile_root / "resource_metadata_template.json")
    project_prefix = res_template["projectPrefix"]
    uuid_ns = res_template["uuidNamespace"]

    for idx, json_path in enumerate(
        sorted(target_live_dir.rglob("*.json")), start=1
    ):
        rel = json_path.relative_to(target_live_dir)
        data = _read_json(json_path)
        if rel == Path("app.json"):
            data.update(app_volatile)
        elif len(rel.parts) >= 2 and rel.parts[0] in {
            "agents",
            "tools",
            "guardrails",
        }:
            data.update(
                {
                    "name": f"{project_prefix}/{rel.parts[0]}/{rel.parts[1]}",
                    "uuid": f"{uuid_ns}{idx:04d}",
                    "etag": res_template["etag"],
                    "createTime": res_template["createTime"],
                    "updateTime": res_template["updateTime"],
                }
            )
        _write_json(json_path, data)

    if overlay_dir is not None and overlay_dir != volatile_root:
        for src in sorted(overlay_dir.rglob("*")):
            if not src.is_file():
                continue
            rel = src.relative_to(overlay_dir)
            if rel.name == "resource_metadata_template.json":
                continue
            dst = target_live_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.suffix == ".json" and dst.exists():
                merged = _read_json(dst)
                merged.update(_read_json(src))
                _write_json(dst, merged)
            else:
                shutil.copy2(src, dst)

    return target_live_dir


def _configure_mock_apps_client(mock_apps_client: Any) -> None:
    mock_app = mock.MagicMock()
    mock_app.name = TARGET_APP_NAME
    mock_app.display_name = (
        "Cymbal Retail Bank Conversational Banking (Digital Multimodal)"
    )
    mock_apps_client.get_app_by_display_name.return_value = mock_app

    mock_import_resp = mock.MagicMock()
    mock_import_resp.name = TARGET_APP_NAME
    mock_import_resp.warnings = []
    mock_import_lro = mock.MagicMock()
    mock_import_lro.result.return_value = mock_import_resp
    mock_apps_client.import_app.return_value = mock_import_lro


@pytest.fixture
def mock_apps_client() -> Any:
    with mock.patch("cxas_scrapi.cli.app.Apps", autospec=True) as mock_apps_cls:
        inst = mock_apps_cls.return_value
        _configure_mock_apps_client(inst)
        yield inst


def _invoke_cxas_push(argv: list[str]) -> None:
    with mock.patch.object(sys, "argv", ["cxas", "push", *argv]):
        cli_main.main()


def test_push_aborts_before_import_app_on_live_drift(
    tmp_path: Path, mock_apps_client: Any
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"
    live_drift = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_drift",
        FIXTURES_DIR / "live_cymbal_retail_digital_drift",
    )

    with pytest.raises(SystemExit) as exc_info:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--live-dir",
                str(live_drift),
                "--lockfile",
                str(lock_path),
            ]
        )
    assert exc_info.value.code == 1
    mock_apps_client.import_app.assert_not_called()


def test_push_aborts_before_import_app_on_live_conflict(
    tmp_path: Path, mock_apps_client: Any
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = write_lockfile(bundle_dir)

    live_conflict = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_conflict",
        FIXTURES_DIR / "live_cymbal_retail_digital_conflict",
    )

    ours_instr = (
        bundle_dir / "agents" / "credit_cards_agent" / "instruction.txt"
    )
    ours_instr.write_text(
        ours_instr.read_text(encoding="utf-8")
        + "\n- Always verify billing cutoff before waiving late fees.\n",
        encoding="utf-8",
    )
    conflicts_dir = tmp_path / "conflicts"

    with pytest.raises(SystemExit) as exc_info:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--live-dir",
                str(live_conflict),
                "--lockfile",
                str(lock_path),
                "--conflicts-dir",
                str(conflicts_dir),
            ]
        )
    assert exc_info.value.code == 1
    assert (conflicts_dir / "agents" / "credit_cards_agent.diff").is_file()
    mock_apps_client.import_app.assert_not_called()


def test_push_aborts_before_import_app_on_live_orphan(
    tmp_path: Path, mock_apps_client: Any
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"
    live_orphan = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_orphan",
        FIXTURES_DIR / "live_cymbal_retail_digital_orphan",
    )

    with pytest.raises(SystemExit) as exc_info:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--live-dir",
                str(live_orphan),
                "--lockfile",
                str(lock_path),
            ]
        )
    assert exc_info.value.code == 1
    mock_apps_client.import_app.assert_not_called()


def test_push_succeeds_and_calls_import_app_when_clean(
    tmp_path: Path, mock_apps_client: Any
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"
    live_clean = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_clean",
        FIXTURES_DIR / "live_volatile_overlay",
    )

    _invoke_cxas_push(
        [
            "--app-dir",
            str(bundle_dir),
            "--to",
            "cymbal_retail-digital",
            "--project-id",
            "test-proj",
            "--location",
            "us",
            "--check-drift",
            "--live-dir",
            str(live_clean),
            "--lockfile",
            str(lock_path),
        ]
    )

    mock_apps_client.import_app.assert_called_once()
    call_kwargs = mock_apps_client.import_app.call_args.kwargs
    assert call_kwargs["app_name"] == TARGET_APP_NAME
    assert isinstance(call_kwargs["app_content"], bytes)
    assert len(call_kwargs["app_content"]) > 0


def test_push_succeeds_when_force_ours_resolves_dirty_resource(
    tmp_path: Path, mock_apps_client: Any
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"
    live_drift = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_drift",
        FIXTURES_DIR / "live_cymbal_retail_digital_drift",
    )

    _invoke_cxas_push(
        [
            "--app-dir",
            str(bundle_dir),
            "--to",
            "cymbal_retail-digital",
            "--project-id",
            "test-proj",
            "--location",
            "us",
            "--check-drift",
            "--live-dir",
            str(live_drift),
            "--lockfile",
            str(lock_path),
            "--force-ours",
            "agents/human_interaction_agent",
        ]
    )

    mock_apps_client.import_app.assert_called_once()


def test_push_check_drift_without_live_dir_exports_live_zip_and_aborts_on_drift(
    tmp_path: Path, mock_apps_client: Any
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"

    live_drift = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_drift_export" / "cymbal_retail-digital",
        FIXTURES_DIR / "live_cymbal_retail_digital_drift",
    )
    exported_zip = package_app_archive(
        live_drift, tmp_path / "remote_drift_export.zip"
    )
    exported_bytes = exported_zip.read_bytes()

    def _fake_export_app(
        app_name: str,
        gcs_uri: str | None = None,
        local_path: str | None = None,
        export_format: str = "JSON",
        app_version: str | None = None,
    ) -> Any:
        del app_name, gcs_uri, export_format, app_version
        if local_path:
            Path(local_path).write_bytes(exported_bytes)
        resp = mock.MagicMock()
        resp.app_content = exported_bytes
        return resp

    mock_apps_client.export_app.side_effect = _fake_export_app

    with pytest.raises(SystemExit) as exc_info:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--lockfile",
                str(lock_path),
            ]
        )
    assert exc_info.value.code == 1
    mock_apps_client.export_app.assert_called_once()
    mock_apps_client.import_app.assert_not_called()


def test_push_check_drift_without_live_dir_exports_live_zip_and_imports_when_clean(
    tmp_path: Path, mock_apps_client: Any
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"

    live_clean = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_clean_export" / "cymbal_retail-digital",
        FIXTURES_DIR / "live_volatile_overlay",
    )
    exported_zip = package_app_archive(
        live_clean, tmp_path / "remote_clean_export.zip"
    )
    exported_bytes = exported_zip.read_bytes()

    mock_export_resp = mock.MagicMock()
    mock_export_resp.app_content = exported_bytes
    mock_apps_client.export_app.return_value = mock_export_resp

    _invoke_cxas_push(
        [
            "--app-dir",
            str(bundle_dir),
            "--to",
            "cymbal_retail-digital",
            "--project-id",
            "test-proj",
            "--location",
            "us",
            "--check-drift",
            "--lockfile",
            str(lock_path),
        ]
    )

    mock_apps_client.export_app.assert_called_once()
    mock_apps_client.import_app.assert_called_once()


def test_push_check_drift_handles_corrupt_zip_zip_slip_and_export_rpc_error(
    tmp_path: Path,
    mock_apps_client: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"

    # (a) export_app returns corrupt non-ZIP bytes
    corrupt_resp = mock.MagicMock()
    corrupt_resp.app_content = b"not-a-zip"
    mock_apps_client.export_app.return_value = corrupt_resp

    capsys.readouterr()
    with pytest.raises(SystemExit) as exc_corrupt:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--lockfile",
                str(lock_path),
            ]
        )
    assert exc_corrupt.value.code == 1
    corrupt_err = capsys.readouterr().err
    assert "Pre-push gate failed:" in corrupt_err
    assert "Traceback" not in corrupt_err
    mock_apps_client.import_app.assert_not_called()

    # (b) export_app returns Zip-Slip archive (backslash and POSIX)
    for bad_member in ("../escape.txt", "..\\escape.txt"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(bad_member, "pwn")
        slip_resp = mock.MagicMock()
        slip_resp.app_content = buf.getvalue()
        mock_apps_client.export_app.return_value = slip_resp

        capsys.readouterr()
        with pytest.raises(SystemExit) as exc_slip:
            _invoke_cxas_push(
                [
                    "--app-dir",
                    str(bundle_dir),
                    "--to",
                    "cymbal_retail-digital",
                    "--project-id",
                    "test-proj",
                    "--location",
                    "us",
                    "--check-drift",
                    "--lockfile",
                    str(lock_path),
                ]
            )
        assert exc_slip.value.code == 1
        assert "Unsafe archive path" in capsys.readouterr().err
        mock_apps_client.import_app.assert_not_called()

    # (c) export_app raises RuntimeError("RPC unavailable")
    mock_apps_client.export_app.side_effect = RuntimeError("RPC unavailable")

    capsys.readouterr()
    with pytest.raises(SystemExit) as exc_rpc:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--lockfile",
                str(lock_path),
            ]
        )
    assert exc_rpc.value.code == 1
    rpc_err = capsys.readouterr().err
    assert "Pre-push gate failed:" in rpc_err
    assert "RPC unavailable" in rpc_err
    assert "Traceback" not in rpc_err
    mock_apps_client.import_app.assert_not_called()


def test_push_check_drift_without_target_or_live_dir_fails_fast(
    tmp_path: Path,
    mock_apps_client: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"

    capsys.readouterr()
    with pytest.raises(SystemExit) as exc_info:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
            ]
        )
    assert exc_info.value.code == 1
    assert "requires an existing target app" in capsys.readouterr().err
    mock_apps_client.import_app.assert_not_called()


def test_push_check_drift_auto_discovers_sibling_lockfile_when_omitted(
    tmp_path: Path,
    mock_apps_client: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    sibling_lock = dist_dir / "cymbal_retail-digital.lock.json"
    assert sibling_lock.is_file()

    live_deleted = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_deleted_guide",
        FIXTURES_DIR / "live_volatile_overlay",
    )
    shutil.rmtree(live_deleted / "agents" / "human_interaction_agent")

    capsys.readouterr()
    with pytest.raises(SystemExit) as exc_info:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--live-dir",
                str(live_deleted),
            ]
        )
    assert exc_info.value.code == 1
    err_out = capsys.readouterr().err
    assert "agents/human_interaction_agent=DRIFT" in err_out
    mock_apps_client.import_app.assert_not_called()


def test_export_live_app_to_dir_rejects_zip_slip_and_symlinks(
    tmp_path: Path,
) -> None:
    for label, entry_name, is_sym in (
        ("dotdot", "../evil.txt", False),
        ("backslash", "agent\\..\\..\\evil.txt", False),
        ("symlink", "agent/link.py", True),
    ):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo(entry_name)
            if is_sym:
                info.external_attr = 0o120777 << 16
            zf.writestr(info, "pwn")
        raw = buf.getvalue()
        fake = mock.MagicMock()

        def _fake_export(
            app_name: str,
            local_path: str | None = None,
            export_format: str = "JSON",
            data: bytes = raw,
        ) -> mock.MagicMock:
            del app_name, export_format
            if local_path:
                Path(local_path).write_bytes(data)
            return mock.MagicMock(app_content=data)

        fake.export_app = _fake_export
        with pytest.raises(BuildGateError):
            _export_live_app_to_dir(
                fake,
                "projects/p/locations/l/apps/a",
                tmp_path / f"ex_{label}",
            )


@pytest.mark.parametrize(
    ("raw_version_id", "expected_lookup_id"),
    [
        (
            "3947e789-0000-4000-8000-000000000001",
            "3947e789-0000-4000-8000-000000000001",
        ),
        (
            "projects/555355609568/locations/us/apps/"
            "cymbal-retail-digital/versions/"
            "3947e789-0000-4000-8000-000000000001",
            "3947e789-0000-4000-8000-000000000001",
        ),
    ],
)
def test_push_check_drift_version_id_resolves_and_passes_app_version(
    tmp_path: Path,
    mock_apps_client: Any,
    raw_version_id: str,
    expected_lookup_id: str,
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"

    live_clean = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_clean_export" / "cymbal_retail-digital",
        FIXTURES_DIR / "live_volatile_overlay",
    )
    exported_bytes = package_app_archive(
        live_clean, tmp_path / "remote_clean_export.zip"
    ).read_bytes()
    mock_apps_client.export_app.return_value = mock.MagicMock(
        app_content=exported_bytes
    )

    resolved_ver = f"{TARGET_APP_NAME}/versions/{expected_lookup_id}"
    with mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls:
        mock_versions_cls.return_value.resolve_version_name.return_value = (
            resolved_ver
        )
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--drift-version-id",
                raw_version_id,
                "--lockfile",
                str(lock_path),
            ]
        )

    mock_versions_cls.assert_called_once_with(app_name=TARGET_APP_NAME)
    mock_versions_cls.return_value.resolve_version_name.assert_called_once_with(
        expected_lookup_id
    )
    export_kwargs = mock_apps_client.export_app.call_args.kwargs
    assert export_kwargs["app_version"] == resolved_ver
    mock_apps_client.import_app.assert_called_once()


def test_push_drift_version_id_validation_and_resolution_failure(
    tmp_path: Path,
    mock_apps_client: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"

    invalid_cases = [
        (
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--drift-version-id",
                "v1",
            ],
            "--drift-version-id requires --check-drift",
        ),
        (
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--live-dir",
                str(bundle_dir),
                "--drift-version-id",
                "v1",
            ],
            "--drift-version-id cannot be combined with --live-dir",
        ),
        (
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--drift-version-id",
                "   ",
            ],
            "--drift-version-id must not be empty",
        ),
    ]
    for argv, expected_err in invalid_cases:
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            _invoke_cxas_push(argv)
        assert exc.value.code == 1
        assert expected_err in capsys.readouterr().err
        mock_apps_client.import_app.assert_not_called()

    # Version lookup failure aborts cleanly before import_app
    with mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls:
        mock_versions_cls.return_value.resolve_version_name.side_effect = (
            ValueError("Version 'missing' not found")
        )
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc_res:
            _invoke_cxas_push(
                [
                    "--app-dir",
                    str(bundle_dir),
                    "--to",
                    "cymbal_retail-digital",
                    "--project-id",
                    "test-proj",
                    "--location",
                    "us",
                    "--check-drift",
                    "--drift-version-id",
                    "missing",
                ]
            )
        assert exc_res.value.code == 1
        err_text = capsys.readouterr().err
        assert "Failed to resolve version" in err_text
        assert "Traceback" not in err_text
        mock_apps_client.import_app.assert_not_called()


def test_push_drift_flags_and_gate_require_experimental_profiles_flag(
    tmp_path: Path,
    mock_apps_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When CXAS_EXPERIMENTAL_PROFILES is unset, push --help hides all 6 flags and gate short-circuits."""
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"

    def _run_push_help(profiles_val: str | None) -> str:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(_REPO_ROOT / "src")
        if profiles_val is None:
            env.pop(ENV_EXPERIMENTAL_PROFILES, None)
        else:
            env[ENV_EXPERIMENTAL_PROFILES] = profiles_val
        proc = subprocess.run(
            [sys.executable, "-m", "cxas_scrapi.cli.main", "push", "--help"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    help_off = _run_push_help(None)
    for flag in _DRIFT_PUSH_FLAGS:
        assert flag not in help_off

    help_on = _run_push_help("1")
    for flag in _DRIFT_PUSH_FLAGS:
        assert flag in help_on
    assert "--lint" not in help_on
    assert "--locked" not in help_on

    # With flag OFF, argparse rejects --check-drift and _maybe_run_pre_push_gate is a no-op
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    with pytest.raises(SystemExit) as exc_cli:
        _invoke_cxas_push(["--app-dir", str(bundle_dir), "--check-drift"])
    assert exc_cli.value.code == 2

    with mock.patch("cxas_scrapi.cli.app.enforce_pre_push_gate") as mock_gate:
        _maybe_run_pre_push_gate(
            app_dir=str(bundle_dir),
            apps_client=mock_apps_client,
            target_app_name=TARGET_APP_NAME,
            args=argparse.Namespace(
                check_drift=True,
                live_dir=str(bundle_dir),
                lockfile=None,
                conflicts_dir=None,
                force_ours=[],
                drift_version_id=None,
            ),
        )
        mock_gate.assert_not_called()
        mock_apps_client.export_app.assert_not_called()


def test_direct_app_push_conflict_blocks_and_force_ours_allows_import(
    tmp_path: Path,
) -> None:
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_file = dist_dir / "cymbal_retail-digital.lock.json"

    live_conflict = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_direct_conflict",
        FIXTURES_DIR / "live_cymbal_retail_digital_conflict",
    )
    ours_instr = (
        bundle_dir / "agents" / "credit_cards_agent" / "instruction.txt"
    )
    ours_instr.write_text(
        ours_instr.read_text(encoding="utf-8") + "\n- Local edit.\n",
        encoding="utf-8",
    )

    live_zip = package_app_archive(
        live_conflict, tmp_path / "direct_live.zip"
    ).read_bytes()
    apps_client = mock.MagicMock()
    apps_client.get_app.return_value = mock.MagicMock(locked=False)

    def _export_live(
        app_name: str,
        local_path: str | None = None,
        export_format: str = "JSON",
    ) -> mock.MagicMock:
        del app_name, export_format
        if local_path:
            Path(local_path).write_bytes(live_zip)
        return mock.MagicMock(app_content=live_zip)

    apps_client.export_app = _export_live
    apps_client.import_app.return_value = mock.MagicMock(
        name=TARGET_APP_NAME, warnings=[]
    )

    conflicts_out = tmp_path / "direct_conflicts"
    args_block = argparse.Namespace(
        check_drift=True,
        live_dir=None,
        drift_version_id=None,
        lockfile=str(lock_file),
        conflicts_dir=str(conflicts_out),
        force_ours=[],
        overwrite=False,
        create_version=False,
    )
    with pytest.raises(SystemExit) as exc:
        _app_push(
            app_dir=str(bundle_dir),
            apps_client=apps_client,
            target_app_name=TARGET_APP_NAME,
            args=args_block,
        )
    assert exc.value.code == 1
    apps_client.import_app.assert_not_called()
    assert (conflicts_out / "agents" / "credit_cards_agent.diff").is_file()

    args_force = argparse.Namespace(
        check_drift=True,
        live_dir=None,
        drift_version_id=None,
        lockfile=str(lock_file),
        conflicts_dir=str(conflicts_out),
        force_ours=["agents/credit_cards_agent"],
        overwrite=False,
        create_version=False,
    )
    _app_push(
        app_dir=str(bundle_dir),
        apps_client=apps_client,
        target_app_name=TARGET_APP_NAME,
        args=args_force,
    )
    apps_client.import_app.assert_called_once()


def test_push_check_drift_rejects_blank_live_dir_instead_of_resolving_cwd(
    tmp_path: Path,
    mock_apps_client: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blank --live-dir '' must fail fast rather than comparing cwd against itself."""
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"
    monkeypatch.chdir(bundle_dir)

    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        _invoke_cxas_push(
            [
                "--app-dir",
                ".",
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--live-dir",
                "",
                "--lockfile",
                str(lock_path),
            ]
        )
    assert exc.value.code == 1
    assert "--live-dir must not be empty" in capsys.readouterr().err
    mock_apps_client.import_app.assert_not_called()


def test_push_drift_version_id_rejects_empty_resolution_and_cross_app_resource_paths(
    tmp_path: Path,
    mock_apps_client: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Version targeting must fail if resolution returns empty/None or targets another app."""
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"

    # (a) resolve_version_name returning None or "" must never fall back to live HEAD.
    for empty_resolution in (None, "", "   "):
        with mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls:
            mock_versions_cls.return_value.resolve_version_name.return_value = (
                empty_resolution
            )
            capsys.readouterr()
            with pytest.raises(SystemExit) as exc:
                _invoke_cxas_push(
                    [
                        "--app-dir",
                        str(bundle_dir),
                        "--to",
                        "cymbal_retail-digital",
                        "--project-id",
                        "test-proj",
                        "--location",
                        "us",
                        "--check-drift",
                        "--drift-version-id",
                        "3947e789-0000-4000-8000-000000000001",
                    ]
                )
            assert exc.value.code == 1
            mock_apps_client.export_app.assert_not_called()
            mock_apps_client.import_app.assert_not_called()

    # (b) Full version resource name for a different app/location must be rejected.
    cross_app_version = (
        "projects/555355609568/locations/eu/apps/other-app/versions/"
        "3947e789-0000-4000-8000-000000000001"
    )
    with mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls:
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc_cross:
            _invoke_cxas_push(
                [
                    "--app-dir",
                    str(bundle_dir),
                    "--to",
                    "cymbal_retail-digital",
                    "--project-id",
                    "test-proj",
                    "--location",
                    "us",
                    "--check-drift",
                    "--drift-version-id",
                    cross_app_version,
                ]
            )
        assert exc_cross.value.code == 1
        mock_versions_cls.assert_not_called()
        mock_apps_client.export_app.assert_not_called()
        mock_apps_client.import_app.assert_not_called()


def test_push_app_name_display_name_and_version_creds_forwarded_during_drift_gate(
    tmp_path: Path,
    mock_apps_client: Any,
) -> None:
    """--app-name display names resolve to full resource names and forward creds to Versions."""
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"

    live_clean = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_clean" / "cymbal_retail-digital",
        FIXTURES_DIR / "live_volatile_overlay",
    )
    exported_bytes = package_app_archive(
        live_clean, tmp_path / "live_clean.zip"
    ).read_bytes()
    mock_apps_client.creds = object()
    mock_apps_client.get_app.return_value = mock.MagicMock(locked=False)
    mock_apps_client.export_app.return_value = mock.MagicMock(
        app_content=exported_bytes
    )

    resolved_ver = (
        f"{TARGET_APP_NAME}/versions/3947e789-0000-4000-8000-000000000001"
    )
    with mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls:
        mock_versions_cls.return_value.resolve_version_name.return_value = (
            resolved_ver
        )
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--app-name",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--drift-version-id",
                "3947e789-0000-4000-8000-000000000001",
                "--lockfile",
                str(lock_path),
            ]
        )

    mock_versions_cls.assert_called_once_with(
        app_name=TARGET_APP_NAME, creds=mock_apps_client.creds
    )
    mock_apps_client.import_app.assert_called_once()


def test_push_check_drift_never_unlocks_locked_remote_app_on_gate_failure(
    tmp_path: Path,
    mock_apps_client: Any,
) -> None:
    """A locked remote CES app must receive 0 update_app calls whenever drift check fails."""
    dist_dir = tmp_path / "dist"
    _build_bundle(dist_dir, write_locks=True)
    bundle_dir = dist_dir / "cymbal_retail-digital"
    lock_path = dist_dir / "cymbal_retail-digital.lock.json"

    live_drift = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_drift" / "cymbal_retail-digital",
        FIXTURES_DIR / "live_cymbal_retail_digital_drift",
    )
    drifted_bytes = package_app_archive(
        live_drift, tmp_path / "drifted.zip"
    ).read_bytes()

    mock_apps_client.get_app.return_value = mock.MagicMock(locked=True)

    # (a) Unresolved live DRIFT
    mock_apps_client.export_app.return_value = mock.MagicMock(
        app_content=drifted_bytes
    )
    with pytest.raises(SystemExit) as exc_drift:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--lockfile",
                str(lock_path),
            ]
        )
    assert exc_drift.value.code == 1
    mock_apps_client.update_app.assert_not_called()
    mock_apps_client.import_app.assert_not_called()

    # (b) Export RPC failure
    mock_apps_client.export_app.side_effect = RuntimeError("503 Unavailable")
    with pytest.raises(SystemExit) as exc_rpc:
        _invoke_cxas_push(
            [
                "--app-dir",
                str(bundle_dir),
                "--to",
                "cymbal_retail-digital",
                "--project-id",
                "test-proj",
                "--location",
                "us",
                "--check-drift",
                "--lockfile",
                str(lock_path),
            ]
        )
    assert exc_rpc.value.code == 1
    mock_apps_client.update_app.assert_not_called()
    mock_apps_client.import_app.assert_not_called()

    # (c) Version resolution failure
    mock_apps_client.export_app.side_effect = None
    with mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls:
        mock_versions_cls.return_value.resolve_version_name.side_effect = (
            ValueError("Version 'missing' not found")
        )
        with pytest.raises(SystemExit) as exc_ver:
            _invoke_cxas_push(
                [
                    "--app-dir",
                    str(bundle_dir),
                    "--to",
                    "cymbal_retail-digital",
                    "--project-id",
                    "test-proj",
                    "--location",
                    "us",
                    "--check-drift",
                    "--drift-version-id",
                    "missing",
                    "--lockfile",
                    str(lock_path),
                ]
            )
    assert exc_ver.value.code == 1
    mock_apps_client.update_app.assert_not_called()
    mock_apps_client.import_app.assert_not_called()

    # (d) Clean remote export DOES unlock, import, and re-lock the governed app.
    live_clean = _materialize_live_snapshot(
        bundle_dir,
        tmp_path / "live_clean" / "cymbal_retail-digital",
        FIXTURES_DIR / "live_volatile_overlay",
    )
    clean_bytes = package_app_archive(
        live_clean, tmp_path / "clean.zip"
    ).read_bytes()
    mock_apps_client.export_app.return_value = mock.MagicMock(
        app_content=clean_bytes
    )
    _invoke_cxas_push(
        [
            "--app-dir",
            str(bundle_dir),
            "--to",
            "cymbal_retail-digital",
            "--project-id",
            "test-proj",
            "--location",
            "us",
            "--check-drift",
            "--lockfile",
            str(lock_path),
        ]
    )
    assert mock_apps_client.update_app.call_args_list == [
        mock.call(TARGET_APP_NAME, locked=False),
        mock.call(TARGET_APP_NAME, locked=True),
    ]
    mock_apps_client.import_app.assert_called_once()
