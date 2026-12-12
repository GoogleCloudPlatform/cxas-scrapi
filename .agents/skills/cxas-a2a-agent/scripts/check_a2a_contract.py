#!/usr/bin/env python3
# Copyright 2026 Google LLC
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
"""Offline cross-app contract validator for CXAS A2A (RemoteAgentTool) apps.

Checks an orchestrator app directory (and optional specialist app directories)
for common Agent-to-Agent wiring bugs that single-app linting cannot catch.
Finding codes:

- A2A000: no RemoteAgentTool definitions found (warning).
- A2A001: missing or unparseable app.json, or no orchestrator tools/ directory.
- A2A002: invalid tool JSON, conflicting camelCase/snake_case keys, or more
  than one tool-type oneof field.
- A2A003: missing AgentCard or a required AgentCard field.
- A2A004: missing or invalid AgentInterface (url, protocolBinding,
  protocolVersion).
- A2A005: missing AgentSkill list or a required AgentSkill field.
- A2A006: RemoteAgentTool not attached to any orchestrator agent's `tools`
  list (callback function_calls to unregistered tools are dropped silently).
- A2A007 / A2A008: a mapped orchestrator / specialist variable is missing from
  that app's `variableDeclarations`.
- A2A009: two specialists write the same orchestrator output variable.
- A2A010: a credential-like variable mapped across the A2A boundary, in either
  direction (warning).
- A2A011: an interface URL that is neither HTTPS nor a placeholder (warning).
- A2A012: the reserved `current_date` variable is declared (warning).
- A2A013: a stateless remote tool with no `inputVariableMapping` (warning).
- A2A014: an async twin with no sync pair (warning) or a different output
  mapping (error).
- A2A015: a variable mapping that is not an object.
- A2A016: a specialist directory that no RemoteAgentTool resolved to, so its
  variables were not checked (warning; pair it explicitly with --map).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_VALID_BINDINGS = frozenset({"HTTP+JSON", "JSONRPC", "GRPC"})
_OTHER_TOOL_KEYS = frozenset(
    {
        "agentTool",
        "agent_tool",
        "applicationIntegrationTool",
        "application_integration_tool",
        "clientFunction",
        "client_function",
        "connectorTool",
        "connector_tool",
        "dataStoreTool",
        "data_store_tool",
        "enterpriseAgentTool",
        "enterprise_agent_tool",
        "fileSearchTool",
        "file_search_tool",
        "googleSearchTool",
        "google_search_tool",
        "mcpTool",
        "mcp_tool",
        "openApiTool",
        "open_api_tool",
        "pythonFunction",
        "python_function",
        "systemTool",
        "system_tool",
        "widgetTool",
        "widget_tool",
    }
)
_SECRET_KEY_RE = re.compile(
    r"(bearer|access|auth|refresh|id)_?token|api_?key|secret|password|passwd"
    r"|(?:^|_)token(?:_|$)",
    re.IGNORECASE,
)
_CES_APP_URL_RE = re.compile(
    r"^https://[^/]+/v\d[^/]*/projects/([^/]+)/locations/([^/]+)/apps/([^/?#]+)"
)


@dataclass(frozen=True)
class Finding:
    """Single validation diagnostic."""

    severity: str  # "ERROR" or "WARNING"
    code: str
    app: str
    subject: str
    message: str


def _load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _load_app_vars(app_dir: Path, findings: list[Finding]) -> dict[str, str]:
    """Return {var_name: schema_type} from app.json variableDeclarations."""
    app_json = app_dir / "app.json"
    app_name = app_dir.name
    if not app_json.is_file():
        findings.append(
            Finding(
                "ERROR", "A2A001", app_name, str(app_json), "Missing app.json."
            )
        )
        return {}
    try:
        data = _load_json(app_json)
    except (OSError, ValueError) as exc:
        findings.append(
            Finding(
                "ERROR",
                "A2A001",
                app_name,
                str(app_json),
                f"Failed to parse app.json: {exc}",
            )
        )
        return {}
    decls = (
        data.get("variableDeclarations")
        or data.get("variable_declarations")
        or []
    )
    result: dict[str, str] = {}
    for entry in decls:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        if name == "current_date":
            findings.append(
                Finding(
                    "WARNING",
                    "A2A012",
                    app_name,
                    "current_date",
                    "Reserved predefined variable 'current_date' should not be "
                    "declared; split its runtime value on '[' to strip zone.",
                )
            )
        schema = entry.get("schema")
        schema_type = (
            str(schema.get("type") or "").upper()
            if isinstance(schema, dict)
            else ""
        )
        result[name] = schema_type
    return result


def _load_registered_tools(app_dir: Path) -> set[str] | None:
    """Collect tool identifiers referenced by any agent JSON under agents/.

    Returns None when the app has no agents/ directory (nothing to check
    against), and a possibly empty set otherwise.
    """
    agents_dir = app_dir / "agents"
    if not agents_dir.is_dir():
        return None
    registered: set[str] = set()
    for path in sorted(agents_dir.glob("*/*.json")):
        try:
            data = _load_json(path)
        except (OSError, ValueError):
            continue
        for entry in data.get("tools") or []:
            if isinstance(entry, str) and entry.strip():
                val = entry.strip()
                registered.add(val)
                if "/" in val:
                    registered.add(val.rsplit("/", maxsplit=1)[-1])
    return registered


def _get_field(mapping: dict[str, Any], camel: str, snake: str) -> Any:
    if camel in mapping:
        return mapping[camel]
    return mapping.get(snake)


def _validate_agent_card(
    app_name: str,
    tool_label: str,
    remote: dict[str, Any],
    findings: list[Finding],
) -> list[str]:
    """Validate AgentCard required fields and return declared interface URLs."""
    card = _get_field(remote, "agentCard", "agent_card")
    if not isinstance(card, dict):
        findings.append(
            Finding(
                "ERROR",
                "A2A003",
                app_name,
                tool_label,
                "Missing required 'agentCard' object on remoteAgentTool.",
            )
        )
        return []
    for req_key in ("name", "description", "version"):
        if not str(card.get(req_key) or "").strip():
            findings.append(
                Finding(
                    "ERROR",
                    "A2A003",
                    app_name,
                    tool_label,
                    f"agentCard missing required field '{req_key}'.",
                )
            )

    interfaces = _get_field(card, "supportedInterfaces", "supported_interfaces")
    urls: list[str] = []
    if not isinstance(interfaces, list) or not interfaces:
        findings.append(
            Finding(
                "ERROR",
                "A2A004",
                app_name,
                tool_label,
                "agentCard.supportedInterfaces must be a non-empty list.",
            )
        )
    else:
        for idx, iface in enumerate(interfaces):
            if not isinstance(iface, dict):
                findings.append(
                    Finding(
                        "ERROR",
                        "A2A004",
                        app_name,
                        f"{tool_label}.supportedInterfaces[{idx}]",
                        "Interface entry must be an object.",
                    )
                )
                continue
            url = str(iface.get("url") or "").strip()
            if not url:
                findings.append(
                    Finding(
                        "ERROR",
                        "A2A004",
                        app_name,
                        f"{tool_label}.supportedInterfaces[{idx}]",
                        "Interface missing required 'url'.",
                    )
                )
            else:
                urls.append(url)
                if not url.startswith("https://") and not url.startswith("$"):
                    findings.append(
                        Finding(
                            "WARNING",
                            "A2A011",
                            app_name,
                            tool_label,
                            f"Interface URL '{url}' is not HTTPS or a "
                            "placeholder.",
                        )
                    )
            binding = str(
                _get_field(iface, "protocolBinding", "protocol_binding") or ""
            ).strip()
            if binding not in _VALID_BINDINGS:
                findings.append(
                    Finding(
                        "ERROR",
                        "A2A004",
                        app_name,
                        f"{tool_label}.supportedInterfaces[{idx}]",
                        f"protocolBinding '{binding}' not in "
                        f"{sorted(_VALID_BINDINGS)}.",
                    )
                )
            proto_ver = str(
                _get_field(iface, "protocolVersion", "protocol_version") or ""
            ).strip()
            if not proto_ver:
                findings.append(
                    Finding(
                        "ERROR",
                        "A2A004",
                        app_name,
                        f"{tool_label}.supportedInterfaces[{idx}]",
                        "Interface missing required 'protocolVersion'.",
                    )
                )

    skills = card.get("skills")
    if not isinstance(skills, list) or not skills:
        findings.append(
            Finding(
                "ERROR",
                "A2A005",
                app_name,
                tool_label,
                "agentCard.skills must be a non-empty list.",
            )
        )
    else:
        for idx, skill in enumerate(skills):
            if not isinstance(skill, dict):
                continue
            for req_key in ("id", "name", "description"):
                if not str(skill.get(req_key) or "").strip():
                    findings.append(
                        Finding(
                            "ERROR",
                            "A2A005",
                            app_name,
                            f"{tool_label}.skills[{idx}]",
                            f"AgentSkill missing required field '{req_key}'.",
                        )
                    )
            tags = skill.get("tags")
            if not isinstance(tags, list) or not tags:
                findings.append(
                    Finding(
                        "ERROR",
                        "A2A005",
                        app_name,
                        f"{tool_label}.skills[{idx}]",
                        "AgentSkill.tags must be a non-empty list.",
                    )
                )
    return urls


def _validate_var_map(
    app_name: str,
    tool_label: str,
    field_label: str,
    mapping: Any,
    orch_vars: dict[str, str],
    spec_dir_name: str | None,
    spec_vars: dict[str, str] | None,
    findings: list[Finding],
) -> dict[str, str]:
    if mapping is None:
        return {}
    if not isinstance(mapping, dict):
        findings.append(
            Finding(
                "ERROR",
                "A2A015",
                app_name,
                tool_label,
                f"{field_label} must be an object mapping remote->local names.",
            )
        )
        return {}
    clean: dict[str, str] = {}
    for remote_var, local_var in mapping.items():
        r_name = str(remote_var).strip()
        l_name = str(local_var).strip()
        clean[r_name] = l_name
        if l_name not in orch_vars:
            findings.append(
                Finding(
                    "ERROR",
                    "A2A007",
                    app_name,
                    tool_label,
                    f"{field_label} references undeclared orchestrator "
                    f"variable '{l_name}'.",
                )
            )
        if spec_vars is not None and r_name not in spec_vars:
            findings.append(
                Finding(
                    "ERROR",
                    "A2A008",
                    spec_dir_name or "specialist",
                    tool_label,
                    f"{field_label} references undeclared specialist variable "
                    f"'{r_name}'.",
                )
            )
        if _SECRET_KEY_RE.search(r_name) or _SECRET_KEY_RE.search(l_name):
            findings.append(
                Finding(
                    "WARNING",
                    "A2A010",
                    app_name,
                    tool_label,
                    f"Credential-like variable '{r_name}' -> '{l_name}' mapped "
                    f"across A2A in {field_label}; mint downstream tokens "
                    "locally per app.",
                )
            )
    return clean


def _resolve_specialist(
    tool_label: str,
    urls: list[str],
    explicit_map: dict[str, Path],
    by_dir_name: dict[str, Path],
) -> Path | None:
    if tool_label in explicit_map:
        return explicit_map[tool_label]
    for url in urls:
        match = _CES_APP_URL_RE.match(url)
        if match and match.group(3) in by_dir_name:
            return by_dir_name[match.group(3)]
    return None


def validate(
    orchestrator_dir: Path,
    specialist_dirs: list[Path],
    explicit_map: dict[str, Path],
) -> list[Finding]:
    """Validate A2A wiring for an orchestrator and optional specialists."""
    findings: list[Finding] = []
    orch_name = orchestrator_dir.name
    orch_vars = _load_app_vars(orchestrator_dir, findings)
    registered_tools = _load_registered_tools(orchestrator_dir)

    # Every specialist path is resolved once, so a relative or symlinked --map
    # path finds the same variable cache as the directory it names.
    explicit_map = {tool: path.resolve() for tool, path in explicit_map.items()}
    by_dir_name: dict[str, Path] = {}
    spec_vars_cache: dict[Path, dict[str, str]] = {}
    for sdir in [*specialist_dirs, *explicit_map.values()]:
        resolved = sdir.resolve()
        by_dir_name[resolved.name] = resolved
        if resolved not in spec_vars_cache:
            spec_vars_cache[resolved] = _load_app_vars(resolved, findings)
    matched_specialists: set[Path] = set()

    tools_dir = orchestrator_dir / "tools"
    if not tools_dir.is_dir():
        findings.append(
            Finding(
                "ERROR",
                "A2A001",
                orch_name,
                str(tools_dir),
                "Missing tools/ directory in orchestrator.",
            )
        )
        return findings

    # Track local output var -> (primary_url, tool_label) for collision checks.
    output_owners: dict[str, tuple[str, str]] = {}
    sync_tools: dict[str, tuple[str, dict[str, str]]] = {}
    async_tools: list[tuple[str, str, dict[str, str]]] = []
    remote_count = 0

    for tool_path in sorted(tools_dir.glob("*/*.json")):
        try:
            tool_data = _load_json(tool_path)
        except (OSError, ValueError) as exc:
            findings.append(
                Finding(
                    "ERROR",
                    "A2A002",
                    orch_name,
                    str(tool_path),
                    f"Invalid tool JSON: {exc}",
                )
            )
            continue
        has_camel = "remoteAgentTool" in tool_data
        has_snake = "remote_agent_tool" in tool_data
        if not (has_camel or has_snake):
            continue
        remote_count += 1
        tool_label = str(
            _get_field(tool_data, "displayName", "display_name")
            or tool_path.parent.name
        )
        tool_id = str(tool_data.get("name") or "")

        if has_camel and has_snake:
            findings.append(
                Finding(
                    "ERROR",
                    "A2A002",
                    orch_name,
                    tool_label,
                    "Both 'remoteAgentTool' and 'remote_agent_tool' are set.",
                )
            )
            continue
        conflicts = sorted(k for k in _OTHER_TOOL_KEYS if k in tool_data)
        if conflicts:
            findings.append(
                Finding(
                    "ERROR",
                    "A2A002",
                    orch_name,
                    tool_label,
                    f"Conflicting tool_type oneof fields: {conflicts}.",
                )
            )
        rkey = "remoteAgentTool" if has_camel else "remote_agent_tool"
        remote = tool_data[rkey]
        if not isinstance(remote, dict):
            findings.append(
                Finding(
                    "ERROR",
                    "A2A002",
                    orch_name,
                    tool_label,
                    "remoteAgentTool must be a JSON object.",
                )
            )
            continue

        if registered_tools is not None and not (
            {tool_label, tool_id, tool_path.parent.name} & registered_tools
        ):
            findings.append(
                Finding(
                    "ERROR",
                    "A2A006",
                    orch_name,
                    tool_label,
                    "Tool is not listed in any orchestrator agent's 'tools' "
                    "array; callback function_calls are dropped silently.",
                )
            )

        urls = _validate_agent_card(orch_name, tool_label, remote, findings)
        primary_url = urls[0] if urls else f"unknown:{tool_label}"

        spec_path = _resolve_specialist(
            tool_label, urls, explicit_map, by_dir_name
        )
        spec_vars = spec_vars_cache.get(spec_path) if spec_path else None
        spec_name = spec_path.name if spec_path else None
        if spec_path is not None:
            matched_specialists.add(spec_path)

        in_map = _validate_var_map(
            orch_name,
            tool_label,
            "inputVariableMapping",
            _get_field(
                remote, "inputVariableMapping", "input_variable_mapping"
            ),
            orch_vars,
            spec_name,
            spec_vars,
            findings,
        )
        out_map = _validate_var_map(
            orch_name,
            tool_label,
            "outputVariableMapping",
            _get_field(
                remote, "outputVariableMapping", "output_variable_mapping"
            ),
            orch_vars,
            spec_name,
            spec_vars,
            findings,
        )

        stateful = bool(_get_field(remote, "statefulAgent", "stateful_agent"))
        if not in_map and not stateful:
            findings.append(
                Finding(
                    "WARNING",
                    "A2A013",
                    orch_name,
                    tool_label,
                    "Neither statefulAgent nor inputVariableMapping is set; "
                    "specialist state resets on subsequent turns.",
                )
            )

        for local_var in out_map.values():
            prev = output_owners.get(local_var)
            if prev is not None and prev[0] != primary_url:
                findings.append(
                    Finding(
                        "ERROR",
                        "A2A009",
                        orch_name,
                        tool_label,
                        f"outputVariableMapping target '{local_var}' collides "
                        f"with '{prev[1]}' (different target URL); give each "
                        "specialist its own orchestrator output variable.",
                    )
                )
            else:
                output_owners[local_var] = (primary_url, tool_label)

        exec_type = str(
            _get_field(tool_data, "executionType", "execution_type")
            or "SYNCHRONOUS"
        ).upper()
        if exec_type == "ASYNCHRONOUS":
            async_tools.append((tool_label, primary_url, out_map))
        else:
            sync_tools[primary_url] = (tool_label, out_map)

    for async_label, url, async_out in async_tools:
        twin = sync_tools.get(url)
        if twin is None:
            findings.append(
                Finding(
                    "WARNING",
                    "A2A014",
                    orch_name,
                    async_label,
                    "Asynchronous remoteAgentTool has no synchronous twin "
                    "targeting the same URL.",
                )
            )
        elif twin[1] != async_out:
            findings.append(
                Finding(
                    "ERROR",
                    "A2A014",
                    orch_name,
                    async_label,
                    f"Async twin outputVariableMapping {async_out} differs "
                    f"from sync twin '{twin[0]}' ({twin[1]}).",
                )
            )

    for spec_path in sorted(set(spec_vars_cache) - matched_specialists):
        findings.append(
            Finding(
                "WARNING",
                "A2A016",
                spec_path.name,
                str(spec_path),
                "No remoteAgentTool resolved to this specialist, so its "
                "variables were not checked; pair it with --map "
                "TOOL_NAME=APP_DIR when the directory name differs from the "
                "app ID in the tool URL.",
            )
        )

    if remote_count == 0:
        findings.append(
            Finding(
                "WARNING",
                "A2A000",
                orch_name,
                str(tools_dir),
                "No remoteAgentTool definitions found.",
            )
        )
    return findings


def _parse_map_arg(items: list[str]) -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    for item in items:
        if "=" not in item:
            raise argparse.ArgumentTypeError(
                f"Expected TOOL_NAME=APP_DIR for --map, got '{item}'."
            )
        tool_name, raw_path = item.split("=", maxsplit=1)
        mapping[tool_name.strip()] = Path(raw_path.strip()).expanduser()
    return mapping


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate CXAS multi-app A2A (RemoteAgentTool) contracts."
    )
    parser.add_argument(
        "--orchestrator",
        required=True,
        type=Path,
        help="Path to the orchestrator app directory (containing app.json).",
    )
    parser.add_argument(
        "--specialist",
        action="append",
        default=[],
        type=Path,
        help="Path to a specialist app directory (repeatable; matched by app "
        "ID suffix in supportedInterfaces[].url).",
    )
    parser.add_argument(
        "--map",
        action="append",
        default=[],
        help="Explicit TOOL_NAME=APP_DIR pairing when directory name differs "
        "from the deployed app ID in the URL (repeatable).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit findings as a JSON array.",
    )
    args = parser.parse_args(argv)

    explicit_map = _parse_map_arg(args.map)
    findings = validate(
        args.orchestrator.expanduser(),
        [p.expanduser() for p in args.specialist],
        explicit_map,
    )
    errors = sum(1 for f in findings if f.severity == "ERROR")
    warnings = sum(1 for f in findings if f.severity == "WARNING")

    if args.as_json:
        print(json.dumps([asdict(f) for f in findings], indent=2))
    else:
        for f in findings:
            print(
                f"[{f.severity}] {f.code} ({f.app} / {f.subject}): {f.message}"
            )
        print(f"Summary: {errors} error(s), {warnings} warning(s).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
