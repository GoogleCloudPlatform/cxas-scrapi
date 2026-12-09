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

"""Strict JSON / YAML 1.2 config I/O helpers used by the build engine."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, NoReturn

import yaml

from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.utils.yaml_utils import YAML_EXTENSIONS, load_yaml_12

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "read_config_data",
    "read_json_strict",
    "read_json_text",
    "read_yaml_text",
    "write_config_data",
]


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key '{key}'")
        obj[key] = val
    return obj


def _reject_json_constant(val: str) -> NoReturn:
    raise ValueError(f"Out of range float values are not JSON compliant: {val}")


def read_json_text(path: Path, text: str) -> Any:
    """Parse strict JSON ``text`` read from ``path``."""
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    except ValueError as exc:
        raise BuildError(f"{path}: invalid JSON: {exc}") from exc


def read_json_strict(path: Path) -> Any:
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: invalid JSON: {exc}") from exc
    return read_json_text(path, text)


def read_yaml_text(path: Path, text: str) -> Any:
    """Parse YAML 1.2 ``text`` (unique keys) read from ``path``."""
    try:
        return load_yaml_12(text, unique_keys=True)
    except yaml.YAMLError as exc:
        raise BuildError(f"{path}: invalid YAML: {exc}") from exc


def read_config_data(path: Path) -> Any:
    """Read a JSON or YAML config file with strict parsing."""
    if path.suffix.lower() == ".json":
        return read_json_strict(path)
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: invalid YAML: {exc}") from exc
    return read_yaml_text(path, text)


def write_config_data(
    path: Path, data: Any, *, is_yaml: bool | None = None
) -> None:
    """Write ``data`` as YAML (for ``.yaml``/``.yml``) or strict UTF-8 JSON."""
    use_yaml = (
        is_yaml
        if is_yaml is not None
        else path.suffix.lower() in YAML_EXTENSIONS
    )
    if use_yaml:
        try:
            payload = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        except (TypeError, yaml.YAMLError) as exc:
            raise BuildError(f"{path}: cannot serialize YAML: {exc}") from exc
    else:
        try:
            payload = (
                json.dumps(data, indent=2, allow_nan=False, ensure_ascii=False)
                + "\n"
            )
        except (TypeError, ValueError) as exc:
            raise BuildError(f"{path}: cannot serialize JSON: {exc}") from exc
    try:
        path.write_text(payload, encoding="utf-8")
    except OSError as exc:
        raise BuildError(f"{path}: cannot write config: {exc}") from exc
