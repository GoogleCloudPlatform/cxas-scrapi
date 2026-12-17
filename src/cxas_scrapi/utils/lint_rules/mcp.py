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

"""Resilient MCP toolset and dynamic tool-hiding lint rules (A020, T023, T024).

Catches common MCP toolset configuration and dynamic tool-hiding pitfalls:
- A020: Agent attaches an MCP toolset directly in ``toolsets[]``
- T023: MCP toolset manifest omits an explicit top-level ``timeout``
- T024: Agent instruction statically references ``{@TOOL: X}`` while
  ``before_model_callback`` hides ``X`` via ``hide_tool()`` / ``excluded_tools``
"""

import ast
import json
import re
import warnings
from pathlib import Path
from typing import Any

import yaml

from cxas_scrapi.utils.linter import (
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
)

_MANIFEST_SUFFIXES = (".json", ".yaml", ".yml")
_ZERO_DURATION_RE = re.compile(r"^0+(?:\.0+)?s?$")
_TOOL_REF_RE = re.compile(r"\{@TOOL:\s*([^}]+?)\s*\}")
_EXCLUDED_TOOLS_ATTRS = frozenset({"excluded_tools", "excludedTools"})


def _rel_or_str(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


def _load_manifest(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        data = (
            json.loads(text)
            if path.suffix == ".json"
            else (yaml.safe_load(text) or {})
        )
    except (OSError, json.JSONDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _parse_content_dict(file_path: Path, content: str) -> dict[str, Any] | None:
    try:
        data = (
            json.loads(content)
            if file_path.suffix == ".json"
            else (yaml.safe_load(content) or {})
        )
    except (json.JSONDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _find_line(text: str, needle: str) -> int:
    for idx, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return idx
    return 1


def _strip_resource_prefix(ref: str) -> str:
    stripped = ref.strip()
    return stripped.rsplit("/", 1)[-1] if "/" in stripped else stripped


def _candidate_toolsets_dirs(
    file_path: Path, context: LintContext
) -> list[Path]:
    candidates: list[Path] = []
    if context.app_root is not None:
        candidates.append(context.app_root / "toolsets")
    if file_path.parent.parent.name == "agents":
        candidates.append(file_path.parent.parent.parent / "toolsets")
    candidates.append(context.app_dir / "toolsets")
    seen: set[Path] = set()
    unique: list[Path] = []
    for cand in candidates:
        resolved = cand.resolve()
        if resolved not in seen and cand.is_dir():
            seen.add(resolved)
            unique.append(cand)
    return unique


def _find_toolset_manifest(
    toolsets_dir: Path, ts_id: str
) -> dict[str, Any] | None:
    ts_dir = toolsets_dir / ts_id
    if ts_dir.is_dir():
        for suffix in _MANIFEST_SUFFIXES:
            candidate = ts_dir / f"{ts_id}{suffix}"
            if candidate.is_file():
                return _load_manifest(candidate)

    for entry in sorted(toolsets_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            manifest: Path | None = None
            for suffix in _MANIFEST_SUFFIXES:
                cand = entry / f"{entry.name}{suffix}"
                if cand.is_file():
                    manifest = cand
                    break
            if manifest is None:
                for child in sorted(entry.iterdir()):
                    if child.is_file() and child.suffix in _MANIFEST_SUFFIXES:
                        manifest = child
                        break
            if manifest is None:
                continue
            data = _load_manifest(manifest)
            if not data:
                continue
            names = {
                entry.name,
                str(data.get("displayName") or ""),
                str(data.get("display_name") or ""),
                _strip_resource_prefix(str(data.get("name") or "")),
            }
            if ts_id in names:
                return data
        elif entry.is_file() and entry.suffix in _MANIFEST_SUFFIXES:
            data = _load_manifest(entry)
            if not data:
                continue
            names = {
                entry.stem,
                str(data.get("displayName") or ""),
                str(data.get("display_name") or ""),
                _strip_resource_prefix(str(data.get("name") or "")),
            }
            if ts_id in names:
                return data
    return None


def _has_mcp_toolset(data: dict[str, Any]) -> bool:
    return isinstance(data.get("mcpToolset"), dict) or isinstance(
        data.get("mcp_toolset"), dict
    )


@rule("config")
class AgentMcpToolsetAttached(Rule):
    """Warn when an agent config attaches an MCP toolset directly."""

    id = "A020"
    name = "agent-mcp-toolset-attached"
    description = (
        "Agent config attaches an MCP toolset directly instead of keeping "
        "it App-level only"
    )
    default_severity = Severity.WARNING

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        if file_path.name in ("app.json", "app.yaml", "app.yml"):
            return []

        data = _parse_content_dict(file_path, content)
        if data is None:
            return []

        toolsets = data.get("toolsets")
        if not isinstance(toolsets, list) or not toolsets:
            return []

        ts_dirs = _candidate_toolsets_dirs(file_path, context)
        rel = _rel_or_str(file_path, context.project_root)
        results: list[LintResult] = []

        for entry in toolsets:
            ts_id: str | None = None
            is_mcp = False

            if isinstance(entry, dict):
                if _has_mcp_toolset(entry):
                    is_mcp = True
                    raw = (
                        entry.get("toolset")
                        or entry.get("displayName")
                        or entry.get("display_name")
                    )
                    ts_id = (
                        _strip_resource_prefix(raw)
                        if isinstance(raw, str) and raw.strip()
                        else "inline_mcp"
                    )
                else:
                    raw_ref = entry.get("toolset")
                    if isinstance(raw_ref, str) and raw_ref.strip():
                        ts_id = _strip_resource_prefix(raw_ref)
            elif isinstance(entry, str) and entry.strip():
                ts_id = _strip_resource_prefix(entry)

            if not ts_id:
                continue

            if not is_mcp:
                for ts_dir in ts_dirs:
                    manifest = _find_toolset_manifest(ts_dir, ts_id)
                    if manifest is not None and _has_mcp_toolset(manifest):
                        is_mcp = True
                        break

            if not is_mcp:
                continue

            needle = (
                ts_id
                if ts_id in content
                else (
                    "mcpToolset" if "mcpToolset" in content else "mcp_toolset"
                )
            )
            results.append(
                self.make_result(
                    file=rel,
                    line=_find_line(content, needle),
                    message=(
                        f"Agent attaches MCP toolset '{ts_id}' in "
                        "'toolsets[]'. Agent-level MCP toolsets trigger eager "
                        "initialization and repeated per-turn tool discovery "
                        "before before_model_callback runs, so any handshake "
                        "failure aborts the turn before Python error handling "
                        "can run."
                    ),
                    fix=(
                        f"Keep MCP toolset '{ts_id}' defined at the App level "
                        "under toolsets/ (detached from the agent's "
                        "'toolsets[]') and call it through a Python tool "
                        "facade with explicit error handling, or set an "
                        "explicit Toolset.timeout if direct attachment is "
                        "required."
                    ),
                )
            )

        return results


def _resolve_toolset_manifest_path(file_path: Path) -> tuple[Path | None, str]:
    if file_path.is_dir():
        ts_name = file_path.name
        for suffix in _MANIFEST_SUFFIXES:
            cand = file_path / f"{ts_name}{suffix}"
            if cand.is_file():
                return cand, ts_name
        for child in sorted(file_path.iterdir()):
            if child.is_file() and child.suffix in _MANIFEST_SUFFIXES:
                return child, ts_name
        return None, ts_name

    if file_path.is_file() and file_path.suffix in _MANIFEST_SUFFIXES:
        ts_name = (
            file_path.parent.name
            if file_path.parent.name not in ("", "toolsets")
            and file_path.stem == file_path.parent.name
            else file_path.stem
        )
        return file_path, ts_name

    return None, file_path.stem


def _is_unset_timeout(timeout: Any) -> bool:
    if timeout is None:
        return True
    if isinstance(timeout, bool):
        return True
    if isinstance(timeout, (int, float)):
        return timeout <= 0
    if isinstance(timeout, str):
        stripped = timeout.strip()
        return not stripped or bool(_ZERO_DURATION_RE.fullmatch(stripped))
    return False


@rule("tools")
class McpToolsetMissingTimeout(Rule):
    """Warn when an MCP toolset manifest omits an explicit top-level timeout."""

    id = "T023"
    name = "mcp-toolset-missing-timeout"
    description = (
        "MCP toolset manifest omits an explicit top-level timeout "
        "(runtime defaults to 10s)"
    )
    default_severity = Severity.WARNING
    target = "toolset_config"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        manifest_path, ts_name = _resolve_toolset_manifest_path(file_path)
        if manifest_path is None:
            return []

        try:
            manifest_text = manifest_path.read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return []

        data = _parse_content_dict(manifest_path, manifest_text)
        if data is None or not _has_mcp_toolset(data):
            return []

        if "timeout" in data and not _is_unset_timeout(data.get("timeout")):
            return []

        needle = (
            "mcpToolset" if "mcpToolset" in manifest_text else "mcp_toolset"
        )
        rel = _rel_or_str(manifest_path, context.project_root)
        return [
            self.make_result(
                file=rel,
                line=_find_line(manifest_text, needle),
                message=(
                    f"MCP toolset '{ts_name}' omits top-level 'timeout'. "
                    "Although Toolset.timeout documents a 30s default, MCP "
                    "runtime calls default to 10s when unset, causing "
                    "premature timeouts on slower servers."
                ),
                fix=(
                    "Set an explicit top-level 'timeout' duration in the "
                    'toolset manifest (recommended: "20s" to "30s").'
                ),
            )
        ]


def _resolve_callback_code_path(
    code_ref: str, agent_dir: Path, context: LintContext
) -> Path | None:
    p = Path(code_ref)
    if p.is_absolute():
        return p if p.is_file() else None

    roots: list[Path] = []
    if context.app_root is not None:
        roots.append(context.app_root)
    if agent_dir.parent.name == "agents":
        roots.append(agent_dir.parent.parent)
    roots.append(context.app_dir)
    roots.append(agent_dir)

    for root in roots:
        cand = root / p
        if cand.is_file():
            return cand
    return None


def _discover_agent_before_model_callbacks(
    agent_dir: Path, context: LintContext
) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path | None) -> None:
        if p is not None and p.is_file():
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(p)

    # 1. Agent manifest beforeModelCallbacks / before_model_callbacks
    for suffix in _MANIFEST_SUFFIXES:
        agent_cfg_path = agent_dir / f"{agent_dir.name}{suffix}"
        if not agent_cfg_path.is_file():
            continue
        cfg = _load_manifest(agent_cfg_path)
        if not cfg:
            continue
        raw_cbs = cfg.get("beforeModelCallbacks")
        if raw_cbs is None:
            raw_cbs = cfg.get("before_model_callbacks")
        if isinstance(raw_cbs, list):
            for cb in raw_cbs:
                if isinstance(cb, dict):
                    code_ref = cb.get("pythonCode") or cb.get("python_code")
                    if isinstance(code_ref, str) and code_ref.strip():
                        _add(
                            _resolve_callback_code_path(
                                code_ref.strip(), agent_dir, context
                            )
                        )
        break

    # 2. On-disk nested layout: before_model_callbacks/*/python_code.py
    nested_dir = agent_dir / "before_model_callbacks"
    if nested_dir.is_dir():
        for child in sorted(nested_dir.iterdir()):
            if child.is_dir():
                _add(child / "python_code.py")

    # 3. On-disk flat layout: before_model_callbacks_*/python_code.py
    if agent_dir.is_dir():
        for child in sorted(agent_dir.iterdir()):
            if child.is_dir() and child.name.startswith(
                "before_model_callbacks_"
            ):
                _add(child / "python_code.py")

    return found


def _string_constants_from_seq(node: ast.AST) -> list[str]:
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return []
    out: list[str] = []
    for elt in node.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            val = elt.value.strip()
            if val:
                out.append(val)
    return out


def _is_excluded_tools_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute) and node.attr in _EXCLUDED_TOOLS_ATTRS
    )


def _extract_hidden_tools_from_callback(cb_path: Path) -> set[str]:
    try:
        text = cb_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text)
    except SyntaxError:
        return set()

    hidden: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr == "hide_tool":
                str_node: ast.expr | None = node.args[0] if node.args else None
                if str_node is None:
                    for kw in node.keywords:
                        if kw.arg == "tool_name":
                            str_node = kw.value
                            break
                if (
                    isinstance(str_node, ast.Constant)
                    and isinstance(str_node.value, str)
                    and str_node.value.strip()
                ):
                    hidden.add(str_node.value.strip())
            elif attr in ("append", "add") and _is_excluded_tools_attr(
                node.func.value
            ):
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value.strip()
                ):
                    hidden.add(node.args[0].value.strip())
            elif (
                attr == "extend"
                and _is_excluded_tools_attr(node.func.value)
                and node.args
            ):
                hidden.update(_string_constants_from_seq(node.args[0]))
        elif isinstance(node, ast.Assign):
            if any(_is_excluded_tools_attr(t) for t in node.targets):
                hidden.update(_string_constants_from_seq(node.value))
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None and _is_excluded_tools_attr(node.target):
                hidden.update(_string_constants_from_seq(node.value))
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.op, ast.Add)
            and _is_excluded_tools_attr(node.target)
        ):
            hidden.update(_string_constants_from_seq(node.value))

    return hidden


