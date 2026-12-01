# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Read-only helpers for walking an exported CES app directory tree.

Used by ``core/packaging.py`` and ``build/`` to enumerate category manifests,
resolve manifest-relative file references inside the app root, and tell
OpenAPI schema documents apart from tool/toolset manifests.
"""

from __future__ import annotations

import contextlib
import json
import posixpath
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from google.cloud.ces_v1beta import types as ces_types

from cxas_scrapi.utils.yaml_utils import (
    CONFIG_EXTENSIONS,
    load_config_text,
    resolve_confined_path,
)

ENV_VAR_PLACEHOLDER = "$env_var"

_CONFIG_IO_ERRORS = (
    OSError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    yaml.YAMLError,
)

# Top-level keys of an OpenAPI/Swagger document.
_OPENAPI_DOCUMENT_KEYS: tuple[str, ...] = ("openapi", "swagger")
# Top-level keys that mark a mapping as a tool/toolset manifest: display names
# plus every ``Tool.tool_type`` / ``Toolset.toolset_type`` oneof body
# (snake_case and camelCase).
_RESOURCE_MANIFEST_KEYS: frozenset[str] = frozenset(
    {"displayName", "display_name"}
    | {
        name
        for descriptor in (
            ces_types.Tool.pb().DESCRIPTOR,
            ces_types.Toolset.pb().DESCRIPTOR,
        )
        for oneof in descriptor.oneofs
        for proto_field in oneof.fields
        for name in (proto_field.name, proto_field.camelcase_name)
    }
)

TOOL_NAME_CONTAINERS: tuple[str, ...] = (
    "openApiTool",
    "open_api_tool",
    "connectorTool",
    "connector_tool",
    "mcpTool",
    "mcp_tool",
    "dataStoreTool",
    "data_store_tool",
    "fileSearchTool",
    "file_search_tool",
    "remoteAgentTool",
    "remote_agent_tool",
    "applicationIntegrationTool",
    "application_integration_tool",
    "enterpriseAgentTool",
    "enterprise_agent_tool",
    "googleSearchTool",
    "google_search_tool",
    "pythonFunction",
    "python_function",
    "clientFunction",
    "client_function",
    "widgetTool",
    "widget_tool",
    "agentTool",
    "agent_tool",
    "systemTool",
    "system_tool",
)

_OPENAPI_SECTIONS: tuple[str, ...] = (
    "openApiTool",
    "open_api_tool",
    "openApiToolset",
    "open_api_toolset",
)
_OPENAPI_SCHEMA_KEYS: tuple[str, ...] = ("openApiSchema", "open_api_schema")


def iter_category_manifests(
    app_dir: Path, category: str
) -> list[tuple[str, Path]]:
    """Return ``(entry_stem, manifest_path)`` under ``<app_dir>/<category>``."""
    cat_dir = app_dir / category
    if not cat_dir.is_dir():
        return []
    manifests: list[tuple[str, Path]] = []
    for child in sorted(cat_dir.iterdir()):
        if child.is_dir():
            for ext in CONFIG_EXTENSIONS:
                candidate = child / f"{child.name}{ext}"
                if candidate.is_file():
                    manifests.append((child.name, candidate))
                    break
        elif (
            child.is_file() and child.suffix in CONFIG_EXTENSIONS and child.stem
        ):
            manifests.append((child.stem, child))
    return manifests


def _is_direct_confined_rel(ref: str) -> bool:
    norm = ref.replace("\\", "/")
    return bool(norm) and not (
        Path(ref).is_absolute()
        or norm.startswith("/")
        or ".." in PurePosixPath(norm).parts
    )


def _normalize_manifest_rel(manifest_rel_dir: Path, ref: str) -> str | None:
    """Resolve relative ``ref`` against ``manifest_rel_dir`` if confined."""
    norm = ref.replace("\\", "/")
    if not norm or Path(ref).is_absolute() or norm.startswith("/"):
        return None
    base = manifest_rel_dir.as_posix()
    joined = posixpath.normpath(f"{base}/{norm}" if base != "." else norm)
    if joined in ("", ".", "..") or joined.startswith("../"):
        return None
    return joined


def resolve_confined_manifest_ref(
    root: Path,
    ref: str,
    manifest_dir: Path | None = None,
    *,
    label: str = "",
    kind: str = "file",
    required: bool = False,
    reject_escape: bool = False,
) -> Path | None:
    """Resolve a manifest file ref app-root-first, then manifest-relative.

    Normalizes ``..`` segments relative to ``manifest_dir`` while enforcing
    strict confinement inside ``root`` and rejecting symlinks along the path.
    """
    is_direct = _is_direct_confined_rel(ref)
    if is_direct:
        direct = resolve_confined_path(root, ref, label=label)
        if direct.is_file():
            return direct
    manifest_norm: str | None = None
    if manifest_dir is not None:
        with contextlib.suppress(ValueError):
            manifest_norm = _normalize_manifest_rel(
                manifest_dir.relative_to(root), ref
            )
    if manifest_norm is not None:
        nested = resolve_confined_path(root, manifest_norm, label=label)
        if nested.is_file():
            return nested
    elif reject_escape and not is_direct:
        ctx = f" in '{label}'" if label else ""
        raise ValueError(
            f"Referenced {kind} '{ref}'{ctx} escapes app directory."
        )
    if required:
        ctx = f" in '{label}'" if label else ""
        raise ValueError(f"Referenced {kind} '{ref}'{ctx} was not found.")
    return None


def parse_openapi_schema_file_ref(val: object) -> str | None:
    """Return a cleaned OpenAPI schema file path ref, or ``None`` for
    non-strings, inline specs, URLs, or ``$env_var`` placeholders."""
    if not isinstance(val, str) or any(c in val for c in "\n\r\t"):
        return None
    stripped = val.strip()
    # Spaces are legal in file names ("schemas/Order API.yaml"); inline
    # specs are still rejected via newlines, ':' and leading '{' / '['.
    if not stripped or ENV_VAR_PLACEHOLDER in stripped:
        return None
    if ":" in stripped or stripped.startswith(("{", "[")):
        return None
    return stripped


def extract_openapi_schema_file_ref(data: dict[str, Any]) -> str | None:
    """Extract a file-path OpenAPI schema ref from a tool/toolset mapping."""
    for oa_key in _OPENAPI_SECTIONS:
        oa = data.get(oa_key)
        if not isinstance(oa, dict):
            continue
        for schema_key in _OPENAPI_SCHEMA_KEYS:
            if schema_key in oa:
                ref = parse_openapi_schema_file_ref(oa.get(schema_key))
                if ref is not None:
                    return ref
                break
    return None


def is_openapi_schema_document(data: object) -> bool:
    """Return True if ``data`` is an OpenAPI/Swagger document, not a resource.

    The top level must have ``openapi`` or ``swagger`` and none of the
    tool/toolset manifest keys (display names or tool/toolset bodies).
    """
    if not isinstance(data, dict):
        return False
    if any(
        k in data for k in (*_RESOURCE_MANIFEST_KEYS, *TOOL_NAME_CONTAINERS)
    ):
        return False
    return any(k in data for k in _OPENAPI_DOCUMENT_KEYS)


def is_openapi_schema_file(path: Path, *, yaml12: bool = False) -> bool:
    """``is_openapi_schema_document`` for a file; unreadable or unparsable
    files are not treated as schema documents.
    """
    try:
        data = load_config_text(
            path, path.read_text(encoding="utf-8"), yaml12=yaml12
        )
    except _CONFIG_IO_ERRORS:
        return False
    return is_openapi_schema_document(data)
