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

"""Environment variable resolution for app variables, tools, and toolsets."""

import contextlib
import copy
import json
import logging
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from google.cloud.ces_v1beta import types as ces_types
from google.protobuf.descriptor import Descriptor, FieldDescriptor

from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    YAML_EXTENSIONS,
    load_config_text,
    resolve_confined_path,
)

logger = logging.getLogger(__name__)

_CONFIG_IO_ERRORS = (
    OSError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    yaml.YAMLError,
)

ENV_VAR_PLACEHOLDER = "$env_var"

RESOURCE_DESCRIPTORS: dict[str, Descriptor] = {
    "app": ces_types.App.pb().DESCRIPTOR,
    "agents": ces_types.Agent.pb().DESCRIPTOR,
    "tools": ces_types.Tool.pb().DESCRIPTOR,
    "toolsets": ces_types.Toolset.pb().DESCRIPTOR,
    "guardrails": ces_types.Guardrail.pb().DESCRIPTOR,
    "evaluations": ces_types.Evaluation.pb().DESCRIPTOR,
    "evaluationExpectations": ces_types.EvaluationExpectation.pb().DESCRIPTOR,
}
_RESOURCE_DESCRIPTORS = RESOURCE_DESCRIPTORS

# Top-level keys of an OpenAPI/Swagger document.
_OPENAPI_DOCUMENT_KEYS: tuple[str, ...] = ("openapi", "swagger")
# Top-level keys that mark a mapping as a tool/toolset manifest: display names
# plus every ``Tool.tool_type`` / ``Toolset.toolset_type`` oneof body
# (snake_case and camelCase).
_RESOURCE_MANIFEST_KEYS: frozenset[str] = frozenset(
    {"displayName", "display_name"}
    | {
        name
        for category in ("tools", "toolsets")
        for oneof in _RESOURCE_DESCRIPTORS[category].oneofs
        for proto_field in oneof.fields
        for name in (proto_field.name, proto_field.camelcase_name)
    }
)

_ENV_CATEGORY_KEYS: frozenset[str] = frozenset(
    {
        "app",
        "agents",
        "tools",
        "toolsets",
        "guardrails",
        "examples",
        "evaluations",
        "evaluationExpectations",
    }
)
_APP_VAR_DECL_KEYS: frozenset[str] = frozenset(
    {"variableDeclarations", "variable_declarations"}
)
_COMPONENT_CATEGORIES: tuple[str, ...] = (
    "tools",
    "toolsets",
    "agents",
    "guardrails",
    "evaluations",
    "evaluationExpectations",
)
CONNECTION_NAME_RE = re.compile(
    r"^projects/[^/\s]+/locations/[^/\s]+/connections/[^/\s]+$"
)
HTTP_URL_RE = re.compile(r"^https?://[^\s]+$")
SERVICE_DIRECTORY_RE = re.compile(
    r"^projects/[^/\s]+/locations/[^/\s]+/namespaces/[^/\s]+/services/[^/\s]+$"
)
SECRET_VERSION_RE = re.compile(
    r"^projects/[^/\s]+/secrets/[^/\s]+/versions/[^/\s]+$"
)
ENGINE_NAME_RE = re.compile(
    r"^projects/[^/\s]+/locations/[^/\s]+/collections/[^/\s]+/engines/[^/\s]+$"
)
DATA_STORE_NAME_RE = re.compile(
    r"^projects/[^/\s]+/locations/[^/\s]+/collections/[^/\s]+/"
    r"dataStores/[^/\s]+$"
)
RAG_CORPUS_RE = re.compile(
    r"^projects/[^/\s]+/locations/[^/\s]+/ragCorpora/[^/\s]+$"
)
INTEGRATION_VERSION_RE = re.compile(
    r"^projects/[^/\s]+/locations/[^/\s]+/integrations/[^/\s]+/"
    r"versions/[^/\s]+$"
)


@dataclass
class EnvVarExtraction:
    """Parsed environment variable defaults and any structural errors."""

    defaults: dict[str, Any] = field(default_factory=dict)
    declared_types: dict[str, str] = field(default_factory=dict)
    seen_names: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)


def _value_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return type(value).__name__


def infer_schema_type(schema: dict[str, Any]) -> str | None:
    """Return normalized CES schema type string or None if unspecified."""
    if not isinstance(schema, dict):
        return None
    raw_type = schema.get("type")
    if raw_type is not None:
        norm = str(raw_type).strip().upper()
        if norm in ("", "TYPE_UNSPECIFIED", "0"):
            return None
        return norm
    if "properties" in schema:
        return "OBJECT"
    if "items" in schema:
        return "ARRAY"
    return None


def validate_value_for_schema(value: Any, schema: dict[str, Any]) -> str | None:
    """Validate a JSON/YAML default value against a CES Schema dict.

    Returns an error description if invalid, or None if valid.
    """
    schema_type = infer_schema_type(schema)
    if schema_type is None:
        return None

    if value is None:
        if schema.get("nullable") is True:
            return None
        return (
            f"expected {schema_type}, got null "
            "(set nullable: true to allow null)"
        )

    valid = False
    if schema_type == "BOOLEAN":
        valid = isinstance(value, bool)
    elif schema_type == "INTEGER":
        valid = isinstance(value, int) and not isinstance(value, bool)
    elif schema_type == "NUMBER":
        valid = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif schema_type == "STRING":
        valid = isinstance(value, str)
    elif schema_type == "OBJECT":
        valid = isinstance(value, dict)
    elif schema_type == "ARRAY":
        valid = isinstance(value, list)
    else:
        return f"unsupported schema type '{schema.get('type')}'"

    if not valid:
        return f"expected {schema_type}, got {_value_type_name(value)}"
    return None


def parse_env_variable_declarations(env_data: Any) -> EnvVarExtraction:
    """Parse ``app.variableDeclarations`` from ``environment.json`` content."""
    result = EnvVarExtraction()
    if not isinstance(env_data, dict):
        result.errors.append("environment.json root must be a JSON object")
        return result

    if (
        "variableDeclarations" in env_data
        or "variable_declarations" in env_data
    ):
        result.errors.append(
            "Found top-level 'variableDeclarations' in environment.json; "
            "nest it under 'app.variableDeclarations'"
        )

    app_section = env_data.get("app")
    if app_section is None:
        return result
    if not isinstance(app_section, dict):
        result.errors.append(
            "Field 'app' in environment.json must be a JSON object"
        )
        return result

    has_camel = "variableDeclarations" in app_section
    has_snake = "variable_declarations" in app_section
    if not has_camel and not has_snake:
        return result

    raw_decls = (
        app_section["variableDeclarations"]
        if has_camel
        else app_section["variable_declarations"]
    )
    if not isinstance(raw_decls, list):
        result.errors.append(
            "Field 'app.variableDeclarations' in environment.json must be a "
            "list"
        )
        return result

    for idx, entry in enumerate(raw_decls):
        if not isinstance(entry, dict):
            result.errors.append(
                f"app.variableDeclarations[{idx}] in environment.json must be "
                "an object"
            )
            continue

        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            result.errors.append(
                f"app.variableDeclarations[{idx}] in environment.json is "
                "missing a non-empty string 'name'"
            )
            continue

        if name in result.seen_names:
            result.errors.append(
                f"Duplicate variable '{name}' in environment.json "
                "app.variableDeclarations"
            )
            continue
        result.seen_names.add(name)

        schema = entry.get("schema")
        if not isinstance(schema, dict) or "default" not in schema:
            result.errors.append(
                f"Variable '{name}' in environment.json "
                "app.variableDeclarations must define 'schema.default'"
            )
            continue

        raw_type = schema.get("type")
        if isinstance(raw_type, str) and raw_type.strip():
            result.declared_types[name] = raw_type.strip()

        default_val = schema["default"]
        if default_val == ENV_VAR_PLACEHOLDER:
            result.errors.append(
                f"Variable '{name}' in environment.json "
                f"app.variableDeclarations has unresolved "
                f"'{ENV_VAR_PLACEHOLDER}' as schema.default"
            )
            continue

        result.defaults[name] = default_val

    return result


def extract_env_variable_defaults(
    env_data: Any,
) -> tuple[dict[str, Any], list[str]]:
    """Return ``(defaults_by_name, errors)`` from ``environment.json`` data."""
    parsed = parse_env_variable_declarations(env_data)
    return parsed.defaults, parsed.errors


