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

"""Canonical lockfiles, 3-way CES drift/conflict engine, and pre-push gate."""

from __future__ import annotations

import ast
import difflib
import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from google.cloud.ces_v1beta import types as ces_types
from google.protobuf.descriptor import Descriptor, FieldDescriptor

from cxas_scrapi.build.bundle_io import (
    BuildGateError,
    DriftGateError,
    DriftReport,
    Lockfile,
    NormalizedResource,
    ResourceDrift,
    assert_safe_subpath,
    load_json_dict_strict,
    load_mapping_strict,
    read_utf8_strict,
    write_canonical_json,
    write_canonical_mapping,
)
from cxas_scrapi.core.python_bundler import (
    BundleDigestMismatchError,
    PythonBundlerError,
    _bundle_digest,
    _compile_python_source,
    _compute_dependency_closure,
    _extract_valid_bundle_header_digest,
    _load_available_modules,
    _remove_nodes_from_source,
    _scan_bundle_ast,
    _topo_sort_modules,
    _verify_bundle_node,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

# Shared dual-casing schema field constants (camelCase, snake_case).
_CREATE_TIME_KEYS = ("createTime", "create_time")
_UPDATE_TIME_KEYS = ("updateTime", "update_time")
_DISPLAY_NAME_KEYS = ("displayName", "display_name")
_CHILD_AGENTS_KEYS = ("childAgents", "child_agents")
_VARIABLE_DECLARATIONS_KEYS = ("variableDeclarations", "variable_declarations")
_LOGGING_SETTINGS_KEYS = ("loggingSettings", "logging_settings")
_CONVERSATION_LOGGING_KEYS = (
    "conversationLoggingSettings",
    "conversation_logging_settings",
)
_RETENTION_WINDOW_KEYS = ("retentionWindow", "retention_window")
_DATA_STORE_SETTINGS_KEYS = ("dataStoreSettings", "data_store_settings")
_OPEN_API_TOOL_KEYS = ("openApiTool", "open_api_tool")
_OPEN_API_TOOLSET_KEYS = ("openApiToolset", "open_api_toolset")
_OPEN_API_SCHEMA_FIELD_KEYS = ("openApiSchema", "open_api_schema")
_PYTHON_FUNCTION_KEYS = ("pythonFunction", "python_function")
_DEFAULT_RETENTION_WINDOW = "31536000s"

_CATEGORY_OPENAPI_SPEC: dict[str, tuple[tuple[str, ...], str]] = {
    "tools": (_OPEN_API_TOOL_KEYS, "open_api_tool"),
    "toolsets": (_OPEN_API_TOOLSET_KEYS, "open_api_toolset"),
}
_RESOURCE_DESCRIPTORS: dict[str, Descriptor] = {
    "app": ces_types.App.pb().DESCRIPTOR,
    "agents": ces_types.Agent.pb().DESCRIPTOR,
    "tools": ces_types.Tool.pb().DESCRIPTOR,
    "toolsets": ces_types.Toolset.pb().DESCRIPTOR,
    "guardrails": ces_types.Guardrail.pb().DESCRIPTOR,
}
_ARBITRARY_KEY_PROTOS: frozenset[str] = frozenset(
    {
        "google.protobuf.Struct",
        "google.protobuf.Value",
        "google.protobuf.ListValue",
    }
)

# Lockfile JSON field constants.
LOCKFILE_SCHEMA_VERSION = "1.0"
_KEY_APP_ID = "app_id"
_KEY_BUNDLE_SHA256 = "bundle_sha256"
_KEY_RESOURCES = "resources"
_KEY_SCHEMA_VERSION = "schema_version"
_KEY_SHA256 = "sha256"
_KEY_NORMALIZED = "normalized"
_KEY_ACCEPTED_FROM_LIVE = "accepted_from_live"

VOLATILE_JSON_KEYS: frozenset[str] = frozenset(
    {"uuid", "uid", "etag", *_CREATE_TIME_KEYS, *_UPDATE_TIME_KEYS}
)

# CES returns these reference lists sorted alphabetically on export, so their
# order carries no meaning across a CES round trip.
ORDER_INSENSITIVE_STRING_LIST_KEYS: frozenset[str] = frozenset(
    {"tools", *_CHILD_AGENTS_KEYS, "guardrails", "toolsets"}
)
# Lists of objects identified by their `name` that CES re-orders on export.
NAME_KEYED_LIST_KEYS: frozenset[str] = frozenset(_VARIABLE_DECLARATIONS_KEYS)
# app.json keys that describe the CES control plane rather than bundle content:
# `displayName` is chosen at push time (`cxas push --display-name`); `locked`
# is never present in a CES export (GetApp reports it, the export omits it) and
# is applied by `cxas push` via UpdateApp after import (the env manifest's
# `locked:` declares it in the built app.json).
APP_CONTROL_PLANE_KEYS: frozenset[str] = frozenset(
    {*_DISPLAY_NAME_KEYS, "locked"}
)
# Values CES adds server-side when a bundle does not set them. A key is
# ignored only when its normalized value equals the server default, so a real
# override (e.g. a shorter retention window) still reads as drift.
CES_SERVER_DEFAULT_APP_VALUES: dict[str, Any] = {
    "loggingSettings": {
        "conversationLoggingSettings": {
            "retentionWindow": _DEFAULT_RETENTION_WINDOW
        }
    },
    "logging_settings": {
        "conversation_logging_settings": {
            "retention_window": _DEFAULT_RETENTION_WINDOW
        }
    },
}
# CES replaces OpenAPI `servers[].url` with this placeholder on export and
# moves the concrete URL into environment.json (`tools.<name>.openApiTool.url`).
CES_ENV_VAR_PLACEHOLDER = "$env_var"
_OPENAPI_SERVER_URL_RE = re.compile(r"^(\s*-\s*url:\s*)\S.*$")
_OPENAPI_SERVER_BLOCK_URL_RE = re.compile(r"^(\s*(?:-\s*)?url:\s*)\S.*$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_CONFIG_EXTS = (".json", ".yaml", ".yml")
_YAML_EXTS = frozenset({".yaml", ".yml"})
_OPENAPI_SCHEMA_FILENAMES_ORDERED = (
    "open_api_schema.yaml",
    "open_api_schema.yml",
)
_OPENAPI_SCHEMA_FILENAMES = frozenset(_OPENAPI_SCHEMA_FILENAMES_ORDERED)
_RESOURCE_CATEGORIES = ("agents", "tools", "guardrails", "toolsets")

DriftStatus = Literal["CLEAN", "DRIFT", "ORPHAN", "CONFLICT"]
ResolutionMode = Literal["accept-live", "force-ours"]
_EditSpan = tuple[int, int, list[str]]


def _get_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first present value for any casing in ``keys``, else None."""
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _paths_overlap(a: Path, b: Path) -> bool:
    """Return True if ``a`` and ``b`` are equal or nested inside each other."""
    ra, rb = a.resolve(), b.resolve()
    return ra == rb or ra in rb.parents or rb in ra.parents


def _reject_symlink(path: Path, *, label: str) -> None:
    if path.is_symlink():
        raise BuildGateError(f"Symlinks are not permitted in {label}: {path}")


def _find_config_file(
    directory: Path,
    stem: str,
    root: Path,
    *,
    fallback_any: bool = False,
    exclude_names: frozenset[str] = frozenset(),
    label: str = "app bundle",
) -> Path | None:
    """Locate ``<stem>.{json,yaml,yml}`` (or fallback config) safely."""
    for ext in _CONFIG_EXTS:
        cand = directory / f"{stem}{ext}"
        _reject_symlink(cand, label=label)
        if cand.is_file():
            assert_safe_subpath(cand, root, label=label)
            return cand
    if not fallback_any:
        return None
    return _find_fallback_config_file(
        directory, root, exclude_names=exclude_names, label=label
    )


def _find_fallback_config_file(
    directory: Path,
    root: Path,
    *,
    exclude_names: frozenset[str],
    label: str,
) -> Path | None:
    for ext in _CONFIG_EXTS:
        for cand in sorted(directory.glob(f"*{ext}")):
            if cand.name in exclude_names:
                continue
            _reject_symlink(cand, label=label)
            if cand.is_file():
                assert_safe_subpath(cand, root, label=label)
                return cand
    return None


def _validate_safe_identifier(value: str, *, label: str) -> str:
    """Validate an app_id or resource_id against traversal/flag injection."""
    if not isinstance(value, str) or not value.strip():
        raise BuildGateError(f"Invalid empty {label}.")
    posix = PurePosixPath(value)
    if (
        "\\" in value
        or value.startswith(("/", "-"))
        or "\x00" in value
        or posix.is_absolute()
        or ".." in posix.parts
    ):
        raise BuildGateError(
            f"Unsafe {label} {value!r}: path traversal or leading '-' is "
            "not permitted."
        )
    if any(
        part in {"", ".", ".."} or (len(part) >= 2 and part[1] == ":")
        for part in posix.parts
    ):
        raise BuildGateError(
            f"Unsafe {label} {value!r}: must be a clean relative identifier."
        )
    return value


def _walk_safe_py_files(entry: Path, root: Path) -> list[Path]:
    """Return sorted `.py` files under ``entry``, rejecting any symlinks."""
    py_files: list[Path] = []
    for cur_root, dirs, files in os.walk(entry, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs if d != "__pycache__" and not d.startswith(".")
        )
        for d in dirs:
            assert_safe_subpath(Path(cur_root) / d, root, label="app bundle")
        for fname in sorted(files):
            if fname.startswith("."):
                continue
            fpath = Path(cur_root) / fname
            assert_safe_subpath(fpath, root, label="app bundle")
            if fname.endswith(".py"):
                py_files.append(fpath)
    return sorted(py_files)


def _inspect_unbundled_entrypoint(
    raw_py: str, ep: Path, app_dir: Path
) -> tuple[str, str | None, dict[str, str], set[str]]:
    available_modules, _, packages = _load_available_modules(app_dir)
    if not available_modules:
        return raw_py, None, {}, set()
    try:
        _compile_python_source(raw_py, str(ep))
    except (SyntaxError, ValueError) as exc:
        raise PythonBundlerError(
            f"Entrypoint {ep} is not valid Python: {exc}"
        ) from exc
    closure = _compute_dependency_closure(raw_py, available_modules, packages)
    if not closure:
        return raw_py, None, {}, set()
    subset = {m: available_modules[m] for m in closure}
    sorted_mods = _topo_sort_modules(subset, packages)
    return raw_py, _bundle_digest(sorted_mods), subset, packages & closure


def inspect_entrypoint_bundle(
    raw_py: str,
    ep: Path | None = None,
    *,
    app_dir: Path | None = None,
) -> tuple[str, str | None, dict[str, str], set[str]]:
    """Inspect a callback/tool entrypoint for shared ``python_lib`` modules.

    Returns ``(clean_source, bundle_digest, modules_map, package_names)``.
    For bundled entrypoints, validates and strips the AST bundle block; for
    unbundled entrypoints (e.g. ``--native-python-env``), hashes the matching
    ``python_lib`` closure under ``app_dir`` so both modes match.
    """
    ep_path = ep if ep is not None else Path("<entrypoint>")
    scan = _scan_bundle_ast(raw_py, ep_path)
    if scan.error is not None:
        raise BundleDigestMismatchError(scan.error)
    if scan.bundle_nodes:
        node = scan.bundle_nodes[0]
        parsed_modules, packages = _verify_bundle_node(raw_py, node, ep_path)
        digest = _extract_valid_bundle_header_digest(node)
        clean_py = _remove_nodes_from_source(raw_py, (node,))
        return clean_py, digest, parsed_modules, packages
    if app_dir is None:
        return raw_py, None, {}, set()
    return _inspect_unbundled_entrypoint(raw_py, ep_path, app_dir)


def _is_proto3_default(value: Any) -> bool:
    """True for values CES (proto3 JSON) omits on export: false/null/[]/{}."""
    if value is False or value is None:
        return True
    return isinstance(value, (list, dict)) and not value


def _sort_name_keyed(items: list[Any]) -> list[Any]:
    if all(
        isinstance(i, dict) and isinstance(i.get("name"), str) for i in items
    ):
        return sorted(items, key=lambda i: i["name"])
    return items


def _should_strip_name_key(
    value: Any, *, is_root: bool, has_display_name: bool
) -> bool:
    if is_root or has_display_name:
        return True
    return (
        isinstance(value, str)
        and value.startswith("projects/")
        and "/apps/" in value
    )


def _lookup_proto_field(
    descriptor: Descriptor | None, key: str
) -> FieldDescriptor | None:
    if descriptor is None or descriptor.full_name in _ARBITRARY_KEY_PROTOS:
        return None
    return descriptor.fields_by_name.get(
        key
    ) or descriptor.fields_by_camelcase_name.get(key)


def _child_message_info(
    field: FieldDescriptor | None,
) -> tuple[Descriptor | None, bool]:
    """Return ``(child_descriptor, is_map_field)`` for a protobuf field."""
    if field is None or field.type != FieldDescriptor.TYPE_MESSAGE:
        return None, False
    msg_desc = field.message_type
    if msg_desc is None:
        return None, False
    if not msg_desc.GetOptions().map_entry:
        return msg_desc, False
    val_field = msg_desc.fields_by_name.get("value")
    val_desc = (
        val_field.message_type
        if val_field is not None
        and val_field.type == FieldDescriptor.TYPE_MESSAGE
        else None
    )
    return val_desc, True


def _normalize_map_obj(
    obj: dict[str, Any], value_desc: Descriptor | None
) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in obj.items():
        norm_v = normalize_json_obj(v, is_root=False, _descriptor=value_desc)
        if _is_proto3_default(norm_v):
            continue
        cleaned[k] = norm_v
    return cleaned


def _snake_to_lower_camel(key: str) -> str:
    parts = [p for p in key.split("_") if p]
    if len(parts) <= 1:
        return key
    return parts[0] + "".join(p[0].upper() + p[1:] for p in parts[1:])


def _canonical_proto_key(
    descriptor: Descriptor | None, field: FieldDescriptor | None, key: str
) -> str:
    if field is not None:
        return field.json_name
    if (
        descriptor is not None
        and descriptor.full_name not in _ARBITRARY_KEY_PROTOS
        and "_" in key
        and not key.startswith("_")
        and key.islower()
    ):
        return _snake_to_lower_camel(key)
    return key


def _normalize_dict_obj(
    obj: dict[str, Any],
    *,
    is_root: bool,
    descriptor: Descriptor | None = None,
) -> dict[str, Any]:
    has_display_name = any(k in obj for k in _DISPLAY_NAME_KEYS)
    cleaned: dict[str, Any] = {}
    for k, v in obj.items():
        field = _lookup_proto_field(descriptor, k)
        canon_k = _canonical_proto_key(descriptor, field, k)
        if canon_k in VOLATILE_JSON_KEYS:
            continue
        if canon_k == "name" and _should_strip_name_key(
            v, is_root=is_root, has_display_name=has_display_name
        ):
            continue
        child_desc, is_map = _child_message_info(field)
        norm_v = (
            _normalize_map_obj(v, child_desc)
            if is_map and isinstance(v, dict)
            else normalize_json_obj(
                v,
                is_root=False,
                _parent_key=canon_k,
                _descriptor=child_desc,
            )
        )
        if _is_proto3_default(norm_v):
            continue
        cleaned[canon_k] = norm_v
    return cleaned


def normalize_json_obj(
    obj: Any,
    *,
    is_root: bool = True,
    _parent_key: str | None = None,
    _descriptor: Descriptor | None = None,
) -> Any:
    """Canonicalizes a CES resource JSON so a CES round trip reads as CLEAN.

    Strips volatile control-plane envelope fields, canonicalizes protobuf
    ``snake_case`` field names to ``lowerCamelCase`` (preserving user map keys),
    drops proto3 default values (`false`, `null`, `[]`, `{}`), sorts reference
    lists CES returns alphabetically, and orders name-keyed declarations.
    """
    if isinstance(obj, dict):
        return _normalize_dict_obj(obj, is_root=is_root, descriptor=_descriptor)
    if isinstance(obj, list):
        raw_items = (
            _sort_name_keyed(obj)
            if _parent_key in NAME_KEYED_LIST_KEYS
            else obj
        )
        items = [
            normalize_json_obj(item, is_root=False, _descriptor=_descriptor)
            for item in raw_items
        ]
        if _parent_key in ORDER_INSENSITIVE_STRING_LIST_KEYS and all(
            isinstance(i, str) for i in items
        ):
            return sorted(items)
        return items
    return obj


def _is_default_logging_settings(value: Any) -> bool:
    """True when ``loggingSettings`` matches CES's unmodified server default."""
    if not isinstance(value, dict) or len(value) != 1:
        return False
    conv_cfg = _get_field(value, _CONVERSATION_LOGGING_KEYS)
    if not isinstance(conv_cfg, dict) or len(conv_cfg) != 1:
        return False
    return _get_field(conv_cfg, _RETENTION_WINDOW_KEYS) == (
        _DEFAULT_RETENTION_WINDOW
    )


def _normalize_app_obj(raw_app: dict[str, Any]) -> dict[str, Any]:
    norm_app = normalize_json_obj(
        raw_app, is_root=True, _descriptor=_RESOURCE_DESCRIPTORS["app"]
    )
    for key in APP_CONTROL_PLANE_KEYS:
        norm_app.pop(key, None)
    for key in _LOGGING_SETTINGS_KEYS:
        if key in norm_app and _is_default_logging_settings(norm_app[key]):
            norm_app.pop(key)
    for key in _DATA_STORE_SETTINGS_KEYS:
        if key in norm_app and _is_proto3_default(norm_app[key]):
            norm_app.pop(key)
    for key, default_val in CES_SERVER_DEFAULT_APP_VALUES.items():
        if key in norm_app and norm_app[key] == normalize_json_obj(
            default_val, is_root=False
        ):
            norm_app.pop(key)
    return norm_app


def _extract_env_category_urls(
    section: Any, oa_keys: tuple[str, ...]
) -> dict[str, str]:
    if not isinstance(section, dict):
        return {}
    urls: dict[str, str] = {}
    for item_name, item_cfg in section.items():
        oa = (
            _get_field(item_cfg, oa_keys)
            if isinstance(item_cfg, dict)
            else None
        )
        if isinstance(oa, dict) and isinstance(oa.get("url"), str):
            urls[str(item_name)] = oa["url"]
    return urls


def _load_environment_openapi_urls(root: Path) -> dict[str, dict[str, str]]:
    """Reads OpenAPI tool & toolset URLs from environment.json."""
    env_path = root / "environment.json"
    _reject_symlink(env_path, label="environment.json")
    if not env_path.is_file():
        return {"tools": {}, "toolsets": {}}
    assert_safe_subpath(env_path, root, label="app bundle")
    env = load_json_dict_strict(env_path, context="environment.json")
    return {
        cat: _extract_env_category_urls(env.get(cat), oa_keys)
        for cat, (oa_keys, _) in _CATEGORY_OPENAPI_SPEC.items()
    }


def _canonical_openapi_schema_lines(text: str) -> list[str]:
    in_servers = False
    out: list[str] = []
    for line in text.replace("\r\n", "\n").splitlines():
        stripped = line.strip()
        if line and not line[0].isspace() and not stripped.startswith("#"):
            in_servers = stripped.startswith("servers:")
        pattern = (
            _OPENAPI_SERVER_BLOCK_URL_RE
            if in_servers
            else _OPENAPI_SERVER_URL_RE
        )
        out.append(pattern.sub(rf"\g<1>{CES_ENV_VAR_PLACEHOLDER}", line))
    return out


def _docstring_summary(doc: str) -> str:
    cleaned = inspect.cleandoc(doc).replace("\r\n", "\n").strip()
    return next((ln.strip() for ln in cleaned.splitlines() if ln.strip()), "")


def _index_docstring(doc: str, mapping: dict[str, str]) -> None:
    cleaned = inspect.cleandoc(doc).replace("\r\n", "\n").strip()
    if not cleaned:
        return
    raw_lines = cleaned.splitlines()
    summary = next((line.strip() for line in raw_lines if line.strip()), "")
    if not summary:
        return
    para_lines: list[str] = []
    for line in raw_lines:
        if not line.strip():
            break
        para_lines.append(line.strip())
    trimmed_full = "\n".join(line.strip() for line in raw_lines)
    for variant in (
        cleaned,
        trimmed_full,
        "\n".join(para_lines),
        " ".join(para_lines),
        summary,
    ):
        mapping[variant] = summary


def _extract_python_docstrings(code: str) -> dict[str, str]:
    """Map docstring forms in ``code`` to their canonical first-line summary."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return {}
    mapping: dict[str, str] = {}
    doc_nodes = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if isinstance(node, doc_nodes):
            doc = ast.get_docstring(node, clean=True)
            if doc:
                _index_docstring(doc, mapping)
    return mapping


def _extract_function_doc_summaries(code: str) -> dict[str, str]:
    """Return ``{func_name: first_line_summary}`` for functions in ``code``."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return {}
    summaries: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=True)
            summary = _docstring_summary(doc) if doc else ""
            if summary:
                summaries[node.name] = summary
    return summaries


def _resolve_omitted_py_description(
    pf_cfg: dict[str, Any], py_sources: Mapping[str, str]
) -> str | None:
    fn_summaries: dict[str, str] = {}
    for code in py_sources.values():
        fn_summaries.update(_extract_function_doc_summaries(code))
    fn_name = pf_cfg.get("name")
    if isinstance(fn_name, str) and fn_name in fn_summaries:
        return fn_summaries[fn_name]
    if len(fn_summaries) == 1:
        return next(iter(fn_summaries.values()))
    return None


def _normalize_python_tool_description(
    norm_obj: dict[str, Any], py_sources: Mapping[str, str]
) -> None:
    """Normalize CES server-expanded ``pythonFunction.description`` values."""
    pf_cfg = _get_field(norm_obj, _PYTHON_FUNCTION_KEYS)
    if not isinstance(pf_cfg, dict) or not py_sources:
        return
    desc = pf_cfg.get("description")
    if desc is None or (isinstance(desc, str) and not desc.strip()):
        inferred = _resolve_omitted_py_description(pf_cfg, py_sources)
        if inferred is not None:
            pf_cfg["description"] = inferred
        return
    if not isinstance(desc, str):
        return
    doc_map: dict[str, str] = {}
    for code in py_sources.values():
        doc_map.update(_extract_python_docstrings(code))
    if not doc_map:
        return
    desc_norm = desc.replace("\r\n", "\n").strip()
    desc_clean = inspect.cleandoc(desc).replace("\r\n", "\n").strip()
    desc_trimmed = "\n".join(line.strip() for line in desc_clean.splitlines())
    canonical = (
        doc_map.get(desc_norm)
        or doc_map.get(desc_clean)
        or doc_map.get(desc_trimmed)
    )
    if canonical is not None:
        pf_cfg["description"] = canonical


def _make_normalized_resource(
    resource_id: str, canonical_obj: dict[str, Any]
) -> NormalizedResource:
    try:
        normalized = (
            json.dumps(
                canonical_obj, indent=2, sort_keys=True, ensure_ascii=False
            )
            + "\n"
        )
    except TypeError as exc:
        raise BuildGateError(
            f"Failed to serialize normalized resource {resource_id!r}: {exc}"
        ) from exc
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return NormalizedResource(
        resource_id=resource_id,
        sha256=digest,
        normalized=normalized,
    )


def _extract_app_resource(root: Path) -> NormalizedResource | None:
    app_cfg_path = _find_config_file(root, "app", root, label="app bundle")
    global_instr_path = root / "global_instruction.txt"
    _reject_symlink(global_instr_path, label="app bundle")
    if app_cfg_path is None and not global_instr_path.is_file():
        return None
    raw_app = (
        load_mapping_strict(app_cfg_path, context=app_cfg_path.name)
        if app_cfg_path is not None
        else {}
    )
    norm_app = _normalize_app_obj(raw_app)
    if global_instr_path.is_file():
        assert_safe_subpath(global_instr_path, root, label="app bundle")
        norm_app["_globalInstructionLines"] = (
            read_utf8_strict(
                global_instr_path, context="global_instruction.txt"
            )
            .replace("\r\n", "\n")
            .splitlines()
        )
    return _make_normalized_resource("app", norm_app)


def _extract_agent_instruction(
    entry: Path, root: Path, res_id: str, norm_obj: dict[str, Any]
) -> None:
    instr_file = entry / "instruction.txt"
    if instr_file.is_symlink() or instr_file.is_file():
        assert_safe_subpath(instr_file, root, label=res_id)
    if instr_file.is_file():
        norm_obj["_instructionLines"] = (
            read_utf8_strict(instr_file, context=f"{res_id} instruction.txt")
            .replace("\r\n", "\n")
            .splitlines()
        )


def _find_openapi_schema_file(
    oa_dir: Path, root: Path, res_id: str
) -> Path | None:
    _reject_symlink(oa_dir, label=res_id)
    if not oa_dir.is_dir():
        return None
    assert_safe_subpath(oa_dir, root, label=res_id)
    for fname in _OPENAPI_SCHEMA_FILENAMES_ORDERED:
        cand = oa_dir / fname
        _reject_symlink(cand, label=res_id)
        if cand.is_file():
            assert_safe_subpath(cand, root, label=res_id)
            return cand
    return None


def _inject_openapi_env_url(
    norm_obj: dict[str, Any],
    category: str,
    item_name: str,
    env_urls: Mapping[str, Mapping[str, str]],
    *,
    normalize_schema_ext: bool = True,
) -> dict[str, Any] | None:
    spec = _CATEGORY_OPENAPI_SPEC.get(category)
    if spec is None:
        return None
    oa_keys, _ = spec
    oa_cfg = _get_field(norm_obj, oa_keys)
    if not isinstance(oa_cfg, dict):
        return None
    display_name = _get_field(norm_obj, _DISPLAY_NAME_KEYS)
    cat_urls = env_urls.get(category, {})
    env_key = str(display_name) if display_name is not None else item_name
    env_url = cat_urls.get(env_key, cat_urls.get(item_name))
    if env_url is not None and (
        "url" not in oa_cfg or oa_cfg.get("url") == CES_ENV_VAR_PLACEHOLDER
    ):
        oa_cfg["url"] = env_url
    if normalize_schema_ext:
        for sk in _OPEN_API_SCHEMA_FIELD_KEYS:
            val = oa_cfg.get(sk)
            if isinstance(val, str) and val.endswith("open_api_schema.yml"):
                oa_cfg[sk] = val[:-4] + ".yaml"
    return oa_cfg


def _extract_tool_openapi_extras(
    category: str,
    entry: Path,
    root: Path,
    res_id: str,
    norm_obj: dict[str, Any],
    env_urls: Mapping[str, Mapping[str, str]],
) -> None:
    oa_cfg = _inject_openapi_env_url(norm_obj, category, entry.name, env_urls)
    _, subdir_name = _CATEGORY_OPENAPI_SPEC[category]
    oa_file = _find_openapi_schema_file(entry / subdir_name, root, res_id)
    if oa_file is None:
        return
    oa_raw = read_utf8_strict(oa_file, context=f"{res_id} OpenAPI schema")
    if isinstance(oa_cfg, dict) and "url" in oa_cfg:
        norm_obj["_openApiSchemaLines"] = _canonical_openapi_schema_lines(
            oa_raw
        )
    else:
        norm_obj["_openApiSchemaLines"] = oa_raw.replace(
            "\r\n", "\n"
        ).splitlines()


def _extract_python_extras(
    entry: Path, root: Path, res_id: str, norm_obj: dict[str, Any]
) -> dict[str, str]:
    py_files = _walk_safe_py_files(entry, root)
    if not py_files:
        return {}
    extra_files: dict[str, list[str]] = {}
    bundle_digests: dict[str, str] = {}
    py_sources: dict[str, str] = {}
    for p in py_files:
        rel_posix = p.relative_to(entry).as_posix()
        raw_py = read_utf8_strict(p, context=f"{res_id} Python file")
        try:
            clean_py, bundle_digest, _, _ = inspect_entrypoint_bundle(
                raw_py, p, app_dir=root
            )
        except PythonBundlerError as exc:
            raise BuildGateError(str(exc)) from exc
        py_sources[rel_posix] = clean_py
        extra_files[rel_posix] = clean_py.replace("\r\n", "\n").splitlines()
        if bundle_digest is not None:
            bundle_digests[rel_posix] = bundle_digest
    norm_obj["_extraFiles"] = extra_files
    if bundle_digests:
        norm_obj["_sharedBundleDigests"] = bundle_digests
    return py_sources


def _extract_directory_resource(
    category: str,
    entry: Path,
    root: Path,
    env_urls: Mapping[str, Mapping[str, str]],
) -> tuple[str, NormalizedResource]:
    dir_name = entry.name
    res_id = f"{category}/{dir_name}"
    primary_cfg = _find_config_file(
        entry,
        dir_name,
        root,
        fallback_any=True,
        exclude_names=_OPENAPI_SCHEMA_FILENAMES,
        label=res_id,
    )
    raw_obj = (
        load_mapping_strict(primary_cfg, context=f"{res_id} config")
        if primary_cfg is not None
        else {}
    )
    norm_obj = normalize_json_obj(
        raw_obj, is_root=True, _descriptor=_RESOURCE_DESCRIPTORS.get(category)
    )
    if category == "agents":
        _extract_agent_instruction(entry, root, res_id, norm_obj)
    if category in _CATEGORY_OPENAPI_SPEC:
        _extract_tool_openapi_extras(
            category, entry, root, res_id, norm_obj, env_urls
        )
    py_sources = _extract_python_extras(entry, root, res_id, norm_obj)
    if category in _CATEGORY_OPENAPI_SPEC:
        _normalize_python_tool_description(norm_obj, py_sources)
    return res_id, _make_normalized_resource(res_id, norm_obj)


def _extract_flat_category_resources(
    category: str,
    entries: Sequence[Path],
    env_urls: Mapping[str, Mapping[str, str]],
    out: dict[str, NormalizedResource],
) -> None:
    desc = _RESOURCE_DESCRIPTORS.get(category)
    for ext in _CONFIG_EXTS:
        for entry in entries:
            if not entry.is_file() or entry.suffix.lower() != ext:
                continue
            res_id = f"{category}/{entry.stem}"
            if res_id in out:
                continue
            raw_obj = load_mapping_strict(entry, context=f"{res_id} config")
            norm_obj = normalize_json_obj(
                raw_obj, is_root=True, _descriptor=desc
            )
            if category in _CATEGORY_OPENAPI_SPEC:
                _inject_openapi_env_url(
                    norm_obj, category, entry.stem, env_urls
                )
            out[res_id] = _make_normalized_resource(res_id, norm_obj)


def _extract_category_resources(
    category: str,
    root: Path,
    env_urls: Mapping[str, Mapping[str, str]],
    out: dict[str, NormalizedResource],
) -> None:
    cat_dir = root / category
    _reject_symlink(cat_dir, label="app bundle")
    if not cat_dir.is_dir():
        return
    assert_safe_subpath(cat_dir, root, label="app bundle")
    entries = sorted(cat_dir.iterdir())
    for entry in entries:
        assert_safe_subpath(entry, root, label="app bundle")
    for entry in entries:
        if entry.is_dir():
            res_id, norm_res = _extract_directory_resource(
                category, entry, root, env_urls
            )
            out[res_id] = norm_res
    _extract_flat_category_resources(category, entries, env_urls, out)


def extract_normalized_resources(
    app_dir: Path | str,
) -> dict[str, NormalizedResource]:
    """Extracts volatile-stripped canonical resources from an app export dir."""
    raw_root = Path(app_dir)
    if raw_root.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as app export directory: {raw_root}"
        )
    root = raw_root.resolve()
    if not root.is_dir():
        raise BuildGateError(f"App export directory does not exist: {root}")

    resources: dict[str, NormalizedResource] = {}
    app_res = _extract_app_resource(root)
    if app_res is not None:
        resources["app"] = app_res

    env_urls = _load_environment_openapi_urls(root)
    for category in _RESOURCE_CATEGORIES:
        _extract_category_resources(category, root, env_urls, resources)

    return dict(sorted(resources.items()))


