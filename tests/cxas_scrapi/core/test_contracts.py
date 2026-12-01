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

"""Contract schema, golden-fixture, and import-hygiene tests."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from cxas_scrapi.core import contracts as contracts_mod
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    CONTRACT_SCHEMA_VERSION,
    ArtifactDescriptor,
    ArtifactTarget,
    BuildManifest,
    MemberSpec,
    ProvenanceEntry,
    ProvenanceKind,
    PrunedResources,
    SourceInfo,
)

# Frozen pre-existing cross-module private imports from baseline commit 5278cea8.
# Do NOT add new files here; export public symbols instead.
_LEGACY_PRIVATE_IMPORT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "cli/versions_cli.py",
        "cli/hot_patch_cli.py",
        "evals/simulation_evals.py",
        "evals/shadow_evals.py",
        "evals/runner.py",
        "migration/instruction_lint.py",
        "utils/lint_rules/runtime_traps.py",
        "utils/env_vars.py",
    }
)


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
        model_pins={"default": "gemini-2.5-flash"},
        lock_policy={"mode": "strict"},
        overrides_applied=("envs/prod.yaml",),
        python_lib={"mode": "inline"},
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
        "model_pins": {"default": "gemini-2.5-flash"},
        "lock_policy": {"mode": "strict"},
        "overrides_applied": ["envs/prod.yaml"],
        "python_lib": {"mode": "inline"},
    }

    # Unknown future keys must be tolerated on read.
    raw["future_extension"] = {"v": 2}
    raw["source"]["future_field"] = True
    raw["pruned"]["future_kind"] = []
    out_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    assert BuildManifest.load_json(out_path) == manifest


def test_artifact_descriptor_golden_fixture_round_trip(tmp_path: Path) -> None:
    desc = ArtifactDescriptor(
        member=MemberSpec(
            profile_id="brand_a", channel="WEB", environment="staging"
        ),
        zip_sha256="f" * 64,
        build_manifest_sha256="e" * 64,
        target=ArtifactTarget(
            project="proj-1",
            location="us",
            app="projects/proj-1/locations/us/apps/app-1",
        ),
        version_label="v1.2.3",
        app_version="projects/proj-1/locations/us/apps/app-1/versions/v1",
        deployment="projects/proj-1/locations/us/apps/app-1/deployments/web",
        lock={"lock_id": "abc"},
        model_pins={"default": "gemini-2.5-flash"},
    )
    path = tmp_path / "brand_a_web.artifact.json"
    desc.save_json(path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == CONTRACT_SCHEMA_VERSION
    assert raw["model_pins"] == {"default": "gemini-2.5-flash"}
    assert "lock_policy" not in raw

    raw["unknown_future_key"] = "ignored"
    path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    assert ArtifactDescriptor.load_json(path) == desc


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


def test_contracts_module_imports_nothing_from_cxas_scrapi() -> None:
    assert contracts_mod.__file__ is not None
    tree = ast.parse(Path(contracts_mod.__file__).read_text(encoding="utf-8"))
    internal_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "cxas_scrapi" or alias.name.startswith(
                    "cxas_scrapi."
                ):
                    internal_imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if (
                node.level > 0
                or mod == "cxas_scrapi"
                or mod.startswith("cxas_scrapi.")
            ):
                internal_imports.append(f"{'.' * node.level}{mod}")
    assert internal_imports == []


def test_no_new_cross_module_private_imports_in_src() -> None:
    assert contracts_mod.__file__ is not None
    src_root = Path(contracts_mod.__file__).resolve().parents[1]
    violations: list[str] = []

    for py_path in sorted(src_root.rglob("*.py")):
        rel = py_path.relative_to(src_root).as_posix()
        if rel in _LEGACY_PRIVATE_IMPORT_ALLOWLIST:
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            mod = node.module or ""
            is_cross_pkg = mod.startswith("cxas_scrapi.") or node.level > 0
            if not is_cross_pkg:
                continue
            for alias in node.names:
                if alias.name.startswith("_") and not (
                    alias.name.startswith("__") and alias.name.endswith("__")
                ):
                    violations.append(
                        f"{rel}:{node.lineno}: from {'.' * node.level}{mod} "
                        f"import {alias.name}"
                    )

    assert violations == []
