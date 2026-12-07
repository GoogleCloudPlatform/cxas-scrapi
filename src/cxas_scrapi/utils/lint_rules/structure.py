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

"""Structure validation rules (S001-S012).

Validates app structure and cross-references using the existing
``cxas_scrapi.utils.validator.Validator`` for structural checks, plus
custom rules for cross-referencing (e.g., instruction references a tool
not in the agent's tool list, or configs reference missing guardrails,
toolsets, or code/schema files).
"""

import re
from pathlib import Path

from cxas_scrapi.core.app_tree import (
    extract_openapi_schema_file_ref,
    is_file_path_ref,
    is_flat_openapi_schema,
    iter_category_manifests,
    resolve_confined_manifest_ref,
)
from cxas_scrapi.utils.lint_context import (
    LintContext,
    ToolsetValidationBehavior,
    as_list,
    get_toolset_tools,
)
from cxas_scrapi.utils.linter import LintResult, Rule, Severity, rule
from cxas_scrapi.utils.yaml_utils import (
    CONFIG_EXTENSIONS,
    TOOL_AND_TOOLSET_CATEGORIES,
    load_config_dict,
)

# S020: where a flat OpenAPI schema under tools/ should move to.
_TOOLS_SCHEMA_FIX = (
    "Move it to a schema directory such as schemas/ and update the "
    "referencing openApiSchema path."
)


@rule("structure")
class AgentToolReferences(Rule):
    """Instruction references tools not in the agent's tool list.

    When an instruction tells the LLM to call a tool that isn't in the
    agent's tool list, the LLM can't call it — it silently improvises.
    """

    id = "S002"
    name = "agent-tool-references"
    description = (
        "Instruction references tools that exist in the agent's tool list"
    )
    default_severity = Severity.ERROR
    target = "instruction"

    TOOL_REF_PATTERN = re.compile(r"\{@TOOL[:\s]+([^}]+)\}", re.IGNORECASE)

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        agent_dir = file_path.parent
        agent_config, agent_cfg_path = context.get_resource_config(
            "agents", agent_dir
        )
        if agent_config is None or agent_cfg_path is None:
            return []

        app_root = file_path.parent.parent.parent

        known_tools = {
            t for t in as_list(agent_config.get("tools")) if isinstance(t, str)
        } | context.platform_tools

        bypass_prefixes = set()

        # Resolve toolsets and add their tools to known_tools
        for ts_entry in as_list(agent_config.get("toolsets")):
            if isinstance(ts_entry, dict):
                toolset_name = ts_entry.get("toolset")
                allowed_tool_ids = ts_entry.get("toolIds") or ts_entry.get(
                    "tool_ids"
                )
                if toolset_name:
                    res = get_toolset_tools(
                        app_root, toolset_name, allowed_tool_ids
                    )
                    if res.behavior == ToolsetValidationBehavior.BYPASS:
                        # Skip operation-level checks for MCP/Connector toolsets
                        bypass_prefixes.add(f"{toolset_name}_")
                    else:
                        known_tools.update(res.tools)

        known_tools_lower = {t.lower() for t in known_tools}

        referenced = {
            match.group(1).strip()
            for match in self.TOOL_REF_PATTERN.finditer(content)
        }

        # Filter out referenced tools matching bypass prefixes
        if bypass_prefixes:
            referenced = {
                ref
                for ref in referenced
                if not any(ref.startswith(pfx) for pfx in bypass_prefixes)
            }

        missing = {t for t in referenced if t.lower() not in known_tools_lower}
        if not missing:
            return []

        # Build line index once for all missing tools
        lines = content.splitlines()
        results = []
        for tool_name in missing:
            line_num = next(
                (i for i, line in enumerate(lines, 1) if tool_name in line),
                None,
            )
            results.append(
                self.make_result(
                    str(file_path),
                    (
                        "Instruction references"
                        f" tool '{tool_name}'"
                        " but it's not in the"
                        " agent's tool list."
                    ),
                    line=line_num,
                    fix=(
                        f"Add '{tool_name}' to"
                        " the tools list in"
                        f" {agent_cfg_path.name},"
                        " or remove the"
                        " reference from the"
                        " instruction."
                    ),
                )
            )
        return results