def compute_bundle_sha256(resource_hashes: Mapping[str, str]) -> str:
    """Return SHA-256 over sorted ``<resource_id>:<sha256>\\n`` lines."""
    canonical_lines = "".join(
        f"{res_id}:{sha}\n" for res_id, sha in sorted(resource_hashes.items())
    )
    return hashlib.sha256(canonical_lines.encode("utf-8")).hexdigest()


def _build_lockfile_payload(
    app_id: str,
    resources: Mapping[str, NormalizedResource],
    *,
    include_accepted_flags: bool = False,
) -> dict[str, Any]:
    resource_hashes = {res_id: res.sha256 for res_id, res in resources.items()}
    serialized_resources: dict[str, dict[str, Any]] = {}
    for res_id, res in sorted(resources.items()):
        entry: dict[str, Any] = {
            _KEY_NORMALIZED: res.normalized,
            _KEY_SHA256: res.sha256,
        }
        if include_accepted_flags and res.accepted_from_live:
            entry[_KEY_ACCEPTED_FROM_LIVE] = True
        serialized_resources[res_id] = entry
    return {
        _KEY_APP_ID: app_id,
        _KEY_BUNDLE_SHA256: compute_bundle_sha256(resource_hashes),
        _KEY_RESOURCES: serialized_resources,
        _KEY_SCHEMA_VERSION: LOCKFILE_SCHEMA_VERSION,
    }


