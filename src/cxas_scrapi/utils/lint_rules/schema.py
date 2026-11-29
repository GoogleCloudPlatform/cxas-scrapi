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


"""CES schema validation rules (V001-V007).

Validates that resource configs (app, agent, tool, toolset, guardrail,
evaluation, evaluation_expectation) conform to the CES protobuf schema.
Ported from ``utils/validator.py`` — the linter is now the single
validation tool.
"""

import copy
import json
import re
import typing
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

import proto
import yaml
from google.cloud.ces_v1beta import types
from google.protobuf import json_format

from cxas_scrapi.utils.linter import (
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
)

# ── Shared helpers (ported from Validator) ───────────────────────────────


def _load_json_or_yaml(directory: Path, file_name: str) -> typing.Any:
    """Load config from ``.yaml``, ``.yml``, or ``.json``."""
    yaml_path = directory / f"{file_name}.yaml"
    yml_path = directory / f"{file_name}.yml"
    json_path = directory / f"{file_name}.json"

    if yaml_path.exists():
        with open(yaml_path) as f:
            return yaml.safe_load(f)
    if yml_path.exists():
        with open(yml_path) as f:
            return yaml.safe_load(f)
    if json_path.exists():
        with open(json_path) as f:
            return json.load(f)
    raise FileNotFoundError(
        f"Missing {file_name}.yaml, {file_name}.yml, or "
        f"{file_name}.json in {directory}"
    )


_NON_PATH_KEYS: frozenset[str] = frozenset(
    {
        "default",
        "description",
        "displayName",
        "display_name",
        "metadata",
        "name",
        "prompt",
        "text",
        "variableDeclarations",
        "variable_declarations",
        "variableOverrides",
        "variable_overrides",
    }
)


def _has_symlink_component(base: Path, raw_rel: str) -> bool:
    cur = base
    for part in PurePosixPath(raw_rel.replace("\\", "/")).parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _resolve_confined_file(base_path: str | Path, data: str) -> Path:
    base_dir = Path(base_path)
    base_resolved = base_dir.resolve()
    normalized = data.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if (
        Path(data).is_absolute()
        or normalized.startswith("/")
        or ".." in posix.parts
        or _has_symlink_component(base_dir, data)
    ):
        raise ValueError(f"Referenced path '{data}' escapes app directory.")
    candidate = (base_dir / data).resolve()
    if not candidate.is_relative_to(base_resolved):
        raise ValueError(f"Referenced path '{data}' escapes app directory.")
    if not candidate.is_file():
        raise FileNotFoundError(f"Referenced file not found: {data}")
    return candidate


def _resolve_unconfined_file(
    data: str, extra_prefixes: typing.Any, base_path: typing.Any
) -> Path:
    if base_path and (alt := Path(base_path) / data).exists():
        return alt
    for prefix in extra_prefixes or ():
        if data.startswith(prefix) and base_path and prefix in base_path:
            parts = base_path.rsplit(prefix, 1)
            if parts and (alt := Path(parts[0]) / data).exists():
                return alt
    candidate = Path(data)
    if candidate.exists():
        return candidate
    raise FileNotFoundError(f"Referenced file not found: {data}")


