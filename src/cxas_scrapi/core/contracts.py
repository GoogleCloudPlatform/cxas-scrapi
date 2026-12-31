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
import json
import os
import re
import secrets
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Iterator

_ContractT = TypeVar("_ContractT", bound="_JsonContract")

__all__ = [
    "ARTIFACT_DESCRIPTOR_SUFFIX",
    "BUILD_MANIFEST_FILENAME",
    "BUILD_MARKER_FILE",
    "BUILD_TAG_RE",
    "BUILD_TOKEN_RE",
    "CHANNEL_PROFILE_TYPES",
    "CONTRACT_SCHEMA_VERSION",
    "DEPLOYMENTS_SEGMENT",
    "MANIFEST_LOCKED_KEY",
    "MANIFEST_LOCK_POLICY_KEY",
    "MANIFEST_MODEL_PINS_KEY",
    "VERSIONS_SEGMENT",
    "ArtifactDescriptor",
    "BuildManifest",
    "MemberSpec",
    "PythonLibSummary",
    "artifact_descriptor_path",
    "atomic_write_target",
    "channel_slug",
    "is_build_output",
    "is_valid_ces_app_name",
    "reject_draft_app_version",
    "validate_pinnable_app_version",
    "write_utf8_lf",
]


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


def write_utf8_lf(path: Path, text: str) -> None:
    """Write ``text`` as UTF-8 bytes without OS newline translation."""
    path.write_bytes(text.encode("utf-8"))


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
            write_utf8_lf(tmp, self.to_json())


CONTRACT_SCHEMA_VERSION = "1.0"
_CONTRACT_MAJOR_VERSION = CONTRACT_SCHEMA_VERSION.split(".", 1)[0]
ARTIFACT_DESCRIPTOR_SUFFIX = ".artifact.json"
BUILD_MANIFEST_FILENAME = ".cxas-build-manifest.json"
BUILD_MARKER_FILE = ".cxas-build-output"
MANIFEST_LOCK_POLICY_KEY = "lock_policy"
# Key inside serialized ``lock_policy`` JSON object holding the boolean.
MANIFEST_LOCKED_KEY = "locked"
MANIFEST_MODEL_PINS_KEY = "model_pins"
DEPLOYMENTS_SEGMENT = "/deployments/"
VERSIONS_SEGMENT = "/versions/"
_CES_APP_LABELS = ("projects", "locations", "apps")
_DRAFT_LITERALS = frozenset({"-", "versions/-"})
_VER_LEAF_RE = re.compile(r"\A[^/\s]+\Z")
CHANNEL_PROFILE_TYPES: dict[str, str] = {
    "VOICE_TELEPHONY": "GOOGLE_TELEPHONY_PLATFORM",
    "CONTACT_CENTER": "CONTACT_CENTER_AS_A_SERVICE",
    "DIGITAL_APP": "WEB_UI",
    "WEB": "WEB_UI",
    "API": "API",
}
BUILD_TOKEN_RE = re.compile(r"@@([^@\s]+)@@")
BUILD_TAG_RE = re.compile(r"\{@(start|end)([A-Z][A-Za-z0-9]*)_([^}\r\n]+)\}")


def channel_slug(channel: str) -> str:
    """Return lowercase hyphenated slug for a channel/deployment key."""
    return channel.lower().replace("_", "-")


def is_valid_ces_app_name(name: str) -> bool:
    """Return ``True`` for ``projects/<p>/locations/<l>/apps/<a>``."""
    parts = name.split("/")
    ok = (
        len(parts) == 2 * len(_CES_APP_LABELS)
        and tuple(parts[::2]) == _CES_APP_LABELS
    )
    return ok and all(parts) and name.split() == [name]


def reject_draft_app_version(app_version: str) -> str:
    """Trim and reject draft version literals (``-`` / ``versions/-``)."""
    s = app_version.strip()
    if s in _DRAFT_LITERALS or s.endswith(f"{VERSIONS_SEGMENT}-"):
        raise ValueError(
            f"Refusing to pin --deployment to draft version '{s}'; "
            "CES serves the mutable draft at 'versions/-'. Pass "
            "--create-version to create a concrete immutable version first."
        )
    return s