def _resolve_target_lockfile_path(
    bundle_dir: Path, lockfile_path: Path | str | None
) -> Path:
    if lockfile_path is not None:
        if isinstance(lockfile_path, str) and not lockfile_path.strip():
            raise BuildGateError("--lockfile must not be empty.")
        raw_lock = Path(lockfile_path)
        if raw_lock.is_symlink():
            raise BuildGateError(
                f"Symlinks are not permitted as lockfile path: {raw_lock}"
            )
        target_lock = raw_lock.resolve()
    else:
        target_lock = bundle_dir.parent / f"{bundle_dir.name}.lock.json"
        if target_lock.is_symlink():
            raise BuildGateError(
                f"Symlinks are not permitted as lockfile path: {target_lock}"
            )
    if target_lock.is_dir():
        raise BuildGateError(
            f"Lockfile path is a directory, expected a file path: {target_lock}"
        )
    return target_lock


def write_lockfile(
    app_dir: Path | str,
    lockfile_path: Path | str | None = None,
    *,
    app_id: str | None = None,
) -> Path:
    """Writes canonical normalized SHA-256 lockfile (`<app>.lock.json`)."""
    raw_dir = Path(app_dir)
    if raw_dir.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as bundle directory: {raw_dir}"
        )
    bundle_dir = raw_dir.resolve()
    target_lock = _resolve_target_lockfile_path(bundle_dir, lockfile_path)
    eff_app_id = app_id if app_id is not None else bundle_dir.name
    _validate_safe_identifier(eff_app_id, label="app_id")

    resources = extract_normalized_resources(bundle_dir)
    payload = _build_lockfile_payload(eff_app_id, resources)
    write_canonical_json(target_lock, payload)
    return target_lock