def _find_app_config_file(app_dir: Path) -> Path | None:
    for name in APP_CONFIG_FILENAMES:
        candidate = app_dir / name
        if candidate.is_file():
            return candidate
    return None


def _load_config_file(path: Path, *, yaml12: bool = False) -> Any:
    return load_config_text(
        path, path.read_text(encoding="utf-8"), yaml12=yaml12
    )


def _write_config_file(path: Path, data: dict[str, Any]) -> None:
    if path.suffix in YAML_EXTENSIONS:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    else:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _get_variable_declarations_list(
    app_data: dict[str, Any],
) -> list[Any] | None:
    if "variableDeclarations" in app_data:
        decls = app_data["variableDeclarations"]
    elif "variable_declarations" in app_data:
        decls = app_data["variable_declarations"]
    else:
        return None
    return decls if isinstance(decls, list) else None


def collect_env_var_declaration_names(
    app_dir: str | Path, *, yaml12: bool = False
) -> set[str]:
    """Return variable names whose ``schema.default`` is ``"$env_var"``."""
    app_cfg = _find_app_config_file(Path(app_dir))
    if app_cfg is None:
        return set()
    try:
        app_data = _load_config_file(app_cfg, yaml12=yaml12)
    except _CONFIG_IO_ERRORS:
        return set()
    if not isinstance(app_data, dict):
        return set()
    decls = _get_variable_declarations_list(app_data)
    if not decls:
        return set()

    names: set[str] = set()
    for decl in decls:
        if not isinstance(decl, dict):
            continue
        name = decl.get("name")
        schema = decl.get("schema")
        if (
            isinstance(name, str)
            and name
            and isinstance(schema, dict)
            and schema.get("default") == ENV_VAR_PLACEHOLDER
        ):
            names.add(name)
    return names


