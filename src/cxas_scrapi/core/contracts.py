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

"""Leaf data contracts shared across build, packaging, and push CLI workflows.

This module intentionally imports nothing from ``cxas_scrapi.*`` so ordinary
push paths stay decoupled from the build package.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

CONTRACT_SCHEMA_VERSION = "1.0"
ARTIFACT_SCHEMA_VERSION = CONTRACT_SCHEMA_VERSION
ARTIFACT_DESCRIPTOR_SUFFIX = ".artifact.json"
BUILD_MANIFEST_FILENAME = ".cxas-build-manifest.json"

PROVENANCE_KINDS: frozenset[str] = frozenset(
    {
        "verbatim",
        "token",
        "conditional_kept",
        "overlay",
        "merged",
        "generated",
        "env",
    }
)


def descriptor_path_for_archive(archive_path: Path) -> Path:
    """Return the sibling ``.artifact.json`` path for ``archive_path``."""
    return archive_path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)


def _require_str(mapping: dict[str, Any], key: str, *, context: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val:
        raise ValueError(f"{context} requires a non-empty string '{key}'.")
    return val


def _optional_str(
    mapping: dict[str, Any], key: str, *, default: str = ""
) -> str:
    val = mapping.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"Field '{key}' must be a string.")
    return val


def _nullable_str(mapping: dict[str, Any], key: str) -> str | None:
    val = mapping.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"Field '{key}' must be a string or null.")
    return val


def _nullable_bool(mapping: dict[str, Any], key: str) -> bool | None:
    val = mapping.get(key)
    if val is None:
        return None
    if not isinstance(val, bool):
        raise ValueError(f"Field '{key}' must be a boolean or null.")
    return val


def _optional_dict(mapping: dict[str, Any], key: str) -> dict[str, Any] | None:
    val = mapping.get(key)
    if val is None:
        return None
    if not isinstance(val, dict):
        raise ValueError(f"Field '{key}' must be an object or null.")
    return dict(val)


def _optional_str_tuple(
    mapping: dict[str, Any], key: str
) -> tuple[str, ...] | None:
    val = mapping.get(key)
    if val is None:
        return None
    if not isinstance(val, (list, tuple)) or any(
        not isinstance(item, str) for item in val
    ):
        raise ValueError(f"Field '{key}' must be a list of strings or null.")
    return tuple(val)


def _str_dict(mapping: dict[str, Any], key: str) -> dict[str, str]:
    val = mapping.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in val.items()
    ):
        raise ValueError(f"Field '{key}' must be a mapping of string->string.")
    return dict(sorted(val.items()))


def _any_dict(mapping: dict[str, Any], key: str) -> dict[str, Any]:
    val = mapping.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ValueError(f"Field '{key}' must be an object.")
    return dict(sorted(val.items()))


@dataclass(frozen=True)
class MemberSpec:
    """Identifies a built workspace member (profile, channel, environment)."""

    profile_id: str
    channel: str
    environment: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "channel": self.channel,
            "environment": self.environment,
        }

    @classmethod
    def from_dict(cls, data: Any) -> MemberSpec:
        if not isinstance(data, dict):
            raise ValueError("Contract 'member' must be an object.")
        return cls(
            profile_id=_require_str(data, "profile_id", context="member"),
            channel=_require_str(data, "channel", context="member"),
            environment=_require_str(data, "environment", context="member"),
        )


@dataclass(frozen=True)
class ArtifactTarget:
    """Optional target CES app coordinates for an artifact."""

    project: str = ""
    location: str = ""
    app: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "location": self.location,
            "app": self.app,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ArtifactTarget:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("Artifact descriptor 'target' must be an object.")
        return cls(
            project=_optional_str(data, "project"),
            location=_optional_str(data, "location"),
            app=_optional_str(data, "app"),
        )


@dataclass(frozen=True)
class SourceInfo:
    """Git repository state captured during a build."""

    git_sha: str | None = None
    dirty: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"git_sha": self.git_sha, "dirty": self.dirty}

    @classmethod
    def from_dict(cls, data: Any) -> SourceInfo:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("Build manifest 'source' must be an object.")
        return cls(
            git_sha=_nullable_str(data, "git_sha"),
            dirty=_nullable_bool(data, "dirty"),
        )


@dataclass(frozen=True)
class PrunedResources:
    """Agents and tools pruned from a member build."""

    agents: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "agents": sorted(self.agents),
            "tools": sorted(self.tools),
        }

    @classmethod
    def from_dict(cls, data: Any) -> PrunedResources:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("Build manifest 'pruned' must be an object.")
        agents = _optional_str_tuple(data, "agents") or ()
        tools = _optional_str_tuple(data, "tools") or ()
        return cls(agents=tuple(sorted(agents)), tools=tuple(sorted(tools)))


@dataclass(frozen=True)
class ProvenanceEntry:
    """Traces an output file back to its source file and transformation kind."""

    locator: str
    source_path: str
    kind: str

    def __post_init__(self) -> None:
        if self.kind not in PROVENANCE_KINDS:
            valid = ", ".join(sorted(PROVENANCE_KINDS))
            raise ValueError(
                f"Invalid provenance kind {self.kind!r}; expected one of: "
                f"{valid}."
            )
        if not self.locator:
            raise ValueError("ProvenanceEntry 'locator' must be non-empty.")
        if not self.source_path:
            raise ValueError("ProvenanceEntry 'source_path' must be non-empty.")

    def to_dict(self) -> dict[str, str]:
        return {
            "locator": self.locator,
            "source_path": self.source_path,
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ProvenanceEntry:
        if not isinstance(data, dict):
            raise ValueError("Provenance entry must be an object.")
        return cls(
            locator=_require_str(data, "locator", context="provenance entry"),
            source_path=_require_str(
                data, "source_path", context="provenance entry"
            ),
            kind=_require_str(data, "kind", context="provenance entry"),
        )


def _parse_provenance_map(
    raw: Any,
) -> dict[str, tuple[ProvenanceEntry, ...]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Build manifest 'provenance' must be an object.")
    parsed: dict[str, tuple[ProvenanceEntry, ...]] = {}
    for rel_path, entries in sorted(raw.items()):
        if not isinstance(rel_path, str) or not isinstance(
            entries, (list, tuple)
        ):
            raise ValueError(
                "Build manifest 'provenance' values must be lists of entries."
            )
        parsed[rel_path] = tuple(ProvenanceEntry.from_dict(e) for e in entries)
    return parsed


@dataclass(frozen=True)
class BuildManifest:
    """Deterministic manifest emitted by ``cxas build`` into each member dir."""

    member: MemberSpec
    source: SourceInfo = field(default_factory=SourceInfo)
    inputs: dict[str, str] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)
    pruned: PrunedResources = field(default_factory=PrunedResources)
    tokens: dict[str, Any] = field(default_factory=dict)
    brand_variables: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, tuple[ProvenanceEntry, ...]] = field(
        default_factory=dict
    )
    schema_version: str = CONTRACT_SCHEMA_VERSION
    model_pins: dict[str, Any] | None = None
    lock_policy: dict[str, Any] | None = None
    overrides_applied: tuple[str, ...] | None = None
    python_lib: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "member": self.member.to_dict(),
            "source": self.source.to_dict(),
            "inputs": dict(sorted(self.inputs.items())),
            "outputs": dict(sorted(self.outputs.items())),
            "pruned": self.pruned.to_dict(),
            "tokens": dict(sorted(self.tokens.items())),
            "brand_variables": dict(sorted(self.brand_variables.items())),
            "provenance": {
                k: [entry.to_dict() for entry in entries]
                for k, entries in sorted(self.provenance.items())
            },
        }
        if self.model_pins is not None:
            payload["model_pins"] = dict(self.model_pins)
        if self.lock_policy is not None:
            payload["lock_policy"] = dict(self.lock_policy)
        if self.overrides_applied is not None:
            payload["overrides_applied"] = list(self.overrides_applied)
        if self.python_lib is not None:
            payload["python_lib"] = dict(self.python_lib)
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2) + "\n"

    @classmethod
    def from_dict(cls, data: Any) -> BuildManifest:
        if not isinstance(data, dict):
            raise ValueError("Build manifest root must be a JSON object.")
        return cls(
            schema_version=_optional_str(
                data, "schema_version", default=CONTRACT_SCHEMA_VERSION
            ),
            member=MemberSpec.from_dict(data.get("member")),
            source=SourceInfo.from_dict(data.get("source")),
            inputs=_str_dict(data, "inputs"),
            outputs=_str_dict(data, "outputs"),
            pruned=PrunedResources.from_dict(data.get("pruned")),
            tokens=_any_dict(data, "tokens"),
            brand_variables=_any_dict(data, "brand_variables"),
            provenance=_parse_provenance_map(data.get("provenance")),
            model_pins=_optional_dict(data, "model_pins"),
            lock_policy=_optional_dict(data, "lock_policy"),
            overrides_applied=_optional_str_tuple(data, "overrides_applied"),
            python_lib=_optional_dict(data, "python_lib"),
        )

    @classmethod
    def load_json(cls, path: Path) -> BuildManifest:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    def save_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")


@dataclass(frozen=True)
class ArtifactDescriptor:
    """Metadata descriptor stored alongside a packaged ``.zip`` archive."""

    member: MemberSpec
    zip_sha256: str
    schema_version: str = CONTRACT_SCHEMA_VERSION
    build_manifest_sha256: str = ""
    target: ArtifactTarget = field(default_factory=ArtifactTarget)
    version_label: str = ""
    app_version: str | None = None
    deployment: str | None = None
    lock: dict[str, Any] = field(default_factory=dict)
    model_pins: dict[str, Any] | None = None
    lock_policy: dict[str, Any] | None = None
    overrides_applied: tuple[str, ...] | None = None
    python_lib: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "member": self.member.to_dict(),
            "zip_sha256": self.zip_sha256,
            "build_manifest_sha256": self.build_manifest_sha256,
            "target": self.target.to_dict(),
            "version_label": self.version_label,
            "app_version": self.app_version,
            "deployment": self.deployment,
            "lock": dict(self.lock),
        }
        if self.model_pins is not None:
            payload["model_pins"] = dict(self.model_pins)
        if self.lock_policy is not None:
            payload["lock_policy"] = dict(self.lock_policy)
        if self.overrides_applied is not None:
            payload["overrides_applied"] = list(self.overrides_applied)
        if self.python_lib is not None:
            payload["python_lib"] = dict(self.python_lib)
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2) + "\n"

    @classmethod
    def from_dict(cls, data: Any) -> ArtifactDescriptor:
        if not isinstance(data, dict):
            raise ValueError("Artifact descriptor root must be a JSON object.")
        raw_lock = data.get("lock")
        if raw_lock is None:
            lock_data: dict[str, Any] = {}
        elif isinstance(raw_lock, dict):
            lock_data = dict(raw_lock)
        else:
            raise ValueError("Artifact descriptor 'lock' must be an object.")
        return cls(
            schema_version=_optional_str(
                data, "schema_version", default=CONTRACT_SCHEMA_VERSION
            ),
            member=MemberSpec.from_dict(data.get("member")),
            zip_sha256=_require_str(
                data, "zip_sha256", context="Artifact descriptor"
            ),
            build_manifest_sha256=_optional_str(data, "build_manifest_sha256"),
            target=ArtifactTarget.from_dict(data.get("target")),
            version_label=_optional_str(data, "version_label"),
            app_version=_nullable_str(data, "app_version"),
            deployment=_nullable_str(data, "deployment"),
            lock=lock_data,
            model_pins=_optional_dict(data, "model_pins"),
            lock_policy=_optional_dict(data, "lock_policy"),
            overrides_applied=_optional_str_tuple(data, "overrides_applied"),
            python_lib=_optional_dict(data, "python_lib"),
        )

    @classmethod
    def load_json(cls, path: Path) -> ArtifactDescriptor:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    def save_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")
