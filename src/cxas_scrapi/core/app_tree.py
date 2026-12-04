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

Used by ``core/packaging.py`` to enumerate category manifests,
discover and resolve manifest-relative file references inside the app root,
and tell OpenAPI schema documents apart from tool/toolset manifests.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import json
import posixpath
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from google.cloud.ces_v1beta import types as ces_types

from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME
from cxas_scrapi.utils.env_vars import ENV_VAR_PLACEHOLDER
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    load_config_text,
    resolve_confined_path,
)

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
_CALLBACK_LIST_KEYS: tuple[str, ...] = (
    "beforeAgentCallbacks",
    "before_agent_callbacks",
    "afterAgentCallbacks",
    "after_agent_callbacks",
    "beforeModelCallbacks",
    "before_model_callbacks",
    "afterModelCallbacks",
    "after_model_callbacks",
    "beforeToolCallbacks",
    "before_tool_callbacks",
    "afterToolCallbacks",
    "after_tool_callbacks",
)
_GUARDRAIL_CALLBACK_KEYS: tuple[str, ...] = (
    "beforeAgentCallback",
    "before_agent_callback",
    "afterAgentCallback",
    "after_agent_callback",
    "beforeModelCallback",
    "before_model_callback",
    "afterModelCallback",
    "after_model_callback",
    "beforeToolCallback",
    "before_tool_callback",
    "afterToolCallback",
    "after_tool_callback",
)
_FILE_REF_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".txt",
    ".md",
    ".yaml",
    ".yml",
    ".json",
)
_PYTHON_REF_EXTENSIONS: tuple[str, ...] = (".py",)
_INLINE_PROSE_PATH_ANCHORS: tuple[str, ...] = (
    " /",
    " ./",
    " ../",
    " ~/",
    " \\",
    " .\\",
    " ..\\",
)


def _find_child_manifest(child: Path) -> tuple[str, Path] | None:
    if child.is_dir():
        for ext in CONFIG_EXTENSIONS:
            candidate = child / f"{child.name}{ext}"
            if candidate.is_file():
                return (child.name, candidate)
        return None
    if child.is_file() and child.suffix in CONFIG_EXTENSIONS and child.stem:
        return (child.stem, child)
    return None


def iter_category_manifests(
    app_dir: Path, category: str
) -> list[tuple[str, Path]]:
    """Return ``(entry_stem, manifest_path)`` under ``<app_dir>/<category>``."""
    cat_dir = app_dir / category
    if not cat_dir.is_dir():
        return []
    manifests: list[tuple[str, Path]] = []
    for child in sorted(cat_dir.iterdir()):
        found = _find_child_manifest(child)
        if found is not None:
            manifests.append(found)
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


def _resolve_manifest_rel_norm(
    root: Path, manifest_dir: Path | None, ref: str
) -> str | None:
    if manifest_dir is None:
        return None
    with contextlib.suppress(ValueError):
        return _normalize_manifest_rel(manifest_dir.relative_to(root), ref)
    return None