def _parse_lockfile_entry(
    res_id: str, entry: Any, lockfile_path: Path
) -> NormalizedResource:
    _validate_safe_identifier(str(res_id), label="lockfile resource_id")
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get(_KEY_SHA256), str)
        or not _SHA256_HEX_RE.fullmatch(entry[_KEY_SHA256])
    ):
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: resource {res_id!r} "
            "must be an object containing a 64-character lowercase hex "
            "'sha256'."
        )
    raw_norm = entry.get(_KEY_NORMALIZED, "")
    if not isinstance(raw_norm, str):
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: resource {res_id!r} "
            "'normalized' field must be a string."
        )
    raw_accepted = entry.get(_KEY_ACCEPTED_FROM_LIVE, False)
    if not isinstance(raw_accepted, bool):
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: resource {res_id!r} "
            f"'{_KEY_ACCEPTED_FROM_LIVE}' field must be a boolean."
        )
    return NormalizedResource(
        resource_id=res_id,
        sha256=entry[_KEY_SHA256],
        normalized=raw_norm,
        accepted_from_live=raw_accepted,
    )


def _validate_lockfile_bundle_sha(
    data: Mapping[str, Any],
    expected_sha: str,
    lockfile_path: Path,
) -> str:
    if _KEY_BUNDLE_SHA256 not in data:
        return expected_sha
    raw_bundle_sha = data[_KEY_BUNDLE_SHA256]
    if not isinstance(raw_bundle_sha, str) or not _SHA256_HEX_RE.fullmatch(
        raw_bundle_sha
    ):
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: '{_KEY_BUNDLE_SHA256}' must "
            "be a 64-character lowercase hex SHA-256."
        )
    if raw_bundle_sha != expected_sha:
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: '{_KEY_BUNDLE_SHA256}' "
            f"mismatch (declared {raw_bundle_sha!r}, expected "
            f"{expected_sha!r})."
        )
    return raw_bundle_sha


def read_lockfile(lockfile_path: Path | str) -> Lockfile:
    """Reads and validates a canonical ``<app>.lock.json`` lockfile.

    Backward-compatible with lockfiles created before ``bundle_sha256`` was
    introduced: computes ``bundle_sha256`` on load when absent, and validates
    both format and consistency when present.
    """
    raw_lock = Path(lockfile_path)
    if raw_lock.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as lockfile: {raw_lock}"
        )
    resolved = raw_lock.resolve()
    if not resolved.is_file():
        raise BuildGateError(f"Lockfile does not exist: {resolved}")
    data = load_json_dict_strict(resolved, context="lockfile")
    if data.get(_KEY_SCHEMA_VERSION) != LOCKFILE_SCHEMA_VERSION:
        raise BuildGateError(
            f"Unsupported or missing schema_version in lockfile {resolved}: "
            f"expected '{LOCKFILE_SCHEMA_VERSION}', got "
            f"{data.get(_KEY_SCHEMA_VERSION)!r}."
        )
    raw_res = data.get(_KEY_RESOURCES)
    if not isinstance(raw_res, dict):
        raise BuildGateError(
            f"Invalid lockfile {resolved}: 'resources' must be present and "
            "be a JSON object."
        )
    raw_app_id = data.get(_KEY_APP_ID, "")
    if not isinstance(raw_app_id, str):
        raise BuildGateError(
            f"Invalid lockfile {resolved}: 'app_id' must be a string."
        )
    loaded = {
        res_id: _parse_lockfile_entry(res_id, entry, resolved)
        for res_id, entry in raw_res.items()
    }
    expected_sha = compute_bundle_sha256(
        {res_id: res.sha256 for res_id, res in loaded.items()}
    )
    bundle_sha = _validate_lockfile_bundle_sha(data, expected_sha, resolved)
    return Lockfile(
        schema_version=LOCKFILE_SCHEMA_VERSION,
        app_id=raw_app_id,
        bundle_sha256=bundle_sha,
        resources=loaded,
    )


def _load_lockfile_resources(
    lockfile_path: Path | None,
) -> dict[str, NormalizedResource]:
    if lockfile_path is None:
        return {}
    if lockfile_path.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as lockfile: {lockfile_path}"
        )
    if not lockfile_path.is_file():
        return {}
    return read_lockfile(lockfile_path).resources


def _has_app_config_file(directory: Path) -> bool:
    return any((directory / f"app{ext}").is_file() for ext in _CONFIG_EXTS)


def _has_app_marker(directory: Path) -> bool:
    return _has_app_config_file(directory) or (directory / "agents").is_dir()