def validate_pinnable_app_version(
    app_version: str | None, *, app_name: str | None = None
) -> str:
    """Return ``app_version`` when it names a concrete immutable version."""
    s = app_version.strip() if isinstance(app_version, str) else ""
    if not s:
        raise ValueError(
            "Cannot pin --deployment without a concrete app_version "
            "(pass --create-version, a non-empty --app-version "
            "'<app>/versions/<version_id>', or provide an artifact descriptor "
            "with a concrete app_version)."
        )
    s = reject_draft_app_version(s)
    prefix, sep, leaf = s.rpartition(VERSIONS_SEGMENT)
    if not sep and "/" not in s:
        raise ValueError(
            f"app_version '{s}' must be a full "
            "'<app>/versions/<version_id>' resource name (pass "
            "--create-version or --app-version with a full resource name)."
        )
    if not all((sep, _VER_LEAF_RE.match(leaf), is_valid_ces_app_name(prefix))):
        raise ValueError(
            f"Invalid app_version '{s}': expected "
            "'<app>/versions/<version_id>' with a single non-empty "
            "concrete version ID."
        )
    if app_name and prefix != app_name:
        raise ValueError(
            f"app_version '{s}' belongs to a different app than target "
            f"'{app_name}'."
        )
    return s


def artifact_descriptor_path(zip_path: Path | str) -> Path:
    """Return the sibling ``.artifact.json`` path for ``zip_path``."""
    return Path(zip_path).with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)


def is_build_output(app_dir: Path) -> bool:
    """Return True if ``app_dir`` holds a non-symlink build output marker."""
    marker = Path(app_dir) / BUILD_MARKER_FILE
    return marker.is_file() and not marker.is_symlink()


def _require_str(mapping: dict[str, Any], key: str, *, context: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val:
        raise ValueError(f"{context} requires a non-empty string '{key}'.")
    return val


def _require_bool(mapping: dict[str, Any], key: str, *, context: str) -> bool:
    val = mapping.get(key)
    if not isinstance(val, bool):
        raise ValueError(f"{context} requires a boolean '{key}'.")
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
    mapping: dict[str, Any], key: str, *, context: str
) -> str | None:
    val = mapping.get(key)
    if val is None:
        return None
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{context} '{key}' must be a non-empty string.")
    return val


@dataclass(frozen=True, kw_only=True)
class MemberSpec:
    """Identifies a built workspace member (profile, environment, channel)."""

    profile_id: str
    environment: str
    channel: str | None = None
    app_id: str | None = None
    deployment_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "profile_id": self.profile_id,
            "environment": self.environment,
        }
        if self.channel is not None:
            payload["channel"] = self.channel
        if self.app_id is not None:
            payload["app_id"] = self.app_id
        if self.deployment_id is not None:
            payload["deployment_id"] = self.deployment_id
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> MemberSpec:
        if not isinstance(data, dict):
            raise ValueError("Contract 'member' must be an object.")
        return cls(
            profile_id=_require_str(data, "profile_id", context="member"),
            environment=_require_str(data, "environment", context="member"),
            channel=_optional_str(data, "channel", context="member"),
            app_id=_optional_str(data, "app_id", context="member"),
            deployment_id=_optional_str(
                data, "deployment_id", context="member"
            ),
        )


@dataclass(frozen=True)
class PythonLibSummary:
    """How ``python_lib/`` was bundled (``BuildManifest.python_lib``).

    ``entrypoints`` maps app-relative entrypoint paths to embedded bundle
    bytes, sorted by path.
    """

    present: bool
    native_python_env: bool
    entrypoints: tuple[tuple[str, int], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "present": self.present,
            "native_python_env": self.native_python_env,
            "entrypoints": dict(self.entrypoints),
        }

    @classmethod
    def from_dict(cls, data: Any) -> PythonLibSummary:
        if not isinstance(data, dict):
            raise ValueError("Expected object for 'python_lib'.")
        entrypoints = data.get("entrypoints", {})
        if not isinstance(entrypoints, dict) or not all(
            isinstance(k, str) and type(v) is int and v >= 0
            for k, v in entrypoints.items()
        ):
            raise ValueError(
                "Expected object of non-negative integer byte counts for "
                "'python_lib.entrypoints'."
            )
        return cls(
            present=_require_bool(data, "present", context="python_lib"),
            native_python_env=_require_bool(
                data, "native_python_env", context="python_lib"
            ),
            entrypoints=tuple(sorted(entrypoints.items())),
        )


def _parse_manifest_deployments(raw_deps: Any) -> tuple[str, ...]:
    if raw_deps is None:
        return ()
    if isinstance(raw_deps, list) and all(
        isinstance(d, str) and d for d in raw_deps
    ):
        return tuple(raw_deps)
    raise ValueError(
        "Build manifest 'deployments' must be a list of non-empty strings."
    )


