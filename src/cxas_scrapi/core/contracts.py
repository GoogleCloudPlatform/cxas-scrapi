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

import contextlib
import enum
import json
import os
import secrets
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Iterator

_ContractT = TypeVar("_ContractT", bound="_JsonContract")


def _create_umask_temp_file(target: Path) -> Path:
    """Create an exclusive sibling temp file honoring the process umask."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    for _ in range(16):
        candidate = target.parent / f".{target.name}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(candidate, flags, 0o666)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate
    raise FileExistsError(f"Could not create unique temp file for {target}")


@contextlib.contextmanager
def atomic_write_target(target: Path) -> Iterator[Path]:
    """Yield a sibling temp path and atomically replace ``target`` on exit."""
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    try:
        target_stat = target.lstat()
    except FileNotFoundError:
        target_stat = None
    if target_stat is not None and not stat.S_ISLNK(target_stat.st_mode):
        existing_mode = stat.S_IMODE(target_stat.st_mode)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=target.parent,
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
    else:
        tmp_path = _create_umask_temp_file(target)
    try:
        yield tmp_path
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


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
        with atomic_write_target(path) as tmp:
            tmp.write_text(self.to_json(), encoding="utf-8")


CONTRACT_SCHEMA_VERSION = "1.0"
_CONTRACT_MAJOR_VERSION = CONTRACT_SCHEMA_VERSION.split(".", 1)[0]
ARTIFACT_DESCRIPTOR_SUFFIX = ".artifact.json"
BUILD_MANIFEST_FILENAME = ".cxas-build-manifest.json"
BUILD_MARKER_FILE = ".cxas-build-output"


def artifact_descriptor_path(zip_path: Path | str) -> Path:
    """Return the sibling ``.artifact.json`` path for ``zip_path``."""
    path = Path(zip_path)
    return path.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)


class ProvenanceKind(str, enum.Enum):
    """How an output file was derived from its source."""

    VERBATIM = "verbatim"
    TOKEN = "token"
    CONDITIONAL_KEPT = "conditional_kept"
    OVERLAY = "overlay"
    MERGED = "merged"
    GENERATED = "generated"
    ENV = "env"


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
    if not isinstance(val, dict) or any(not isinstance(k, str) for k in val):
        raise ValueError(f"Field '{key}' must be a JSON object.")
    return dict(sorted(val.items()))


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType(
            {k: _freeze_value(v) for k, v in sorted(value.items())}
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return value


def _unfreeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _unfreeze_value(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_unfreeze_value(item) for item in value]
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

    def __post_init__(self) -> None:
        object.__setattr__(self, "agents", tuple(self.agents))
        object.__setattr__(self, "tools", tuple(self.tools))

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
    kind: ProvenanceKind

    def __post_init__(self) -> None:
        if not self.locator:
            raise ValueError("ProvenanceEntry 'locator' must be non-empty.")
        if not self.source_path:
            raise ValueError("ProvenanceEntry 'source_path' must be non-empty.")

    def to_dict(self) -> dict[str, str]:
        return {
            "locator": self.locator,
            "source_path": self.source_path,
            "kind": self.kind.value,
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
            kind=ProvenanceKind(
                _require_str(data, "kind", context="provenance entry")
            ),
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
class BuildManifest(_JsonContract):
    """Deterministic manifest emitted by ``cxas build`` into each member dir."""

    member: MemberSpec
    source: SourceInfo = field(default_factory=SourceInfo)
    inputs: Mapping[str, str] = field(default_factory=dict)
    outputs: Mapping[str, str] = field(default_factory=dict)
    pruned: PrunedResources = field(default_factory=PrunedResources)
    tokens: Mapping[str, Any] = field(default_factory=dict)
    brand_variables: Mapping[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, tuple[ProvenanceEntry, ...]] = field(
        default_factory=dict
    )
    python_lib: Mapping[str, Any] | None = None
    schema_version: str = CONTRACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        _validate_schema_version(self.schema_version, context="Build manifest")
        object.__setattr__(
            self, "inputs", MappingProxyType(dict(sorted(self.inputs.items())))
        )
        object.__setattr__(
            self,
            "outputs",
            MappingProxyType(dict(sorted(self.outputs.items()))),
        )
        object.__setattr__(self, "tokens", _freeze_value(self.tokens))
        object.__setattr__(
            self, "brand_variables", _freeze_value(self.brand_variables)
        )
        object.__setattr__(
            self,
            "provenance",
            MappingProxyType(
                {
                    k: tuple(entries)
                    for k, entries in sorted(self.provenance.items())
                }
            ),
        )
        object.__setattr__(
            self,
            "python_lib",
            _freeze_value(self.python_lib)
            if self.python_lib is not None
            else None,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "member": self.member.to_dict(),
            "source": self.source.to_dict(),
            "inputs": dict(self.inputs),
            "outputs": dict(self.outputs),
            "pruned": self.pruned.to_dict(),
            "tokens": _unfreeze_value(self.tokens),
            "brand_variables": _unfreeze_value(self.brand_variables),
            "provenance": {
                k: [entry.to_dict() for entry in entries]
                for k, entries in self.provenance.items()
            },
        }
        if self.python_lib is not None:
            payload["python_lib"] = _unfreeze_value(self.python_lib)
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> BuildManifest:
        if not isinstance(data, dict):
            raise ValueError("Build manifest root must be a JSON object.")
        return cls(
            schema_version=_validate_schema_version(
                data.get("schema_version"), context="Build manifest"
            ),
            member=MemberSpec.from_dict(data.get("member")),
            source=SourceInfo.from_dict(data.get("source")),
            inputs=_str_dict(data, "inputs"),
            outputs=_str_dict(data, "outputs"),
            pruned=PrunedResources.from_dict(data.get("pruned")),
            tokens=_any_dict(data, "tokens"),
            brand_variables=_any_dict(data, "brand_variables"),
            provenance=_parse_provenance_map(data.get("provenance")),
            python_lib=(
                _any_dict(data, "python_lib")
                if data.get("python_lib") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class ArtifactDescriptor(_JsonContract):
    """Metadata descriptor stored alongside a packaged ``.zip`` archive."""

    zip_sha256: str
    member: MemberSpec | None = None
    schema_version: str = CONTRACT_SCHEMA_VERSION
    build_manifest_sha256: str = ""
    app_version: str | None = None
    deployment: str | None = None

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
            "build_manifest_sha256": self.build_manifest_sha256,
        }
        if self.member is not None:
            payload["member"] = self.member.to_dict()
        if self.app_version is not None:
            payload["app_version"] = self.app_version
        if self.deployment is not None:
            payload["deployment"] = self.deployment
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
            build_manifest_sha256=_optional_str(data, "build_manifest_sha256"),
            app_version=_nullable_str(data, "app_version"),
            deployment=_nullable_str(data, "deployment"),
        )