def _iter_two_level_candidates(app_id: str) -> list[tuple[str, str]]:
    if "-" not in app_id or "/" in app_id:
        return []
    pairs: list[tuple[str, str]] = []
    for idx, ch in enumerate(app_id):
        if ch != "-":
            continue
        brand_part, chan_part = app_id[:idx], app_id[idx + 1 :]
        if not brand_part or not chan_part:
            continue
        chan_variants = dict.fromkeys(
            (
                chan_part,
                chan_part.replace("-", "_"),
                chan_part.lower(),
                chan_part.lower().replace("-", "_"),
            )
        )
        pairs.extend((brand_part, variant) for variant in chan_variants)
    return pairs


def _find_two_level_bundle_dir(
    base_or_bundle: Path, app_id: str
) -> Path | None:
    for brand_part, chan_cand in _iter_two_level_candidates(app_id):
        two_level = base_or_bundle / brand_part / chan_cand
        if two_level.is_symlink():
            raise BuildGateError(
                f"Symlinks are not permitted as bundle directory: {two_level}"
            )
        if two_level.is_dir() and _has_app_marker(two_level):
            assert_safe_subpath(two_level, base_or_bundle, label="bundle root")
            return two_level
    return None


def _resolve_app_bundle_dir(base_or_bundle: Path, app_id: str) -> Path:
    _validate_safe_identifier(app_id, label="app_id")
    if _has_app_config_file(base_or_bundle):
        return base_or_bundle
    candidate = base_or_bundle / app_id
    if candidate.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as bundle directory: {candidate}"
        )
    if candidate.is_dir() and _has_app_marker(candidate):
        assert_safe_subpath(candidate, base_or_bundle, label="bundle root")
        return candidate
    two_level = _find_two_level_bundle_dir(base_or_bundle, app_id)
    if two_level is not None:
        return two_level
    if _has_app_marker(base_or_bundle):
        return base_or_bundle
    return candidate


def _two_way_conflict_lines(
    live_lines: Sequence[str],
    ours_lines: Sequence[str],
) -> tuple[list[str], int]:
    matcher = difflib.SequenceMatcher(
        None, list(live_lines), list(ours_lines), autojunk=False
    )
    merged: list[str] = []
    hunk_count = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            merged.extend(live_lines[i1:i2])
        else:
            merged.append("<<<<<<< live")
            merged.extend(live_lines[i1:i2])
            merged.append("=======")
            merged.extend(ours_lines[j1:j2])
            merged.append(">>>>>>> ours")
            hunk_count += 1
    return merged, hunk_count


def _diff_edit_spans(
    base_lines: Sequence[str], target_lines: Sequence[str]
) -> list[_EditSpan]:
    return [
        (b1, b2, list(target_lines[t1:t2]))
        for tag, b1, b2, t1, t2 in difflib.SequenceMatcher(
            None, base_lines, target_lines, autojunk=False
        ).get_opcodes()
        if tag != "equal"
    ]


def _apply_base_edits(
    base_lines: Sequence[str],
    slice_start: int,
    slice_end: int,
    edits: Sequence[_EditSpan],
) -> list[str]:
    out: list[str] = []
    cursor = slice_start
    for eb1, eb2, erepl in edits:
        out.extend(base_lines[cursor:eb1])
        out.extend(erepl)
        cursor = eb2
    out.extend(base_lines[cursor:slice_end])
    return out


def _edit_overlaps_cluster(
    eb1: int, eb2: int, c_start: int, c_end: int, *, cluster_empty: bool
) -> bool:
    if eb1 < c_end:
        return True
    return eb1 == c_end and (cluster_empty or eb1 == eb2 or c_start == c_end)


def _consume_overlapping_edits(
    edits: Sequence[_EditSpan],
    idx: int,
    c_start: int,
    c_end: int,
    target: list[_EditSpan],
    *,
    other_empty: bool,
) -> tuple[int, int, bool]:
    progressed = False
    while idx < len(edits):
        eb1, eb2, erepl = edits[idx]
        cluster_empty = not target and other_empty
        if not _edit_overlaps_cluster(
            eb1, eb2, c_start, c_end, cluster_empty=cluster_empty
        ):
            break
        target.append((eb1, eb2, erepl))
        c_end = max(c_end, eb2)
        idx += 1
        progressed = True
    return idx, c_end, progressed


def _collect_edit_cluster(
    live_edits: Sequence[_EditSpan],
    ours_edits: Sequence[_EditSpan],
    i: int,
    j: int,
) -> tuple[int, int, list[_EditSpan], list[_EditSpan], int, int]:
    if j >= len(ours_edits) or (
        i < len(live_edits) and live_edits[i][0] <= ours_edits[j][0]
    ):
        c_start, c_end = live_edits[i][0], live_edits[i][1]
    else:
        c_start, c_end = ours_edits[j][0], ours_edits[j][1]

    cluster_live: list[_EditSpan] = []
    cluster_ours: list[_EditSpan] = []
    progressed = True
    while progressed:
        i, c_end, p_live = _consume_overlapping_edits(
            live_edits,
            i,
            c_start,
            c_end,
            cluster_live,
            other_empty=not cluster_ours,
        )
        j, c_end, p_ours = _consume_overlapping_edits(
            ours_edits,
            j,
            c_start,
            c_end,
            cluster_ours,
            other_empty=not cluster_live,
        )
        progressed = p_live or p_ours
    return c_start, c_end, cluster_live, cluster_ours, i, j


def _merge_edit_cluster(
    base_lines: Sequence[str],
    c_start: int,
    c_end: int,
    cluster_live: Sequence[_EditSpan],
    cluster_ours: Sequence[_EditSpan],
) -> tuple[list[str], int]:
    if cluster_live and not cluster_ours:
        return _apply_base_edits(base_lines, c_start, c_end, cluster_live), 0
    if cluster_ours and not cluster_live:
        return _apply_base_edits(base_lines, c_start, c_end, cluster_ours), 0
    l_chunk = _apply_base_edits(base_lines, c_start, c_end, cluster_live)
    o_chunk = _apply_base_edits(base_lines, c_start, c_end, cluster_ours)
    if l_chunk == o_chunk:
        return l_chunk, 0
    return _two_way_conflict_lines(l_chunk, o_chunk)


def _render_conflict_markers(
    live_text: str,
    ours_text: str,
    base_text: str | None = None,
) -> str:
    """Renders base-aware 3-way conflict markers for edited line hunks."""
    live_lines = live_text.splitlines()
    ours_lines = ours_text.splitlines()
    if not base_text:
        two_way, _ = _two_way_conflict_lines(live_lines, ours_lines)
        return "\n".join(two_way) + "\n"

    base_lines = base_text.splitlines()
    live_edits = _diff_edit_spans(base_lines, live_lines)
    ours_edits = _diff_edit_spans(base_lines, ours_lines)
    merged_lines: list[str] = []
    conflict_hunks = 0
    i, j, b_pos = 0, 0, 0
    while i < len(live_edits) or j < len(ours_edits):
        c_start, c_end, c_live, c_ours, i, j = _collect_edit_cluster(
            live_edits, ours_edits, i, j
        )
        merged_lines.extend(base_lines[b_pos:c_start])
        chunk, sub_hunks = _merge_edit_cluster(
            base_lines, c_start, c_end, c_live, c_ours
        )
        merged_lines.extend(chunk)
        conflict_hunks += sub_hunks
        b_pos = c_end
    merged_lines.extend(base_lines[b_pos:])
    if conflict_hunks > 0:
        return "\n".join(merged_lines) + "\n"
    fallback_lines, _ = _two_way_conflict_lines(live_lines, ours_lines)
    return "\n".join(fallback_lines) + "\n"


def _resolve_single_selector(
    sel: str, all_ids: Sequence[str], all_id_set: set[str], flag_name: str
) -> str:
    if "/" in sel or sel == "app":
        if sel not in all_id_set:
            raise BuildGateError(
                f"Unknown resource selector {sel!r} for {flag_name}. "
                f"Available resources: {sorted(all_id_set)}"
            )
        return sel
    matches = [
        rid for rid in all_ids if rid == sel or rid.rsplit("/", 1)[-1] == sel
    ]
    if not matches:
        raise BuildGateError(
            f"Unknown bare-leaf selector {sel!r} for {flag_name}. "
            f"Available resources: {sorted(all_id_set)}"
        )
    if len(matches) > 1:
        raise BuildGateError(
            f"Ambiguous bare-leaf selector {sel!r} for {flag_name} "
            f"matches multiple resources {matches}; specify full "
            "'<category>/<name>'."
        )
    return matches[0]


def _resolve_resource_selectors(
    selectors: Sequence[str],
    all_ids: Sequence[str],
    flag_name: str,
) -> set[str]:
    all_id_set = set(all_ids)
    resolved: set[str] = set()
    for raw_sel in selectors:
        sel = raw_sel.strip()
        if not sel:
            raise BuildGateError(
                f"Empty resource selector passed to {flag_name}."
            )
        resolved.add(
            _resolve_single_selector(sel, all_ids, all_id_set, flag_name)
        )
    return resolved


def _write_adopted_shared_modules(
    ours_bundle: Path,
    parsed_modules: dict[str, str],
    mod_packages: set[str],
) -> None:
    env_content_root = ours_bundle / "pythonEnvFiles" / "content"
    use_env_content = (env_content_root / "python_lib").is_dir() and not (
        ours_bundle / "python_lib"
    ).is_dir()
    lib_parent = env_content_root if use_env_content else ours_bundle
    for mod_name, mod_src in sorted(parsed_modules.items()):
        if mod_name != "python_lib" and not mod_name.startswith("python_lib."):
            raise BuildGateError(
                "Refusing to write shared module outside python_lib: "
                f"{mod_name!r}"
            )
        rel_str = (
            f"{mod_name.replace('.', '/')}/__init__.py"
            if mod_name in mod_packages
            else f"{mod_name.replace('.', '/')}.py"
        )
        rel_path = Path(rel_str)
        if ".." in rel_path.parts or rel_path.is_absolute():
            raise BuildGateError(
                f"Invalid module path {rel_str!r} in shared bundle."
            )
        target_py = lib_parent / rel_path
        assert_safe_subpath(target_py, lib_parent, label="python_lib")
        target_py.parent.mkdir(parents=True, exist_ok=True)
        with target_py.open("w", encoding="utf-8", newline="") as fh:
            fh.write(mod_src)


