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


"""Strict file I/O primitives shared by ``cxas build`` lockfile tooling.

Every reader rejects symlinks and raises :class:`BuildGateError` (a
``ValueError``) with the offending path so CLI callers can report a single
actionable message instead of a traceback.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.utils.yaml_utils import YAML_EXTENSIONS, Yaml12SafeLoader

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "BuildGateError",
    "Lockfile",
    "NormalizedResource",
    "assert_safe_subpath",
    "load_json_dict_strict",
    "load_mapping_strict",
    "read_utf8_strict",
    "write_canonical_json",
]


class BuildGateError(ValueError):
    """Raised on invalid bundles, lockfiles, or lock gate inputs."""


@dataclass(frozen=True)
class NormalizedResource:
    """Canonical volatile-stripped representation of a single CES resource."""

    resource_id: str
    sha256: str
    normalized: str


@dataclass(frozen=True)
class Lockfile:
    """Parsed canonical ``<app>.lock.json`` lockfile."""

    schema_version: str
    app_id: str
    bundle_sha256: str
    resources: dict[str, NormalizedResource]


def assert_safe_subpath(path: Path, root: Path, *, label: str) -> None:
    """Reject symlinks and paths resolving outside ``root``."""
    if path.is_symlink():
        raise BuildGateError(f"Symlinks are not permitted in {label}: {path}")
    resolved_root = root.resolve()
    resolved = path.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise BuildGateError(
            f"Path escapes {label} root ({resolved_root}): {path}"
        )


def read_utf8_strict(path: Path, *, context: str = "file") -> str:
    """Reads a UTF-8 file, raising `BuildGateError` on I/O or decode errors."""
    if path.is_symlink():
        raise BuildGateError(f"Symlinks are not permitted in {context}: {path}")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildGateError(f"Failed to read {context} {path}: {exc}") from exc


def load_json_dict_strict(
    path: Path, *, context: str = "JSON file"
) -> dict[str, Any]:
    """Reads a JSON object (dict) from disk or raises `BuildGateError`."""
    raw_text = read_utf8_strict(path, context=context)
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise BuildGateError(
            f"Corrupt JSON in {context} {path}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise BuildGateError(
            f"Expected JSON object at root of {context} {path}, "
            f"got {type(data).__name__}."
        )
    return data


def _sanitize_yaml_value(value: Any, path: Path, context: str) -> Any:
    """Convert YAML dates to ISO strings and reject non-string keys."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, list):
        return [_sanitize_yaml_value(item, path, context) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise BuildGateError(
                    f"Non-string YAML key {key!r} in {context} {path}: "
                    "config mapping keys must be strings."
                )
            cleaned[key] = _sanitize_yaml_value(item, path, context)
        return cleaned
    raise BuildGateError(
        f"Unsupported YAML scalar type {type(value).__name__} in {context} "
        f"{path}."
    )


def load_mapping_strict(
    path: Path, *, context: str = "config file"
) -> dict[str, Any]:
    """Reads a JSON or YAML 1.2 mapping dict or raises BuildGateError."""
    if path.suffix.lower() in YAML_EXTENSIONS:
        raw_text = read_utf8_strict(path, context=context)
        try:
            data = yaml.load(raw_text, Loader=Yaml12SafeLoader)
        except yaml.YAMLError as exc:
            raise BuildGateError(
                f"Corrupt YAML in {context} {path}: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise BuildGateError(
                f"Expected mapping object at root of {context} {path}, "
                f"got {type(data).__name__}."
            )
        return _sanitize_yaml_value(data, path, context)
    return load_json_dict_strict(path, context=context)


def _assert_writable_file_target(path: Path) -> None:
    if path.is_symlink():
        raise BuildGateError(f"Refusing to write through symlink: {path}")
    if path.is_dir():
        raise BuildGateError(f"Refusing to write file over directory: {path}")


def write_canonical_json(path: Path, payload: dict[str, Any]) -> None:
    """Writes sorted, indented, newline-terminated UTF-8 JSON."""
    _assert_writable_file_target(path)
    try:
        rendered = (
            json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
    except (OSError, TypeError) as exc:
        raise BuildGateError(f"Failed to write JSON {path}: {exc}") from exc