def resolve_app_env_variables_in_dir(
    app_dir: str | Path, *, yaml12: bool = False
) -> list[str]:
    """Resolve ``"$env_var"`` defaults in staged ``app.json`` / ``app.yaml``.

    Reads ``environment.json`` in ``app_dir``, validates structure and schema
    types, substitutes concrete defaults into ``app.json`` / ``app.yaml`` in
    place, and returns the resolved variable names. Raises ``ValueError`` if
    any placeholder cannot be resolved or fails type validation.
    """
    root = Path(app_dir)
    app_cfg = _find_app_config_file(root)
    env_path = root / "environment.json"

    placeholder_decls: list[dict[str, Any]] = []
    app_data: Any = None
    if app_cfg is not None:
        try:
            app_data = _load_config_file(app_cfg, yaml12=yaml12)
        except (json.JSONDecodeError, yaml.YAMLError) as e:
            raise ValueError(f"Invalid {app_cfg.name}: {e}") from e
        if isinstance(app_data, dict):
            decls = _get_variable_declarations_list(app_data)
            if decls:
                for decl in decls:
                    if not isinstance(decl, dict):
                        continue
                    name = decl.get("name")
                    schema = decl.get("schema")
                    if (
                        isinstance(name, str)
                        and name
                        and isinstance(schema, dict)
                        and schema.get("default") == ENV_VAR_PLACEHOLDER
                    ):
                        placeholder_decls.append(decl)

    if not placeholder_decls:
        if env_path.is_file():
            try:
                raw_env = json.loads(env_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return []
            if isinstance(raw_env, dict) and (
                "variableDeclarations" in raw_env
                or "variable_declarations" in raw_env
            ):
                raise ValueError(
                    "Found top-level 'variableDeclarations' in "
                    "environment.json; nest it under "
                    "'app.variableDeclarations' and set 'schema.default' to "
                    f"'{ENV_VAR_PLACEHOLDER}' in app config"
                )
        return []

    assert app_cfg is not None
    if not env_path.is_file():
        missing_list = ", ".join(d["name"] for d in placeholder_decls)
        raise ValueError(
            f"{app_cfg.name} declares '{ENV_VAR_PLACEHOLDER}' for variable(s) "
            f"[{missing_list}], but environment.json was not found "
            "(add environment.json to the app directory or pass --env-file)"
        )

    try:
        env_data = json.loads(env_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in environment.json: {e}") from e

    parsed = parse_env_variable_declarations(env_data)
    errors = list(parsed.errors)
    resolved_names: list[str] = []

    for decl in placeholder_decls:
        var_name = decl["name"]
        schema = decl["schema"]
        if var_name not in parsed.defaults:
            if var_name not in parsed.seen_names:
                errors.append(
                    f"Variable '{var_name}' has schema.default="
                    f"'{ENV_VAR_PLACEHOLDER}' in {app_cfg.name} but is missing "
                    "from environment.json under 'app.variableDeclarations'"
                )
            continue

        resolved_val = parsed.defaults[var_name]
        type_err = validate_value_for_schema(resolved_val, schema)
        if type_err:
            errors.append(
                f"Variable '{var_name}' in environment.json has invalid "
                f"schema.default ({type_err})"
            )
            continue

        schema["default"] = resolved_val
        resolved_names.append(var_name)

    if errors:
        raise ValueError("; ".join(errors))

    _write_config_file(app_cfg, app_data)
    return resolved_names


def preserve_env_var_placeholders_on_pull(
    app_dir: str | Path,
    previous_env_var_names: set[str],
    previous_env_defaults: dict[str, Any] | None = None,
) -> list[str]:
    """Restore ``"$env_var"`` in pulled app config and sync environment.json.

    For each variable in ``previous_env_var_names`` that still exists in the
    exported ``app.json`` / ``app.yaml``, writes its exported default into
    ``environment.json`` under ``app.variableDeclarations`` and restores
    ``schema.default = "$env_var"`` in the local app config.
    """
    if not previous_env_var_names:
        return []

    root = Path(app_dir)
    app_cfg = _find_app_config_file(root)
    if app_cfg is None:
        return []

    try:
        app_data = _load_config_file(app_cfg)
    except (json.JSONDecodeError, yaml.YAMLError, OSError):
        return []
    if not isinstance(app_data, dict):
        return []

    decls = _get_variable_declarations_list(app_data)
    if not decls:
        return []

    preserved: list[str] = []
    exported_updates: list[tuple[str, Any, str | None]] = []
    fallback_defaults = previous_env_defaults or {}

    for decl in decls:
        if not isinstance(decl, dict):
            continue
        name = decl.get("name")
        schema = decl.get("schema")
        if (
            not isinstance(name, str)
            or name not in previous_env_var_names
            or not isinstance(schema, dict)
        ):
            continue

        var_type = (
            schema.get("type") if isinstance(schema.get("type"), str) else None
        )
        if "default" in schema and schema["default"] != ENV_VAR_PLACEHOLDER:
            exported_updates.append((name, schema["default"], var_type))
        elif name in fallback_defaults:
            exported_updates.append((name, fallback_defaults[name], var_type))

        schema["default"] = ENV_VAR_PLACEHOLDER
        preserved.append(name)

    if not preserved:
        return []

    _write_config_file(app_cfg, app_data)

    if exported_updates:
        env_path = root / "environment.json"
        env_data: dict[str, Any] = {}
        if env_path.is_file():
            try:
                loaded = json.loads(env_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    env_data = loaded
            except (json.JSONDecodeError, OSError):
                env_data = {}

        app_section = env_data.get("app")
        if not isinstance(app_section, dict):
            app_section = {}
            env_data["app"] = app_section

        decl_key = (
            "variable_declarations"
            if "variable_declarations" in app_section
            and "variableDeclarations" not in app_section
            else "variableDeclarations"
        )
        env_decls = app_section.get(decl_key)
        if not isinstance(env_decls, list):
            env_decls = []
            app_section[decl_key] = env_decls

        by_name: dict[str, dict[str, Any]] = {}
        for item in env_decls:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                by_name[item["name"]] = item

        for var_name, val, var_type in exported_updates:
            if var_name in by_name:
                existing_entry = by_name[var_name]
                entry_schema = existing_entry.get("schema")
                if not isinstance(entry_schema, dict):
                    entry_schema = {}
                    existing_entry["schema"] = entry_schema
                if var_type and "type" not in entry_schema:
                    entry_schema["type"] = var_type
                entry_schema["default"] = val
            else:
                new_schema: dict[str, Any] = {}
                if var_type:
                    new_schema["type"] = var_type
                new_schema["default"] = val
                entry = {"name": var_name, "schema": new_schema}
                env_decls.append(entry)
                by_name[var_name] = entry

        env_path.write_text(
            json.dumps(env_data, indent=2) + "\n", encoding="utf-8"
        )

    return preserved


_TOOL_AND_TOOLSET_CATEGORIES: tuple[str, ...] = ("tools", "toolsets")

_TOOL_NAME_CONTAINERS: tuple[str, ...] = (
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

_EXACT_PATH_VALIDATORS: dict[tuple[str, ...], tuple[re.Pattern[str], str]] = {
    ("connector_toolset", "connection"): (
        CONNECTION_NAME_RE,
        "projects/{project}/locations/{location}/connections/{connection}",
    ),
    ("connector_tool", "connection"): (
        CONNECTION_NAME_RE,
        "projects/{project}/locations/{location}/connections/{connection}",
    ),
    ("mcp_toolset", "server_address"): (
        HTTP_URL_RE,
        "https://<host>/<path>",
    ),
    ("mcp_tool", "server_address"): (
        HTTP_URL_RE,
        "https://<host>/<path>",
    ),
    ("open_api_tool", "url"): (
        HTTP_URL_RE,
        "https://<host>/<path>",
    ),
    ("open_api_toolset", "url"): (
        HTTP_URL_RE,
        "https://<host>/<path>",
    ),
    ("file_search_tool", "file_corpus"): (
        RAG_CORPUS_RE,
        "projects/{project}/locations/{location}/ragCorpora/{rag_corpus}",
    ),
    ("data_store_tool", "engine_source", "engine"): (
        ENGINE_NAME_RE,
        "projects/{project}/locations/{location}/collections/{collection}/"
        "engines/{engine}",
    ),
    ("data_store_tool", "boost_specs", "data_stores"): (
        DATA_STORE_NAME_RE,
        "projects/{project}/locations/{location}/collections/{collection}/"
        "dataStores/{dataStore}",
    ),
    ("application_integration_tool", "integration_version"): (
        INTEGRATION_VERSION_RE,
        "projects/{project}/locations/{location}/integrations/{integration}/"
        "versions/{version}",
    ),
    ("google_search_tool", "context_urls"): (
        HTTP_URL_RE,
        "https://<host>/<path>",
    ),
}

_SUFFIX_PATH_VALIDATORS: dict[tuple[str, ...], tuple[re.Pattern[str], str]] = {
    ("service_directory_config", "service"): (
        SERVICE_DIRECTORY_RE,
        "projects/{project}/locations/{location}/namespaces/{namespace}/"
        "services/{service}",
    ),
    ("api_key_config", "api_key_secret_version"): (
        SECRET_VERSION_RE,
        "projects/{project}/secrets/{secret}/versions/{version}",
    ),
    ("oauth_config", "client_secret_version"): (
        SECRET_VERSION_RE,
        "projects/{project}/secrets/{secret}/versions/{version}",
    ),
    ("oauth_config", "token_endpoint"): (
        HTTP_URL_RE,
        "https://<host>/<path>",
    ),
    ("data_store", "name"): (
        DATA_STORE_NAME_RE,
        "projects/{project}/locations/{location}/collections/{collection}/"
        "dataStores/{dataStore}",
    ),
    ("supported_interfaces", "url"): (
        HTTP_URL_RE,
        "https://<host>/<path>",
    ),
}


@dataclass
class ResourceEnvIssue:
    """Validation issue for a tool/toolset ``$env_var`` placeholder."""

    is_env_file_issue: bool
    manifest_path: Path | None
    message: str
    fix: str


@dataclass(frozen=True)
class ResourceEnvPlaceholder:
    """A ``$env_var`` placeholder discovered in a tool or toolset manifest."""

    category: str
    entry: str
    label: str
    candidate_keys: tuple[str, ...]
    manifest_path: Path
    field_path: tuple[str | int, ...]
    is_list_placeholder: bool = False
    openapi_schema_path: Path | None = None
    openapi_schema_inline: bool = False


def is_valid_connection_resource_name(value: Any) -> bool:
    """Return True if ``value`` matches Integration Connectors Connection."""
    return isinstance(value, str) and bool(CONNECTION_NAME_RE.match(value))


def _sanitize_resource_key(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-_]", "_", name)


def _to_snake(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def _to_camel(name: str) -> str:
    parts = name.split("_")
    if len(parts) <= 1:
        return name
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:] if p)


def _find_dict_key(mapping: dict[str, Any], key: str) -> str | None:
    if key in mapping:
        return key
    camel = _to_camel(key)
    if camel in mapping:
        return camel
    snake = _to_snake(key)
    if snake in mapping:
        return snake
    return None


def _format_field_path(field_path: tuple[str | int, ...]) -> str:
    out = ""
    for part in field_path:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out = f"{out}.{part}" if out else part
    return out


def _get_field_validator(
    field_path: tuple[str | int, ...],
) -> tuple[re.Pattern[str], str] | None:
    str_parts = tuple(_to_snake(p) for p in field_path if isinstance(p, str))
    if str_parts in _EXACT_PATH_VALIDATORS:
        return _EXACT_PATH_VALIDATORS[str_parts]
    for suffix_len in (2, 1):
        if len(str_parts) >= suffix_len:
            suffix = str_parts[-suffix_len:]
            if suffix in _SUFFIX_PATH_VALIDATORS:
                return _SUFFIX_PATH_VALIDATORS[suffix]
    return None


def iter_category_manifests(
    app_dir: Path, category: str, *, all_extensions: bool = False
) -> list[tuple[str, Path]]:
    """Yield ``(entry_stem, manifest_path)`` under ``<app_dir>/<category>``."""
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
                    if not all_extensions:
                        break
        elif (
            child.is_file() and child.suffix in CONFIG_EXTENSIONS and child.stem
        ):
            manifests.append((child.stem, child))
    return manifests


def _get_resource_candidate_keys(
    category: str, entry: str, data: dict[str, Any]
) -> tuple[str, tuple[str, ...]]:
    """Return ``(label, ordered_candidate_env_keys)`` for a tool or toolset."""
    keys: list[str] = []
    for key_name in ("displayName", "display_name"):
        val = data.get(key_name)
        if isinstance(val, str) and val.strip() and val.strip() not in keys:
            keys.append(val.strip())

    if category == "tools":
        for container_key in _TOOL_NAME_CONTAINERS:
            sub = data.get(container_key)
            if isinstance(sub, dict):
                sub_name = sub.get("name")
                if (
                    isinstance(sub_name, str)
                    and sub_name.strip()
                    and sub_name.strip() not in keys
                ):
                    keys.append(sub_name.strip())

    if entry not in keys:
        keys.append(entry)

    return keys[0], tuple(keys)


def resolve_proto_field(
    desc: Descriptor | None, key: str
) -> FieldDescriptor | None:
    """Find a field on ``desc`` matching ``key`` (snake_case or camelCase)."""
    if desc is None or desc.full_name.startswith("google.protobuf."):
        return None
    for proto_field in desc.fields:
        if key in (proto_field.name, proto_field.camelcase_name):
            return proto_field
    return None


def coerce_bool(value: Any) -> bool | None:
    """Coerce a boolean, 0/1 integer, or stringified boolean to ``bool``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes"):
            return True
        if norm in ("false", "0", "no"):
            return False
    return None


_resolve_proto_field = resolve_proto_field
_coerce_bool = coerce_bool


def _collect_placeholders_from_dict(
    node: dict[str, Any],
    desc: Descriptor | None,
    prefix: tuple[str | int, ...],
    out: list[tuple[tuple[str | int, ...], bool]],
) -> None:
    for key, val in node.items():
        proto_field = _resolve_proto_field(desc, key)
        if (
            proto_field is not None
            and proto_field.type == FieldDescriptor.TYPE_BOOL
            and not proto_field.is_repeated
        ):
            continue

        cur_path = (*prefix, key)
        if val == ENV_VAR_PLACEHOLDER:
            out.append((cur_path, False))
            continue

        child_desc = None
        is_bool_map = False
        if (
            proto_field is not None
            and proto_field.type == FieldDescriptor.TYPE_MESSAGE
            and proto_field.message_type is not None
            and not proto_field.message_type.full_name.startswith(
                "google.protobuf."
            )
        ):
            if proto_field.message_type.GetOptions().map_entry:
                val_field = proto_field.message_type.fields_by_name["value"]
                if val_field.type == FieldDescriptor.TYPE_BOOL:
                    is_bool_map = True
                elif val_field.type == FieldDescriptor.TYPE_MESSAGE:
                    child_desc = val_field.message_type
            else:
                child_desc = proto_field.message_type

        if is_bool_map:
            continue

        if isinstance(val, dict):
            if (
                proto_field is not None
                and proto_field.type == FieldDescriptor.TYPE_MESSAGE
                and proto_field.message_type is not None
                and proto_field.message_type.GetOptions().map_entry
            ):
                for map_k, map_v in val.items():
                    map_path = (*cur_path, map_k)
                    if map_v == ENV_VAR_PLACEHOLDER:
                        out.append((map_path, False))
                    elif isinstance(map_v, dict):
                        _collect_placeholders_from_dict(
                            map_v, child_desc, map_path, out
                        )
            else:
                _collect_placeholders_from_dict(val, child_desc, cur_path, out)
        elif isinstance(val, list) and val:
            if all(item == ENV_VAR_PLACEHOLDER for item in val):
                out.append((cur_path, True))
            else:
                for idx, item in enumerate(val):
                    item_path = (*cur_path, idx)
                    if item == ENV_VAR_PLACEHOLDER:
                        out.append((item_path, False))
                    elif isinstance(item, dict):
                        _collect_placeholders_from_dict(
                            item, child_desc, item_path, out
                        )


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


def _find_confined_schema_file(
    root: Path, ref: str, manifest_dir: Path | None
) -> Path | None:
    """Resolve an OpenAPI schema file ref app-root-first, then
    manifest-relative; both lookups reject traversal and symlinks."""
    try:
        return resolve_confined_manifest_ref(root, ref, manifest_dir)
    except ValueError:
        return None


_OPENAPI_SECTIONS: tuple[str, ...] = (
    "openApiTool",
    "open_api_tool",
    "openApiToolset",
    "open_api_toolset",
)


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
        schema_key = _find_dict_key(oa, "openApiSchema")
        if schema_key is None:
            continue
        ref = parse_openapi_schema_file_ref(oa.get(schema_key))
        if ref is not None:
            return ref
    return None


def _inspect_openapi_schema_value(
    root: Path,
    oa_key: str,
    schema_val: str,
    manifest_dir: Path | None = None,
) -> tuple[tuple[str, str], Path | None, bool] | None:
    if schema_val == ENV_VAR_PLACEHOLDER:
        return None
    if ENV_VAR_PLACEHOLDER in schema_val:
        return (oa_key, "url"), None, True
    ref = parse_openapi_schema_file_ref(schema_val)
    if ref is None:
        return None
    candidate_path = _find_confined_schema_file(root, ref, manifest_dir)
    if candidate_path is None:
        return None
    try:
        raw = candidate_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if ENV_VAR_PLACEHOLDER in raw:
        return (oa_key, "url"), candidate_path, False
    return None


def _detect_openapi_schema_placeholder(
    root: Path,
    category: str,
    data: dict[str, Any],
    manifest_dir: Path | None = None,
) -> tuple[tuple[str, str], Path | None, bool] | None:
    """Return ``((oa_key, 'url'), schema_path, is_inline)`` if OpenAPI schema
    contains ``$env_var``.
    """
    oa_candidates = (
        ("openApiToolset", "open_api_toolset")
        if category == "toolsets"
        else ("openApiTool", "open_api_tool")
    )
    for oa_key in oa_candidates:
        oa = data.get(oa_key)
        if not isinstance(oa, dict):
            continue
        schema_key = _find_dict_key(oa, "openApiSchema")
        schema_val = oa.get(schema_key) if schema_key is not None else None
        if not isinstance(schema_val, str) or not schema_val.strip():
            continue
        return _inspect_openapi_schema_value(
            root, oa_key, schema_val, manifest_dir
        )
    return None


def is_openapi_schema_document(data: object) -> bool:
    """Return True if ``data`` is an OpenAPI/Swagger document, not a resource.

    The top level must have ``openapi`` or ``swagger`` and none of the
    tool/toolset manifest keys (display names or tool/toolset bodies).
    """
    if not isinstance(data, dict):
        return False
    if any(
        k in data for k in (*_RESOURCE_MANIFEST_KEYS, *_TOOL_NAME_CONTAINERS)
    ):
        return False
    return any(k in data for k in _OPENAPI_DOCUMENT_KEYS)


def is_openapi_schema_file(path: Path, *, yaml12: bool = False) -> bool:
    """``is_openapi_schema_document`` for a file; unreadable or unparsable
    files are not treated as schema documents.
    """
    try:
        data = _load_config_file(path, yaml12=yaml12)
    except _CONFIG_IO_ERRORS:
        return False
    return is_openapi_schema_document(data)


def _is_flat_schema_manifest(
    root: Path, category: str, mpath: Path, data: object
) -> bool:
    """True for an OpenAPI document placed directly in ``<root>/<category>``.

    Directory-form entries (``tools/api/api.yaml``) are never skipped.
    """
    return mpath.parent == root / category and is_openapi_schema_document(data)


def collect_tool_and_toolset_env_var_placeholders(
    app_dir: str | Path,
    *,
    yaml12: bool = False,
    skip_schema_documents: bool = False,
) -> list[ResourceEnvPlaceholder]:
    """Return all non-boolean ``"$env_var"`` placeholders across ``tools/``
    and ``toolsets/`` manifests (including OpenAPI schemas with ``$env_var``).

    With ``skip_schema_documents``, OpenAPI documents placed directly in
    ``tools/`` / ``toolsets/`` are not treated as resources; their
    placeholders resolve through the tool or toolset that references them.
    The default keeps them (``cxas pull`` relies on that).
    """
    root = Path(app_dir)
    found: list[ResourceEnvPlaceholder] = []

    for category in _TOOL_AND_TOOLSET_CATEGORIES:
        cat_desc = _RESOURCE_DESCRIPTORS.get(category)
        for entry, mpath in iter_category_manifests(root, category):
            try:
                data = _load_config_file(mpath, yaml12=yaml12)
            except _CONFIG_IO_ERRORS:
                continue
            if not isinstance(data, dict) or (
                skip_schema_documents
                and _is_flat_schema_manifest(root, category, mpath, data)
            ):
                continue

            label, cand_keys = _get_resource_candidate_keys(
                category, entry, data
            )
            raw_paths: list[tuple[tuple[str | int, ...], bool]] = []
            _collect_placeholders_from_dict(data, cat_desc, (), raw_paths)
            for field_path, is_list in raw_paths:
                found.append(
                    ResourceEnvPlaceholder(
                        category=category,
                        entry=entry,
                        label=label,
                        candidate_keys=cand_keys,
                        manifest_path=mpath,
                        field_path=field_path,
                        is_list_placeholder=is_list,
                    )
                )

            oa_hit = _detect_openapi_schema_placeholder(
                root, category, data, mpath.parent
            )
            if oa_hit is not None:
                oa_url_path, schema_path, is_inline = oa_hit
                found.append(
                    ResourceEnvPlaceholder(
                        category=category,
                        entry=entry,
                        label=label,
                        candidate_keys=cand_keys,
                        manifest_path=mpath,
                        field_path=oa_url_path,
                        is_list_placeholder=False,
                        openapi_schema_path=schema_path,
                        openapi_schema_inline=is_inline,
                    )
                )

    return found


def _lookup_env_resource_spec(
    cat_env: dict[str, Any], candidate_keys: tuple[str, ...]
) -> tuple[str, Any, bool]:
    for key in candidate_keys:
        if key in cat_env:
            return key, cat_env[key], True
    return candidate_keys[0], None, False


def _get_nested_env_value(
    spec: Any, field_path: tuple[str | int, ...]
) -> tuple[bool, Any]:
    cur = spec
    for part in field_path:
        if isinstance(part, int):
            if not isinstance(cur, list) or part >= len(cur):
                return False, None
            cur = cur[part]
        else:
            if not isinstance(cur, dict):
                return False, None
            matched_key = _find_dict_key(cur, part)
            if matched_key is None:
                return False, None
            cur = cur[matched_key]
    return True, cur


def _set_nested_value(
    container: Any, field_path: tuple[str | int, ...], value: Any
) -> None:
    cur = container
    for idx, part in enumerate(field_path[:-1]):
        nxt = field_path[idx + 1]
        if isinstance(part, int):
            while len(cur) <= part:
                cur.append({} if isinstance(nxt, str) else [])
            if isinstance(nxt, str) and not isinstance(cur[part], dict):
                cur[part] = {}
            elif isinstance(nxt, int) and not isinstance(cur[part], list):
                cur[part] = []
            cur = cur[part]
        else:
            matched_key = _find_dict_key(cur, part) or part
            existing = cur.get(matched_key)
            if isinstance(nxt, str) and not isinstance(existing, dict):
                cur[matched_key] = {}
            elif isinstance(nxt, int) and not isinstance(existing, list):
                cur[matched_key] = []
            cur = cur[matched_key]

    last = field_path[-1]
    if isinstance(last, int):
        while len(cur) <= last:
            cur.append(None)
        cur[last] = value
    else:
        matched_key = _find_dict_key(cur, last) or last
        cur[matched_key] = value


def _validate_resolved_string(
    val: Any,
    placeholder: ResourceEnvPlaceholder,
    expected_path: str,
    env_label: str,
) -> ResourceEnvIssue | None:
    kind = "Toolset" if placeholder.category == "toolsets" else "Tool"
    validator = _get_field_validator(placeholder.field_path)
    expected_hint = validator[1] if validator is not None else "non-empty value"

    if val == ENV_VAR_PLACEHOLDER:
        return ResourceEnvIssue(
            is_env_file_issue=True,
            manifest_path=placeholder.manifest_path,
            message=(
                f"{kind} '{placeholder.label}' in {env_label} under "
                f"'{expected_path}' has unresolved '{ENV_VAR_PLACEHOLDER}'"
            ),
            fix=(
                f"Replace '{ENV_VAR_PLACEHOLDER}' at '{expected_path}' in "
                f"{env_label} with the concrete value ({expected_hint})"
            ),
        )

    if not isinstance(val, str) or not val.strip():
        return ResourceEnvIssue(
            is_env_file_issue=True,
            manifest_path=placeholder.manifest_path,
            message=(
                f"{kind} '{placeholder.label}' in {env_label} under "
                f"'{expected_path}' must be a non-empty string "
                f"(got {_value_type_name(val)})"
            ),
            fix=f"Set '{expected_path}' in {env_label} to '{expected_hint}'",
        )

    if validator is not None:
        pattern, pattern_desc = validator
        if not pattern.match(val):
            return ResourceEnvIssue(
                is_env_file_issue=True,
                manifest_path=placeholder.manifest_path,
                message=(
                    f"{kind} '{placeholder.label}' in {env_label} under "
                    f"'{expected_path}' has invalid value '{val}' "
                    f"(expected '{pattern_desc}')"
                ),
                fix=(
                    f"Update '{expected_path}' in {env_label} to match "
                    f"'{pattern_desc}'"
                ),
            )
    return None


def _dedupe_resource_issues(
    issues: list[ResourceEnvIssue],
) -> list[ResourceEnvIssue]:
    seen: set[tuple[bool, Path | None, str]] = set()
    unique: list[ResourceEnvIssue] = []
    for issue in issues:
        key = (issue.is_env_file_issue, issue.manifest_path, issue.message)
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    return unique


def validate_tool_and_toolset_env_vars(
    app_dir: str | Path,
    env_data: Any,
    env_label: str = "environment.json",
    *,
    yaml12: bool = False,
    skip_schema_documents: bool = True,
) -> tuple[
    list[tuple[ResourceEnvPlaceholder, Any]],
    list[str],
    list[ResourceEnvIssue],
]:
    """Validate all ``tools/`` and ``toolsets/`` ``"$env_var"`` placeholders
    against ``env_data``.

    Returns ``(resolutions, resolved_labels, issues)``.
    """
    placeholders = collect_tool_and_toolset_env_var_placeholders(
        app_dir, yaml12=yaml12, skip_schema_documents=skip_schema_documents
    )
    if not placeholders:
        return [], [], []

    issues: list[ResourceEnvIssue] = []
    if not isinstance(env_data, dict):
        issues.append(
            ResourceEnvIssue(
                is_env_file_issue=True,
                manifest_path=None,
                message=f"{env_label} root must be a JSON object",
                fix=(
                    f"Ensure {env_label} is a JSON object with 'tools' / "
                    "'toolsets' mappings"
                ),
            )
        )
        return [], [], issues

    for category in sorted({p.category for p in placeholders}):
        cat_val = env_data.get(category)
        if cat_val is not None and not isinstance(cat_val, dict):
            issues.append(
                ResourceEnvIssue(
                    is_env_file_issue=True,
                    manifest_path=None,
                    message=(
                        f"Field '{category}' in {env_label} must be a JSON "
                        "object"
                    ),
                    fix=(
                        f"Set '{category}' in {env_label} to an object keyed "
                        "by displayName (or directory name)"
                    ),
                )
            )
    if issues:
        return [], [], issues

    resolutions: list[tuple[ResourceEnvPlaceholder, Any]] = []
    resolved_labels: list[str] = []

    for ph in placeholders:
        cat_map = env_data.get(ph.category)
        cat_dict = cat_map if isinstance(cat_map, dict) else {}
        matched_key, spec, found = _lookup_env_resource_spec(
            cat_dict, ph.candidate_keys
        )
        field_dotted = _format_field_path(ph.field_path)
        expected_path = f"{ph.category}.{matched_key}.{field_dotted}"
        kind = "Toolset" if ph.category == "toolsets" else "Tool"

        if not found or not isinstance(spec, dict):
            issues.append(
                ResourceEnvIssue(
                    is_env_file_issue=False,
                    manifest_path=ph.manifest_path,
                    message=(
                        f"{kind} '{ph.label}' uses '{ENV_VAR_PLACEHOLDER}' for "
                        f"'{field_dotted}' in {ph.manifest_path.name} but is "
                        f"missing from {env_label} under '{expected_path}'"
                    ),
                    fix=f"Add '{expected_path}' in {env_label}",
                )
            )
            continue

        val_found, raw_val = _get_nested_env_value(spec, ph.field_path)
        if not val_found:
            issues.append(
                ResourceEnvIssue(
                    is_env_file_issue=True,
                    manifest_path=ph.manifest_path,
                    message=(
                        f"{kind} '{ph.label}' uses '{ENV_VAR_PLACEHOLDER}' for "
                        f"'{field_dotted}' in {ph.manifest_path.name} but "
                        f"'{expected_path}' is missing in {env_label}"
                    ),
                    fix=f"Set '{expected_path}' in {env_label}",
                )
            )
            continue

        if ph.is_list_placeholder:
            if not isinstance(raw_val, list) or not raw_val:
                issues.append(
                    ResourceEnvIssue(
                        is_env_file_issue=True,
                        manifest_path=ph.manifest_path,
                        message=(
                            f"{kind} '{ph.label}' in {env_label} under "
                            f"'{expected_path}' must be a non-empty list of "
                            f"strings (got {_value_type_name(raw_val)})"
                        ),
                        fix=(
                            f"Set '{expected_path}' in {env_label} to a "
                            "non-empty list of strings"
                        ),
                    )
                )
                continue
            item_failed = False
            for idx, item in enumerate(raw_val):
                item_issue = _validate_resolved_string(
                    item, ph, f"{expected_path}[{idx}]", env_label
                )
                if item_issue is not None:
                    issues.append(item_issue)
                    item_failed = True
            if item_failed:
                continue
        else:
            issue = _validate_resolved_string(
                raw_val, ph, expected_path, env_label
            )
            if issue is not None:
                issues.append(issue)
                continue

        resolutions.append((ph, raw_val))
        resolved_labels.append(f"{ph.label}.{field_dotted}")

    issues.extend(
        _shared_schema_conflict_issues(Path(app_dir), resolutions, env_label)
    )
    return (
        resolutions,
        list(dict.fromkeys(resolved_labels)),
        _dedupe_resource_issues(issues),
    )


def _group_schema_resolutions(
    resolutions: list[tuple[ResourceEnvPlaceholder, Any]],
) -> dict[Path, list[tuple[ResourceEnvPlaceholder, str]]]:
    by_schema: dict[Path, list[tuple[ResourceEnvPlaceholder, str]]] = {}
    for ph, val in resolutions:
        if ph.openapi_schema_path is not None:
            by_schema.setdefault(ph.openapi_schema_path.resolve(), []).append(
                (ph, str(val))
            )
    return by_schema


def _shared_schema_conflict_issues(
    root: Path,
    resolutions: list[tuple[ResourceEnvPlaceholder, Any]],
    env_label: str,
) -> list[ResourceEnvIssue]:
    """Report shared OpenAPI schema files resolved to conflicting values."""
    resolved_root = root.resolve()
    issues: list[ResourceEnvIssue] = []
    for schema_path, items in sorted(
        _group_schema_resolutions(resolutions).items()
    ):
        unique_vals = sorted({val for _, val in items})
        if len(unique_vals) <= 1:
            continue
        labels = ", ".join(sorted({ph.label for ph, _ in items}))
        schema_label = (
            schema_path.relative_to(resolved_root).as_posix()
            if schema_path.is_relative_to(resolved_root)
            else schema_path.name
        )
        issues.append(
            ResourceEnvIssue(
                is_env_file_issue=True,
                manifest_path=None,
                message=(
                    f"Conflicting '{ENV_VAR_PLACEHOLDER}' values for shared "
                    f"OpenAPI schema '{schema_label}' ({labels}): "
                    f"{unique_vals}"
                ),
                fix=(
                    f"Use the same value for every tool sharing "
                    f"'{schema_label}' in {env_label}, or give each tool its "
                    "own schema file"
                ),
            )
        )
    return issues


def resolve_tool_and_toolset_env_vars_in_dir(
    app_dir: str | Path,
    *,
    yaml12: bool = False,
    skip_schema_documents: bool = True,
) -> list[str]:
    """Resolve ``"$env_var"`` placeholders across staged ``tools/`` and
    ``toolsets/`` manifests (and OpenAPI schemas) from ``environment.json``.
    """
    root = Path(app_dir)
    placeholders = collect_tool_and_toolset_env_var_placeholders(
        root, yaml12=yaml12, skip_schema_documents=skip_schema_documents
    )
    if not placeholders:
        return []

    env_path = root / "environment.json"
    if not env_path.is_file():
        missing_list = ", ".join(
            sorted(
                {
                    f"{p.label}.{_format_field_path(p.field_path)}"
                    for p in placeholders
                }
            )
        )
        raise ValueError(
            f"Tool/toolset manifest(s) declare '{ENV_VAR_PLACEHOLDER}' "
            f"[{missing_list}], but environment.json was not found (add "
            "environment.json to the app directory or pass --env-file)"
        )

    try:
        env_data = json.loads(env_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in environment.json: {e}") from e

    resolutions, resolved_labels, issues = validate_tool_and_toolset_env_vars(
        root,
        env_data,
        yaml12=yaml12,
        skip_schema_documents=skip_schema_documents,
    )
    if issues:
        raise ValueError("; ".join(i.message for i in issues))

    # Shared-schema conflicts are reported as issues by
    # ``validate_tool_and_toolset_env_vars`` above.
    by_schema = _group_schema_resolutions(resolutions)
    by_manifest: dict[Path, list[tuple[ResourceEnvPlaceholder, Any]]] = {}
    for ph, val in resolutions:
        if ph.openapi_schema_path is None:
            by_manifest.setdefault(ph.manifest_path, []).append((ph, val))

    for schema_path, items in by_schema.items():
        raw = schema_path.read_text(encoding="utf-8")
        schema_path.write_text(
            raw.replace(ENV_VAR_PLACEHOLDER, items[0][1]), encoding="utf-8"
        )

    for mpath, items in by_manifest.items():
        data = _load_config_file(mpath, yaml12=yaml12)
        for ph, val in items:
            if ph.openapi_schema_inline:
                oa_dict = data.get(ph.field_path[0])
                if isinstance(oa_dict, dict):
                    schema_key = _find_dict_key(oa_dict, "openApiSchema")
                    if schema_key and isinstance(oa_dict.get(schema_key), str):
                        oa_dict[schema_key] = oa_dict[schema_key].replace(
                            ENV_VAR_PLACEHOLDER, str(val)
                        )
            else:
                _set_nested_value(data, ph.field_path, val)
        _write_config_file(mpath, data)

    return resolved_labels


def preserve_tool_and_toolset_env_vars_on_pull(
    app_dir: str | Path,
    previous_placeholders: list[ResourceEnvPlaceholder],
    previous_env_data: dict[str, Any] | None = None,
) -> list[str]:
    """Restore ``"$env_var"`` across pulled ``tools/`` and ``toolsets/``
    manifests and sync concrete exported values into ``environment.json``.
    """
    if not previous_placeholders:
        return []

    root = Path(app_dir)
    prev_env = previous_env_data if isinstance(previous_env_data, dict) else {}

    env_path = root / "environment.json"
    env_data: dict[str, Any] = {}
    if env_path.is_file():
        try:
            loaded = json.loads(env_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                env_data = loaded
        except (json.JSONDecodeError, OSError):
            env_data = {}

    # Group prior placeholders by category -> set of normalized keys
    by_category: dict[str, list[ResourceEnvPlaceholder]] = {}
    for ph in previous_placeholders:
        if ph.openapi_schema_path is not None or ph.openapi_schema_inline:
            continue
        by_category.setdefault(ph.category, []).append(ph)

    preserved: list[str] = []
    env_modified = False

    for category, cat_placeholders in by_category.items():
        existing_cat_env = (
            env_data.get(category)
            if isinstance(env_data.get(category), dict)
            else {}
        )
        prev_cat_env = (
            prev_env.get(category)
            if isinstance(prev_env.get(category), dict)
            else {}
        )

        for entry, mpath in iter_category_manifests(root, category):
            try:
                data = _load_config_file(mpath)
            except (json.JSONDecodeError, yaml.YAMLError, OSError):
                continue
            if not isinstance(data, dict):
                continue

            label, cand_keys = _get_resource_candidate_keys(
                category, entry, data
            )
            cand_set = set(cand_keys) | {
                _sanitize_resource_key(k) for k in cand_keys
            }

            matched_phs: list[ResourceEnvPlaceholder] = []
            seen_field_paths: set[tuple[str | int, ...]] = set()
            for ph in cat_placeholders:
                ph_keys = set(ph.candidate_keys) | {
                    _sanitize_resource_key(k) for k in ph.candidate_keys
                }
                if cand_set & ph_keys and ph.field_path not in seen_field_paths:
                    matched_phs.append(ph)
                    seen_field_paths.add(ph.field_path)

            if not matched_phs:
                continue

            # Preserve existing environment.json key choice if present,
            # defaulting to displayName / tool name / entry.
            target_env_key = label
            for key in cand_keys:
                if key in existing_cat_env:
                    target_env_key = key
                    break
            else:
                for key in cand_keys:
                    if key in prev_cat_env:
                        target_env_key = key
                        break

            manifest_changed = False
            for ph in matched_phs:
                val_found, cur_val = _get_nested_env_value(data, ph.field_path)
                if not val_found:
                    continue

                is_already_placeholder = cur_val == ENV_VAR_PLACEHOLDER or (
                    ph.is_list_placeholder
                    and isinstance(cur_val, list)
                    and bool(cur_val)
                    and all(x == ENV_VAR_PLACEHOLDER for x in cur_val)
                )

                env_value_to_write: Any = None
                has_env_value_to_write = False
                if not is_already_placeholder:
                    if ph.is_list_placeholder:
                        if isinstance(cur_val, list) and cur_val:
                            env_value_to_write = cur_val
                            has_env_value_to_write = True
                    elif isinstance(cur_val, str) and cur_val.strip():
                        env_value_to_write = cur_val
                        has_env_value_to_write = True

                    restored_val: Any = (
                        [ENV_VAR_PLACEHOLDER]
                        if ph.is_list_placeholder
                        else ENV_VAR_PLACEHOLDER
                    )
                    _set_nested_value(data, ph.field_path, restored_val)
                    manifest_changed = True
                else:
                    # Native CES ENV_VAR field already exported "$env_var":
                    # preserve CES's exported environment.json value if present,
                    # otherwise backfill from pre-pull environment.json.
                    already_in_env = any(
                        _get_nested_env_value(
                            existing_cat_env.get(k), ph.field_path
                        )[0]
                        for k in cand_keys
                        if k in existing_cat_env
                    )
                    if not already_in_env:
                        for k in cand_keys:
                            if k in prev_cat_env:
                                ok, prev_v = _get_nested_env_value(
                                    prev_cat_env[k], ph.field_path
                                )
                                if ok and prev_v != ENV_VAR_PLACEHOLDER:
                                    env_value_to_write = prev_v
                                    has_env_value_to_write = True
                                    break

                if has_env_value_to_write:
                    cat_section = env_data.get(category)
                    if not isinstance(cat_section, dict):
                        cat_section = {}
                        env_data[category] = cat_section
                    res_entry = cat_section.get(target_env_key)
                    if not isinstance(res_entry, dict):
                        res_entry = {}
                        cat_section[target_env_key] = res_entry
                    _set_nested_value(
                        res_entry, ph.field_path, env_value_to_write
                    )
                    env_modified = True

                preserved.append(f"{label}.{_format_field_path(ph.field_path)}")

            if manifest_changed:
                _write_config_file(mpath, data)

    if env_modified:
        env_path.write_text(
            json.dumps(env_data, indent=2) + "\n", encoding="utf-8"
        )

    return preserved


def _is_user_message_field(field: FieldDescriptor) -> bool:
    return (
        field.type == FieldDescriptor.TYPE_MESSAGE
        and field.message_type is not None
        and not field.message_type.full_name.startswith("google.protobuf.")
    )


def _merge_bool_map_entry(
    target_map: Any, env_val: dict[str, Any], map_desc: Descriptor
) -> tuple[bool, bool]:
    if not isinstance(target_map, dict):
        return False, False
    val_field = map_desc.fields_by_name["value"]
    target_modified = False
    env_modified = False
    if val_field.type == FieldDescriptor.TYPE_BOOL:
        for map_key, map_env_val in list(env_val.items()):
            coerced = _coerce_bool(map_env_val)
            if coerced is None:
                continue
            if env_val[map_key] is not coerced:
                env_val[map_key] = coerced
                env_modified = True
            if target_map.get(map_key) is not coerced:
                target_map[map_key] = coerced
                target_modified = True
    elif _is_user_message_field(val_field):
        for map_key, map_env_val in env_val.items():
            if isinstance(map_env_val, dict) and isinstance(
                target_map.get(map_key), dict
            ):
                t_mod, e_mod = _merge_env_booleans_into_dict(
                    target_map[map_key], map_env_val, val_field.message_type
                )
                target_modified |= t_mod
                env_modified |= e_mod
    return target_modified, env_modified


def _merge_repeated_booleans(
    target_list: Any, env_val: Any, msg_desc: Descriptor
) -> tuple[bool, bool]:
    if not (isinstance(env_val, list) and isinstance(target_list, list)):
        return False, False
    named_targets = {
        t["name"]: t
        for t in target_list
        if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]
    }
    use_names = bool(named_targets) and any(
        isinstance(e, dict) and isinstance(e.get("name"), str) for e in env_val
    )
    if use_names:
        pairs = [
            (named_targets[e["name"]], e)
            for e in env_val
            if isinstance(e, dict)
            and isinstance(e.get("name"), str)
            and e["name"] in named_targets
        ]
    else:
        pairs = [
            (t, e)
            for t, e in zip(target_list, env_val, strict=False)
            if isinstance(t, dict) and isinstance(e, dict)
        ]
    target_modified = False
    env_modified = False
    for t_item, e_item in pairs:
        t_mod, e_mod = _merge_env_booleans_into_dict(t_item, e_item, msg_desc)
        target_modified |= t_mod
        env_modified |= e_mod
    return target_modified, env_modified


def _merge_single_message_booleans(
    target: dict[str, Any],
    target_key: str,
    env_val: dict[str, Any],
    msg_desc: Descriptor,
) -> tuple[bool, bool]:
    existing_child = target.get(target_key)
    if isinstance(existing_child, dict):
        return _merge_env_booleans_into_dict(existing_child, env_val, msg_desc)
    if target_key not in target or existing_child is None:
        sub_target: dict[str, Any] = {}
        t_mod, e_mod = _merge_env_booleans_into_dict(
            sub_target, env_val, msg_desc
        )
        if t_mod and sub_target:
            target[target_key] = sub_target
            return True, e_mod
        return False, e_mod
    return False, False


def _apply_scalar_bool_override(
    target: dict[str, Any],
    target_key: str,
    env_node: dict[str, Any],
    key: str,
    env_val: Any,
) -> tuple[bool, bool]:
    coerced = _coerce_bool(env_val)
    if coerced is None:
        return False, False
    env_mod = env_node[key] is not coerced
    if env_mod:
        env_node[key] = coerced
    target_mod = target.get(target_key) is not coerced
    if target_mod:
        target[target_key] = coerced
    return target_mod, env_mod


def _merge_env_booleans_into_dict(
    target: dict[str, Any],
    env_node: dict[str, Any],
    desc: Descriptor,
    skip_keys: frozenset[str] = frozenset(),
) -> tuple[bool, bool]:
    """Recursively resolve boolean ``$env_var`` placeholders and boolean
    overrides from ``env_node`` into ``target`` guided by protobuf ``desc``.

    Returns ``(target_modified, env_modified)``.
    """
    target_modified = False
    env_modified = False
    for key, env_val in list(env_node.items()):
        if key in skip_keys:
            continue
        proto_field = _resolve_proto_field(desc, key)
        if proto_field is None:
            continue
        target_key = next(
            (
                k
                for k in (key, proto_field.camelcase_name, proto_field.name)
                if k in target
            ),
            key,
        )
        if (
            proto_field.type == FieldDescriptor.TYPE_BOOL
            and not proto_field.is_repeated
        ):
            t_mod, e_mod = _apply_scalar_bool_override(
                target, target_key, env_node, key, env_val
            )
        elif not _is_user_message_field(proto_field):
            continue
        elif proto_field.message_type.GetOptions().map_entry and isinstance(
            env_val, dict
        ):
            t_mod, e_mod = _merge_bool_map_entry(
                target.get(target_key), env_val, proto_field.message_type
            )
        elif proto_field.is_repeated:
            t_mod, e_mod = _merge_repeated_booleans(
                target.get(target_key), env_val, proto_field.message_type
            )
        elif isinstance(env_val, dict):
            t_mod, e_mod = _merge_single_message_booleans(
                target, target_key, env_val, proto_field.message_type
            )
        else:
            continue
        target_modified |= t_mod
        env_modified |= e_mod
    return target_modified, env_modified


def _field_has_bool_placeholder(proto_field: FieldDescriptor, val: Any) -> bool:
    msg_desc = proto_field.message_type
    if msg_desc.GetOptions().map_entry and isinstance(val, dict):
        val_field = msg_desc.fields_by_name["value"]
        if val_field.type == FieldDescriptor.TYPE_BOOL:
            return any(v == ENV_VAR_PLACEHOLDER for v in val.values())
        if _is_user_message_field(val_field):
            return any(
                isinstance(mv, dict)
                and _dict_has_bool_placeholders(mv, val_field.message_type)
                for mv in val.values()
            )
        return False
    if proto_field.is_repeated and isinstance(val, list):
        return any(
            isinstance(item, dict)
            and _dict_has_bool_placeholders(item, msg_desc)
            for item in val
        )
    if not proto_field.is_repeated and isinstance(val, dict):
        return _dict_has_bool_placeholders(val, msg_desc)
    return False


def _dict_has_bool_placeholders(
    target: dict[str, Any],
    desc: Descriptor,
    skip_keys: frozenset[str] = frozenset(),
) -> bool:
    """Return True if ``target`` has ``"$env_var"`` on any proto bool field."""
    for key, val in target.items():
        if key in skip_keys:
            continue
        proto_field = _resolve_proto_field(desc, key)
        if proto_field is None:
            continue
        if (
            proto_field.type == FieldDescriptor.TYPE_BOOL
            and not proto_field.is_repeated
            and val == ENV_VAR_PLACEHOLDER
        ):
            return True
        if _is_user_message_field(proto_field) and _field_has_bool_placeholder(
            proto_field, val
        ):
            return True
    return False


def has_bool_env_var_placeholders(
    agent_dir: str | Path, *, yaml12: bool = False
) -> bool:
    """Return True if any staged manifest in ``agent_dir`` has a boolean
    ``"$env_var"`` placeholder.
    """
    root = Path(agent_dir)
    app_desc = _RESOURCE_DESCRIPTORS["app"]
    for fname in APP_CONFIG_FILENAMES:
        fpath = root / fname
        if not fpath.is_file():
            continue
        try:
            data = _load_config_file(fpath, yaml12=yaml12)
        except _CONFIG_IO_ERRORS:
            continue
        if isinstance(data, dict):
            target = data["app"] if isinstance(data.get("app"), dict) else data
            if _dict_has_bool_placeholders(
                target, app_desc, skip_keys=_APP_VAR_DECL_KEYS
            ):
                return True

    for category in _COMPONENT_CATEGORIES:
        cat_desc = _RESOURCE_DESCRIPTORS[category]
        for _, mpath in iter_category_manifests(
            root, category, all_extensions=True
        ):
            try:
                comp_data = _load_config_file(mpath, yaml12=yaml12)
            except _CONFIG_IO_ERRORS:
                continue
            if (
                isinstance(comp_data, dict)
                and not _is_flat_schema_manifest(
                    root, category, mpath, comp_data
                )
                and _dict_has_bool_placeholders(comp_data, cat_desc)
            ):
                return True
    return False


def _replace_map_bool_placeholders(
    val: dict[str, Any], map_desc: Descriptor
) -> None:
    val_field = map_desc.fields_by_name["value"]
    if val_field.type == FieldDescriptor.TYPE_BOOL:
        for map_key, map_val in list(val.items()):
            if map_val == ENV_VAR_PLACEHOLDER:
                val[map_key] = False
    elif _is_user_message_field(val_field):
        for map_val in val.values():
            if isinstance(map_val, dict):
                _replace_bool_placeholders_with_default(
                    map_val, val_field.message_type
                )


def _replace_field_bool_placeholders(
    proto_field: FieldDescriptor, val: Any
) -> None:
    msg_desc = proto_field.message_type
    if msg_desc.GetOptions().map_entry and isinstance(val, dict):
        _replace_map_bool_placeholders(val, msg_desc)
    elif proto_field.is_repeated and isinstance(val, list):
        for item in val:
            if isinstance(item, dict):
                _replace_bool_placeholders_with_default(item, msg_desc)
    elif not proto_field.is_repeated and isinstance(val, dict):
        _replace_bool_placeholders_with_default(val, msg_desc)


def _replace_bool_placeholders_with_default(
    target: dict[str, Any], desc: Descriptor
) -> None:
    """Replace literal ``"$env_var"`` on proto bool fields with ``False``."""
    for key, val in list(target.items()):
        proto_field = _resolve_proto_field(desc, key)
        if proto_field is None:
            continue
        if (
            proto_field.type == FieldDescriptor.TYPE_BOOL
            and not proto_field.is_repeated
            and val == ENV_VAR_PLACEHOLDER
        ):
            target[key] = False
        elif _is_user_message_field(proto_field):
            _replace_field_bool_placeholders(proto_field, val)


def resolve_env_booleans_for_lint(
    data: dict[str, Any],
    category: str,
    resource_name: str,
    app_root: Path,
    env_file: Path | None = None,
) -> None:
    """Resolve boolean ``$env_var`` placeholders in-memory for ``cxas lint``."""
    desc = _RESOURCE_DESCRIPTORS.get(category)
    if desc is None or not isinstance(data, dict):
        return

    env_path = (
        env_file
        if env_file is not None and env_file.is_file()
        else app_root / "environment.json"
    )
    if not env_path.is_file():
        _replace_bool_placeholders_with_default(data, desc)
        return

    try:
        env_data = json.loads(env_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(env_data, dict):
        return

    env_copy = copy.deepcopy(env_data)
    if category == "app":
        target_app = data["app"] if isinstance(data.get("app"), dict) else data
        if isinstance(env_copy.get("app"), dict):
            _merge_env_booleans_into_dict(
                target_app,
                env_copy["app"],
                desc,
                skip_keys=_APP_VAR_DECL_KEYS,
            )
        _merge_env_booleans_into_dict(
            target_app,
            env_copy,
            desc,
            skip_keys=_ENV_CATEGORY_KEYS | _APP_VAR_DECL_KEYS,
        )
        return

    cat_env = env_copy.get(category)
    if not isinstance(cat_env, dict):
        return
    disp = data.get("displayName") or data.get("display_name")
    spec = (
        cat_env.get(disp) if isinstance(disp, str) and disp else None
    ) or cat_env.get(resource_name)
    if isinstance(spec, dict):
        _merge_env_booleans_into_dict(data, spec, desc)


def _write_bool_config_file(path: Path, data: dict[str, Any]) -> None:
    if path.suffix in YAML_EXTENSIONS:
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    else:
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _resolve_app_file_booleans(
    fpath: Path,
    env_data: dict[str, Any],
    app_desc: Descriptor,
    *,
    yaml12: bool,
) -> tuple[bool, bool]:
    try:
        app_data = _load_config_file(fpath, yaml12=yaml12)
        if not isinstance(app_data, dict):
            return False, False
        target_app = (
            app_data["app"]
            if isinstance(app_data.get("app"), dict)
            else app_data
        )
        app_mod = False
        env_mod = False
        if isinstance(env_data.get("app"), dict):
            t_mod, e_mod = _merge_env_booleans_into_dict(
                target_app,
                env_data["app"],
                app_desc,
                skip_keys=_APP_VAR_DECL_KEYS,
            )
            app_mod |= t_mod
            env_mod |= e_mod
        t_mod, e_mod = _merge_env_booleans_into_dict(
            target_app,
            env_data,
            app_desc,
            skip_keys=_ENV_CATEGORY_KEYS | _APP_VAR_DECL_KEYS,
        )
        app_mod |= t_mod
        env_mod |= e_mod
        if app_mod:
            _write_bool_config_file(fpath, app_data)
        return app_mod, env_mod
    except _CONFIG_IO_ERRORS as e:
        logger.warning(f"Failed to resolve booleans in {fpath}: {e}")
        return False, False


def _resolve_component_booleans(
    root: Path,
    category: str,
    cat_env: dict[str, Any],
    *,
    yaml12: bool,
) -> tuple[bool, bool]:
    cat_desc = _RESOURCE_DESCRIPTORS[category]
    any_mod = False
    env_mod = False
    for entry, mpath in iter_category_manifests(
        root, category, all_extensions=True
    ):
        try:
            comp_data = _load_config_file(mpath, yaml12=yaml12)
            if not isinstance(comp_data, dict) or _is_flat_schema_manifest(
                root, category, mpath, comp_data
            ):
                continue
            disp = comp_data.get("displayName") or comp_data.get("display_name")
            spec = (
                cat_env.get(disp) if isinstance(disp, str) and disp else None
            ) or cat_env.get(entry)
            if not isinstance(spec, dict):
                continue
            t_mod, e_mod = _merge_env_booleans_into_dict(
                comp_data, spec, cat_desc
            )
            env_mod |= e_mod
            if t_mod:
                _write_bool_config_file(mpath, comp_data)
                any_mod = True
        except _CONFIG_IO_ERRORS as e:
            logger.warning(f"Failed to resolve booleans in {mpath}: {e}")
    return any_mod, env_mod


def resolve_env_booleans_in_dir(
    agent_dir: str | Path, *, yaml12: bool = False
) -> bool:
    """Resolve boolean ``$env_var`` placeholders and boolean overrides from
    ``environment.json`` into staged resource manifests inside ``agent_dir``.
    """
    root = Path(agent_dir)
    env_path = root / "environment.json"
    if not env_path.is_file():
        return False

    try:
        env_data = json.loads(env_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning(f"Failed to parse {env_path}: {e}")
        return False
    if not isinstance(env_data, dict):
        return False

    any_modified = False
    env_modified = False
    app_desc = _RESOURCE_DESCRIPTORS["app"]

    for fname in APP_CONFIG_FILENAMES:
        fpath = root / fname
        if fpath.is_file():
            f_mod, e_mod = _resolve_app_file_booleans(
                fpath, env_data, app_desc, yaml12=yaml12
            )
            any_modified |= f_mod
            env_modified |= e_mod

    for category in _COMPONENT_CATEGORIES:
        cat_env = env_data.get(category)
        if isinstance(cat_env, dict):
            c_mod, e_mod = _resolve_component_booleans(
                root, category, cat_env, yaml12=yaml12
            )
            any_modified |= c_mod
            env_modified |= e_mod

    if env_modified:
        try:
            env_path.write_text(
                json.dumps(env_data, indent=2), encoding="utf-8"
            )
            any_modified = True
        except OSError as e:
            logger.debug(f"Could not update staged {env_path}: {e}")

    return any_modified