def _strip_existing_ours_app_configs(
    ours_bundle: Path,
) -> tuple[str | None, dict[str, Any]]:
    ours_existing_ext: str | None = None
    ours_preserved_cp: dict[str, Any] = {}
    for ext in _CONFIG_EXTS:
        cand = ours_bundle / f"app{ext}"
        _reject_symlink(cand, label="ours bundle")
        if not cand.is_file():
            continue
        assert_safe_subpath(cand, ours_bundle, label="ours bundle")
        if ours_existing_ext is None:
            ours_existing_ext = ext
            ours_raw_app = load_mapping_strict(
                cand, context=f"ours {cand.name}"
            )
            for cp_key in APP_CONTROL_PLANE_KEYS:
                if cp_key in ours_raw_app:
                    ours_preserved_cp[cp_key] = ours_raw_app[cp_key]
        cand.unlink()
    return ours_existing_ext, ours_preserved_cp


def _adopt_live_global_instruction(
    live_bundle: Path, ours_bundle: Path
) -> None:
    live_global = live_bundle / "global_instruction.txt"
    ours_global = ours_bundle / "global_instruction.txt"
    _reject_symlink(live_global, label="live bundle")
    _reject_symlink(ours_global, label="ours bundle")
    if live_global.is_file():
        ours_global.parent.mkdir(parents=True, exist_ok=True)
        ours_global.write_text(
            read_utf8_strict(
                live_global, context="live global_instruction.txt"
            ).replace("\r\n", "\n"),
            encoding="utf-8",
        )
    elif ours_global.exists():
        ours_global.unlink()


def _adopt_live_app_resource(live_bundle: Path, ours_bundle: Path) -> None:
    live_app_cfg = _find_config_file(
        live_bundle, "app", live_bundle, label="live bundle"
    )
    ours_existing_ext, ours_preserved_cp = _strip_existing_ours_app_configs(
        ours_bundle
    )
    if live_app_cfg is not None:
        raw_app = load_mapping_strict(
            live_app_cfg, context=f"live {live_app_cfg.name}"
        )
        norm_app = normalize_json_obj(
            raw_app, is_root=True, _descriptor=_RESOURCE_DESCRIPTORS["app"]
        )
        norm_app.update(ours_preserved_cp)
        target_ext = (
            ours_existing_ext
            if ours_existing_ext is not None
            else live_app_cfg.suffix.lower()
        )
        write_canonical_mapping(ours_bundle / f"app{target_ext}", norm_app)
    _adopt_live_global_instruction(live_bundle, ours_bundle)


def _adopt_live_json_file(
    src_file: Path,
    dst_file: Path,
    *,
    is_root_json: bool,
    res_id: str,
    category: str,
    item_name: str,
    live_env_urls: Mapping[str, Mapping[str, str]],
) -> None:
    if is_root_json:
        raw_obj: Any = load_json_dict_strict(
            src_file, context=f"live {res_id} JSON"
        )
    else:
        try:
            raw_obj = json.loads(
                read_utf8_strict(src_file, context="live JSON")
            )
        except ValueError as exc:
            raise BuildGateError(f"Corrupt JSON in {src_file}: {exc}") from exc
    desc = _RESOURCE_DESCRIPTORS.get(category) if is_root_json else None
    norm_obj = normalize_json_obj(
        raw_obj, is_root=is_root_json, _descriptor=desc
    )
    if is_root_json and isinstance(norm_obj, dict):
        _inject_openapi_env_url(
            norm_obj,
            category,
            item_name,
            live_env_urls,
            normalize_schema_ext=False,
        )
        write_canonical_json(dst_file, norm_obj)
    elif isinstance(norm_obj, dict):
        write_canonical_json(dst_file, norm_obj)
    else:
        dst_file.write_text(
            json.dumps(norm_obj, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )


def _adopt_live_python_file(
    src_file: Path,
    dst_file: Path,
    *,
    live_bundle: Path,
    ours_bundle: Path,
    res_id: str,
) -> None:
    raw_py = read_utf8_strict(src_file, context=f"live {res_id} Python file")
    try:
        clean_py, _, parsed_modules, mod_packages = inspect_entrypoint_bundle(
            raw_py, src_file, app_dir=live_bundle
        )
    except PythonBundlerError as exc:
        raise BuildGateError(str(exc)) from exc
    dst_file.write_text(clean_py.replace("\r\n", "\n"), encoding="utf-8")
    if parsed_modules:
        _write_adopted_shared_modules(ours_bundle, parsed_modules, mod_packages)


def _adopt_live_raw_file(
    src_file: Path, dst_file: Path, *, res_id: str
) -> None:
    try:
        raw_bytes = src_file.read_bytes()
    except OSError as exc:
        raise BuildGateError(
            f"Failed to read live {res_id} file {src_file}: {exc}"
        ) from exc
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        dst_file.write_bytes(raw_bytes)
    else:
        dst_file.write_text(text.replace("\r\n", "\n"), encoding="utf-8")


def _adopt_live_dir_file(
    src_file: Path,
    rel: Path,
    dst_file: Path,
    *,
    live_bundle: Path,
    ours_bundle: Path,
    res_id: str,
    category: str,
    item_name: str,
    live_env_urls: Mapping[str, Mapping[str, str]],
) -> None:
    suffix = src_file.suffix.lower()
    if suffix == ".json":
        _adopt_live_json_file(
            src_file,
            dst_file,
            is_root_json=len(rel.parts) == 1,
            res_id=res_id,
            category=category,
            item_name=item_name,
            live_env_urls=live_env_urls,
        )
    elif (
        len(rel.parts) == 1
        and suffix in _YAML_EXTS
        and src_file.name not in _OPENAPI_SCHEMA_FILENAMES
    ):
        raw_yaml = load_mapping_strict(src_file, context=f"live {res_id} YAML")
        norm_yaml = normalize_json_obj(
            raw_yaml,
            is_root=True,
            _descriptor=_RESOURCE_DESCRIPTORS.get(category),
        )
        _inject_openapi_env_url(
            norm_yaml,
            category,
            item_name,
            live_env_urls,
            normalize_schema_ext=False,
        )
        write_canonical_mapping(dst_file, norm_yaml)
    elif suffix == ".py":
        _adopt_live_python_file(
            src_file,
            dst_file,
            live_bundle=live_bundle,
            ours_bundle=ours_bundle,
            res_id=res_id,
        )
    else:
        _adopt_live_raw_file(src_file, dst_file, res_id=res_id)


def _adopt_live_item_dir(
    live_item_dir: Path,
    ours_item_dir: Path,
    *,
    live_bundle: Path,
    ours_bundle: Path,
    res_id: str,
    category: str,
    item_name: str,
    live_env_urls: Mapping[str, Mapping[str, str]],
) -> None:
    assert_safe_subpath(live_item_dir, live_bundle, label="live bundle")
    ours_item_dir.mkdir(parents=True, exist_ok=True)
    for cur_root, dirs, files in os.walk(live_item_dir, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs if d != "__pycache__" and not d.startswith(".")
        )
        for d in dirs:
            assert_safe_subpath(
                Path(cur_root) / d, live_bundle, label="live bundle"
            )
        for fname in sorted(files):
            if fname.startswith("."):
                continue
            src_file = Path(cur_root) / fname
            assert_safe_subpath(src_file, live_bundle, label="live bundle")
            rel = src_file.relative_to(live_item_dir)
            dst_file = ours_item_dir / rel
            assert_safe_subpath(dst_file, ours_bundle, label="ours bundle")
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            _adopt_live_dir_file(
                src_file,
                rel,
                dst_file,
                live_bundle=live_bundle,
                ours_bundle=ours_bundle,
                res_id=res_id,
                category=category,
                item_name=item_name,
                live_env_urls=live_env_urls,
            )


def _clear_existing_ours_flat_configs(
    ours_cat_dir: Path, item_name: str, ours_bundle: Path
) -> str | None:
    ours_flat_ext: str | None = None
    for ext in _CONFIG_EXTS:
        ours_flat = ours_cat_dir / f"{item_name}{ext}"
        assert_safe_subpath(ours_flat, ours_bundle, label="ours bundle")
        if ours_flat.is_file():
            if ours_flat_ext is None:
                ours_flat_ext = ext
            ours_flat.unlink()
    return ours_flat_ext


def _adopt_live_flat_item(
    live_cat_dir: Path,
    ours_cat_dir: Path,
    item_name: str,
    ours_flat_ext: str | None,
    *,
    live_bundle: Path,
    ours_bundle: Path,
    res_id: str,
    category: str,
    live_env_urls: Mapping[str, Mapping[str, str]],
) -> None:
    live_flat_cfg = _find_config_file(
        live_cat_dir, item_name, live_bundle, label="live bundle"
    )
    if live_flat_cfg is None:
        return
    raw_obj = load_mapping_strict(
        live_flat_cfg, context=f"live {res_id} config"
    )
    norm_obj = normalize_json_obj(
        raw_obj, is_root=True, _descriptor=_RESOURCE_DESCRIPTORS.get(category)
    )
    _inject_openapi_env_url(
        norm_obj,
        category,
        item_name,
        live_env_urls,
        normalize_schema_ext=False,
    )
    target_ext = (
        ours_flat_ext
        if ours_flat_ext is not None
        else live_flat_cfg.suffix.lower()
    )
    dst_flat = ours_cat_dir / f"{item_name}{target_ext}"
    assert_safe_subpath(dst_flat, ours_bundle, label="ours bundle")
    write_canonical_mapping(dst_flat, norm_obj)


def _adopt_live_resource_into_ours(
    res_id: str, live_bundle: Path, ours_bundle: Path
) -> None:
    """Back-ports a normalized live resource into `ours_bundle`."""
    _validate_safe_identifier(res_id, label="resource_id")
    ours_bundle.mkdir(parents=True, exist_ok=True)
    if res_id == "app":
        _adopt_live_app_resource(live_bundle, ours_bundle)
        return
    if "/" not in res_id:
        return

    category, item_name = res_id.split("/", 1)
    live_env_urls = (
        _load_environment_openapi_urls(live_bundle)
        if category in _CATEGORY_OPENAPI_SPEC
        else {}
    )
    ours_cat_dir = ours_bundle / category
    live_cat_dir = live_bundle / category
    ours_item_dir = ours_cat_dir / item_name
    live_item_dir = live_cat_dir / item_name
    assert_safe_subpath(ours_item_dir, ours_bundle, label="ours bundle")

    if ours_item_dir.exists():
        shutil.rmtree(ours_item_dir)
    ours_flat_ext = _clear_existing_ours_flat_configs(
        ours_cat_dir, item_name, ours_bundle
    )
    _reject_symlink(live_item_dir, label="live bundle")
    if live_item_dir.is_dir():
        _adopt_live_item_dir(
            live_item_dir,
            ours_item_dir,
            live_bundle=live_bundle,
            ours_bundle=ours_bundle,
            res_id=res_id,
            category=category,
            item_name=item_name,
            live_env_urls=live_env_urls,
        )
        return
    _reject_symlink(live_cat_dir, label="live bundle")
    if live_cat_dir.is_dir():
        _adopt_live_flat_item(
            live_cat_dir,
            ours_cat_dir,
            item_name,
            ours_flat_ext,
            live_bundle=live_bundle,
            ours_bundle=ours_bundle,
            res_id=res_id,
            category=category,
            live_env_urls=live_env_urls,
        )


def _validate_git_mirror_dir(mirror_dir: Path) -> None:
    """Refuse to overwrite dirty git repos or non-empty non-git directories."""
    if (mirror_dir / ".git").exists():
        env = dict(os.environ)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        try:
            proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(mirror_dir),
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            raise BuildGateError(
                f"Failed to inspect git_mirror repository {mirror_dir}: "
                f"{stderr}"
            ) from exc
        if proc.stdout.strip():
            raise BuildGateError(
                "Refusing to write git_mirror into a dirty git repository "
                f"with uncommitted or untracked changes: {mirror_dir}"
            )
    elif mirror_dir.exists():
        if not mirror_dir.is_dir():
            raise BuildGateError(
                f"git_mirror path exists and is not a directory: {mirror_dir}"
            )
        if any(mirror_dir.iterdir()):
            raise BuildGateError(
                "Refusing to initialize git_mirror in a non-empty non-git "
                f"directory: {mirror_dir}"
            )


def _run_mirror_git(mirror_dir: Path, env: dict[str, str], *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(mirror_dir),
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise BuildGateError(
            f"Git mirror command failed (`git {' '.join(args)}`): {stderr}"
        ) from exc
    return proc.stdout.strip()


def _commit_live_git_mirror(
    mirror_dir: Path,
    app_id: str,
    live_resources: dict[str, NormalizedResource],
) -> str:
    _validate_safe_identifier(app_id, label="app_id")
    _validate_git_mirror_dir(mirror_dir)
    mirror_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}

    if not (mirror_dir / ".git").exists():
        _run_mirror_git(mirror_dir, env, "init")
    _run_mirror_git(mirror_dir, env, "config", "user.name", "cxas-drift-mirror")
    _run_mirror_git(
        mirror_dir, env, "config", "user.email", "noreply@example.invalid"
    )
    _run_mirror_git(mirror_dir, env, "config", "commit.gpgsign", "false")

    branch_exists = (
        subprocess.run(
            [
                "git",
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/live/{app_id}",
            ],
            cwd=str(mirror_dir),
            env=env,
            check=False,
        ).returncode
        == 0
    )
    if branch_exists:
        _run_mirror_git(mirror_dir, env, "checkout", "-f", f"live/{app_id}")
    else:
        _run_mirror_git(
            mirror_dir, env, "checkout", "--orphan", f"live/{app_id}"
        )
        _run_mirror_git(mirror_dir, env, "rm", "-rf", "--ignore-unmatch", ".")

    for child in mirror_dir.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()

    for res_id, norm_res in sorted(live_resources.items()):
        _validate_safe_identifier(res_id, label="resource_id")
        out_file = mirror_dir / f"{res_id}.json"
        assert_safe_subpath(out_file, mirror_dir, label="git mirror")
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(norm_res.normalized, encoding="utf-8")

    _run_mirror_git(mirror_dir, env, "add", "-A")
    _run_mirror_git(
        mirror_dir,
        env,
        "commit",
        "--allow-empty",
        "-m",
        f"snapshot live/{app_id}",
    )
    return _run_mirror_git(mirror_dir, env, "rev-parse", "HEAD")


def _restore_bundle_backup(backup_bundle: Path, ours_bundle: Path) -> None:
    """Restore ``ours_bundle`` from ``backup_bundle`` after a failed adopt."""
    if not backup_bundle.is_dir():
        return
    if ours_bundle.exists():
        shutil.rmtree(ours_bundle)
    shutil.copytree(backup_bundle, ours_bundle)


def _resolve_drift_lockfile(
    dist_root: Path,
    ours_bundle: Path,
    app_id: str,
    eff_lock: Path | str | None,
) -> Path:
    if eff_lock is not None:
        raw_lock = Path(eff_lock)
        if raw_lock.is_symlink():
            raise BuildGateError(
                f"Symlinks are not permitted as lockfile: {raw_lock}"
            )
        resolved_lock = raw_lock.resolve()
        if not resolved_lock.is_file():
            raise BuildGateError(
                f"Explicit lockfile does not exist: {resolved_lock}"
            )
        return resolved_lock
    default_lock = ours_bundle.parent / f"{ours_bundle.name}.lock.json"
    lock_candidates = (
        default_lock,
        dist_root / f"{app_id}.lock.json",
        ours_bundle.parent / f"{app_id.replace('/', '-')}.lock.json",
    )
    resolved_lock = next(
        (c for c in lock_candidates if c.is_symlink() or c.is_file()),
        default_lock,
    )
    if resolved_lock.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as lockfile: {resolved_lock}"
        )
    return resolved_lock


