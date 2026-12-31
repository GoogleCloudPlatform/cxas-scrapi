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

"""Contract schema, immutability, and leaf-module boundary tests."""

from __future__ import annotations

import ast
import copy
import json
import os
import pickle
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core import artifact_lock as artifact_lock_mod
from cxas_scrapi.core import contracts as contracts_mod
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    CONTRACT_SCHEMA_VERSION,
    MANIFEST_LOCK_POLICY_KEY,
    MANIFEST_LOCKED_KEY,
    MANIFEST_MODEL_PINS_KEY,
    ArtifactDescriptor,
    BuildManifest,
    MemberSpec,
    PythonLibSummary,
    atomic_write_target,
)

if TYPE_CHECKING:
    from types import ModuleType


def test_build_manifest_golden_fixture_round_trip(tmp_path: Path) -> None:
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id="brand_a",
            channel="VOICE_TELEPHONY",
            environment="prod",
        ),
    )

    out_path = tmp_path / BUILD_MANIFEST_FILENAME
    manifest.save_json(out_path)
    raw = json.loads(out_path.read_text(encoding="utf-8"))

    assert raw == {
        "schema_version": CONTRACT_SCHEMA_VERSION,
        "member": {
            "profile_id": "brand_a",
            "channel": "VOICE_TELEPHONY",
            "environment": "prod",
        },
    }

    # Unknown future keys and compatible minor versions must load cleanly.
    raw["schema_version"] = "1.7"
    raw["future_extension"] = {"v": 2}
    out_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    loaded = BuildManifest.load_json(out_path)
    assert loaded.schema_version == "1.7"
    assert loaded.member == manifest.member


def test_artifact_descriptor_round_trip_with_and_without_member(
    tmp_path: Path,
) -> None:
    desc = ArtifactDescriptor(
        member=MemberSpec(
            profile_id="brand_a", channel="WEB", environment="staging"
        ),
        zip_sha256="f" * 64,
    )
    path = tmp_path / "brand_a_web.artifact.json"
    desc.save_json(path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw == {
        "schema_version": CONTRACT_SCHEMA_VERSION,
        "member": {
            "profile_id": "brand_a",
            "channel": "WEB",
            "environment": "staging",
        },
        "zip_sha256": "f" * 64,
    }

    raw["schema_version"] = "1.7"
    raw["unknown_future_key"] = "ignored"
    path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    loaded = ArtifactDescriptor.load_json(path)
    assert loaded.schema_version == "1.7"
    assert loaded.member == desc.member
    assert loaded.zip_sha256 == desc.zip_sha256

    # Optional member: omitted in JSON when None, accepted when absent or null,
    # validated when present.
    plain = ArtifactDescriptor(zip_sha256="a" * 64)
    plain_path = tmp_path / "plain.artifact.json"
    plain.save_json(plain_path)
    plain_raw = json.loads(plain_path.read_text(encoding="utf-8"))
    assert "member" not in plain_raw
    assert ArtifactDescriptor.load_json(plain_path) == plain

    plain_raw["member"] = None
    assert ArtifactDescriptor.from_dict(plain_raw) == plain

    plain_raw["member"] = {"profile_id": "only_one_field"}
    with pytest.raises(ValueError, match="environment"):
        ArtifactDescriptor.from_dict(plain_raw)


@pytest.mark.parametrize(
    ("bad_version", "match"),
    [
        (None, "schema_version"),
        ("", "schema_version"),
        (1, "schema_version"),
        ("9.0", "9.0"),
        ("2.0", "2.0"),
        ("0.9", "0.9"),
    ],
)
def test_schema_version_rejects_missing_or_unsupported_major(
    bad_version: Any, match: str
) -> None:
    manifest_data: dict[str, Any] = {
        "member": {
            "profile_id": "brand_a",
            "channel": "WEB",
            "environment": "prod",
        }
    }
    desc_data: dict[str, Any] = {"zip_sha256": "a" * 64}
    if bad_version is not None:
        manifest_data["schema_version"] = bad_version
        desc_data["schema_version"] = bad_version

    with pytest.raises(ValueError, match=match):
        BuildManifest.from_dict(manifest_data)
    with pytest.raises(ValueError, match=match):
        ArtifactDescriptor.from_dict(desc_data)


def test_build_manifest_supports_deepcopy_pickle_and_hash() -> None:
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id="brand_a", channel="WEB", environment="prod"
        ),
    )

    copied = copy.deepcopy(manifest)
    assert copied == manifest
    assert hash(manifest) == hash(copied)
    assert manifest in {manifest}
    assert copied in {manifest}

    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        restored = pickle.loads(pickle.dumps(manifest, protocol=proto))
        assert restored == manifest
        assert hash(restored) == hash(manifest)