def _resolve_path(app_dir: Path, relative_path: str) -> Path:
    """Resolve a relative path against app_dir, with subdirectory fallback."""
    candidate = app_dir / relative_path
    if candidate.exists():
        return candidate
    for child in app_dir.iterdir():
        if child.is_dir() and (child / relative_path).exists():
            return child / relative_path
    return candidate


_CALLBACK_TYPES = [
    "beforeAgentCallbacks",
    "afterAgentCallbacks",
    "beforeModelCallbacks",
    "afterModelCallbacks",
    "beforeToolCallbacks",
    "afterToolCallbacks",
]


@rule("structure")
class CallbackFileReferences(Rule):
    """Agent JSON references callback files that don't exist."""

    id = "S003"
    name = "callback-file-references"
    description = "Callback code files referenced in agent JSON exist on disk"
    default_severity = Severity.ERROR
    target = "agent_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        agent_config = load_config_dict(file_path, content)
        if agent_config is None:
            return []

        results = []
        code_paths = [
            cb.get("pythonCode")
            for cb_type in _CALLBACK_TYPES
            for cb in as_list(agent_config.get(cb_type))
            if isinstance(cb, dict)
        ]
        for code_path in (p for p in code_paths if isinstance(p, str) and p):
            resolved = _resolve_path(context.app_dir, code_path)
            if not resolved.exists():
                results.append(
                    self.make_result(
                        str(file_path),
                        f"Callback references '{code_path}' but file not found",
                        fix=(
                            "Create the callback"
                            " file or fix the path"
                            " in the agent JSON"
                        ),
                    )
                )
        return results


@rule("structure")
class ChildAgentReferences(Rule):
    """Agent JSON references child agents that don't exist."""

    id = "S004"
    name = "child-agent-references"
    description = (
        "Child agent references in agent JSON point to existing agents"
    )
    default_severity = Severity.ERROR
    target = "agent_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        agent_config = load_config_dict(file_path, content)
        if agent_config is None:
            return []

        results = []
        child_agents = as_list(
            agent_config.get("childAgents") or agent_config.get("child_agents")
        )
        valid_agents = context.all_agent_names | context.all_agent_display_names
        for child_name in child_agents:
            if isinstance(child_name, str) and child_name not in valid_agents:
                results.append(
                    self.make_result(
                        str(file_path),
                        (
                            "References child agent"
                            f" '{child_name}' but no"
                            " agent directory found."
                            " Available agents:"
                            f" {sorted(valid_agents)}"
                        ),
                        fix="Create the agent directory or fix the reference",
                    )
                )
        return results


@rule("structure")
class StrictAgentPathLayout(Rule):
    id = "S005"
    name = "strict-agent-path-layout"
    description = (
        "Agent config relative paths must be app-relative and "
        "prefixed with agents/{agent_name}/"
    )
    default_severity = Severity.ERROR
    target = "agent_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        agent_name = file_path.stem
        agent_config = load_config_dict(file_path, content)
        if agent_config is None:
            return []

        results = []

        # 1. Check instruction path
        instruction_path = agent_config.get("instruction")
        if instruction_path:
            expected_prefix = f"agents/{agent_name}/"
            if not instruction_path.startswith(expected_prefix):
                results.append(
                    self.make_result(
                        str(file_path),
                        (
                            f"Agent instruction path '{instruction_path}' "
                            "must be relative to the app root and start "
                            f"with '{expected_prefix}'"
                        ),
                        fix=(
                            f"Change '{instruction_path}' to "
                            f"'{expected_prefix}instruction.txt'"
                        ),
                    )
                )

        # 2. Check callbacks paths
        for cb_type in _CALLBACK_TYPES:
            callbacks = as_list(agent_config.get(cb_type))
            for i, cb in enumerate(callbacks):
                code_path = (
                    cb.get("pythonCode") if isinstance(cb, dict) else None
                )
                if isinstance(code_path, str) and code_path:
                    expected_prefix = f"agents/{agent_name}/"
                    if not code_path.startswith(expected_prefix):
                        results.append(
                            self.make_result(
                                str(file_path),
                                (
                                    "Agent callback pythonCode path "
                                    f"'{code_path}' in {cb_type}[{i}] "
                                    "must be relative to the app root and "
                                    f"start with '{expected_prefix}'"
                                ),
                                fix=(
                                    f"Change '{code_path}' to start "
                                    f"with '{expected_prefix}'"
                                ),
                            )
                        )

        return results