def _resolve_non_overlapping_dir(
    raw_dir: Path | str | None,
    default_dir: Path | None,
    ours_bundle: Path,
    live_bundle: Path,
    *,
    label: str,
) -> Path | None:
    if raw_dir is None:
        if default_dir is None:
            return None
        resolved = default_dir.resolve()
    else:
        path = Path(raw_dir)
        if path.is_symlink():
            raise BuildGateError(
                f"Symlinks are not permitted as {label}: {path}"
            )
        resolved = path.resolve()
    if _paths_overlap(resolved, ours_bundle) or _paths_overlap(
        resolved, live_bundle
    ):
        raise BuildGateError(
            f"{label} ({resolved}) must not overlap with ours or live app "
            "bundle directories."
        )
    return resolved


def _classify_resource_status(
    res_id: str,
    base_map: Mapping[str, NormalizedResource],
    ours_map: Mapping[str, NormalizedResource],
    live_map: Mapping[str, NormalizedResource],
) -> DriftStatus:
    base_res = base_map.get(res_id)
    ours_res = ours_map.get(res_id)
    live_res = live_map.get(res_id)
    base_sha = base_res.sha256 if base_res is not None else None
    ours_sha = ours_res.sha256 if ours_res is not None else None
    live_sha = live_res.sha256 if live_res is not None else None

    if live_sha == ours_sha:
        return "CLEAN"
    if base_res is not None and live_sha == base_sha:
        return "DRIFT" if base_res.accepted_from_live else "CLEAN"
    if ours_res is not None and live_res is None and base_res is None:
        return "CLEAN"
    if base_res is not None and ours_sha == base_sha:
        return "DRIFT"
    if live_res is not None and ours_res is None and base_res is None:
        return "ORPHAN"
    return "CONFLICT"


def _write_conflict_diff(
    res_id: str,
    eff_conflicts_dir: Path,
    base_map: Mapping[str, NormalizedResource],
    ours_map: Mapping[str, NormalizedResource],
    live_map: Mapping[str, NormalizedResource],
) -> Path:
    _validate_safe_identifier(res_id, label="resource_id")
    conflict_file = eff_conflicts_dir / f"{res_id}.diff"
    assert_safe_subpath(conflict_file, eff_conflicts_dir, label="conflicts_dir")
    conflict_file.parent.mkdir(parents=True, exist_ok=True)
    live_text = live_map[res_id].normalized if res_id in live_map else ""
    ours_text = ours_map[res_id].normalized if res_id in ours_map else ""
    base_text = base_map[res_id].normalized if res_id in base_map else None
    conflict_file.write_text(
        _render_conflict_markers(live_text, ours_text, base_text=base_text),
        encoding="utf-8",
    )
    return conflict_file


def _apply_live_acceptance(
    res_id: str,
    live_bundle: Path,
    ours_bundle: Path,
    base_map: dict[str, NormalizedResource],
    ours_map: dict[str, NormalizedResource],
    live_map: Mapping[str, NormalizedResource],
) -> None:
    _adopt_live_resource_into_ours(res_id, live_bundle, ours_bundle)
    if res_id in live_map:
        accepted_res = NormalizedResource(
            resource_id=res_id,
            sha256=live_map[res_id].sha256,
            normalized=live_map[res_id].normalized,
            accepted_from_live=True,
        )
        ours_map[res_id] = accepted_res
        base_map[res_id] = accepted_res
    else:
        ours_map.pop(res_id, None)
        base_map.pop(res_id, None)