def _internal_import_names(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [
            alias.name
            for alias in node.names
            if alias.name == "cxas_scrapi"
            or alias.name.startswith("cxas_scrapi.")
        ]
    if isinstance(node, ast.ImportFrom):
        mod = node.module or ""
        if (
            node.level > 0
            or mod == "cxas_scrapi"
            or mod.startswith("cxas_scrapi.")
        ):
            return [f"{'.' * node.level}{mod}"]
    return []


@pytest.mark.parametrize(
    "leaf_mod",
    [contracts_mod, artifact_lock_mod],
    ids=["contracts", "artifact_lock"],
)
def test_leaf_module_imports_nothing_from_cxas_scrapi(
    leaf_mod: ModuleType,
) -> None:
    assert leaf_mod.__file__ is not None
    tree = ast.parse(Path(leaf_mod.__file__).read_text(encoding="utf-8"))
    internal_imports = [
        name for node in ast.walk(tree) for name in _internal_import_names(node)
    ]
    assert internal_imports == []


def test_artifact_descriptor_app_version_round_trip() -> None:
    desc = ArtifactDescriptor(
        zip_sha256="b" * 64,
        app_version="projects/p/locations/us/apps/a/versions/v1",
    )
    payload = desc.to_dict()
    assert payload["app_version"] == desc.app_version
    assert ArtifactDescriptor.from_dict(payload) == desc

    bare = ArtifactDescriptor(zip_sha256="b" * 64)
    assert "app_version" not in bare.to_dict()
    with pytest.raises(ValueError, match="app_version"):
        ArtifactDescriptor.from_dict({**bare.to_dict(), "app_version": 123})
    with pytest.raises(ValueError, match="non-empty string"):
        ArtifactDescriptor.from_dict({**bare.to_dict(), "app_version": ""})


def test_save_json_writes_atomically_and_preserves_existing_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "artifact.json"
    original = ArtifactDescriptor(zip_sha256="a" * 64)
    original.save_json(target)
    assert sorted(tmp_path.iterdir()) == [target]

    def _fail_replace(_src: str | os.PathLike[str], _dst: Path) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _fail_replace)
    replacement = ArtifactDescriptor(zip_sha256="b" * 64)
    with pytest.raises(OSError, match="simulated replace failure"):
        replacement.save_json(target)

    assert ArtifactDescriptor.load_json(target) == original
    assert sorted(tmp_path.iterdir()) == [target]


def test_atomic_write_target_replaces_atomically_and_cleans_up_on_error(
    tmp_path: Path,
) -> None:
    target = tmp_path / "nested" / "payload.txt"
    with atomic_write_target(target) as tmp:
        tmp.write_text("v1", encoding="utf-8")
        assert not target.exists()

    assert target.read_text(encoding="utf-8") == "v1"
    assert sorted(target.parent.iterdir()) == [target]

    def _abort_write() -> None:
        with atomic_write_target(target) as tmp:
            tmp.write_text("partial", encoding="utf-8")
            raise RuntimeError("mid-write abort")

    with pytest.raises(RuntimeError, match="mid-write abort"):
        _abort_write()

    assert target.read_text(encoding="utf-8") == "v1"
    assert sorted(target.parent.iterdir()) == [target]


@pytest.mark.parametrize(
    ("mask", "expected_mode"),
    [
        pytest.param(0o022, 0o644, id="standard_umask_022"),
        pytest.param(0o077, 0o600, id="restrictive_umask_077"),
    ],
)
def test_atomic_write_target_respects_process_umask_for_new_files(
    tmp_path: Path, mask: int, expected_mode: int
) -> None:
    target = tmp_path / "artifact.json"
    previous_mask = os.umask(mask)
    try:
        with atomic_write_target(target) as tmp:
            tmp.write_text("initial", encoding="utf-8")
    finally:
        os.umask(previous_mask)

    assert stat.S_IMODE(target.stat().st_mode) == expected_mode


