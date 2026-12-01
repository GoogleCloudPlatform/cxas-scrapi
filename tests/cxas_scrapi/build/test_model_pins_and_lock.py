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

"""Tests for 3-slot model pins and the governed app lock lifecycle."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import zipfile
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from cxas_scrapi.build.builder import BuildError
from cxas_scrapi.build.manifests import (
    EnvManifest,
    ManifestError,
    ModelPins,
    load_manifests,
)
from cxas_scrapi.cli import app as cli_app
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    BuildManifest,
    MemberSpec,
)
from tests.cxas_scrapi.build_fixtures import (
    API_TEMPLATE,
    make_build_workspace,
    read_json,
    write_minimal_profile,
)
from tests.cxas_scrapi.cli.conftest import RecordingAppsClient

if TYPE_CHECKING:
    from pathlib import Path

_PROFILES_FLAG = "CXAS_EXPERIMENTAL_PROFILES"
_APP_NAME = "projects/test-proj/locations/us/apps/app-123"
_AGENT_MODEL = "gemini-3.5-flash"
_GUARDRAIL_MODEL = "gemini-3.5-flash-lite"
_DATA_STORE_MODEL = "gemini-3.5-pro"


# --------------------------------------------------------------------------
# ModelPins / EnvManifest validation
# --------------------------------------------------------------------------


def test_model_pins_strip_whitespace_and_reject_bad_values() -> None:
    pins = ModelPins.model_validate(
        {
            "agent": f"  {_AGENT_MODEL}  ",
            "guardrail": f"\t{_GUARDRAIL_MODEL}\n",
            "data_store": f" {_DATA_STORE_MODEL} ",
        }
    )
    assert (pins.agent, pins.guardrail, pins.data_store) == (
        _AGENT_MODEL,
        _GUARDRAIL_MODEL,
        _DATA_STORE_MODEL,
    )
    for bad in (
        {"agent": ""},
        {"guardrail": "   "},
        {"data_store": "\t\n"},
        {"agent": 123},
        {"agent": True},
        {"unknown_slot": _AGENT_MODEL},
    ):
        with pytest.raises(ValidationError):
            ModelPins.model_validate(bad)


@pytest.mark.parametrize(
    "app_yaml",
    [
        "  modelSettings:\n    model: gemini-3.5-pro\n",
        "  model_settings:\n    model: gemini-3.5-pro\n",
        "  modelSettings: null\n",
        "  model_settings: null\n",
        '  modelSettings: "garbage"\n',
        "  modelSettings: [1, 2]\n",
    ],
)
def test_env_manifest_rejects_app_model_conflict_when_agent_pin_set(
    tmp_path: Path, app_yaml: str
) -> None:
    write_minimal_profile(tmp_path)
    (tmp_path / "envs").mkdir()
    (tmp_path / "envs" / "prod.yaml").write_text(
        f"environment: prod\nmodels:\n  agent: {_AGENT_MODEL}\napp:\n{app_yaml}",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match=r"(?s)prod\.yaml:.*model"):
        load_manifests(tmp_path)


def test_env_manifest_allows_non_model_settings_and_unpinned_agent_model() -> (
    None
):
    with_temp = EnvManifest.model_validate(
        {
            "environment": "prod",
            "models": {"agent": _AGENT_MODEL},
            "app": {"modelSettings": {"temperature": 0.2}},
        }
    )
    assert with_temp.app == {"modelSettings": {"temperature": 0.2}}
    assert with_temp.models is not None
    assert with_temp.models.agent == _AGENT_MODEL

    guardrail_only = EnvManifest.model_validate(
        {
            "environment": "prod",
            "models": {"guardrail": _GUARDRAIL_MODEL},
            "app": {"modelSettings": {"model": _AGENT_MODEL}},
        }
    )
    assert guardrail_only.app == {"modelSettings": {"model": _AGENT_MODEL}}


@pytest.mark.parametrize(
    "raw_locked", ["yes", "no", '"true"', '"false"', "1", "0"]
)
def test_env_manifest_locked_rejects_non_boolean_yaml_values(
    tmp_path: Path, raw_locked: str
) -> None:
    write_minimal_profile(tmp_path)
    (tmp_path / "envs").mkdir()
    (tmp_path / "envs" / "prod.yaml").write_text(
        f"environment: prod\nlocked: {raw_locked}\n", encoding="utf-8"
    )
    with pytest.raises(ManifestError, match=r"(?s)prod\.yaml:.*locked"):
        load_manifests(tmp_path)


@pytest.mark.parametrize("locked_val", ["true", "false", "null"])
def test_env_manifest_app_block_rejects_locked(
    tmp_path: Path, locked_val: str
) -> None:
    write_minimal_profile(tmp_path)
    (tmp_path / "envs").mkdir()
    (tmp_path / "envs" / "prod.yaml").write_text(
        f"environment: prod\napp:\n  locked: {locked_val}\n", encoding="utf-8"
    )
    with pytest.raises(
        ManifestError, match=r"(?s)prod\.yaml:.*Forbidden key 'app\.locked'"
    ):
        load_manifests(tmp_path)


# --------------------------------------------------------------------------
# Build: pins rewrite staged configs, manifest records pins + lock policy
# --------------------------------------------------------------------------


def _write_pinned_env(ws: Any, *, locked: bool | None = True) -> None:
    data: dict[str, Any] = {
        "environment": "prod",
        "templates": {"api": API_TEMPLATE},
        "models": {
            "agent": _AGENT_MODEL,
            "guardrail": _GUARDRAIL_MODEL,
            "data_store": _DATA_STORE_MODEL,
        },
        "app": {"modelSettings": {"temperature": 0.3}},
    }
    if locked is not None:
        data["locked"] = locked
    ws.m("envs/prod.yaml", data)


def test_build_applies_three_model_slots_and_records_manifest(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w(
        "tools/kb_tool/kb_tool.json",
        {
            "displayName": "kb_tool",
            "dataStoreTool": {
                "modalityConfigs": [
                    {
                        "rewriterConfig": {"modelSettings": {"model": "old"}},
                        "summarizationConfig": {},
                    }
                ]
            },
        },
    )
    ws.w(
        "guardrails/flat_guardrail.yaml",
        "llm_prompt_security:\n  model_settings:\n    temperature: 0.1\n",
    )
    _write_pinned_env(ws, locked=True)

    out = tmp_path / "out"
    ws.build(out)

    app_cfg = read_json(out / "app.json")
    assert app_cfg["modelSettings"] == {
        "temperature": 0.3,
        "model": _AGENT_MODEL,
    }
    agent_cfg = read_json(out / "agents/default_agent/default_agent.json")
    assert agent_cfg["modelSettings"]["model"] == _AGENT_MODEL
    assert "locked" not in app_cfg

    guardrail = read_json(
        out / "guardrails/profile_guardrail/profile_guardrail.json"
    )
    assert guardrail["llmPolicy"]["modelSettings"]["model"] == _GUARDRAIL_MODEL
    flat = (out / "guardrails/flat_guardrail.yaml").read_text("utf-8")
    assert f"model: {_GUARDRAIL_MODEL}" in flat
    assert "model_settings:" in flat

    kb_tool = read_json(out / "tools/kb_tool/kb_tool.json")
    modality = kb_tool["dataStoreTool"]["modalityConfigs"][0]
    assert modality["rewriterConfig"]["modelSettings"]["model"] == (
        _DATA_STORE_MODEL
    )
    assert modality["summarizationConfig"]["modelSettings"]["model"] == (
        _DATA_STORE_MODEL
    )
    active_tool = read_json(out / "tools/active_tool/active_tool.json")
    assert "modelSettings" not in active_tool

    manifest = BuildManifest.load_json(out / BUILD_MANIFEST_FILENAME)
    assert manifest.model_pins == {
        "agent": _AGENT_MODEL,
        "guardrail": _GUARDRAIL_MODEL,
        "data_store": _DATA_STORE_MODEL,
    }
    assert manifest.lock_policy == {"locked": True}


def test_build_without_pins_or_lock_omits_manifest_fields(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    out = tmp_path / "out"
    ws.build(out)
    raw = json.loads((out / BUILD_MANIFEST_FILENAME).read_text("utf-8"))
    assert "model_pins" not in raw
    assert "lock_policy" not in raw
    assert "modelSettings" not in read_json(out / "app.json")


def test_build_rejects_non_mapping_model_settings_in_core(
    tmp_path: Path,
) -> None:
    ws = make_build_workspace(tmp_path)
    ws.w(
        "agents/default_agent/default_agent.json",
        {"displayName": "default_agent", "modelSettings": "garbage"},
    )
    _write_pinned_env(ws, locked=None)
    with pytest.raises(BuildError, match=r"default_agent\.json.*modelSettings"):
        ws.build(tmp_path / "out")


# --------------------------------------------------------------------------
# Push: governed lock lifecycle driven by the archive build manifest
# --------------------------------------------------------------------------


class _LockRecordingClient(RecordingAppsClient):
    def __init__(self, *, locked: bool, fail_import: bool = False) -> None:
        super().__init__(imported_app_name=_APP_NAME)
        self.locked = locked
        self.fail_import = fail_import

    def get_app(self, app_name: str) -> Any:
        self.calls.append(("get_app", {"app_name": app_name}))
        return argparse.Namespace(name=app_name, locked=self.locked)

    def update_app(self, app_name: str, **kwargs: Any) -> Any:
        self.calls.append(("update_app", {"app_name": app_name, **kwargs}))
        self.locked = bool(kwargs.get("locked", self.locked))
        return argparse.Namespace(name=app_name, locked=self.locked)

    def import_app(self, **kwargs: Any) -> Any:
        if self.fail_import:
            raise RuntimeError("import exploded")
        return super().import_app(**kwargs)


def _make_governed_archive(
    tmp_path: Path, *, lock_policy: dict[str, Any] | None
) -> Path:
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id="brand_a", channel="WEB", environment="prod"
        ),
        lock_policy=lock_policy,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("agent/app.yaml", "displayName: Archive App\n")
        zf.writestr(f"agent/{BUILD_MANIFEST_FILENAME}", manifest.to_json())
    zip_bytes = buf.getvalue()
    zip_path = tmp_path / "brand_web_prod.zip"
    zip_path.write_bytes(zip_bytes)
    ArtifactDescriptor(
        member=manifest.member,
        zip_sha256=hashlib.sha256(zip_bytes).hexdigest(),
    ).save_json(zip_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX))
    return zip_path


def _push_archive(
    zip_path: Path, client: Any, *, governed_lock: bool = True
) -> str | None:
    args = argparse.Namespace(
        archive=str(zip_path),
        overwrite=False,
        create_version=False,
        deployment=None,
        governed_lock=governed_lock,
    )
    return cli_app._app_push_archive(
        archive=str(zip_path),
        apps_client=client,
        target_app_name=_APP_NAME,
        identifier=_APP_NAME,
        args=args,
    )


def _call_names(client: Any) -> list[str]:
    return [name for name, _ in client.calls]


def test_governed_lock_unlocks_imports_and_relocks(tmp_path: Path) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(locked=True)

    assert _push_archive(zip_path, client) == _APP_NAME
    assert _call_names(client) == [
        "get_app",
        "update_app",
        "import_app",
        "update_app",
    ]
    assert client.calls[1][1]["locked"] is False
    assert client.calls[-1][1]["locked"] is True
    assert client.locked is True
    # Archive bytes are uploaded verbatim (no re-packaging to clear the lock).
    assert client.uploaded_zips == [zip_path.read_bytes()]


def test_governed_lock_false_unlocks_and_leaves_unlocked(
    tmp_path: Path,
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": False})
    client = _LockRecordingClient(locked=True)

    _push_archive(zip_path, client)
    assert _call_names(client) == ["get_app", "update_app", "import_app"]
    assert client.locked is False


def test_governed_lock_on_unlocked_target_locks_after_import(
    tmp_path: Path,
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(locked=False)

    _push_archive(zip_path, client)
    assert _call_names(client) == ["get_app", "import_app", "update_app"]
    assert client.locked is True


def test_governed_lock_restores_lock_when_import_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(locked=True, fail_import=True)

    with pytest.raises(SystemExit):
        _push_archive(zip_path, client)
    assert _call_names(client) == ["get_app", "update_app", "update_app"]
    assert client.locked is True
    assert "restoring lock" in capsys.readouterr().out


def test_governed_lock_requires_lock_policy_in_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy=None)
    client = _LockRecordingClient(locked=True)

    with pytest.raises(SystemExit):
        _push_archive(zip_path, client)
    assert client.calls == []
    assert "requires the archive build manifest" in capsys.readouterr().out


def test_push_without_governed_lock_never_touches_lock_state(
    tmp_path: Path,
) -> None:
    zip_path = _make_governed_archive(tmp_path, lock_policy={"locked": True})
    client = _LockRecordingClient(locked=False)

    _push_archive(zip_path, client, governed_lock=False)
    assert _call_names(client) == ["import_app"]
    assert client.locked is False


def test_ordinary_push_rejects_governed_lock_without_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(deployment=None, governed_lock=True)
    with pytest.raises(SystemExit):
        cli_app._app_push(app_dir=str(tmp_path), apps_client=None, args=args)
    assert "--governed-lock requires --archive" in capsys.readouterr().out


def test_governed_lock_flag_is_feature_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_PROFILES_FLAG, raising=False)
    with pytest.raises(SystemExit):
        get_parser().parse_args(
            ["push", "--archive", "x.zip", "--governed-lock"]
        )

    monkeypatch.setenv(_PROFILES_FLAG, "1")
    parsed = get_parser().parse_args(
        ["push", "--archive", "x.zip", "--governed-lock"]
    )
    assert parsed.governed_lock is True
