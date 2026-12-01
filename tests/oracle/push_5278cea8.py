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

"""Self-contained behavioral oracle for ``_app_push`` at commit ``5278cea8``.

Vendors the exact ``5278cea8`` push staging, archive creation, app-variable,
boolean, and tool/toolset ``$env_var`` resolution logic so parity tests remain
immune to changes in ``src/``.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from google.cloud.ces_v1beta import types as ces_types
from google.protobuf.descriptor import Descriptor, FieldDescriptor

from cxas_scrapi.core.versions import Versions

if TYPE_CHECKING:
    import argparse

logger = logging.getLogger(__name__)

ENV_VAR_PLACEHOLDER = "$env_var"
APP_CONFIG_FILENAMES: tuple[str, ...] = ("app.json", "app.yaml")
CONFIG_EXTENSIONS: tuple[str, ...] = (".json", ".yaml", ".yml")
YAML_EXTENSIONS: tuple[str, ...] = (".yaml", ".yml")
ENVIRONMENT_JSON = "environment.json"

VALID_ROOTS_5278CEA8: tuple[str, ...] = (
    "app.yaml",
    "app.json",
    "global_instruction.txt",
    ENVIRONMENT_JSON,
    "agents",
    "tools",
    "examples",
    "guardrails",
    "toolsets",
    "evaluations",
    "evaluationDatasets",
    "evaluationExpectations",
    ".github/workflows",
)

_RESOURCE_DESCRIPTORS: dict[str, Descriptor] = {
    "app": ces_types.App.pb().DESCRIPTOR,
    "agents": ces_types.Agent.pb().DESCRIPTOR,
    "tools": ces_types.Tool.pb().DESCRIPTOR,
    "toolsets": ces_types.Toolset.pb().DESCRIPTOR,
    "guardrails": ces_types.Guardrail.pb().DESCRIPTOR,
    "evaluations": ces_types.Evaluation.pb().DESCRIPTOR,
    "evaluationExpectations": ces_types.EvaluationExpectation.pb().DESCRIPTOR,
}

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

_CONFIG_IO_ERRORS = (OSError, ValueError, yaml.YAMLError)
_PUSH_RUNTIME_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    TypeError,
    KeyError,
    yaml.YAMLError,
    shutil.Error,
)


@dataclass(frozen=True)
class ZipEntry:
    """Normalized file entry extracted from an uploaded ZIP archive."""

    name: str
    data: bytes
    mode: int


def extract_zip_entries(zip_bytes: bytes) -> dict[str, ZipEntry]:
    """Extract file entries (name, bytes, POSIX mode bits) from ZIP bytes."""
    entries: dict[str, ZipEntry] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            mode = (info.external_attr >> 16) & 0o777
            entries[info.filename] = ZipEntry(
                name=info.filename,
                data=zf.read(info.filename),
                mode=mode,
            )
    return entries


class _FakeResponse:
    """Minimal import response carrying ``name`` and ``warnings``."""

    def __init__(self, name: str, warnings: list[str] | None = None) -> None:
        self.name = name
        self.warnings = warnings or []


class _FakeOperation:
    """Minimal LRO wrapper returning ``_FakeResponse`` from ``result()``."""

    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    def result(self) -> _FakeResponse:
        return self._response


class _FakeVersion:
    """Minimal version response carrying ``name``."""

    def __init__(self, name: str) -> None:
        self.name = name


class RecordingAppsClient:
    """Mock ``Apps`` client recording ordered API calls and uploaded ZIPs."""

    def __init__(
        self,
        *,
        imported_app_name: str = "projects/p/locations/us/apps/app-1",
        warnings: list[str] | None = None,
    ) -> None:
        self.creds = object()
        self.imported_app_name = imported_app_name
        self.warnings = list(warnings or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.uploaded_zips: list[bytes] = []

    def import_app(
        self,
        *,
        app_name: str,
        app_content: bytes,
        conflict_strategy: str | None = None,
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        self.calls.append(
            (
                "import_app",
                {
                    "app_name": app_name,
                    "conflict_strategy": conflict_strategy,
                },
            )
        )
        return _FakeOperation(
            _FakeResponse(name=app_name, warnings=self.warnings)
        )

    def import_as_new_app(
        self,
        *,
        display_name: str | None,
        app_content: bytes,
    ) -> _FakeOperation:
        self.uploaded_zips.append(app_content)
        self.calls.append(
            (
                "import_as_new_app",
                {"display_name": display_name},
            )
        )
        return _FakeOperation(
            _FakeResponse(name=self.imported_app_name, warnings=self.warnings)
        )

    def create_app_version(
        self,
        *,
        app_name: str,
        display_name: str | None = None,
        description: str | None = None,
    ) -> _FakeVersion:
        self.calls.append(
            (
                "create_version",
                {
                    "app_name": app_name,
                    "display_name": display_name,
                    "description": description,
                },
            )
        )
        return _FakeVersion(name=f"{app_name}/versions/v1")

    def make_versions_cls(self) -> type[Any]:
        """Return a ``Versions`` stand-in recording calls on this client."""
        recorder = self

        class _RecordingVersions:
            def __init__(self, *, app_name: str, creds: Any = None) -> None:
                self._app_name = app_name
                self._creds = creds

            def create_version(
                self,
                *,
                display_name: str | None = None,
                description: str | None = None,
            ) -> _FakeVersion:
                return recorder.create_app_version(
                    app_name=self._app_name,
                    display_name=display_name,
                    description=description,
                )

        return _RecordingVersions


@dataclass
class _EnvVarExtraction:
    defaults: dict[str, Any] = field(default_factory=dict)
    declared_types: dict[str, str] = field(default_factory=dict)
    seen_names: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)


@dataclass
class _ResourceEnvIssue:
    is_env_file_issue: bool
    manifest_path: Path | None
    message: str
    fix: str


@dataclass(frozen=True)
class _ResourceEnvPlaceholder:
    category: str
    entry: str
    label: str
    candidate_keys: tuple[str, ...]
    manifest_path: Path
    field_path: tuple[str | int, ...]
    is_list_placeholder: bool = False
    openapi_schema_path: Path | None = None
    openapi_schema_inline: bool = False


def _value_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    type_names = (
        (int, "integer"),
        (float, "number"),
        (str, "string"),
        (dict, "object"),
        (list, "array"),
    )
    for py_type, label in type_names:
        if isinstance(value, py_type):
            return label
    return type(value).__name__


def _infer_schema_type(schema: dict[str, Any]) -> str | None:
    if not isinstance(schema, dict):
        return None
    raw_type = schema.get("type")
    if raw_type is not None:
        norm = str(raw_type).strip().upper()
        return None if norm in ("", "TYPE_UNSPECIFIED", "0") else norm
    if "properties" in schema:
        return "OBJECT"
    if "items" in schema:
        return "ARRAY"
    return None


def _validate_value_for_schema(
    value: Any, schema: dict[str, Any]
) -> str | None:
    schema_type = _infer_schema_type(schema)
    if schema_type is None:
        return None
    if value is None:
        if schema.get("nullable") is True:
            return None
        return (
            f"expected {schema_type}, got null "
            "(set nullable: true to allow null)"
        )
    checks: dict[str, bool] = {
        "BOOLEAN": isinstance(value, bool),
        "INTEGER": isinstance(value, int) and not isinstance(value, bool),
        "NUMBER": isinstance(value, (int, float))
        and not isinstance(value, bool),
        "STRING": isinstance(value, str),
        "OBJECT": isinstance(value, dict),
        "ARRAY": isinstance(value, list),
    }
    if schema_type not in checks:
        return f"unsupported schema type '{schema.get('type')}'"
    if not checks[schema_type]:
        return f"expected {schema_type}, got {_value_type_name(value)}"
    return None


def _parse_single_env_decl(
    idx: int, entry: Any, result: _EnvVarExtraction
) -> None:
    if not isinstance(entry, dict):
        result.errors.append(
            f"app.variableDeclarations[{idx}] in {ENVIRONMENT_JSON} must be "
            "an object"
        )
        return
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        result.errors.append(
            f"app.variableDeclarations[{idx}] in {ENVIRONMENT_JSON} is "
            "missing a non-empty string 'name'"
        )
        return
    if name in result.seen_names:
        result.errors.append(
            f"Duplicate variable '{name}' in {ENVIRONMENT_JSON} "
            "app.variableDeclarations"
        )
        return
    result.seen_names.add(name)
    schema = entry.get("schema")
    if not isinstance(schema, dict) or "default" not in schema:
        result.errors.append(
            f"Variable '{name}' in {ENVIRONMENT_JSON} "
            "app.variableDeclarations must define 'schema.default'"
        )
        return
    raw_type = schema.get("type")
    if isinstance(raw_type, str) and raw_type.strip():
        result.declared_types[name] = raw_type.strip()
    default_val = schema["default"]
    if default_val == ENV_VAR_PLACEHOLDER:
        result.errors.append(
            f"Variable '{name}' in {ENVIRONMENT_JSON} "
            f"app.variableDeclarations has unresolved "
            f"'{ENV_VAR_PLACEHOLDER}' as schema.default"
        )
        return
    result.defaults[name] = default_val


def _parse_env_variable_declarations(env_data: Any) -> _EnvVarExtraction:
    result = _EnvVarExtraction()
    if not isinstance(env_data, dict):
        result.errors.append(f"{ENVIRONMENT_JSON} root must be a JSON object")
        return result
    if any(k in env_data for k in _APP_VAR_DECL_KEYS):
        result.errors.append(
            f"Found top-level 'variableDeclarations' in {ENVIRONMENT_JSON}; "
            "nest it under 'app.variableDeclarations'"
        )
    app_section = env_data.get("app")
    if app_section is None:
        return result
    if not isinstance(app_section, dict):
        result.errors.append(
            f"Field 'app' in {ENVIRONMENT_JSON} must be a JSON object"
        )
        return result
    if "variableDeclarations" in app_section:
        raw_decls = app_section["variableDeclarations"]
    elif "variable_declarations" in app_section:
        raw_decls = app_section["variable_declarations"]
    else:
        return result
    if not isinstance(raw_decls, list):
        result.errors.append(
            f"Field 'app.variableDeclarations' in {ENVIRONMENT_JSON} must be "
            "a list"
        )
        return result
    for idx, entry in enumerate(raw_decls):
        _parse_single_env_decl(idx, entry, result)
    return result


def _find_app_config_file(app_dir: Path) -> Path | None:
    for name in APP_CONFIG_FILENAMES:
        candidate = app_dir / name
        if candidate.is_file():
            return candidate
    return None


def _load_config_file(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    if path.suffix in YAML_EXTENSIONS:
        return yaml.safe_load(text)
    return json.loads(text)


def _write_config_file(path: Path, data: dict[str, Any]) -> None:
    if path.suffix in YAML_EXTENSIONS:
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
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


def _extract_placeholder_decls(app_data: Any) -> list[dict[str, Any]]:
    if not isinstance(app_data, dict):
        return []
    decls = _get_variable_declarations_list(app_data)
    if not decls:
        return []
    out: list[dict[str, Any]] = []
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
            out.append(decl)
    return out


def _collect_env_var_declaration_names(app_dir: str | Path) -> set[str]:
    app_cfg = _find_app_config_file(Path(app_dir))
    if app_cfg is None:
        return set()
    try:
        app_data = _load_config_file(app_cfg)
    except _CONFIG_IO_ERRORS:
        return set()
    return {d["name"] for d in _extract_placeholder_decls(app_data)}


def _check_stray_top_level_decls(env_path: Path) -> None:
    if not env_path.is_file():
        return
    try:
        raw_env = json.loads(env_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return
    if isinstance(raw_env, dict) and any(
        k in raw_env for k in _APP_VAR_DECL_KEYS
    ):
        raise ValueError(
            f"Found top-level 'variableDeclarations' in {ENVIRONMENT_JSON}; "
            "nest it under 'app.variableDeclarations' and set 'schema.default' "
            f"to '{ENV_VAR_PLACEHOLDER}' in app config"
        )


def _apply_app_var_resolutions(
    placeholder_decls: list[dict[str, Any]],
    parsed: _EnvVarExtraction,
    app_cfg_name: str,
) -> tuple[list[str], list[str]]:
    errors = list(parsed.errors)
    resolved_names: list[str] = []
    for decl in placeholder_decls:
        var_name = decl["name"]
        schema = decl["schema"]
        if var_name not in parsed.defaults:
            if var_name not in parsed.seen_names:
                errors.append(
                    f"Variable '{var_name}' has schema.default="
                    f"'{ENV_VAR_PLACEHOLDER}' in {app_cfg_name} but is missing "
                    f"from {ENVIRONMENT_JSON} under 'app.variableDeclarations'"
                )
            continue
        resolved_val = parsed.defaults[var_name]
        type_err = _validate_value_for_schema(resolved_val, schema)
        if type_err:
            errors.append(
                f"Variable '{var_name}' in {ENVIRONMENT_JSON} has invalid "
                f"schema.default ({type_err})"
            )
            continue
        schema["default"] = resolved_val
        resolved_names.append(var_name)
    return resolved_names, errors


def _resolve_app_env_variables_in_dir(app_dir: str | Path) -> list[str]:
    root = Path(app_dir)
    app_cfg = _find_app_config_file(root)
    env_path = root / ENVIRONMENT_JSON

    app_data: Any = None
    if app_cfg is not None:
        try:
            app_data = _load_config_file(app_cfg)
        except (json.JSONDecodeError, yaml.YAMLError) as e:
            raise ValueError(f"Invalid {app_cfg.name}: {e}") from e
    placeholder_decls = _extract_placeholder_decls(app_data)
    if not placeholder_decls:
        _check_stray_top_level_decls(env_path)
        return []

    assert app_cfg is not None
    if not env_path.is_file():
        missing_list = ", ".join(d["name"] for d in placeholder_decls)
        raise ValueError(
            f"{app_cfg.name} declares '{ENV_VAR_PLACEHOLDER}' for variable(s) "
            f"[{missing_list}], but {ENVIRONMENT_JSON} was not found "
            "(add environment.json to the app directory or pass --env-file)"
        )
    try:
        env_data = json.loads(env_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in {ENVIRONMENT_JSON}: {e}") from e

    parsed = _parse_env_variable_declarations(env_data)
    resolved_names, errors = _apply_app_var_resolutions(
        placeholder_decls, parsed, app_cfg.name
    )
    if errors:
        raise ValueError("; ".join(errors))
    _write_config_file(app_cfg, app_data)
    return resolved_names


def _resolve_proto_field(
    desc: Descriptor | None, key: str
) -> FieldDescriptor | None:
    if desc is None or desc.full_name.startswith("google.protobuf."):
        return None
    for proto_field in desc.fields:
        if key in (proto_field.name, proto_field.camelcase_name):
            return proto_field
    return None


def _is_user_message_field(proto_field: FieldDescriptor) -> bool:
    return (
        proto_field.type == FieldDescriptor.TYPE_MESSAGE
        and proto_field.message_type is not None
        and not proto_field.message_type.full_name.startswith(
            "google.protobuf."
        )
    )


def _coerce_bool(value: Any) -> bool | None:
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


def _merge_bool_map_field(
    target: dict[str, Any],
    target_key: str,
    env_val: dict[str, Any],
    val_field: FieldDescriptor,
) -> tuple[bool, bool]:
    target_modified = False
    env_modified = False
    target_map = target.get(target_key)
    if val_field.type == FieldDescriptor.TYPE_BOOL and isinstance(
        target_map, dict
    ):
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
        assert val_field.message_type is not None
        for map_key, map_env_val in env_val.items():
            if not isinstance(map_env_val, dict):
                continue
            if isinstance(target_map, dict) and isinstance(
                target_map.get(map_key), dict
            ):
                t_mod, e_mod = _merge_env_booleans_into_dict(
                    target_map[map_key], map_env_val, val_field.message_type
                )
                target_modified |= t_mod
                env_modified |= e_mod
    return target_modified, env_modified


def _pair_repeated_items(
    target_list: list[Any], env_val: list[Any]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    named_targets = {
        t_item["name"]: t_item
        for t_item in target_list
        if isinstance(t_item, dict)
        and isinstance(t_item.get("name"), str)
        and t_item["name"]
    }
    if named_targets and any(
        isinstance(e_item, dict) and isinstance(e_item.get("name"), str)
        for e_item in env_val
    ):
        return [
            (named_targets[e_item["name"]], e_item)
            for e_item in env_val
            if isinstance(e_item, dict)
            and isinstance(e_item.get("name"), str)
            and e_item["name"] in named_targets
        ]
    return [
        (t_item, e_item)
        for t_item, e_item in zip(target_list, env_val, strict=False)
        if isinstance(t_item, dict) and isinstance(e_item, dict)
    ]


def _merge_single_message_bools(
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


def _apply_scalar_bool(
    target: dict[str, Any],
    env_node: dict[str, Any],
    key: str,
    target_key: str,
) -> tuple[bool, bool]:
    coerced = _coerce_bool(env_node[key])
    if coerced is None:
        return False, False
    e_mod = env_node[key] is not coerced
    if e_mod:
        env_node[key] = coerced
    t_mod = target.get(target_key) is not coerced
    if t_mod:
        target[target_key] = coerced
    return t_mod, e_mod


def _merge_repeated_bools(
    target_list: Any, env_val: Any, msg_desc: Descriptor
) -> tuple[bool, bool]:
    if not (isinstance(env_val, list) and isinstance(target_list, list)):
        return False, False
    t_mod = False
    e_mod = False
    for t_item, e_item in _pair_repeated_items(target_list, env_val):
        tm, em = _merge_env_booleans_into_dict(t_item, e_item, msg_desc)
        t_mod |= tm
        e_mod |= em
    return t_mod, e_mod


def _merge_field_booleans(
    target: dict[str, Any],
    env_node: dict[str, Any],
    key: str,
    target_key: str,
    proto_field: FieldDescriptor,
) -> tuple[bool, bool]:
    if proto_field.type == FieldDescriptor.TYPE_BOOL and (
        not proto_field.is_repeated
    ):
        return _apply_scalar_bool(target, env_node, key, target_key)
    if not _is_user_message_field(proto_field):
        return False, False
    assert proto_field.message_type is not None
    env_val = env_node[key]
    if proto_field.message_type.GetOptions().map_entry and isinstance(
        env_val, dict
    ):
        return _merge_bool_map_field(
            target,
            target_key,
            env_val,
            proto_field.message_type.fields_by_name["value"],
        )
    if proto_field.is_repeated:
        return _merge_repeated_bools(
            target.get(target_key), env_val, proto_field.message_type
        )
    if isinstance(env_val, dict):
        return _merge_single_message_bools(
            target, target_key, env_val, proto_field.message_type
        )
    return False, False


def _merge_env_booleans_into_dict(
    target: dict[str, Any],
    env_node: dict[str, Any],
    desc: Descriptor,
    skip_keys: frozenset[str] = frozenset(),
) -> tuple[bool, bool]:
    target_modified = False
    env_modified = False
    for key in list(env_node):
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
        t_mod, e_mod = _merge_field_booleans(
            target, env_node, key, target_key, proto_field
        )
        target_modified |= t_mod
        env_modified |= e_mod
    return target_modified, env_modified


def _map_has_bool_placeholders(
    val: dict[str, Any], val_field: FieldDescriptor
) -> bool:
    if val_field.type == FieldDescriptor.TYPE_BOOL:
        return any(v == ENV_VAR_PLACEHOLDER for v in val.values())
    if _is_user_message_field(val_field):
        assert val_field.message_type is not None
        return any(
            isinstance(mv, dict)
            and _dict_has_bool_placeholders(mv, val_field.message_type)
            for mv in val.values()
        )
    return False


def _field_has_bool_placeholder(proto_field: FieldDescriptor, val: Any) -> bool:
    if (
        proto_field.type == FieldDescriptor.TYPE_BOOL
        and not proto_field.is_repeated
        and val == ENV_VAR_PLACEHOLDER
    ):
        return True
    if not _is_user_message_field(proto_field):
        return False
    assert proto_field.message_type is not None
    if proto_field.message_type.GetOptions().map_entry and isinstance(
        val, dict
    ):
        return _map_has_bool_placeholders(
            val, proto_field.message_type.fields_by_name["value"]
        )
    if proto_field.is_repeated and isinstance(val, list):
        return any(
            isinstance(item, dict)
            and _dict_has_bool_placeholders(item, proto_field.message_type)
            for item in val
        )
    return (
        not proto_field.is_repeated
        and isinstance(val, dict)
        and _dict_has_bool_placeholders(val, proto_field.message_type)
    )


def _dict_has_bool_placeholders(
    target: dict[str, Any],
    desc: Descriptor,
    skip_keys: frozenset[str] = frozenset(),
) -> bool:
    for key, val in target.items():
        if key in skip_keys:
            continue
        proto_field = _resolve_proto_field(desc, key)
        if proto_field is not None and _field_has_bool_placeholder(
            proto_field, val
        ):
            return True
    return False


def _iter_component_manifests_5278cea8(
    cat_dir: str,
) -> list[tuple[str, str, bool]]:
    """5278cea8 component manifest walk (no break on dual .json + .yaml)."""
    manifests: list[tuple[str, str, bool]] = []
    if not os.path.isdir(cat_dir):
        return manifests
    for entry in sorted(os.listdir(cat_dir)):
        entry_path = os.path.join(cat_dir, entry)
        if os.path.isdir(entry_path):
            for ext in CONFIG_EXTENSIONS:
                fpath = os.path.join(entry_path, f"{entry}{ext}")
                if os.path.isfile(fpath):
                    manifests.append((entry, fpath, ext in YAML_EXTENSIONS))
        elif os.path.isfile(entry_path):
            stem, ext = os.path.splitext(entry)
            if ext in CONFIG_EXTENSIONS and stem:
                manifests.append((stem, entry_path, ext in YAML_EXTENSIONS))
    return manifests


def _load_file_for_bool(fpath: str, is_yaml: bool) -> Any:
    with open(fpath, encoding="utf-8") as f:
        return yaml.safe_load(f) if is_yaml else json.load(f)


def _has_bool_env_var_placeholders(agent_dir: str) -> bool:
    app_desc = _RESOURCE_DESCRIPTORS["app"]
    for fname, is_yaml in (("app.json", False), ("app.yaml", True)):
        fpath = os.path.join(agent_dir, fname)
        if not os.path.isfile(fpath):
            continue
        try:
            data = _load_file_for_bool(fpath, is_yaml)
        except _CONFIG_IO_ERRORS:
            continue
        if isinstance(data, dict):
            target = data["app"] if isinstance(data.get("app"), dict) else data
            if _dict_has_bool_placeholders(
                target, app_desc, skip_keys=_APP_VAR_DECL_KEYS
            ):
                return True

    for category in _COMPONENT_CATEGORIES:
        cat_dir = os.path.join(agent_dir, category)
        cat_desc = _RESOURCE_DESCRIPTORS[category]
        for _, fpath, is_yaml in _iter_component_manifests_5278cea8(cat_dir):
            try:
                comp_data = _load_file_for_bool(fpath, is_yaml)
            except _CONFIG_IO_ERRORS:
                continue
            if isinstance(comp_data, dict) and _dict_has_bool_placeholders(
                comp_data, cat_desc
            ):
                return True
    return False


def _resolve_app_manifest_booleans(
    fpath: str,
    is_yaml: bool,
    env_data: dict[str, Any],
    app_desc: Descriptor,
) -> tuple[bool, bool]:
    if not os.path.isfile(fpath):
        return False, False
    try:
        app_data = _load_file_for_bool(fpath, is_yaml)
    except _CONFIG_IO_ERRORS as e:
        logger.warning("Failed to resolve booleans in %s: %s", fpath, e)
        return False, False
    if not isinstance(app_data, dict):
        return False, False
    target_app = (
        app_data["app"] if isinstance(app_data.get("app"), dict) else app_data
    )
    app_mod = False
    env_mod = False
    if isinstance(env_data.get("app"), dict):
        t_mod, e_mod = _merge_env_booleans_into_dict(
            target_app, env_data["app"], app_desc, skip_keys=_APP_VAR_DECL_KEYS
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
        with open(fpath, "w", encoding="utf-8") as f:
            if is_yaml:
                yaml.safe_dump(app_data, f, sort_keys=False)
            else:
                json.dump(app_data, f, indent=2)
    return app_mod, env_mod


def _resolve_component_booleans_5278cea8(
    agent_dir: str, env_data: dict[str, Any]
) -> tuple[bool, bool]:
    any_modified = False
    env_modified = False
    for category in _COMPONENT_CATEGORIES:
        cat_env = env_data.get(category)
        if not isinstance(cat_env, dict):
            continue
        cat_dir = os.path.join(agent_dir, category)
        cat_desc = _RESOURCE_DESCRIPTORS[category]
        for entry, fpath, is_yaml in _iter_component_manifests_5278cea8(
            cat_dir
        ):
            try:
                comp_data = _load_file_for_bool(fpath, is_yaml)
            except _CONFIG_IO_ERRORS as e:
                logger.warning("Failed to resolve booleans in %s: %s", fpath, e)
                continue
            if not isinstance(comp_data, dict):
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
            env_modified |= e_mod
            if t_mod:
                with open(fpath, "w", encoding="utf-8") as f:
                    if is_yaml:
                        yaml.safe_dump(comp_data, f, sort_keys=False)
                    else:
                        json.dump(comp_data, f, indent=2)
                any_modified = True
    return any_modified, env_modified


def _resolve_env_booleans_in_dir(agent_dir: str) -> bool:
    env_path = os.path.join(agent_dir, ENVIRONMENT_JSON)
    if not os.path.isfile(env_path):
        return False
    try:
        with open(env_path, encoding="utf-8") as f:
            env_data = json.load(f)
    except _CONFIG_IO_ERRORS as e:
        logger.warning("Failed to parse %s: %s", env_path, e)
        return False
    if not isinstance(env_data, dict):
        return False

    app_desc = _RESOURCE_DESCRIPTORS["app"]
    any_modified = False
    env_modified = False
    for fname, is_yaml in (("app.json", False), ("app.yaml", True)):
        a_mod, e_mod = _resolve_app_manifest_booleans(
            os.path.join(agent_dir, fname), is_yaml, env_data, app_desc
        )
        any_modified |= a_mod
        env_modified |= e_mod

    c_mod, e_mod = _resolve_component_booleans_5278cea8(agent_dir, env_data)
    any_modified |= c_mod
    env_modified |= e_mod

    if env_modified:
        try:
            with open(env_path, "w", encoding="utf-8") as f:
                json.dump(env_data, f, indent=2)
            any_modified = True
        except OSError as e:
            logger.debug("Could not update staged %s: %s", env_path, e)
    return any_modified


def _to_snake(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def _to_camel(name: str) -> str:
    parts = name.split("_")
    if len(parts) <= 1:
        return name
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:] if p)


def _find_dict_key(mapping: dict[str, Any], key: str) -> str | None:
    for candidate in (key, _to_camel(key), _to_snake(key)):
        if candidate in mapping:
            return candidate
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


def _iter_category_manifests_5278cea8(
    app_dir: Path, category: str
) -> list[tuple[str, Path]]:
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


def _get_resource_candidate_keys(
    category: str, entry: str, data: dict[str, Any]
) -> tuple[str, tuple[str, ...]]:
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


def _child_desc_for_field(
    proto_field: FieldDescriptor | None,
) -> tuple[Descriptor | None, bool, bool]:
    if proto_field is None or not _is_user_message_field(proto_field):
        return None, False, False
    assert proto_field.message_type is not None
    if proto_field.message_type.GetOptions().map_entry:
        val_field = proto_field.message_type.fields_by_name["value"]
        if val_field.type == FieldDescriptor.TYPE_BOOL:
            return None, True, True
        child = (
            val_field.message_type
            if val_field.type == FieldDescriptor.TYPE_MESSAGE
            else None
        )
        return child, False, True
    return proto_field.message_type, False, False


def _collect_list_placeholders(
    val: list[Any],
    child_desc: Descriptor | None,
    cur_path: tuple[str | int, ...],
    out: list[tuple[tuple[str | int, ...], bool]],
) -> None:
    if all(item == ENV_VAR_PLACEHOLDER for item in val):
        out.append((cur_path, True))
        return
    for idx, item in enumerate(val):
        item_path = (*cur_path, idx)
        if item == ENV_VAR_PLACEHOLDER:
            out.append((item_path, False))
        elif isinstance(item, dict):
            _collect_placeholders_from_dict(item, child_desc, item_path, out)


def _collect_map_placeholders(
    val: dict[str, Any],
    child_desc: Descriptor | None,
    cur_path: tuple[str | int, ...],
    out: list[tuple[tuple[str | int, ...], bool]],
) -> None:
    for map_k, map_v in val.items():
        map_path = (*cur_path, map_k)
        if map_v == ENV_VAR_PLACEHOLDER:
            out.append((map_path, False))
        elif isinstance(map_v, dict):
            _collect_placeholders_from_dict(map_v, child_desc, map_path, out)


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
        child_desc, is_bool_map, is_map = _child_desc_for_field(proto_field)
        if is_bool_map:
            continue
        if isinstance(val, dict):
            if is_map:
                _collect_map_placeholders(val, child_desc, cur_path, out)
            else:
                _collect_placeholders_from_dict(val, child_desc, cur_path, out)
        elif isinstance(val, list) and val:
            _collect_list_placeholders(val, child_desc, cur_path, out)


def _check_openapi_schema_value(
    root: Path, oa_key: str, schema_val: Any
) -> tuple[tuple[str, str], Path | None, bool] | None:
    if not isinstance(schema_val, str) or not schema_val.strip():
        return None
    if schema_val == ENV_VAR_PLACEHOLDER:
        return None
    if ENV_VAR_PLACEHOLDER in schema_val:
        return (oa_key, "url"), None, True
    if "\n" in schema_val:
        return None
    candidate_path = root / schema_val
    if not candidate_path.is_file():
        return None
    try:
        raw = candidate_path.read_text(encoding="utf-8")
    except OSError:
        return None
    if ENV_VAR_PLACEHOLDER in raw:
        return (oa_key, "url"), candidate_path, False
    return None


def _detect_openapi_schema_placeholder(
    root: Path, category: str, data: dict[str, Any]
) -> tuple[tuple[str, str], Path | None, bool] | None:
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
        if schema_key is None:
            continue
        hit = _check_openapi_schema_value(root, oa_key, oa.get(schema_key))
        if hit is not None:
            return hit
    return None


def _collect_tool_and_toolset_env_var_placeholders(
    app_dir: str | Path,
) -> list[_ResourceEnvPlaceholder]:
    root = Path(app_dir)
    found: list[_ResourceEnvPlaceholder] = []
    for category in _TOOL_AND_TOOLSET_CATEGORIES:
        cat_desc = _RESOURCE_DESCRIPTORS.get(category)
        for entry, mpath in _iter_category_manifests_5278cea8(root, category):
            try:
                data = _load_config_file(mpath)
            except _CONFIG_IO_ERRORS:
                continue
            if not isinstance(data, dict):
                continue
            label, cand_keys = _get_resource_candidate_keys(
                category, entry, data
            )
            raw_paths: list[tuple[tuple[str | int, ...], bool]] = []
            _collect_placeholders_from_dict(data, cat_desc, (), raw_paths)
            seen_paths: set[tuple[str | int, ...]] = set()
            for field_path, is_list in raw_paths:
                seen_paths.add(field_path)
                found.append(
                    _ResourceEnvPlaceholder(
                        category=category,
                        entry=entry,
                        label=label,
                        candidate_keys=cand_keys,
                        manifest_path=mpath,
                        field_path=field_path,
                        is_list_placeholder=is_list,
                    )
                )
            oa_hit = _detect_openapi_schema_placeholder(root, category, data)
            if oa_hit is not None:
                oa_url_path, schema_path, is_inline = oa_hit
                if oa_url_path not in seen_paths:
                    found.append(
                        _ResourceEnvPlaceholder(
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
    placeholder: _ResourceEnvPlaceholder,
    expected_path: str,
    env_label: str,
) -> _ResourceEnvIssue | None:
    kind = "Toolset" if placeholder.category == "toolsets" else "Tool"
    validator = _get_field_validator(placeholder.field_path)
    expected_hint = validator[1] if validator is not None else "non-empty value"
    if val == ENV_VAR_PLACEHOLDER:
        return _ResourceEnvIssue(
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
        return _ResourceEnvIssue(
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
            return _ResourceEnvIssue(
                is_env_file_issue=True,
                manifest_path=placeholder.manifest_path,
                message=(
                    f"{kind} '{placeholder.label}' in {env_label} under "
                    f"'{expected_path}' has invalid value '{val}' "
                    f"(expected '{pattern_desc}')"
                ),
                fix=f"Set '{expected_path}' in {env_label} to '{pattern_desc}'",
            )
    return None


def _validate_single_placeholder(
    ph: _ResourceEnvPlaceholder,
    env_data: dict[str, Any],
    env_label: str,
) -> tuple[Any | None, list[_ResourceEnvIssue]]:
    cat_map = env_data.get(ph.category)
    cat_dict = cat_map if isinstance(cat_map, dict) else {}
    matched_key, spec, found = _lookup_env_resource_spec(
        cat_dict, ph.candidate_keys
    )
    field_dotted = _format_field_path(ph.field_path)
    expected_path = f"{ph.category}.{matched_key}.{field_dotted}"
    kind = "Toolset" if ph.category == "toolsets" else "Tool"

    if not found or not isinstance(spec, dict):
        return None, [
            _ResourceEnvIssue(
                is_env_file_issue=False,
                manifest_path=ph.manifest_path,
                message=(
                    f"{kind} '{ph.label}' uses '{ENV_VAR_PLACEHOLDER}' for "
                    f"'{field_dotted}' in {ph.manifest_path.name} but is "
                    f"missing from {env_label} under '{expected_path}'"
                ),
                fix=f"Add '{expected_path}' in {env_label}",
            )
        ]
    val_found, raw_val = _get_nested_env_value(spec, ph.field_path)
    if not val_found:
        return None, [
            _ResourceEnvIssue(
                is_env_file_issue=True,
                manifest_path=ph.manifest_path,
                message=(
                    f"{kind} '{ph.label}' uses '{ENV_VAR_PLACEHOLDER}' for "
                    f"'{field_dotted}' in {ph.manifest_path.name} but "
                    f"'{expected_path}' is missing in {env_label}"
                ),
                fix=f"Set '{expected_path}' in {env_label}",
            )
        ]
    if ph.is_list_placeholder:
        if not isinstance(raw_val, list) or not raw_val:
            return None, [
                _ResourceEnvIssue(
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
            ]
        item_issues = [
            issue
            for idx, item in enumerate(raw_val)
            if (
                issue := _validate_resolved_string(
                    item, ph, f"{expected_path}[{idx}]", env_label
                )
            )
            is not None
        ]
        return (None, item_issues) if item_issues else (raw_val, [])
    issue = _validate_resolved_string(raw_val, ph, expected_path, env_label)
    return (None, [issue]) if issue is not None else (raw_val, [])


def _validate_tool_and_toolset_env_vars(
    app_dir: Path,
    env_data: Any,
    env_label: str = ENVIRONMENT_JSON,
) -> tuple[
    list[tuple[_ResourceEnvPlaceholder, Any]],
    list[str],
    list[_ResourceEnvIssue],
]:
    placeholders = _collect_tool_and_toolset_env_var_placeholders(app_dir)
    if not placeholders:
        return [], [], []
    if not isinstance(env_data, dict):
        return (
            [],
            [],
            [
                _ResourceEnvIssue(
                    is_env_file_issue=True,
                    manifest_path=None,
                    message=f"{env_label} root must be a JSON object",
                    fix=f"Ensure {env_label} contains a valid JSON object",
                )
            ],
        )
    issues: list[_ResourceEnvIssue] = []
    for category in sorted({p.category for p in placeholders}):
        cat_val = env_data.get(category)
        if cat_val is not None and not isinstance(cat_val, dict):
            issues.append(
                _ResourceEnvIssue(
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

    resolutions: list[tuple[_ResourceEnvPlaceholder, Any]] = []
    resolved_labels: list[str] = []
    for ph in placeholders:
        raw_val, ph_issues = _validate_single_placeholder(
            ph, env_data, env_label
        )
        if ph_issues:
            issues.extend(ph_issues)
            continue
        resolutions.append((ph, raw_val))
        resolved_labels.append(
            f"{ph.label}.{_format_field_path(ph.field_path)}"
        )
    return resolutions, resolved_labels, issues


def _apply_manifest_resolutions(
    mpath: Path, items: list[tuple[_ResourceEnvPlaceholder, Any]]
) -> None:
    data = _load_config_file(mpath)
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


def _resolve_tool_and_toolset_env_vars_in_dir(app_dir: str | Path) -> list[str]:
    root = Path(app_dir)
    placeholders = _collect_tool_and_toolset_env_var_placeholders(root)
    if not placeholders:
        return []
    env_path = root / ENVIRONMENT_JSON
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
            f"[{missing_list}], but {ENVIRONMENT_JSON} was not found (add "
            "environment.json to the app directory or pass --env-file)"
        )
    try:
        env_data = json.loads(env_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in {ENVIRONMENT_JSON}: {e}") from e

    resolutions, resolved_labels, issues = _validate_tool_and_toolset_env_vars(
        root, env_data
    )
    if issues:
        raise ValueError("; ".join(i.message for i in issues))

    by_manifest: dict[Path, list[tuple[_ResourceEnvPlaceholder, Any]]] = {}
    for ph, val in resolutions:
        if ph.openapi_schema_path is not None:
            raw = ph.openapi_schema_path.read_text(encoding="utf-8")
            ph.openapi_schema_path.write_text(
                raw.replace(ENV_VAR_PLACEHOLDER, str(val)), encoding="utf-8"
            )
        else:
            by_manifest.setdefault(ph.manifest_path, []).append((ph, val))

    for mpath, items in by_manifest.items():
        _apply_manifest_resolutions(mpath, items)
    return resolved_labels


def _handle_import_result(result: Any, success_verb: str) -> str | None:
    if hasattr(result, "result"):
        print("Waiting for import to complete...")
        app = result.result()
    else:
        app = result
    app_name = getattr(app, "name", None)
    warnings = list(getattr(app, "warnings", None) or [])
    if warnings:
        print(
            f"ERROR: {len(warnings)} resource(s) were rejected by the server "
            "and are not present in the imported app:",
            file=sys.stderr,
        )
        for warning in warnings:
            print(f"  - {warning}", file=sys.stderr)
        print(
            "Fix the reported resources and push again.",
            file=sys.stderr,
        )
        sys.exit(1)
    if app_name:
        print(f"Successfully {success_verb}: {app_name}")
    else:
        print(f"Successfully {success_verb}.")
    return app_name


def _stage_valid_roots(app_dir: str, inner_dir: str) -> None:
    for item in VALID_ROOTS_5278CEA8:
        src_path = os.path.join(app_dir, item)
        if not os.path.exists(src_path):
            continue
        dst_path = os.path.join(inner_dir, item)
        os.makedirs(os.path.dirname(dst_path), exist_ok=True)
        if os.path.isdir(src_path):
            shutil.copytree(src_path, dst_path)
        else:
            shutil.copy2(src_path, dst_path)


def _clamp_zip_timestamps(temp_dir: str) -> None:
    limit_time = time.mktime((1980, 1, 1, 0, 0, 0, 0, 0, 0))
    for root, dirs, files in os.walk(temp_dir):
        for name in (*files, *dirs):
            path = os.path.join(root, name)
            if os.path.getmtime(path) < limit_time:
                os.utime(path, None)


def _stage_and_zip_5278cea8(
    app_dir: str, env_file: str | None, temp_dir: str, temp_zip: str
) -> bytes:
    inner_dir = os.path.join(temp_dir, "agent")
    os.makedirs(inner_dir)
    _stage_valid_roots(app_dir, inner_dir)

    env_file_missing = False
    if env_file:
        if os.path.exists(env_file):
            shutil.copy2(env_file, os.path.join(inner_dir, ENVIRONMENT_JSON))
            print(
                f"Included custom environment file from {env_file} as "
                f"{ENVIRONMENT_JSON}"
            )
        else:
            env_file_missing = True
            print(
                f"Warning: Custom environment file '{env_file}' not found. "
                "Skipping."
            )

    if env_file_missing and (
        _collect_env_var_declaration_names(inner_dir)
        or _collect_tool_and_toolset_env_var_placeholders(inner_dir)
        or _has_bool_env_var_placeholders(inner_dir)
    ):
        raise FileNotFoundError(
            f"Custom environment file '{env_file}' not found; required to "
            "resolve '$env_var' placeholders"
        )

    resolved_vars = _resolve_app_env_variables_in_dir(inner_dir)
    if resolved_vars:
        print(
            f"Resolved {len(resolved_vars)} '$env_var' variable "
            f"default(s) from {ENVIRONMENT_JSON}: {', '.join(resolved_vars)}"
        )

    _resolve_env_booleans_in_dir(inner_dir)

    resolved_resources = _resolve_tool_and_toolset_env_vars_in_dir(inner_dir)
    if resolved_resources:
        print(
            f"Resolved {len(resolved_resources)} '$env_var' "
            f"tool/toolset field(s) from {ENVIRONMENT_JSON}: "
            f"{', '.join(resolved_resources)}"
        )

    _clamp_zip_timestamps(temp_dir)
    shutil.make_archive(temp_zip.replace(".zip", ""), "zip", temp_dir)
    with open(temp_zip, "rb") as f:
        return f.read()


def app_push_5278cea8(
    app_dir: str,
    apps_client: Any = None,
    target_app_name: str | None = None,
    identifier: str | None = None,
    display_name: str | None = None,
    env_file: str | None = None,
    args: argparse.Namespace | None = None,
) -> str | None:
    """Vendored ``5278cea8`` ``_app_push`` oracle."""
    temp_dir = tempfile.mkdtemp()
    temp_zip = os.path.join(temp_dir, "_archive.zip")
    archive_root = os.path.join(temp_dir, "staged")
    os.makedirs(archive_root)
    try:
        app_content = _stage_and_zip_5278cea8(
            app_dir, env_file, archive_root, temp_zip
        )
        print("Uploading to CES...")
        if target_app_name:
            conflict_strategy = (
                "OVERWRITE"
                if args and getattr(args, "overwrite", False)
                else None
            )
            result = apps_client.import_app(
                app_name=target_app_name,
                app_content=app_content,
                conflict_strategy=conflict_strategy,
            )
        else:
            result = apps_client.import_as_new_app(
                display_name=display_name, app_content=app_content
            )
        app_name = _handle_import_result(
            result, "pushed to" if identifier else "pushed"
        )
        if args and getattr(args, "create_version", False) and app_name:
            print(f"Creating version for {app_name}...")
            versions_client = Versions(
                app_name=app_name, creds=apps_client.creds
            )
            version_display_name = (
                getattr(args, "version_name", None)
                or f"import-{time.strftime('%Y%m%d%H%M%S')}"
            )
            description = getattr(args, "version_description", None)
            version = versions_client.create_version(
                display_name=version_display_name, description=description
            )
            args.created_version_name = version.name
        return app_name
    except _PUSH_RUNTIME_ERRORS as e:
        print(f"Failed to push app: {e}")
        sys.exit(1)
    finally:
        if os.path.exists(temp_zip):
            os.remove(temp_zip)
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