def test_atomic_write_target_preserves_existing_file_mode(
    tmp_path: Path,
) -> None:
    target = tmp_path / "artifact.json"
    target.write_text("initial", encoding="utf-8")
    os.chmod(target, 0o640)

    with atomic_write_target(target) as tmp:
        tmp.write_text("updated", encoding="utf-8")

    assert target.read_text(encoding="utf-8") == "updated"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_atomic_write_target_handles_target_vanishing_before_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "artifact.json"
    target.write_text("initial", encoding="utf-8")
    orig_is_symlink = Path.is_symlink

    def _unlink_on_symlink_check(self: Path) -> bool:
        if self == target and target.exists():
            target.unlink()
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _unlink_on_symlink_check)
    with atomic_write_target(target) as tmp:
        tmp.write_text("replaced", encoding="utf-8")

    assert target.read_text(encoding="utf-8") == "replaced"
    assert sorted(target.parent.iterdir()) == [target]


def test_build_manifest_dedupe_fields_round_trip(tmp_path: Path) -> None:
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id="brand_a",
            channel="WEB",
            environment="prod",
        ),
        deduped=True,
        bundle_sha256="a" * 64,
        artifact_path="brand_a.zip",
        deployments=("web", "voice"),
    )
    out_path = tmp_path / BUILD_MANIFEST_FILENAME
    manifest.save_json(out_path)
    loaded = BuildManifest.load_json(out_path)
    assert loaded == manifest
    assert loaded.deduped is True
    assert loaded.bundle_sha256 == "a" * 64
    assert loaded.artifact_path == "brand_a.zip"
    assert loaded.deployments == ("web", "voice")

    # Channel-free brand-level MemberSpec omits channel in JSON.
    shared = BuildManifest(
        member=MemberSpec(
            profile_id="brand_a",
            environment="prod",
            app_id="app-a",
        ),
        deduped=True,
        deployments=("web", "voice"),
    )
    shared_dict = shared.to_dict()
    assert "channel" not in shared_dict["member"]
    assert BuildManifest.from_dict(shared_dict) == shared


def test_member_spec_is_kw_only() -> None:
    with pytest.raises(TypeError):
        MemberSpec("brand_a", "prod")  # type: ignore[misc]


def test_build_manifest_python_lib_round_trips_sorted_entrypoints() -> None:
    summary = PythonLibSummary(
        present=True,
        native_python_env=False,
        entrypoints=(("tools/t/python_code.py", 12), ("agents/a.py", 7)),
    )
    manifest = BuildManifest(
        member=MemberSpec(profile_id="b", environment="prod", channel="WEB"),
        python_lib=summary,
    )
    payload = manifest.to_dict()
    assert payload["python_lib"] == {
        "present": True,
        "native_python_env": False,
        "entrypoints": {"tools/t/python_code.py": 12, "agents/a.py": 7},
    }
    restored = BuildManifest.from_dict(json.loads(json.dumps(payload)))
    assert restored.python_lib == PythonLibSummary(
        True, False, (("agents/a.py", 7), ("tools/t/python_code.py", 12))
    )
    assert (
        BuildManifest.from_dict(
            {
                "schema_version": CONTRACT_SCHEMA_VERSION,
                "member": payload["member"],
            }
        ).python_lib
        is None
    )


@pytest.mark.parametrize(
    "raw",
    [
        "not-an-object",
        {"present": "yes", "native_python_env": False},
        {"present": True},
        {"present": True, "native_python_env": False, "entrypoints": ["a"]},
        {
            "present": True,
            "native_python_env": False,
            "entrypoints": {"a": "1"},
        },
        {
            "present": True,
            "native_python_env": False,
            "entrypoints": {"a": True},
        },
        {
            "present": True,
            "native_python_env": False,
            "entrypoints": {"a": -1},
        },
    ],
)
def test_python_lib_summary_rejects_malformed_payloads(raw: Any) -> None:
    with pytest.raises(ValueError, match="python_lib"):
        PythonLibSummary.from_dict(raw)


