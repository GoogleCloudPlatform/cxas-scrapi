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

"""Leaf data contracts shared across packaging and push CLI workflows.

This module intentionally imports nothing from ``cxas_scrapi.build`` or
``cxas_scrapi.cli`` so ordinary push paths stay decoupled from the build
package.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

ARTIFACT_SCHEMA_VERSION = "1.0"
ARTIFACT_DESCRIPTOR_SUFFIX = ".artifact.json"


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
            raise ValueError("Artifact descriptor 'member' must be an object.")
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
class ArtifactDescriptor:
    """Metadata descriptor stored alongside a packaged ``.zip`` archive."""

    member: MemberSpec
    zip_sha256: str
    schema_version: str = ARTIFACT_SCHEMA_VERSION
    build_manifest_sha256: str = ""
    target: ArtifactTarget = field(default_factory=ArtifactTarget)
    version_label: str = ""
    app_version: str | None = None
    deployment: str | None = None
    lock: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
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
                data, "schema_version", default=ARTIFACT_SCHEMA_VERSION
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
        )

    @classmethod
    def load_json(cls, path: Path) -> ArtifactDescriptor:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    def save_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8"
        )