@rule("tools")
class InstructionHiddenToolReference(Rule):
    """Warn when instruction statically references a tool hidden in callback."""

    id = "T024"
    name = "instruction-hidden-tool-ref"
    description = (
        "Agent instruction statically references {@TOOL: X} while "
        "before_model_callback hides X"
    )
    default_severity = Severity.WARNING
    target = "instruction"

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        if file_path.name == "global_instruction.txt":
            return []

        matches = list(_TOOL_REF_RE.finditer(content))
        if not matches:
            return []

        agent_dir = file_path.parent
        cb_paths = _discover_agent_before_model_callbacks(agent_dir, context)
        if not cb_paths:
            return []

        hidden_to_cb: dict[str, str] = {}
        for cb_path in cb_paths:
            cb_rel = _rel_or_str(cb_path, context.project_root)
            hidden = _extract_hidden_tools_from_callback(cb_path)
            for tool_name in sorted(hidden):
                hidden_to_cb.setdefault(tool_name, cb_rel)

        if not hidden_to_cb:
            return []

        inst_rel = _rel_or_str(file_path, context.project_root)
        seen_hits: set[tuple[str, int]] = set()
        results: list[LintResult] = []

        for m in matches:
            tool_name = m.group(1).strip()
            if tool_name not in hidden_to_cb:
                continue
            line_num = content.count("\n", 0, m.start()) + 1
            key = (tool_name, line_num)
            if key in seen_hits:
                continue
            seen_hits.add(key)
            cb_rel = hidden_to_cb[tool_name]
            results.append(
                self.make_result(
                    file=inst_rel,
                    line=line_num,
                    message=(
                        f"Instruction statically references "
                        f"'{{@TOOL: {tool_name}}}', but before_model_callback "
                        f"({cb_rel}) hides '{tool_name}' via "
                        "hide_tool()/excluded_tools. Keeping a static "
                        "{@TOOL:} reference to a dynamically hidden tool "
                        "triggers undeclared-tool error badges in the Console."
                    ),
                    fix=(
                        f"Replace '{{@TOOL: {tool_name}}}' with plain "
                        f"backticks ('`{tool_name}`') or inject the tool "
                        "guidance dynamically in before_model_callback only "
                        "when the tool is exposed."
                    ),
                )
            )

        return results