def _persist_accepted_lockfile(
    resolved_lock: Path,
    app_id: str,
    ours_bundle: Path,
    accepted_ids: set[str],
    base_map: dict[str, NormalizedResource],
    *,
    had_prior_lockfile: bool,
) -> None:
    refreshed_ours = extract_normalized_resources(ours_bundle)
    ours_map = dict(refreshed_ours)
    for acc_id in accepted_ids:
        if acc_id in refreshed_ours:
            accepted_res = NormalizedResource(
                resource_id=acc_id,
                sha256=refreshed_ours[acc_id].sha256,
                normalized=refreshed_ours[acc_id].normalized,
                accepted_from_live=True,
            )
            ours_map[acc_id] = accepted_res
            base_map[acc_id] = accepted_res
        else:
            ours_map.pop(acc_id, None)
            base_map.pop(acc_id, None)

    if not had_prior_lockfile:
        for r_id, r_val in ours_map.items():
            if r_id not in accepted_ids:
                base_map.setdefault(r_id, r_val)
    payload = _build_lockfile_payload(
        app_id, base_map, include_accepted_flags=True
    )
    write_canonical_json(resolved_lock, payload)


def _evaluate_drift_resources(
    all_ids: Sequence[str],
    *,
    base_map: dict[str, NormalizedResource],
    ours_map: dict[str, NormalizedResource],
    live_map: Mapping[str, NormalizedResource],
    ours_bundle: Path,
    live_bundle: Path,
    eff_conflicts_dir: Path,
    accept_resolved: set[str],
    force_resolved: set[str],
) -> tuple[list[ResourceDrift], set[str]]:
    drifts: list[ResourceDrift] = []
    accepted_ids: set[str] = set()
    for res_id in all_ids:
        base_sha = base_map[res_id].sha256 if res_id in base_map else None
        ours_sha = ours_map[res_id].sha256 if res_id in ours_map else None
        live_sha = live_map[res_id].sha256 if res_id in live_map else None
        status = _classify_resource_status(res_id, base_map, ours_map, live_map)
        conflict_file = (
            _write_conflict_diff(
                res_id, eff_conflicts_dir, base_map, ours_map, live_map
            )
            if status == "CONFLICT"
            else None
        )
        resolved_by: ResolutionMode | None = None
        if status != "CLEAN" and res_id in accept_resolved:
            resolved_by = "accept-live"
            _apply_live_acceptance(
                res_id, live_bundle, ours_bundle, base_map, ours_map, live_map
            )
            accepted_ids.add(res_id)
        elif status != "CLEAN" and res_id in force_resolved:
            resolved_by = "force-ours"
        drifts.append(
            ResourceDrift(
                resource_id=res_id,
                status=status,
                base_sha256=base_sha,
                ours_sha256=ours_sha,
                live_sha256=live_sha,
                resolved_by=resolved_by,
                conflict_path=conflict_file,
            )
        )
    return drifts, accepted_ids


def _resolve_drift_inputs(
    app_id: str,
    dist_dir: Path | str,
    live_dir: Path | str,
    *,
    eff_lock: Path | str | None,
    conflicts_dir: Path | str | None,
    eff_mirror: Path | str | None,
) -> tuple[Path, Path, Path, Path, Path | None]:
    _validate_safe_identifier(app_id, label="app_id")
    raw_dist, raw_live = Path(dist_dir), Path(live_dir)
    if raw_dist.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as dist directory: {raw_dist}"
        )
    if raw_live.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as live directory: {raw_live}"
        )
    dist_root = raw_dist.resolve()
    ours_bundle = _resolve_app_bundle_dir(dist_root, app_id)
    live_bundle = _resolve_app_bundle_dir(raw_live.resolve(), app_id)
    resolved_lock = _resolve_drift_lockfile(
        dist_root, ours_bundle, app_id, eff_lock
    )
    eff_conflicts_dir = _resolve_non_overlapping_dir(
        conflicts_dir,
        ours_bundle.parent / "conflicts" / app_id,
        ours_bundle,
        live_bundle,
        label="conflicts_dir",
    )
    assert eff_conflicts_dir is not None
    resolved_mirror = _resolve_non_overlapping_dir(
        eff_mirror,
        None,
        ours_bundle,
        live_bundle,
        label="git_mirror",
    )
    if resolved_mirror is not None:
        _validate_git_mirror_dir(resolved_mirror)
    return (
        ours_bundle,
        live_bundle,
        resolved_lock,
        eff_conflicts_dir,
        resolved_mirror,
    )


def _resolve_drift_selectors(
    accept_live: Sequence[str],
    force_ours: Sequence[str],
    all_ids: Sequence[str],
) -> tuple[set[str], set[str]]:
    accept_resolved = _resolve_resource_selectors(
        accept_live, all_ids, "--accept-live"
    )
    force_resolved = _resolve_resource_selectors(
        force_ours, all_ids, "--force-ours"
    )
    overlap = sorted(accept_resolved & force_resolved)
    if overlap:
        raise BuildGateError(
            f"Resource(s) {overlap} cannot specify both --accept-live and "
            "--force-ours."
        )
    return accept_resolved, force_resolved


def _run_transactional_drift(
    all_ids: Sequence[str],
    *,
    app_id: str,
    base_map: dict[str, NormalizedResource],
    ours_map: dict[str, NormalizedResource],
    live_map: Mapping[str, NormalizedResource],
    ours_bundle: Path,
    live_bundle: Path,
    resolved_lock: Path,
    eff_conflicts_dir: Path,
    accept_resolved: set[str],
    force_resolved: set[str],
    had_prior_lockfile: bool,
) -> list[ResourceDrift]:
    with tempfile.TemporaryDirectory() as tmp_backup_root:
        backup_bundle = Path(tmp_backup_root) / "ours_backup"
        if accept_resolved and ours_bundle.is_dir():
            shutil.copytree(ours_bundle, backup_bundle)
        try:
            drifts, accepted_ids = _evaluate_drift_resources(
                all_ids,
                base_map=base_map,
                ours_map=ours_map,
                live_map=live_map,
                ours_bundle=ours_bundle,
                live_bundle=live_bundle,
                eff_conflicts_dir=eff_conflicts_dir,
                accept_resolved=accept_resolved,
                force_resolved=force_resolved,
            )
            if accepted_ids:
                _persist_accepted_lockfile(
                    resolved_lock,
                    app_id,
                    ours_bundle,
                    accepted_ids,
                    base_map,
                    had_prior_lockfile=had_prior_lockfile,
                )
        except Exception:
            if accept_resolved and backup_bundle.is_dir():
                _restore_bundle_backup(backup_bundle, ours_bundle)
            raise
    return drifts


def check_drift(
    app_id: str,
    dist_dir: Path | str,
    live_dir: Path | str,
    *,
    lockfile_path: Path | str | None = None,
    lockfile: Path | str | None = None,
    conflicts_dir: Path | str | None = None,
    accept_live: Sequence[str] = (),
    force_ours: Sequence[str] = (),
    git_mirror: Path | str | None = None,
    git_mirror_dir: Path | str | None = None,
) -> DriftReport:
    """Runs per-resource 3-way (`base` vs. `ours` vs. `live`) drift check."""
    (
        ours_bundle,
        live_bundle,
        resolved_lock,
        eff_conflicts_dir,
        resolved_mirror,
    ) = _resolve_drift_inputs(
        app_id,
        dist_dir,
        live_dir,
        eff_lock=lockfile_path if lockfile_path is not None else lockfile,
        conflicts_dir=conflicts_dir,
        eff_mirror=git_mirror if git_mirror is not None else git_mirror_dir,
    )
    had_prior_lockfile = resolved_lock.is_file()
    base_map = _load_lockfile_resources(resolved_lock)
    ours_map = extract_normalized_resources(ours_bundle)
    live_map = extract_normalized_resources(live_bundle)

    all_ids = sorted(set(base_map) | set(ours_map) | set(live_map))
    accept_resolved, force_resolved = _resolve_drift_selectors(
        accept_live, force_ours, all_ids
    )
    drifts = _run_transactional_drift(
        all_ids,
        app_id=app_id,
        base_map=base_map,
        ours_map=ours_map,
        live_map=live_map,
        ours_bundle=ours_bundle,
        live_bundle=live_bundle,
        resolved_lock=resolved_lock,
        eff_conflicts_dir=eff_conflicts_dir,
        accept_resolved=accept_resolved,
        force_resolved=force_resolved,
        had_prior_lockfile=had_prior_lockfile,
    )
    mirror_commit = (
        _commit_live_git_mirror(resolved_mirror, app_id, live_map)
        if resolved_mirror is not None
        else None
    )
    return DriftReport(
        app_id=app_id, resources=drifts, git_mirror_commit=mirror_commit
    )


def enforce_pre_push_gate(
    app_dir: Path | str,
    *,
    app_id: str | None = None,
    live_dir: Path | str | None = None,
    lockfile_path: Path | str | None = None,
    conflicts_dir: Path | str | None = None,
    force_ours: Sequence[str] = (),
) -> DriftReport | None:
    """Enforces the optional 3-way drift gate prior to push."""
    raw_input = Path(app_dir)
    if raw_input.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as app directory: {raw_input}"
        )
    raw_dir = raw_input.resolve()
    eff_app_id = app_id or raw_dir.name
    bundle_dir = _resolve_app_bundle_dir(raw_dir, eff_app_id)
    if live_dir is None:
        return None
    report = check_drift(
        eff_app_id,
        bundle_dir,
        live_dir,
        lockfile_path=lockfile_path,
        conflicts_dir=conflicts_dir,
        force_ours=force_ours,
    )
    if report.has_unresolved:
        dirty = [
            f"{r.resource_id}={r.status}"
            for r in report.resources
            if r.status != "CLEAN" and r.resolved_by is None
        ]
        raise DriftGateError(
            f"Push refused for {eff_app_id}: unresolved live "
            f"drift/conflict/orphan resources: {', '.join(dirty)}",
            drift_report=report,
        )
    return report


__all__ = [
    "DriftGateError",
    "DriftReport",
    "Lockfile",
    "NormalizedResource",
    "ResourceDrift",
    "check_drift",
    "compute_bundle_sha256",
    "enforce_pre_push_gate",
    "extract_normalized_resources",
    "inspect_entrypoint_bundle",
    "normalize_json_obj",
    "read_lockfile",
    "write_lockfile",
]
