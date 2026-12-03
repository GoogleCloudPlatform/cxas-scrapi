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
import concurrent.futures
import contextlib
import json
import operator
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core import contracts as contracts_mod
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    CONTRACT_SCHEMA_VERSION,
    ArtifactDescriptor,
    BuildManifest,
    MemberSpec,
    ProvenanceEntry,
    ProvenanceKind,
    PrunedResources,
    SourceInfo,
    artifact_lock,
    atomic_write_target,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def test_build_manifest_golden_fixture_round_trip(tmp_path: Path) -> None:
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id="brand_a",
            channel="VOICE_TELEPHONY",
            environment="prod",
        ),
        source=SourceInfo(git_sha="a" * 40, dirty=False),
        inputs={
            "core/app.json": "1" * 64,
            "manifests/profiles/brand_a/identity.yaml": "2" * 64,
        },
        outputs={
            "app.json": "3" * 64,
            "tools/t1/code.py": "4" * 64,
        },
        pruned=PrunedResources(agents=("agent_x",), tools=("tool_y",)),
        tokens={"@@profile.display_name@@": "Brand A"},
        brand_variables={"brand.display_name": "Brand A"},
        provenance={
            "app.json": (
                ProvenanceEntry(
                    locator="variableDeclarations",
                    source_path="manifests/profiles/brand_a/identity.yaml",
                    kind=ProvenanceKind.GENERATED,
                ),
            ),
            "tools/t1/code.py": (
                ProvenanceEntry(
                    locator="*",
                    source_path="core/tools/t1/code.py",
                    kind=ProvenanceKind.VERBATIM,
                ),
            ),
        },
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
        "source": {"git_sha": "a" * 40, "dirty": False},
        "inputs": {
            "core/app.json": "1" * 64,
            "manifests/profiles/brand_a/identity.yaml": "2" * 64,
        },
        "outputs": {
            "app.json": "3" * 64,
            "tools/t1/code.py": "4" * 64,
        },
        "pruned": {"agents": ["agent_x"], "tools": ["tool_y"]},
        "tokens": {"@@profile.display_name@@": "Brand A"},
        "brand_variables": {"brand.display_name": "Brand A"},
        "provenance": {
            "app.json": [
                {
                    "locator": "variableDeclarations",
                    "source_path": "manifests/profiles/brand_a/identity.yaml",
                    "kind": "generated",
                }
            ],
            "tools/t1/code.py": [
                {
                    "locator": "*",
                    "source_path": "core/tools/t1/code.py",
                    "kind": "verbatim",
                }
            ],
        },
    }

    # Unknown future keys and compatible minor versions must load cleanly.
    raw["schema_version"] = "1.7"
    raw["future_extension"] = {"v": 2}
    raw["source"]["future_field"] = True
    raw["pruned"]["future_kind"] = []
    out_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    loaded = BuildManifest.load_json(out_path)
    assert loaded.schema_version == "1.7"
    assert loaded.member == manifest.member
    assert loaded.inputs == manifest.inputs
    assert loaded.provenance == manifest.provenance


def test_artifact_descriptor_round_trip_with_and_without_member(
    tmp_path: Path,
) -> None:
    desc = ArtifactDescriptor(
        member=MemberSpec(
            profile_id="brand_a", channel="WEB", environment="staging"
        ),
        zip_sha256="f" * 64,
        build_manifest_sha256="e" * 64,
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
        "build_manifest_sha256": "e" * 64,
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
    with pytest.raises(ValueError, match="channel"):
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


def test_build_manifest_collections_are_immutable() -> None:
    raw_inputs = {"core/app.json": "1" * 64}
    raw_tokens: dict[str, Any] = {
        "nested": {"k": "v", "items": ["a", {"deep": 1}]},
    }
    raw_brand_vars: dict[str, Any] = {"region": {"codes": ["US", "NO"]}}
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id="brand_a", channel="WEB", environment="prod"
        ),
        inputs=raw_inputs,
        outputs={"app.json": "2" * 64},
        pruned=PrunedResources(agents=("a1",), tools=("t1",)),
        tokens=raw_tokens,
        brand_variables=raw_brand_vars,
        provenance={
            "app.json": (
                ProvenanceEntry(
                    locator="*",
                    source_path="core/app.json",
                    kind=ProvenanceKind.VERBATIM,
                ),
            )
        },
    )

    # Mutating caller-supplied dicts/lists cannot affect the manifest.
    raw_inputs["extra"] = "3" * 64
    raw_tokens["nested"]["k"] = "mutated"
    raw_tokens["nested"]["items"].append("x")
    raw_brand_vars["region"]["codes"].append("DE")
    assert "extra" not in manifest.inputs
    assert manifest.tokens["nested"]["k"] == "v"
    assert manifest.tokens["nested"]["items"] == ("a", {"deep": 1})
    assert manifest.brand_variables["region"]["codes"] == ("US", "NO")

    # Direct mutation attempts on every mapping field raise TypeError.
    with pytest.raises(TypeError):
        operator.setitem(manifest.inputs, "x", "y")
    with pytest.raises(TypeError):
        operator.setitem(manifest.outputs, "x", "y")
    with pytest.raises(TypeError):
        operator.setitem(manifest.tokens, "a", 1)
    with pytest.raises(TypeError):
        operator.setitem(manifest.tokens["nested"], "k", "y")
    with pytest.raises(TypeError):
        operator.setitem(manifest.tokens["nested"]["items"][1], "deep", 2)
    with pytest.raises(TypeError):
        operator.setitem(manifest.brand_variables, "x", "y")
    with pytest.raises(TypeError):
        operator.setitem(manifest.provenance, "x", ())

    # to_dict() unfreezes cleanly to JSON-serializable plain dicts/lists.
    serialized = manifest.to_dict()
    assert isinstance(serialized["tokens"]["nested"], dict)
    assert isinstance(serialized["tokens"]["nested"]["items"], list)
    assert isinstance(serialized["brand_variables"]["region"]["codes"], list)
    assert BuildManifest.from_dict(json.loads(manifest.to_json())) == manifest


