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
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from pathlib import Path

_ContractT = TypeVar("_ContractT", bound="_JsonContract")


class _JsonContract:
    """Shared JSON file persistence for top-level contract records."""

    def to_dict(self) -> dict[str, Any]:
        raise NotImplementedError

    @classmethod
    def from_dict(cls: type[_ContractT], data: Any) -> _ContractT:
        raise NotImplementedError

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2) + "\n"

    @classmethod
    def load_json(cls: type[_ContractT], path: Path) -> _ContractT:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    def save_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")


CONTRACT_SCHEMA_VERSION = "1.0"
_CONTRACT_MAJOR_VERSION = CONTRACT_SCHEMA_VERSION.split(".", 1)[0]
ARTIFACT_DESCRIPTOR_SUFFIX = ".artifact.json"
BUILD_MANIFEST_FILENAME = ".cxas-build-manifest.json"


def _require_str(mapping: dict[str, Any], key: str, *, context: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val:
        raise ValueError(f"{context} requires a non-empty string '{key}'.")
    return val


def _validate_schema_version(value: Any, *, context: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(
            f"{context} requires a non-empty string 'schema_version'."
        )
    major = value.split(".", 1)[0]
    if major != _CONTRACT_MAJOR_VERSION:
        raise ValueError(
            f"Unsupported {context} schema_version '{value}' "
            f"(expected major version '{_CONTRACT_MAJOR_VERSION}')."
        )
    return value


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
class BuildManifest(_JsonContract):
    """Deterministic manifest emitted by ``cxas build`` into each member dir."""

    member: MemberSpec
    schema_version: str = CONTRACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _validate_schema_version(self.schema_version, context="Build manifest")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "member": self.member.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Any) -> BuildManifest:
        if not isinstance(data, dict):
            raise ValueError("Build manifest root must be a JSON object.")
        return cls(
            schema_version=_validate_schema_version(
                data.get("schema_version"), context="Build manifest"
            ),
            member=MemberSpec.from_dict(data.get("member")),
        )


@dataclass(frozen=True)
class ArtifactDescriptor(_JsonContract):
    """Metadata descriptor stored alongside a packaged ``.zip`` archive."""

    zip_sha256: str
    member: MemberSpec | None = None
    schema_version: str = CONTRACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _validate_schema_version(
            self.schema_version, context="Artifact descriptor"
        )
        if not isinstance(self.zip_sha256, str) or not self.zip_sha256:
            raise ValueError(
                "Artifact descriptor requires a non-empty string 'zip_sha256'."
            )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "zip_sha256": self.zip_sha256,
        }
        if self.member is not None:
            payload["member"] = self.member.to_dict()
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> ArtifactDescriptor:
        if not isinstance(data, dict):
            raise ValueError("Artifact descriptor root must be a JSON object.")
        raw_member = data.get("member")
        member = (
            MemberSpec.from_dict(raw_member) if raw_member is not None else None
        )
        return cls(
            schema_version=_validate_schema_version(
                data.get("schema_version"), context="Artifact descriptor"
            ),
            member=member,
            zip_sha256=_require_str(
                data, "zip_sha256", context="Artifact descriptor"
            ),
        )