def test_build_manifest_model_pins_and_lock_policy_round_trip(
    tmp_path: Path,
) -> None:
    member = MemberSpec(profile_id="b", channel="WEB", environment="prod")
    expected_pins = {"agent": "gemini-3-flash", "guardrail": "gemini-2.5-flash"}
    input_pins = dict(expected_pins)
    manifest = BuildManifest(
        member=member, model_pins=input_pins, lock_policy=True
    )
    input_pins["agent"] = "mutated-outside"
    assert (manifest.model_pins, manifest.lock_policy) == (expected_pins, True)
    assert copy.deepcopy(manifest) == manifest
    for proto in range(pickle.HIGHEST_PROTOCOL + 1):
        assert pickle.loads(pickle.dumps(manifest, protocol=proto)) == manifest

    payload = manifest.to_dict()
    assert payload[MANIFEST_MODEL_PINS_KEY] == expected_pins
    assert payload[MANIFEST_LOCK_POLICY_KEY] == {MANIFEST_LOCKED_KEY: True}
    payload[MANIFEST_MODEL_PINS_KEY]["agent"] = "mutated-dict"
    assert manifest.model_pins["agent"] == "gemini-3-flash"

    out_path = tmp_path / BUILD_MANIFEST_FILENAME
    manifest.save_json(out_path)
    assert BuildManifest.load_json(out_path) == manifest

    unlocked = BuildManifest(member=member, lock_policy=False)
    unlocked_payload = unlocked.to_dict()
    assert MANIFEST_MODEL_PINS_KEY not in unlocked_payload
    assert unlocked_payload[MANIFEST_LOCK_POLICY_KEY] == {
        MANIFEST_LOCKED_KEY: False
    }
    assert BuildManifest.from_dict(unlocked_payload) == unlocked


@pytest.mark.parametrize(
    ("key", "bad_val", "init_kw"),
    [
        (MANIFEST_MODEL_PINS_KEY, ["gemini-2.5-flash"], "model_pins"),
        (MANIFEST_MODEL_PINS_KEY, "gemini-2.5-flash", "model_pins"),
        (MANIFEST_MODEL_PINS_KEY, {"agent": 123}, "model_pins"),
        (MANIFEST_MODEL_PINS_KEY, {"agent": ""}, "model_pins"),
        (MANIFEST_MODEL_PINS_KEY, {"": "gemini-2.5-flash"}, "model_pins"),
        (MANIFEST_LOCK_POLICY_KEY, True, None),
        (MANIFEST_LOCK_POLICY_KEY, ["locked"], None),
        (MANIFEST_LOCK_POLICY_KEY, {}, None),
        (MANIFEST_LOCK_POLICY_KEY, {MANIFEST_LOCKED_KEY: "true"}, None),
        (MANIFEST_LOCK_POLICY_KEY, {MANIFEST_LOCKED_KEY: 1}, None),
        (MANIFEST_LOCK_POLICY_KEY, {MANIFEST_LOCKED_KEY: True}, "lock_policy"),
        (MANIFEST_LOCK_POLICY_KEY, 1, "lock_policy"),
        (MANIFEST_LOCK_POLICY_KEY, "true", "lock_policy"),
    ],
)
def test_build_manifest_rejects_invalid_model_pins_and_lock_policy(
    key: str, bad_val: Any, init_kw: str | None
) -> None:
    base = {
        "schema_version": CONTRACT_SCHEMA_VERSION,
        "member": {"profile_id": "b", "environment": "prod"},
        key: bad_val,
    }
    if init_kw != "lock_policy":
        with pytest.raises(ValueError, match=key):
            BuildManifest.from_dict(base)
    if init_kw is not None:
        with pytest.raises(ValueError, match=key):
            BuildManifest(
                member=MemberSpec(profile_id="b", environment="prod"),
                **{init_kw: bad_val},
            )


def test_member_spec_deployment_id_round_trip_compat_and_errors() -> None:
    d = {
        "profile_id": "a",
        "environment": "prod",
        "channel": "VOICE_TELEPHONY",
        "deployment_id": "dep-v",
    }
    m = MemberSpec(**d)
    assert m.to_dict() == d
    assert MemberSpec.from_dict(d) == m
    bare = MemberSpec(profile_id="a", environment="prod", deployment_id=None)
    bd = bare.to_dict()
    assert "deployment_id" not in bd
    assert MemberSpec.from_dict(bd) == bare
    assert MemberSpec.from_dict({**bd, "deployment_id": None}) == bare
    leg_d = {
        "schema_version": CONTRACT_SCHEMA_VERSION,
        "zip_sha256": "a" * 64,
        "member": {"profile_id": "a", "environment": "prod"},
    }
    leg = ArtifactDescriptor.from_dict(leg_d)
    assert leg.member is not None
    assert leg.member.deployment_id is None
    for bad in ("", "   ", "\t\n", 123, True, ["dep-1"]):
        row = {"profile_id": "a", "environment": "prod", "deployment_id": bad}
        with pytest.raises(ValueError, match="deployment_id"):
            MemberSpec.from_dict(row)