def test_provenance_entry_rejects_invalid_kind() -> None:
    for kind in ProvenanceKind:
        entry = ProvenanceEntry(
            locator="*", source_path="core/a.txt", kind=kind
        )
        assert entry.kind is kind
        assert entry.to_dict()["kind"] == kind.value
        assert ProvenanceEntry.from_dict(entry.to_dict()) == entry

    with pytest.raises(ValueError, match="not_a_real_kind"):
        ProvenanceEntry.from_dict(
            {
                "locator": "*",
                "source_path": "core/a.txt",
                "kind": "not_a_real_kind",
            }
        )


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


def test_contracts_module_imports_nothing_from_cxas_scrapi() -> None:
    assert contracts_mod.__file__ is not None
    tree = ast.parse(Path(contracts_mod.__file__).read_text(encoding="utf-8"))
    internal_imports = [
        name for node in ast.walk(tree) for name in _internal_import_names(node)
    ]
    assert internal_imports == []


def test_artifact_descriptor_app_version_and_deployment_round_trip() -> None:
    desc = ArtifactDescriptor(
        zip_sha256="b" * 64,
        app_version="projects/p/locations/us/apps/a/versions/v1",
        deployment="projects/p/locations/us/apps/a/deployments/prod",
    )
    payload = desc.to_dict()
    assert payload["app_version"] == desc.app_version
    assert payload["deployment"] == desc.deployment
    assert ArtifactDescriptor.from_dict(payload) == desc

    bare = ArtifactDescriptor(zip_sha256="b" * 64)
    assert "app_version" not in bare.to_dict()
    assert "deployment" not in bare.to_dict()
    with pytest.raises(ValueError, match="app_version"):
        ArtifactDescriptor.from_dict({**bare.to_dict(), "app_version": 123})
    with pytest.raises(ValueError, match="deployment"):
        ArtifactDescriptor.from_dict({**bare.to_dict(), "deployment": []})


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


@contextlib.contextmanager
def _spawn_lock_holder(
    zip_path: Path, log_path: Path
) -> Iterator[Callable[[], None]]:
    assert contracts_mod.__file__ is not None
    src_root = str(Path(contracts_mod.__file__).resolve().parents[2])
    child_code = (
        "import pathlib, sys\n"
        "from cxas_scrapi.core.contracts import artifact_lock\n"
        "z, log = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n"
        "def rec(msg):\n"
        "    with log.open('a', encoding='utf-8') as f: f.write(msg)\n"
        "with artifact_lock(z):\n"
        "    rec('CHILD_ENTER\\n')\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
        "    rec('CHILD_EXIT\\n')\n"
    )
    env = {
        **os.environ,
        "PYTHONPATH": f"{src_root}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(zip_path), str(log_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdin is not None
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "LOCKED"

        def _release() -> None:
            assert proc.stdin is not None
            proc.stdin.write("release\n")
            proc.stdin.flush()
            proc.stdin.close()
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            assert proc.wait(timeout=10.0) == 0, stderr

        yield _release
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_artifact_lock_serializes_across_processes_via_symlink_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    log_path = tmp_path / "lock_events.log"
    acquiring_os, entered = threading.Event(), threading.Event()
    orig_acquire = contracts_mod._acquire_os_lock
    monkeypatch.setattr(
        contracts_mod,
        "_acquire_os_lock",
        lambda fd: (acquiring_os.set(), orig_acquire(fd)),
    )

    def _parent_worker() -> None:
        with artifact_lock(link_dir / "app.zip"):
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write("PARENT_ENTER\n")
            entered.set()

    with (
        _spawn_lock_holder(real_dir / "app.zip", log_path) as release_child,
        concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool,
    ):
        fut = pool.submit(_parent_worker)
        assert acquiring_os.wait(timeout=5.0)
        assert not entered.wait(timeout=0.05)
        release_child()
        fut.result(timeout=10.0)

    assert entered.is_set()
    assert log_path.read_text(encoding="utf-8").splitlines() == [
        "CHILD_ENTER",
        "CHILD_EXIT",
        "PARENT_ENTER",
    ]
    assert list(real_dir.iterdir()) == []


def test_artifact_lock_releases_on_exception(tmp_path: Path) -> None:
    zip_path = tmp_path / "app.zip"

    def _boom() -> None:
        with artifact_lock(zip_path):
            raise RuntimeError("boom inside lock")

    with pytest.raises(RuntimeError, match="boom inside lock"):
        _boom()

    def _reacquire() -> bool:
        with artifact_lock(zip_path):
            return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(_reacquire).result(timeout=5.0)
    assert list(tmp_path.iterdir()) == []