@rule("structure")
class StrictToolPathLayout(Rule):
    id = "S006"
    name = "strict-tool-path-layout"
    description = (
        "Tool config relative paths must be app-relative and "
        "prefixed with tools/{tool_name}/"
    )
    default_severity = Severity.ERROR
    target = "tool_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        tool_name = file_path.name if file_path.is_dir() else file_path.stem
        config_data, target_path = context.get_resource_config(
            "tools", file_path
        )
        if not config_data or target_path is None:
            return []

        results = []
        python_function = config_data.get("pythonFunction", {})
        if isinstance(python_function, dict):
            code_path = python_function.get("pythonCode")
            if code_path:
                expected_prefix = f"tools/{tool_name}/"
                if not code_path.startswith(expected_prefix):
                    results.append(
                        self.make_result(
                            str(target_path),
                            (
                                f"Tool pythonCode path '{code_path}' must be "
                                "relative to the app root and start with "
                                f"'{expected_prefix}'"
                            ),
                            fix=(
                                f"Change '{code_path}' to start with "
                                f"'{expected_prefix}'"
                            ),
                        )
                    )

        return results


@rule("structure")
class SubAgentSingleParent(Rule):
    """Sub-agents have at most one parent agent (strict tree constraint).

    The platform enforces a strict tree constraint where each sub-agent can have
    at most one parent. If a sub-agent is declared in the childAgents list of
    multiple parent agents, the deployment fails.

    Attributes:
        id: Unique identifier for the rule (S007).
        name: Human-readable name of the rule.
        description: Description of what the rule checks.
        default_severity: Default severity if not overridden (ERROR).
        target: Target file type (agent_config).
    """

    id = "S007"
    name = "sub-agent-single-parent"
    description = "Sub-agents have at most one parent agent"
    default_severity = Severity.ERROR
    target = "agent_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        """Check if the agent has multiple parents in the context.

        Args:
            file_path: Path to the agent config file.
            content: Content of the agent config file (unused).
            context: Shared lint context containing the agent_to_parents map.

        Returns:
            A list of LintResult objects if violations are found.
        """
        agent_name = file_path.stem
        parents = context.agent_to_parents.get(agent_name, set())
        if len(parents) > 1:
            return [
                self.make_result(
                    str(file_path),
                    (
                        f"Agent '{agent_name}' is referenced as a child by "
                        f"multiple parents: {sorted(parents)}. "
                        "Each sub-agent must have at most one parent."
                    ),
                    fix=(
                        "Remove the agent from the childAgents list of "
                        "all but one parent."
                    ),
                )
            ]
        return []


# Guardrail types the platform allows at most one of per app, mapped to
# the config keys (camelCase and snake_case) that identify each type.
_SINGLETON_GUARDRAIL_TYPES = {
    "llmPromptSecurity": ("llmPromptSecurity", "llm_prompt_security"),
}


@rule("structure")
class SingletonGuardrailTypes(Rule):
    """At most one guardrail of each singleton type exists per app.

    The platform allows only one guardrail of certain types (currently
    ``llmPromptSecurity``) per app. The console UI enforces the limit,
    but the App Import API used by ``cxas push`` does not — importing
    duplicates leaves the app un-editable in the console ("Too many llm
    prompt security guardrails, the limit is 1").
    """

    id = "S008"
    name = "singleton-guardrail-types"
    description = (
        "At most one guardrail of each singleton type (llmPromptSecurity)"
    )
    default_severity = Severity.ERROR
    target = "guardrail_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        guardrail_dir = file_path if file_path.is_dir() else file_path.parent
        config, _ = context.get_resource_config("guardrails", guardrail_dir)
        if config is None:
            return []

        manifests = context.get_category_manifests("guardrails", guardrail_dir)
        results = []
        for type_name, keys in _SINGLETON_GUARDRAIL_TYPES.items():
            if not any(k in config for k in keys):
                continue
            duplicates = [
                name
                for name, (_cfg_path, sibling_config) in sorted(
                    manifests.items()
                )
                if name != guardrail_dir.name
                and sibling_config
                and any(k in sibling_config for k in keys)
            ]
            if duplicates:
                results.append(
                    self.make_result(
                        str(guardrail_dir),
                        (
                            f"Guardrail '{guardrail_dir.name}' has type "
                            f"'{type_name}', but so do: {duplicates}. "
                            "The platform allows at most one guardrail "
                            "of this type per app."
                        ),
                        fix=(
                            f"Keep a single '{type_name}' guardrail and "
                            "remove the others."
                        ),
                    )
                )
        return results


def _is_missing_local_resource(ref: str, subdir: str, known: set[str]) -> bool:
    """Return True if ``ref`` is a local reference missing from ``known``."""
    if ref in known:
        return False
    m = re.match(
        rf"^projects/[^/]+/locations/[^/]+/apps/[^/]+/{re.escape(subdir)}/([^/]+)$",
        ref,
    )
    if m:
        return m.group(1) not in known
    return "/" not in ref


def _manifest_ref_exists(app_root: Path, ref: str, manifest_dir: Path) -> bool:
    """Return True if ``ref`` resolves to a file confined in ``app_root``."""
    try:
        return (
            resolve_confined_manifest_ref(app_root, ref, manifest_dir)
            is not None
        )
    except ValueError:
        return False


@rule("structure")
class AppResourceReferences(Rule):
    """App config references missing guardrails or globalInstruction."""

    id = "S010"
    name = "app-resource-references"
    description = (
        "Guardrails and globalInstruction file referenced in app config exist"
    )
    default_severity = Severity.ERROR
    target = "app_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_config = load_config_dict(file_path, content)
        if app_config is None:
            return []

        app_root = context.resolve_app_root(file_path) or context.app_dir
        known_guardrails = context.known_resource_names("guardrails", file_path)
        results: list[LintResult] = []

        for gr in as_list(app_config.get("guardrails")):
            if isinstance(gr, str) and _is_missing_local_resource(
                gr, "guardrails", known_guardrails
            ):
                results.append(
                    self.make_result(
                        str(file_path),
                        (
                            f"App config references guardrail '{gr}' "
                            "but no matching guardrail was found in "
                            "guardrails/."
                        ),
                        fix=(
                            f"Create guardrails/{gr}/ or remove '{gr}' "
                            f"from {file_path.name}."
                        ),
                    )
                )

        global_inst = app_config.get("globalInstruction") or app_config.get(
            "global_instruction"
        )
        if is_file_path_ref(global_inst) and not _manifest_ref_exists(
            app_root, global_inst, file_path.parent
        ):
            results.append(
                self.make_result(
                    str(file_path),
                    (
                        "App config globalInstruction references "
                        f"'{global_inst}' but file not found"
                    ),
                    fix=(
                        f"Create '{global_inst}' or fix the path in "
                        f"{file_path.name}."
                    ),
                )
            )

        return results


@rule("structure")
class AgentResourceReferences(Rule):
    """Agent config references missing guardrails, toolsets, or instruction."""

    id = "S011"
    name = "agent-resource-references"
    description = (
        "Guardrails, toolsets, and instruction file referenced in agent "
        "JSON exist on disk"
    )
    default_severity = Severity.ERROR
    target = "agent_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        agent_config = load_config_dict(file_path, content)
        if agent_config is None:
            return []

        app_root = context.resolve_app_root(file_path) or context.app_dir
        known_guardrails = context.known_resource_names("guardrails", file_path)
        known_toolsets = context.known_resource_names("toolsets", file_path)
        results: list[LintResult] = []

        for gr in as_list(agent_config.get("guardrails")):
            if isinstance(gr, str) and _is_missing_local_resource(
                gr, "guardrails", known_guardrails
            ):
                results.append(
                    self.make_result(
                        str(file_path),
                        (
                            f"Agent config references guardrail '{gr}' "
                            "but no matching guardrail was found in "
                            "guardrails/."
                        ),
                        fix=(
                            f"Create guardrails/{gr}/ or remove '{gr}' "
                            f"from {file_path.name}."
                        ),
                    )
                )

        for ts_entry in as_list(agent_config.get("toolsets")):
            ts_name = (
                ts_entry.get("toolset")
                if isinstance(ts_entry, dict)
                else (ts_entry if isinstance(ts_entry, str) else None)
            )
            if (
                isinstance(ts_name, str)
                and ts_name
                and _is_missing_local_resource(
                    ts_name, "toolsets", known_toolsets
                )
            ):
                results.append(
                    self.make_result(
                        str(file_path),
                        (
                            f"Agent config references toolset '{ts_name}' "
                            "but no matching toolset was found in "
                            "toolsets/."
                        ),
                        fix=(
                            f"Create toolsets/{ts_name}/ or remove "
                            f"'{ts_name}' from {file_path.name}."
                        ),
                    )
                )

        instruction_path = agent_config.get("instruction")
        if is_file_path_ref(instruction_path) and not _manifest_ref_exists(
            app_root, instruction_path, file_path.parent
        ):
            results.append(
                self.make_result(
                    str(file_path),
                    (
                        f"Agent instruction references '{instruction_path}' "
                        "but file not found"
                    ),
                    fix=(
                        "Create the instruction file or fix the path in "
                        f"{file_path.name}."
                    ),
                )
            )

        return results


@rule("structure")
class ToolFileReferences(Rule):
    """Tool config references missing pythonCode or openApiSchema files."""

    id = "S012"
    name = "tool-file-references"
    description = (
        "Tool pythonCode and openApiSchema files referenced in tool "
        "config exist on disk"
    )
    default_severity = Severity.ERROR
    target = "tool_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        tool_dir = file_path if file_path.is_dir() else file_path.parent
        config_data, target_path = context.get_resource_config(
            "tools", file_path
        )
        if not config_data or not target_path:
            return []

        app_root = context.resolve_app_root(tool_dir) or context.app_dir
        results: list[LintResult] = []

        py_fn = config_data.get("pythonFunction") or config_data.get(
            "python_function"
        )
        if isinstance(py_fn, dict):
            code_path = py_fn.get("pythonCode") or py_fn.get("python_code")
            if is_file_path_ref(
                code_path, is_code=True
            ) and not _manifest_ref_exists(app_root, code_path, tool_dir):
                results.append(
                    self.make_result(
                        str(target_path),
                        (
                            f"Tool pythonCode references '{code_path}' "
                            "but file not found"
                        ),
                        fix=(
                            "Create the Python file or fix the path in "
                            f"{target_path.name}."
                        ),
                    )
                )

        oa_tool = config_data.get("openApiTool") or config_data.get(
            "open_api_tool"
        )
        if isinstance(oa_tool, dict):
            schema_path = oa_tool.get("openApiSchema") or oa_tool.get(
                "open_api_schema"
            )
            if is_file_path_ref(schema_path) and not _manifest_ref_exists(
                app_root, schema_path, tool_dir
            ):
                results.append(
                    self.make_result(
                        str(target_path),
                        (
                            f"Tool openApiSchema references '{schema_path}' "
                            "but file not found"
                        ),
                        fix=(
                            "Create the OpenAPI schema file or fix the path "
                            f"in {target_path.name}."
                        ),
                    )
                )

        return results


@rule("structure")
class ToolsetFileReferences(Rule):
    """Toolset config openApiSchema path is app-relative and exists on disk."""

    id = "S013"
    name = "toolset-file-references"
    description = (
        "Toolset openApiSchema file path must be prefixed with "
        "toolsets/{toolset_name}/ and exist on disk"
    )
    default_severity = Severity.ERROR
    target = "toolset_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        toolset_dir = file_path if file_path.is_dir() else file_path.parent
        toolset_name = toolset_dir.name
        config_data, target_path = context.get_resource_config(
            "toolsets", toolset_dir
        )
        if not config_data or not target_path:
            return []

        oa_toolset = config_data.get("openApiToolset") or config_data.get(
            "open_api_toolset"
        )
        if not isinstance(oa_toolset, dict):
            return []

        schema_path = oa_toolset.get("openApiSchema") or oa_toolset.get(
            "open_api_schema"
        )
        if not is_file_path_ref(schema_path):
            return []

        app_root = context.resolve_app_root(toolset_dir) or context.app_dir
        results: list[LintResult] = []

        expected_prefix = f"toolsets/{toolset_name}/"
        if not schema_path.startswith(expected_prefix):
            results.append(
                self.make_result(
                    str(target_path),
                    (
                        f"Toolset openApiSchema path '{schema_path}' must be "
                        "relative to the app root and start with "
                        f"'{expected_prefix}'"
                    ),
                    fix=(
                        f"Change '{schema_path}' to start with "
                        f"'{expected_prefix}'"
                    ),
                )
            )

        if not _manifest_ref_exists(app_root, schema_path, toolset_dir):
            results.append(
                self.make_result(
                    str(target_path),
                    (
                        f"Toolset openApiSchema references '{schema_path}' "
                        "but file not found"
                    ),
                    fix=(
                        "Create the OpenAPI schema file or fix the path in "
                        f"{target_path.name}."
                    ),
                )
            )

        return results


@rule("structure")
class EvalResourceDirCasing(Rule):
    """Evaluation expectation and dataset directories must use camelCase."""

    id = "S014"
    name = "eval-resource-dir-casing"
    description = (
        "Evaluation expectation and dataset directories must use camelCase "
        "(evaluationExpectations/ and evaluationDatasets/)"
    )
    default_severity = Severity.ERROR
    target = "app_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        del content
        app_root = context.resolve_app_root(file_path) or file_path.parent
        results: list[LintResult] = []
        for snake_name, camel_name in (
            ("evaluation_expectations", "evaluationExpectations"),
            ("evaluation_datasets", "evaluationDatasets"),
        ):
            snake_dir = app_root / snake_name
            if snake_dir.is_dir():
                try:
                    rel = str(snake_dir.relative_to(context.project_root))
                except ValueError:
                    rel = str(snake_dir)
                results.append(
                    self.make_result(
                        file=rel,
                        message=(
                            f"Directory '{snake_name}/' uses snake_case and "
                            "is ignored by 'cxas push' and CES ImportApp; "
                            f"use '{camel_name}/' instead"
                        ),
                        fix=(
                            f"Rename '{snake_name}/' to '{camel_name}/' (or "
                            f"merge its contents into '{camel_name}/')."
                        ),
                    )
                )
        return results


def _toolsets_referencing(app_root: Path, schema: Path) -> list[str]:
    """Names of directory-form toolsets whose openApiSchema is ``schema``."""
    names: list[str] = []
    for name, mpath in iter_category_manifests(app_root, "toolsets"):
        if mpath.parent == app_root / "toolsets":
            continue
        try:
            data = load_config_dict(mpath, mpath.read_text(encoding="utf-8"))
            ref = extract_openapi_schema_file_ref(data) if data else None
            target = (
                resolve_confined_manifest_ref(app_root, ref, mpath.parent)
                if ref
                else None
            )
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if target is not None and target == schema.resolve():
            names.append(name)
    return names


def _schema_placement_fix(subdir: str, app_root: Path, schema: Path) -> str:
    if subdir == "tools":
        return _TOOLS_SCHEMA_FIX
    dirs = ", ".join(
        f"toolsets/{n}/" for n in _toolsets_referencing(app_root, schema)
    )
    return (
        "Move it into the referencing toolset's directory "
        f"({dirs or 'toolsets/<toolset_name>/'}) and update the "
        "openApiSchema path."
    )


@rule("structure")
class OpenApiSchemaInResourceDir(Rule):
    """OpenAPI schema files must not sit directly under tools/ or toolsets/."""

    id = "S020"
    name = "openapi-schema-in-resource-dir"
    description = (
        "OpenAPI/Swagger schema documents must not sit directly under tools/ "
        "or toolsets/ (tools: schemas/; toolsets: toolsets/<toolset_name>/)"
    )
    default_severity = Severity.ERROR
    target = "app_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_root = context.resolve_app_root(file_path) or file_path.parent
        return [
            self.make_result(
                str(schema),
                (
                    f"'{schema.relative_to(app_root).as_posix()}' is an "
                    f"OpenAPI schema placed in the {subdir}/ resource "
                    "directory, so it is not a resource."
                ),
                fix=_schema_placement_fix(subdir, app_root, schema),
            )
            for subdir in TOOL_AND_TOOLSET_CATEGORIES
            if (app_root / subdir).is_dir()
            for schema in sorted((app_root / subdir).iterdir())
            if schema.is_file()
            and not schema.name.startswith(".")
            and schema.suffix.lower() in CONFIG_EXTENSIONS
            and is_flat_openapi_schema(schema, app_root / subdir)
        ]