def _resolve_paths(
    data: typing.Any,
    extra_prefixes: typing.Any = (),
    base_path: typing.Any = None,
    *,
    confine_to_base: bool = False,
) -> typing.Any:
    """Recursively replace file-path strings with their contents."""
    if isinstance(data, dict):
        return {
            k: (
                v
                if k in _NON_PATH_KEYS
                else _resolve_paths(
                    v,
                    extra_prefixes,
                    base_path,
                    confine_to_base=confine_to_base,
                )
            )
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [
            _resolve_paths(
                item,
                extra_prefixes,
                base_path,
                confine_to_base=confine_to_base,
            )
            for item in data
        ]
    if (
        isinstance(data, str)
        and "://" not in data
        and not any(c.isspace() for c in data)
        and data.endswith((".txt", ".py", ".yaml", ".json"))
    ):
        target = (
            _resolve_confined_file(base_path, data)
            if confine_to_base and base_path is not None
            else _resolve_unconfined_file(data, extra_prefixes, base_path)
        )
        return target.read_text(encoding="utf-8")
    return data


def _to_camel_case(snake_str: str) -> str:
    components = snake_str.split("_")
    return components[0] + "".join(x.title() for x in components[1:])


def _get_required_fields(cls) -> list[str]:  # noqa: ANN001
    """Parse the docstring of a proto class to find required fields."""
    doc = cls.__doc__
    if not doc:
        return []
    lines = doc.split("\n")
    required = []
    cls_name = getattr(cls, "__name__", "")
    for i, line in enumerate(lines):
        match = re.match(r"^\s+(\w+)\s+\([^)]+\):$", line)
        if match and i + 1 < len(lines):  # noqa: SIM102
            if lines[i + 1].strip().startswith("Required."):
                field_name = match.group(1)
                if (
                    cls_name == "VariableDeclaration"
                    and field_name == "description"
                ):
                    continue
                if cls_name == "LlmPolicy" and field_name == "policy_scope":
                    continue
                required.append(field_name)
    return required


def _validate_fields(data: dict, cls, path: str = "") -> None:  # noqa: ANN001
    """Validate required fields and recurse into nested proto messages."""
    required = _get_required_fields(cls)
    cls_name = getattr(cls, "__name__", str(cls))
    if cls_name == "EngineSource" and any(
        bool(data.get(k)) for k in ("dataStoreSources", "data_store_sources")
    ):
        required = [f for f in required if f != "engine"]
    if cls_name == "Scenario" and any(
        k in data
        for k in (
            "evaluationExpectations",
            "evaluation_expectations",
            "taskCompletionBehavior",
            "task_completion_behavior",
            "userGoalBehavior",
            "user_goal_behavior",
            "milestones",
        )
    ):
        required = [
            f for f in required if f not in ("rubrics", "scenario_expectations")
        ]
    missing = [
        f for f in required if f not in data and _to_camel_case(f) not in data
    ]
    if missing:
        raise ValueError(
            f"Missing required fields for {path} {cls_name}: {missing}"
        )

    if hasattr(cls, "meta") and hasattr(cls.meta, "fields"):
        for name, field in cls.meta.fields.items():
            if not (hasattr(field, "message") and field.message is not None):
                continue
            camel_name = _to_camel_case(name)
            field_data = data[name] if name in data else data.get(camel_name)
            if not field_data:
                continue
            sub_path = f"{path}.{name}" if path else name
            if isinstance(field, proto.fields.RepeatedField):
                for item in field_data if isinstance(field_data, list) else []:
                    if isinstance(item, dict) and item:
                        _validate_fields(item, field.message, path=sub_path)
            elif isinstance(field, proto.fields.Field) and isinstance(
                field_data, dict
            ):
                _validate_fields(field_data, field.message, path=sub_path)


def _pop_missing_descriptor_fields(
    msg_dict: typing.Any,
    proto_cls: typing.Any,
    candidate_keys: tuple[str, ...],
) -> None:
    """Remove v1main fields that are not yet present in the v1beta wheel."""
    if not isinstance(msg_dict, dict):
        return
    known = set()
    if hasattr(proto_cls, "meta") and hasattr(proto_cls.meta, "fields"):
        for fname in proto_cls.meta.fields:
            known.add(fname)
            known.add(_to_camel_case(fname))
    for key in candidate_keys:
        if key not in known:
            msg_dict.pop(key, None)


_OTHER_TOOL_ONEOF_KEYS: frozenset[str] = frozenset(
    {
        "clientFunction",
        "client_function",
        "openApiTool",
        "open_api_tool",
        "googleSearchTool",
        "google_search_tool",
        "connectorTool",
        "connector_tool",
        "dataStoreTool",
        "data_store_tool",
        "pythonFunction",
        "python_function",
        "mcpTool",
        "mcp_tool",
        "fileSearchTool",
        "file_search_tool",
        "systemTool",
        "system_tool",
        "agentTool",
        "agent_tool",
        "widgetTool",
        "widget_tool",
    }
)


def _validate_legacy_remote_agent_tool(tool_data: dict) -> str | None:
    """Validate remoteAgentTool shape and oneof exclusivity."""
    has_camel = "remoteAgentTool" in tool_data
    has_snake = "remote_agent_tool" in tool_data
    if not (has_camel or has_snake):
        return None
    if has_camel and has_snake:
        return (
            "Conflicting fields 'remoteAgentTool' and 'remote_agent_tool' "
            "cannot both be set on Tool"
        )
    remote_key = "remoteAgentTool" if has_camel else "remote_agent_tool"
    remote_val = tool_data[remote_key]
    if not isinstance(remote_val, dict):
        return (
            f"Expected '{remote_key}' to be a JSON/YAML object, "
            f"got {type(remote_val).__name__}"
        )
    conflicting = sorted(k for k in _OTHER_TOOL_ONEOF_KEYS if k in tool_data)
    if conflicting:
        return (
            f"Tool oneof 'tool_type' cannot set both '{remote_key}' "
            f"and {conflicting}"
        )
    return None


def _strip_v1main_only_fields(data: typing.Any, target: str) -> None:
    """Strip CES v1main fields that lag in the google-cloud-ces v1beta wheel."""
    if not isinstance(data, dict):
        return
    if target in ("app_config", "agent_config"):
        model_settings = data.get("modelSettings") or data.get("model_settings")
        _pop_missing_descriptor_fields(
            model_settings,
            types.ModelSettings,
            ("thinkingLevel", "thinking_level"),
        )
    elif target == "tool_config":
        ds_tool = data.get("dataStoreTool") or data.get("data_store_tool")
        if isinstance(ds_tool, dict):
            mod_configs = ds_tool.get("modalityConfigs") or ds_tool.get(
                "modality_configs"
            )
            if isinstance(mod_configs, list):
                for mc in mod_configs:
                    _pop_missing_descriptor_fields(
                        mc,
                        types.DataStoreTool.ModalityConfig,
                        ("snippetsConfig", "snippets_config"),
                    )
        if getattr(types, "RemoteAgentTool", None) is None:
            if _validate_legacy_remote_agent_tool(data) is None:
                data.pop("remoteAgentTool", None)
                data.pop("remote_agent_tool", None)
        else:
            remote_tool = data.get("remoteAgentTool") or data.get(
                "remote_agent_tool"
            )
            _pop_missing_descriptor_fields(
                remote_tool,
                types.RemoteAgentTool,
                (
                    "apiAuthentication",
                    "api_authentication",
                    "statefulAgent",
                    "stateful_agent",
                    "inputVariableMapping",
                    "input_variable_mapping",
                    "outputVariableMapping",
                    "output_variable_mapping",
                ),
            )
    elif target == "guardrail_config":
        action = data.get("action")
        _pop_missing_descriptor_fields(
            action,
            types.TriggerAction,
            (
                "endSession",
                "end_session",
                "toolCall",
                "tool_call",
                "retry",
            ),
        )
    elif target == "evaluation_config":
        scenario = data.get("scenario") or data.get("Scenario")
        _pop_missing_descriptor_fields(
            scenario,
            types.Evaluation.Scenario,
            ("milestones", "initialEvent", "initial_event"),
        )


_PROTO_STRUCT_TYPES: frozenset[str] = frozenset(
    {"google.protobuf.Struct", "google.protobuf.Value"}
)
_RESOLVED_FILE_SUFFIXES: tuple[str, ...] = (".txt", ".py", ".yaml", ".json")


def _walk_map_proto_field(
    val: typing.Any, msg_type: typing.Any, sub_path: str
) -> list[str]:
    val_field = msg_type.fields_by_name.get("value")
    if (
        val_field is None
        or val_field.message_type is None
        or not isinstance(val, Mapping)
    ):
        return []
    errors: list[str] = []
    for map_k, map_v in val.items():
        if isinstance(map_v, Mapping):
            errors.extend(
                _find_snake_case_proto_keys(
                    map_v, val_field.message_type, f"{sub_path}.{map_k}"
                )
            )
    return errors


def _walk_nested_proto_field(
    val: typing.Any, field: typing.Any, sub_path: str
) -> list[str]:
    msg_type = field.message_type
    if msg_type is None or msg_type.full_name in _PROTO_STRUCT_TYPES:
        return []
    if msg_type.GetOptions().map_entry:
        return _walk_map_proto_field(val, msg_type, sub_path)
    is_repeated = getattr(
        field,
        "is_repeated",
        getattr(field, "label", None) == field.LABEL_REPEATED,
    )
    if is_repeated and isinstance(val, list):
        errors: list[str] = []
        for idx, item in enumerate(val):
            if isinstance(item, Mapping):
                errors.extend(
                    _find_snake_case_proto_keys(
                        item, msg_type, f"{sub_path}[{idx}]"
                    )
                )
        return errors
    if isinstance(val, Mapping):
        return _find_snake_case_proto_keys(val, msg_type, sub_path)
    return []


def _find_snake_case_proto_keys(
    data: Mapping[str, typing.Any],
    descriptor: typing.Any,
    path: str = "app",
) -> list[str]:
    """Reject snake_case protobuf field names in CES App configs."""
    if descriptor is None or descriptor.full_name in _PROTO_STRUCT_TYPES:
        return []
    errors: list[str] = []
    for field in descriptor.fields:
        if field.name != field.json_name and field.name in data:
            errors.append(
                f"Field '{path}.{field.name}' uses snake_case; "
                f"CES App configs require camelCase '{field.json_name}'."
            )
        val = (
            data[field.json_name]
            if field.json_name in data
            else data.get(field.name)
        )
        if val is not None:
            errors.extend(
                _walk_nested_proto_field(
                    val, field, f"{path}.{field.json_name}"
                )
            )
    return errors


def _check_path_string(
    value: str, app_root_resolved: Path, path: str
) -> list[str]:
    if (
        "://" in value
        or any(c.isspace() for c in value)
        or not value.endswith(_RESOLVED_FILE_SUFFIXES)
    ):
        return []
    normalized = value.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if (
        Path(value).is_absolute()
        or normalized.startswith("/")
        or ".." in posix.parts
        or _has_symlink_component(app_root_resolved, value)
    ):
        return [f"Referenced path '{value}' at '{path}' escapes app directory."]
    resolved = (app_root_resolved / value).resolve()
    if not resolved.is_relative_to(app_root_resolved):
        return [f"Referenced path '{value}' at '{path}' escapes app directory."]
    return []


def _check_path_confinement(
    value: typing.Any, app_root_resolved: Path, path: str = "app"
) -> list[str]:
    """Ensure file references in App configs stay within ``app_root``."""
    if isinstance(value, str):
        return _check_path_string(value, app_root_resolved, path)
    if isinstance(value, Mapping):
        return [
            err
            for k, v in value.items()
            if k not in _NON_PATH_KEYS
            for err in _check_path_confinement(
                v, app_root_resolved, f"{path}.{k}"
            )
        ]
    if isinstance(value, list):
        return [
            err
            for idx, item in enumerate(value)
            for err in _check_path_confinement(
                item, app_root_resolved, f"{path}[{idx}]"
            )
        ]
    return []


def _pop_legacy_app_tools(payload: dict[str, typing.Any]) -> str | None:
    """Remove app-level custom ``tools`` and validate legacy remote tools."""
    if "tools" not in payload:
        return None
    embedded_tools = payload.pop("tools")
    if getattr(types, "RemoteAgentTool", None) is not None or not isinstance(
        embedded_tools, list
    ):
        return None
    for item in embedded_tools:
        if isinstance(item, dict):
            err = _validate_legacy_remote_agent_tool(item)
            if err is not None:
                return err
    return None


def validate_app_config_data(
    data: Mapping[str, typing.Any],
    app_root: Path,
    *,
    env_file: Path | None = None,
) -> list[str]:
    """Validate an in-memory App config dict against ``types.App`` (V001).

    Returns a list of error strings (empty if valid). Does not mutate ``data``.
    """
    from cxas_scrapi.utils.tracing.app_config import (  # noqa: PLC0415
        resolve_env_booleans_for_lint,
    )

    payload: dict[str, typing.Any] = copy.deepcopy(dict(data))
    confinement_errors = _check_path_confinement(payload, app_root.resolve())
    if confinement_errors:
        return confinement_errors

    try:
        payload = _resolve_paths(
            payload, (), str(app_root), confine_to_base=True
        )
    except FileNotFoundError as exc:
        return [f"Missing referenced file: {exc}"]
    except ValueError as exc:
        return [str(exc)]

    tool_err = _pop_legacy_app_tools(payload)
    if tool_err is not None:
        return [tool_err]

    for key in [k for k in payload if k.startswith("_comment_")]:
        payload.pop(key)

    snake_errors = _find_snake_case_proto_keys(
        payload, types.App.pb().DESCRIPTOR
    )
    if snake_errors:
        return snake_errors

    try:
        _validate_fields(payload, types.App, path="app")
    except ValueError as exc:
        return [str(exc)]

    _strip_v1main_only_fields(payload, "app_config")
    resolve_env_booleans_for_lint(
        payload, "app", app_root.name, app_root, env_file=env_file
    )

    try:
        obj = types.App()
        json_format.ParseDict(payload, obj._pb, ignore_unknown_fields=False)
    except (json_format.ParseError, ValueError, TypeError) as exc:
        return [f"Proto schema validation failed: {exc}"]
    return []


# ── Schema validation rule ───────────────────────────────────────────────

# Each tuple: (rule_id, name, description, target, proto_type,
#               config_name, extra_prefixes, resolve_paths)
_RESOURCE_SCHEMAS = [
    (
        "V001",
        "schema-app-valid",
        "App config conforms to CES proto schema",
        "app_config",
        types.App,
        "app",
        (),
        True,
    ),
    (
        "V002",
        "schema-agent-valid",
        "Agent config conforms to CES proto schema",
        "agent_config",
        types.Agent,
        None,
        ("agents/",),
        True,
    ),
    (
        "V003",
        "schema-tool-valid",
        "Tool config conforms to CES proto schema",
        "tool_config",
        types.Tool,
        None,
        ("tools/",),
        True,
    ),
    (
        "V004",
        "schema-toolset-valid",
        "Toolset config conforms to CES proto schema",
        "toolset_config",
        types.Toolset,
        None,
        ("toolsets/",),
        True,
    ),
    (
        "V005",
        "schema-guardrail-valid",
        "Guardrail config conforms to CES proto schema",
        "guardrail_config",
        types.Guardrail,
        None,
        (),
        False,
    ),
    (
        "V006",
        "schema-evaluation-valid",
        "Evaluation config conforms to CES proto schema",
        "evaluation_config",
        types.Evaluation,
        None,
        (),
        False,
    ),
    (
        "V007",
        "schema-eval-expectation-valid",
        "Evaluation expectation config conforms to CES proto schema",
        "eval_expectation_config",
        types.EvaluationExpectation,
        None,
        (),
        False,
    ),
]


class SchemaValid(Rule):
    """Validates a resource directory against its CES proto schema.

    Parameterized per resource type — instantiated once per entry in
    ``_RESOURCE_SCHEMAS``.
    """

    default_severity = Severity.ERROR

    def __init__(
        self,
        rule_id: typing.Any,
        rule_name: typing.Any,
        desc: typing.Any,
        rule_target: typing.Any,
        proto_type: typing.Any,
        config_name: typing.Any,
        extra_prefixes: typing.Any,
        do_resolve: typing.Any,
    ) -> None:
        self.id = rule_id
        self.name = rule_name
        self.description = desc
        self.target = rule_target
        self._proto_type = proto_type
        self._config_name = config_name
        self._extra_prefixes = extra_prefixes
        self._do_resolve = do_resolve

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        resource_dir = file_path if file_path.is_dir() else file_path.parent
        config_name = self._config_name or resource_dir.name
        rel = str(resource_dir)

        try:
            data = _load_json_or_yaml(resource_dir, config_name)
        except FileNotFoundError as e:
            return [self.make_result(rel, f"Missing config: {e}")]

        if not isinstance(data, dict):
            return [
                self.make_result(
                    rel,
                    f"Expected a JSON/YAML object, got {type(data).__name__}",
                )
            ]

        if self._do_resolve:
            try:
                data = _resolve_paths(
                    data, self._extra_prefixes, str(resource_dir)
                )
            except FileNotFoundError as e:
                return [self.make_result(rel, f"Missing referenced file: {e}")]

        # Pop custom tools field from app_config to avoid proto validation
        # failure, while validating embedded remoteAgentTool shapes if needed.
        if self.target == "app_config" and "tools" in data:
            embedded_tools = data.pop("tools")
            if getattr(types, "RemoteAgentTool", None) is None and isinstance(
                embedded_tools, list
            ):
                for item in embedded_tools:
                    if isinstance(item, dict):
                        err = _validate_legacy_remote_agent_tool(item)
                        if err is not None:
                            return [self.make_result(rel, err)]

        # Pop any custom _comment_ fields used for inline documentation
        for key in list(data.keys()):
            if key.startswith("_comment_"):
                data.pop(key)

        if self.target == "evaluation_config":
            lower_keys = {k.lower() for k in data}
            if "turns" in lower_keys or "expectations" in lower_keys:
                # TODO: Deprecate this block of logic if the backend no longer
                # supports these legacy root-level keys (turns/expectations).
                turns = data.pop("turns", None) or data.pop("Turns", None) or []
                expectations = (
                    data.pop("expectations", None)
                    or data.pop("Expectations", None)
                    or []
                )
                data["golden"] = {
                    "turns": turns,
                    "evaluationExpectations": expectations,
                }
                lower_keys.add("golden")

            # Bypass scenario validation if it's a deterministic
            # (golden) evaluation
            if "golden" in lower_keys:
                data.pop("scenario", None)
                data.pop("Scenario", None)

        if (
            self.target == "tool_config"
            and getattr(types, "RemoteAgentTool", None) is None
        ):
            err = _validate_legacy_remote_agent_tool(data)
            if err is not None:
                return [self.make_result(rel, err)]

        try:
            _validate_fields(data, self._proto_type, path=str(resource_dir))
        except ValueError as e:
            return [self.make_result(rel, str(e))]

        _strip_v1main_only_fields(data, self.target)

        from cxas_scrapi.utils.tracing.app_config import (  # noqa: PLC0415
            resolve_env_booleans_for_lint,
        )

        target_to_category = {
            "app_config": "app",
            "agent_config": "agents",
            "tool_config": "tools",
            "toolset_config": "toolsets",
            "guardrail_config": "guardrails",
            "evaluation_config": "evaluations",
            "eval_expectation_config": "evaluationExpectations",
        }
        cat = target_to_category.get(self.target)
        if cat:
            app_root = (
                resource_dir
                if self.target == "app_config"
                else resource_dir.parent.parent
            )
            if (
                not (app_root / "environment.json").is_file()
                and context
                and context.app_dir
                and (context.app_dir / "environment.json").is_file()
            ):
                app_root = context.app_dir
            resolve_env_booleans_for_lint(
                data,
                cat,
                resource_dir.name,
                app_root,
                env_file=context.env_file if context else None,
            )

        try:
            obj = self._proto_type()
            json_format.ParseDict(data, obj._pb, ignore_unknown_fields=False)
        except Exception as e:
            return [
                self.make_result(rel, f"Proto schema validation failed: {e}")
            ]

        return []


# Register one rule per resource type
for (
    _id,
    _name,
    _desc,
    _target,
    _proto,
    _cfg,
    _pfx,
    _resolve,
) in _RESOURCE_SCHEMAS:

    def _make_init(
        rid: typing.Any,
        rn: typing.Any,
        rd: typing.Any,
        rt: typing.Any,
        rp: typing.Any,
        rc: typing.Any,
        rpfx: typing.Any,
        rr: typing.Any,
    ) -> typing.Any:
        def __init__(self) -> None:  # noqa: ANN001
            SchemaValid.__init__(
                self,
                rid,
                rn,
                rd,
                rt,
                rp,
                rc,
                rpfx,
                rr,
            )

        return __init__

    cls = type(
        f"SchemaValid_{_id}",
        (SchemaValid,),
        {
            "__init__": _make_init(
                _id,
                _name,
                _desc,
                _target,
                _proto,
                _cfg,
                _pfx,
                _resolve,
            )
        },
    )
    rule("schema")(cls)