def _parse_manifest_lock_policy(raw_policy: Any) -> bool | None:
    if raw_policy is None:
        return None
    if not isinstance(raw_policy, dict) or not isinstance(
        raw_policy.get(MANIFEST_LOCKED_KEY), bool
    ):
        raise ValueError(
            f"Build manifest '{MANIFEST_LOCK_POLICY_KEY}' must be an object "
            f"with a boolean '{MANIFEST_LOCKED_KEY}' field."
        )
    return raw_policy[MANIFEST_LOCKED_KEY]


def _validate_manifest_deployments_tuple(deployments: Any) -> None:
    if not isinstance(deployments, tuple) or any(
        not isinstance(d, str) or not d for d in deployments
    ):
        raise ValueError(
            "Build manifest 'deployments' must be a tuple of non-empty strings."
        )


@dataclass(frozen=True)
class BuildManifest(_JsonContract):
    """Deterministic manifest emitted by ``cxas build`` into each member dir."""

    member: MemberSpec
    schema_version: str = CONTRACT_SCHEMA_VERSION
    deduped: bool | None = None
    bundle_sha256: str | None = None
    artifact_path: str | None = None
    deployments: tuple[str, ...] = ()
    python_lib: PythonLibSummary | None = None
    model_pins: dict[str, str] | None = None
    lock_policy: bool | None = None

    def _validate_core_fields(self) -> None:
        _validate_schema_version(self.schema_version, context="Build manifest")
        if self.deduped is not None and not isinstance(self.deduped, bool):
            raise ValueError("Build manifest 'deduped' must be a boolean.")
        for opt_str in ("bundle_sha256", "artifact_path"):
            val = getattr(self, opt_str)
            if val is not None and (not isinstance(val, str) or not val):
                raise ValueError(
                    f"Build manifest '{opt_str}' must be a non-empty string."
                )
        _validate_manifest_deployments_tuple(self.deployments)

    def __post_init__(self) -> None:
        self._validate_core_fields()
        if self.lock_policy is not None and not isinstance(
            self.lock_policy, bool
        ):
            raise ValueError(
                f"Build manifest '{MANIFEST_LOCK_POLICY_KEY}' must be a "
                "boolean."
            )
        if self.model_pins is not None:
            if not isinstance(self.model_pins, dict) or not all(
                isinstance(k, str) and k and isinstance(v, str) and v
                for k, v in self.model_pins.items()
            ):
                raise ValueError(
                    f"Build manifest '{MANIFEST_MODEL_PINS_KEY}' must be a "
                    "dict of non-empty strings."
                )
            object.__setattr__(self, "model_pins", dict(self.model_pins))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "member": self.member.to_dict(),
        }
        if self.deduped is not None:
            payload["deduped"] = self.deduped
        if self.bundle_sha256 is not None:
            payload["bundle_sha256"] = self.bundle_sha256
        if self.artifact_path is not None:
            payload["artifact_path"] = self.artifact_path
        if self.deployments:
            payload["deployments"] = list(self.deployments)
        if self.python_lib is not None:
            payload["python_lib"] = self.python_lib.to_dict()
        if self.model_pins is not None:
            payload[MANIFEST_MODEL_PINS_KEY] = dict(self.model_pins)
        if self.lock_policy is not None:
            payload[MANIFEST_LOCK_POLICY_KEY] = {
                MANIFEST_LOCKED_KEY: self.lock_policy
            }
        return payload

    @classmethod
    def from_dict(cls, data: Any) -> BuildManifest:
        if not isinstance(data, dict):
            raise ValueError("Build manifest root must be a JSON object.")
        deployments = _parse_manifest_deployments(data.get("deployments"))
        raw_python_lib = data.get("python_lib")
        return cls(
            schema_version=_validate_schema_version(
                data.get("schema_version"), context="Build manifest"
            ),
            member=MemberSpec.from_dict(data.get("member")),
            deduped=data.get("deduped"),
            bundle_sha256=data.get("bundle_sha256"),
            artifact_path=data.get("artifact_path"),
            deployments=deployments,
            python_lib=(
                None
                if raw_python_lib is None
                else PythonLibSummary.from_dict(raw_python_lib)
            ),
            model_pins=data.get(MANIFEST_MODEL_PINS_KEY),
            lock_policy=_parse_manifest_lock_policy(
                data.get(MANIFEST_LOCK_POLICY_KEY)
            ),
        )


@dataclass(frozen=True)
class ArtifactDescriptor(_JsonContract):
    """Metadata descriptor stored alongside a packaged ``.zip`` archive."""

    zip_sha256: str
    member: MemberSpec | None = None
    schema_version: str = CONTRACT_SCHEMA_VERSION
    app_version: str | None = None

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
        if self.app_version is not None:
            payload["app_version"] = self.app_version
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
            app_version=_optional_str(
                data, "app_version", context="Artifact descriptor"
            ),
        )