def _try_resolve_existing(
    root: Path, rel: str, label: str, *, ignore_name_too_long: bool = False
) -> Path | None:
    try:
        candidate = resolve_confined_path(root, rel, label=label)
        return candidate if candidate.is_file() else None
    except OSError as exc:
        if ignore_name_too_long and exc.errno == errno.ENAMETOOLONG:
            return None
        raise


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
    strict confinement inside ``root`` (allowing symlinks only when their
    resolved targets remain inside ``root``).
    """
    is_direct = _is_direct_confined_rel(ref)
    if is_direct and (
        found := _try_resolve_existing(
            root, ref, label, ignore_name_too_long=not required
        )
    ):
        return found
    manifest_norm = _resolve_manifest_rel_norm(root, manifest_dir, ref)
    if manifest_norm is not None:
        if found := _try_resolve_existing(
            root, manifest_norm, label, ignore_name_too_long=not required
        ):
            return found
    elif reject_escape and not is_direct:
        ctx = f" in '{label}'" if label else ""
        raise ValueError(
            f"Referenced {kind} '{ref}'{ctx} escapes app directory."
        )
    if required:
        ctx = f" in '{label}'" if label else ""
        raise ValueError(f"Referenced {kind} '{ref}'{ctx} was not found.")
    return None


def parse_openapi_schema_file_ref(val: Any) -> str | None:
    """Return a cleaned OpenAPI schema file path ref, or ``None`` for
    non-strings, inline specs, URLs, or ``$env_var`` placeholders."""
    if not isinstance(val, str) or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val
    ):
        return None
    stripped = val.strip()
    if not stripped or ENV_VAR_PLACEHOLDER in stripped:
        return None
    if ":" in stripped or stripped.startswith(("{", "[")):
        return None
    return stripped


def _extract_openapi_from_section(oa: dict[str, Any]) -> str | None:
    for schema_key in _OPENAPI_SCHEMA_KEYS:
        if schema_key not in oa:
            continue
        return parse_openapi_schema_file_ref(oa.get(schema_key))
    return None


def extract_openapi_schema_file_ref(data: dict[str, Any]) -> str | None:
    """Extract a file-path OpenAPI schema ref from a tool/toolset mapping."""
    for oa_key in _OPENAPI_SECTIONS:
        oa = data.get(oa_key)
        if not isinstance(oa, dict):
            continue
        ref = _extract_openapi_from_section(oa)
        if ref is not None:
            return ref
    return None


def _is_path_like_expr(expr: ast.expr) -> bool:
    stack: list[ast.expr] = [expr]
    while stack:
        match stack.pop():
            case ast.Name() | ast.Constant(value=int() | float() | None):
                continue
            case (
                ast.Attribute(value=inner)
                | ast.UnaryOp(op=ast.USub(), operand=inner)
            ):
                stack.append(inner)
            case ast.BinOp(
                left=left, op=ast.Div() | ast.Sub() | ast.Add(), right=right
            ):
                stack.extend((left, right))
            case ast.Call(func=ast.Name(), args=[arg], keywords=[]):
                stack.append(arg)
            case _:
                return False
    return True


def _is_inline_python_statement(code: str) -> bool:
    if code.lstrip().startswith("#"):
        return True
    try:
        tree = ast.parse(f"async def _():\n    {code}\n")
    except (SyntaxError, ValueError, RecursionError):
        return False
    match tree.body:
        case [ast.AsyncFunctionDef(body=[ast.Expr(value=expr)])]:
            if "#" in code or (
                " - " in code and "/" not in code and "\\" not in code
            ):
                return True
            return not _is_path_like_expr(expr)
        case _:
            return True


def _is_file_path_ref(value: Any, *, is_code: bool = False) -> bool:
    cleaned = parse_openapi_schema_file_ref(value)
    if cleaned is None or cleaned != value:
        return False
    if any(anchor in cleaned for anchor in _INLINE_PROSE_PATH_ANCHORS):
        return False
    if is_code:
        return cleaned.lower().endswith(_PYTHON_REF_EXTENSIONS)
    return cleaned.lower().endswith(_FILE_REF_EXTENSIONS)


def _callback_python_code(cb: Any) -> tuple[str, str, bool] | None:
    if not isinstance(cb, dict):
        return None
    code = cb.get("pythonCode") or cb.get("python_code")
    if not _is_file_path_ref(code, is_code=True):
        return None
    return (code, "pythonCode file", not _is_inline_python_statement(code))


def _extract_app_refs(data: dict[str, Any]) -> list[tuple[str, str, bool]]:
    val = data.get("globalInstruction") or data.get("global_instruction")
    return [(val, "file", False)] if _is_file_path_ref(val) else []


def _extract_agent_refs(data: dict[str, Any]) -> list[tuple[str, str, bool]]:
    refs: list[tuple[str, str, bool]] = []
    inst = data.get("instruction")
    if _is_file_path_ref(inst):
        refs.append((inst, "file", False))
    for cb_key in _CALLBACK_LIST_KEYS:
        cb_list = data.get(cb_key)
        if not isinstance(cb_list, list):
            continue
        refs.extend(
            ref
            for cb in cb_list
            if (ref := _callback_python_code(cb)) is not None
        )
    return refs


def _extract_guardrail_refs(
    data: dict[str, Any],
) -> list[tuple[str, str, bool]]:
    cb_container = data.get("codeCallback") or data.get("code_callback")
    if not isinstance(cb_container, dict):
        return []
    return [
        ref
        for cb_key in _GUARDRAIL_CALLBACK_KEYS
        if (ref := _callback_python_code(cb_container.get(cb_key))) is not None
    ]


def _extract_tool_refs(data: dict[str, Any]) -> list[tuple[str, str, bool]]:
    refs: list[tuple[str, str, bool]] = []
    openapi_ref = extract_openapi_schema_file_ref(data)
    if openapi_ref is not None:
        refs.append((openapi_ref, "OpenAPI schema", True))
    py_fn = data.get("pythonFunction") or data.get("python_function")
    if (cb_ref := _callback_python_code(py_fn)) is not None:
        refs.append(cb_ref)
    return refs


def _extract_toolset_refs(data: dict[str, Any]) -> list[tuple[str, str, bool]]:
    openapi_ref = extract_openapi_schema_file_ref(data)
    return (
        [(openapi_ref, "OpenAPI schema", True)]
        if openapi_ref is not None
        else []
    )


_CATEGORY_REF_EXTRACTORS = {
    "app": _extract_app_refs,
    "agents": _extract_agent_refs,
    "guardrails": _extract_guardrail_refs,
    "tools": _extract_tool_refs,
    "toolsets": _extract_toolset_refs,
}


def extract_manifest_file_refs(
    category: str, data: dict[str, Any]
) -> list[tuple[str, str, bool]]:
    """Return ``(ref, kind, required)`` file references from a manifest dict."""
    extractor = _CATEGORY_REF_EXTRACTORS.get(category)
    return extractor(data) if extractor is not None else []


def is_openapi_schema_document(data: Any) -> bool:
    """Return True if ``data`` is an OpenAPI/Swagger document, not a resource.

    The top level must have ``openapi`` or ``swagger`` and none of the
    tool/toolset manifest keys (display names or tool/toolset bodies).
    """
    return (
        isinstance(data, dict)
        and not any(
            k in data for k in (*_RESOURCE_MANIFEST_KEYS, *TOOL_NAME_CONTAINERS)
        )
        and any(k in data for k in _OPENAPI_DOCUMENT_KEYS)
    )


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


def is_hidden_app_rel_path(rel: Path) -> bool:
    """Return True if ``rel`` hits a dot path outside allowlisted roots."""
    if rel.as_posix() == BUILD_MANIFEST_FILENAME:
        return False
    parts = rel.parts
    if len(parts) >= 2 and parts[:2] == (".github", "workflows"):
        parts = parts[2:]
    return any(p.startswith(".") for p in parts)


def _reject_dot_segment(ref: str, kind: str, rel_label: str) -> None:
    parts = PurePosixPath(ref.replace("\\", "/")).parts
    if any(p.startswith(".") and p not in (".", "..") for p in parts):
        raise ValueError(
            f"Referenced {kind} '{ref}' in '{rel_label}' cannot reference "
            "hidden dotfiles or dot-directories."
        )


def resolve_visible_manifest_ref(
    app_dir: Path,
    manifest_rel: Path,
    ref: str,
    kind: str,
    *,
    required: bool,
) -> Path | None:
    """Resolve a confined, non-hidden manifest file reference."""
    rel_label = manifest_rel.as_posix()
    # Reject required dotfile refs upfront (before not-found); defer optional
    # refs until resolved so inline prose like "plain text/.txt" passes.
    if required:
        _reject_dot_segment(ref, kind, rel_label)
    resolved = resolve_confined_manifest_ref(
        app_dir,
        ref,
        app_dir / manifest_rel.parent,
        label=rel_label,
        kind=kind,
        required=required,
        reject_escape=True,
    )
    if resolved is None:
        return None
    if not required:
        _reject_dot_segment(ref, kind, rel_label)
    rel_target = resolved.resolve().relative_to(app_dir)
    if is_hidden_app_rel_path(rel_target):
        raise ValueError(
            f"Referenced {kind} '{ref}' in '{rel_label}' resolves to hidden "
            f"dot path '{rel_target.as_posix()}'."
        )
    return resolved


def resolve_confined_app_entry(path: Path, app_dir: Path, label: str) -> Path:
    """Resolve ``path`` and verify any symlink stays confined in ``app_dir``."""
    if not path.is_symlink():
        return path
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"Invalid symlink in {label} (broken or loop): {path}"
        ) from exc
    if not target.is_relative_to(app_dir):
        raise ValueError(f"Symlink in {label} escapes app directory: {path}")
    if is_hidden_app_rel_path(target.relative_to(app_dir)):
        raise ValueError(f"Symlink in {label} targets hidden dot path: {path}")
    return target


def resolve_app_root_entry(
    app_dir: Path, root_name: str
) -> tuple[Path, Path] | None:
    """Resolve a top-level archive root path and its confined target."""
    cur = app_dir
    for part in PurePosixPath(root_name).parts:
        cur = cur / part
        if cur.is_symlink():
            resolve_confined_app_entry(cur, app_dir, "archive source")
        elif not cur.exists():
            return None
    target = resolve_confined_app_entry(cur, app_dir, "archive source")
    return cur, target


def load_manifest_mapping(path: Path) -> dict[str, Any] | None:
    """Load a YAML 1.2 / JSON manifest file as a dict, or None if unreadable."""
    if path.suffix.lower() not in CONFIG_EXTENSIONS:
        return None
    try:
        # Read-only inspection uses YAML 1.2 boolean rules so unquoted values
        # like `openApiSchema: NO` are discovered as strings, not `False`.
        data = load_config_text(
            path, path.read_text(encoding="utf-8"), yaml12=True
        )
    except _CONFIG_IO_ERRORS:
        return None
    return data if isinstance(data, dict) else None


def resolve_strict_path(
    path: Path, *, missing_label: str, invalid_label: str
) -> Path:
    """Resolve an existing filesystem path with normalized error types."""
    try:
        return Path(path).resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"{missing_label} not found: {path}") from exc
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Invalid {invalid_label} path: {path}") from exc


def resolve_app_dir(app_dir: Path) -> Path:
    """Resolve ``app_dir`` and confirm it contains a recognized app manifest."""
    resolved = resolve_strict_path(
        app_dir, missing_label="App directory", invalid_label="app_dir"
    )
    if not resolved.is_dir():
        raise FileNotFoundError(f"App directory not found: {resolved}")
    for name in APP_CONFIG_FILENAMES:
        candidate = resolved / name
        if candidate.is_symlink():
            resolve_confined_app_entry(candidate, resolved, "archive source")
    if not any((resolved / name).is_file() for name in APP_CONFIG_FILENAMES):
        names = ", ".join(APP_CONFIG_FILENAMES)
        raise ValueError(
            f"No recognized app manifest ({names}) found in {resolved}."
        )
    return resolved
