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


"""Canonical CES resource normalization for ``cxas lock`` lockfiles.

Pure functions (no filesystem access) that turn a raw CES resource config
into the form CES itself exports after a round trip: volatile control-plane
fields stripped, protobuf ``snake_case`` keys canonicalized to
``lowerCamelCase`` via the CES descriptors, proto3 defaults dropped,
order-insensitive reference lists sorted, OpenAPI ``servers[].url`` values
replaced with the CES ``$env_var`` placeholder, and server-expanded Python
tool descriptions folded back to their docstring summary.
"""

from __future__ import annotations

import ast
import inspect
import re
from typing import TYPE_CHECKING, Any

from google.cloud.ces_v1beta import types as ces_types
from google.protobuf.descriptor import Descriptor, FieldDescriptor

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "CATEGORY_OPENAPI_SPEC",
    "CES_ENV_VAR_PLACEHOLDER",
    "DISPLAY_NAME_KEYS",
    "OPEN_API_SCHEMA_FIELD_KEYS",
    "RESOURCE_DESCRIPTORS",
    "canonical_openapi_schema_lines",
    "extract_env_category_urls",
    "get_field",
    "inject_openapi_env_url",
    "normalize_app_obj",
    "normalize_json_obj",
    "normalize_python_tool_description",
]

_CREATE_TIME_KEYS = ("createTime", "create_time")
_UPDATE_TIME_KEYS = ("updateTime", "update_time")
DISPLAY_NAME_KEYS = ("displayName", "display_name")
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
OPEN_API_SCHEMA_FIELD_KEYS = ("openApiSchema", "open_api_schema")
_PYTHON_FUNCTION_KEYS = ("pythonFunction", "python_function")
_DEFAULT_RETENTION_WINDOW = "31536000s"

# ``category -> (openapi config keys, schema subdirectory name)``.
CATEGORY_OPENAPI_SPEC: dict[str, tuple[tuple[str, ...], str]] = {
    "tools": (_OPEN_API_TOOL_KEYS, "open_api_tool"),
    "toolsets": (_OPEN_API_TOOLSET_KEYS, "open_api_toolset"),
}
RESOURCE_DESCRIPTORS: dict[str, Descriptor] = {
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
    {*DISPLAY_NAME_KEYS, "locked"}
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


def get_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first present value for any casing in ``keys``, else None."""
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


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
    has_display_name = any(k in obj for k in DISPLAY_NAME_KEYS)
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
    conv_cfg = get_field(value, _CONVERSATION_LOGGING_KEYS)
    if not isinstance(conv_cfg, dict) or len(conv_cfg) != 1:
        return False
    return get_field(conv_cfg, _RETENTION_WINDOW_KEYS) == (
        _DEFAULT_RETENTION_WINDOW
    )


def normalize_app_obj(raw_app: dict[str, Any]) -> dict[str, Any]:
    norm_app = normalize_json_obj(
        raw_app, is_root=True, _descriptor=RESOURCE_DESCRIPTORS["app"]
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


def extract_env_category_urls(
    section: Any, oa_keys: tuple[str, ...]
) -> dict[str, str]:
    if not isinstance(section, dict):
        return {}
    urls: dict[str, str] = {}
    for item_name, item_cfg in section.items():
        oa = (
            get_field(item_cfg, oa_keys) if isinstance(item_cfg, dict) else None
        )
        if isinstance(oa, dict) and isinstance(oa.get("url"), str):
            urls[str(item_name)] = oa["url"]
    return urls


def canonical_openapi_schema_lines(text: str) -> list[str]:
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


def normalize_python_tool_description(
    norm_obj: dict[str, Any], py_sources: Mapping[str, str]
) -> None:
    """Normalize CES server-expanded ``pythonFunction.description`` values."""
    pf_cfg = get_field(norm_obj, _PYTHON_FUNCTION_KEYS)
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


def inject_openapi_env_url(
    norm_obj: dict[str, Any],
    category: str,
    item_name: str,
    env_urls: Mapping[str, Mapping[str, str]],
    *,
    normalize_schema_ext: bool = True,
) -> dict[str, Any] | None:
    spec = CATEGORY_OPENAPI_SPEC.get(category)
    if spec is None:
        return None
    oa_keys, _ = spec
    oa_cfg = get_field(norm_obj, oa_keys)
    if not isinstance(oa_cfg, dict):
        return None
    display_name = get_field(norm_obj, DISPLAY_NAME_KEYS)
    cat_urls = env_urls.get(category, {})
    env_key = str(display_name) if display_name is not None else item_name
    env_url = cat_urls.get(env_key, cat_urls.get(item_name))
    if env_url is not None and (
        "url" not in oa_cfg or oa_cfg.get("url") == CES_ENV_VAR_PLACEHOLDER
    ):
        oa_cfg["url"] = env_url
    if normalize_schema_ext:
        for sk in OPEN_API_SCHEMA_FIELD_KEYS:
            val = oa_cfg.get(sk)
            if isinstance(val, str) and val.endswith("open_api_schema.yml"):
                oa_cfg[sk] = val[:-4] + ".yaml"
    return oa_cfg
