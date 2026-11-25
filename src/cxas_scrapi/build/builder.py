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

"""Deterministic Profile-Based Build engine for CXAS."""

from __future__ import annotations

import ast
import contextlib
import copy
import io
import itertools
import json
import os
import re
import shutil
import stat
import string
import tempfile
import tokenize
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeAlias, TypeVar

import yaml
from pydantic import BaseModel, Field

from cxas_scrapi.build.drift import write_lockfile
from cxas_scrapi.build.errors import BuildError
from cxas_scrapi.build.manifests import (
    CHANNEL_PROFILE_TYPES,
    COMPOSITION_MODES,
    FIELD_ENV_APP,
    ChannelCapabilities,
    ChannelPolicy,
    CompositionMode,
    ContentBlockCatalog,
    EnvManifest,
    Manifests,
    ModelPins,
    ProfileIdentity,
    load_manifests,
    validate_app_overlay_mapping,
)
from cxas_scrapi.build.overrides import (
    apply_brand_overrides,
    pruned_reference_warnings,
)
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.core.python_bundler import (
    PythonBundlerError,
    bundle_shared_python,
    synthesize_python_env_files,
)
from cxas_scrapi.utils.lint_rules.schema import validate_app_config_data
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    YAML_EXTENSIONS,
    UniqueKeyYaml12SafeLoader,
    Yaml12SafeLoader,
)

_T = TypeVar("_T")
ConfigMap: TypeAlias = dict[str, Any]
AppLayer: TypeAlias = tuple[str, Mapping[str, Any]]
# Identity tuple holding name, displayName, and tool sub-container names.
_IdPair: TypeAlias = tuple[Any, Any, Any]
_CondFrame: TypeAlias = tuple[str, str, bool]

_KEY_ROOT_AGENT = "rootAgent"
_KEY_AUDIO_PROCESSING_CONFIG = "audioProcessingConfig"
_KEY_SYNTHESIZE_SPEECH_CONFIGS = "synthesizeSpeechConfigs"
_KEY_LANGUAGE_SETTINGS = "languageSettings"

_ALLOWED_ENV_TEMPLATE_VARS = frozenset(
    {"profile", "profile_slug", "env", "channel", "service"}
)
_TAG_RE = re.compile(r"\{@(start|end)([A-Za-z][A-Za-z0-9]*)_([^}]+)\}")
_TOKEN_RE = re.compile(r"@@([^@\s]+)@@")
_TOKEN_PREFIXES = ("@@profile.", "@@env.", "@@routing.", "@@build.")

_FSTRING_START = getattr(tokenize, "FSTRING_START", None)
_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", None)
_FSTRING_END = getattr(tokenize, "FSTRING_END", None)
_STAGE_IGNORE_PATTERNS = ("__pycache__", "*.pyc", ".DS_Store")
_CORE_MANIFESTS_DIRNAME = "manifests"
_BUILD_MARKER_FILE = ".cxas-build-output"
_DYNAMIC_COND_KINDS = frozenset({"AgentEnabled", "ToolEnabled"})
_ILLEGAL_COND_MARKERS = ("Conditional tag", "Unbalanced", "Unknown conditional")
_IDENTITY_COND_ERR = (
    "Conditional tag kind '{}' is not allowed inside resource identity fields "
    "(displayName/name); use Channel or Profile conditionals instead."
)
_MISSING_IDENTITY = object()
_MISSING_ID_PAIR: _IdPair = (_MISSING_IDENTITY, _MISSING_IDENTITY, ())
_IDENTITY_KEYS = frozenset({"displayName", "display_name", "name"})
_FSTRING_CONV_RE = re.compile(r"(!\s*[rsa]\s*)$")
_DISPLAY_NAME_KEYS = ("displayName", "display_name")
# CES tool sub-containers whose ``name`` identifies a tool that has no
# top-level displayName (mirrors ``env_vars._TOOL_NAME_CONTAINERS``).
_TOOL_NAME_CONTAINERS = (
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
# ``systemTool.name`` names the built-in system tool being wrapped, so it is
# only used as an identity when the tool declares no displayName.
_SYSTEM_TOOL_CONTAINERS = frozenset({"systemTool", "system_tool"})
_CHILD_AGENT_LIST_KEYS = ("childAgents", "child_agents")
_TRANSFER_RULE_KEYS = (
    ("transferRules", "childAgent"),
    ("transfer_rules", "child_agent"),
)
_GLOBAL_INSTRUCTION_FILE = Path("global_instruction.txt")
_IDENTITY_BLOCK_TOKEN = "@@profile.identity_block@@"
_AGENT_PRUNE_MARKERS = (
    "tools",
    *_CHILD_AGENT_LIST_KEYS,
    *(k for k, _ in _TRANSFER_RULE_KEYS),
)
_CES_TOP_LEVEL_ENTRIES = frozenset(
    {
        "app.json",
        "app.yaml",
        "app.yml",
        "global_instruction.txt",
        "environment.json",
        "agents",
        "tools",
        "toolsets",
        "guardrails",
        "examples",
        "evaluations",
        "evaluationDatasets",
        "evaluationExpectations",
        "python_lib",
        "pythonEnvFiles",
    }
)


class BuildReport(BaseModel):
    """Summary of one built profile/channel CES app."""

    profile_id: str
    channel: str
    environment: str
    out_dir: Path
    zip_path: Path | None = None
    lockfile_path: Path | None = None
    composition_mode: CompositionMode = "canonical_overlay"
    warnings: list[str] = Field(default_factory=list)


@dataclass
class _StagingContext:
    """Shared state threaded across staging, rendering, and validation."""

    core_dir: Path
    staging_dir: Path
    manifests: Manifests
    renderer: _BuildRenderer
    profile: ProfileIdentity
    policy: ChannelPolicy
    env_manifest: EnvManifest
    channel: str
    environment: str
    channel_caps: ChannelCapabilities
    env_source_label: str
    app_layers: tuple[AppLayer, ...]
    expected_resource_ids: dict[Path, _IdPair]
    surviving_agents: frozenset[str]
    known_agents: set[str] = field(default_factory=set)
    known_tools: set[str] = field(default_factory=set)
    core_app_snapshots: dict[str, ConfigMap] = field(default_factory=dict)
    root_agent_sources: dict[str, tuple[str, bool]] = field(
        default_factory=dict
    )


def _merge_into(
    target: ConfigMap, layer: Mapping[str, Any], *, delete_none: bool
) -> ConfigMap:
    for key, val in layer.items():
        if delete_none and val is None:
            target.pop(key, None)
            continue
        existing = target.get(key)
        if isinstance(val, Mapping) and (
            delete_none or isinstance(existing, Mapping)
        ):
            nested: ConfigMap = existing if isinstance(existing, dict) else {}
            target[key] = _merge_into(nested, val, delete_none=delete_none)
        else:
            target[key] = copy.deepcopy(val)
    return target


def merge_app_config(
    base: Mapping[str, Any],
    *layers: Mapping[str, Any] | None,
    delete_none: bool = True,
) -> ConfigMap:
    """Deep-merge ordered ``app:`` overlays onto a deep copy of ``base``."""
    merged: ConfigMap = copy.deepcopy(dict(base))
    for layer in layers:
        if layer is not None:
            _merge_into(merged, layer, delete_none=delete_none)
    return merged


def _resolve_env_field(
    key: str,
    name: str,
    spec: str | None,
    conv: str | None,
    vals: Mapping[str, str],
) -> str:
    if conv is not None or spec or name not in _ALLOWED_ENV_TEMPLATE_VARS:
        raise BuildError(
            f"Invalid placeholder '{{{name}}}' in env template '{key}'; "
            f"allowed: {sorted(_ALLOWED_ENV_TEMPLATE_VARS)}"
        )
    return vals[name]


def _render_env_template(
    key: str, template: str, values: Mapping[str, str]
) -> str:
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise BuildError(
            f"Unmatched brace in env template '{key}': {template!r}"
        ) from exc
    parts: list[str] = []
    for literal, name, spec, conv in parsed:
        if "{" in literal or "}" in literal:
            raise BuildError(
                f"Unmatched brace in env template '{key}': {template!r}"
            )
        parts.append(literal)
        if name is not None:
            parts.append(_resolve_env_field(key, name, spec, conv, values))
    return "".join(parts)


def _try_resolve_key_tokens(
    raw_key: Any, renderer: _BuildRenderer | None
) -> Any:
    if renderer is None or not isinstance(raw_key, str) or "@@" not in raw_key:
        return raw_key
    with contextlib.suppress(BuildError):
        return renderer.substitute_tokens(raw_key)
    return raw_key


def _tool_container_names(
    data: Mapping[Any, Any], render: Callable[[Any], Any] | None = None
) -> tuple[tuple[str, Any], ...]:
    return tuple(
        (k, render(name) if render else name)
        for k in _TOOL_NAME_CONTAINERS
        if isinstance(sub := data.get(k), Mapping)
        and (name := sub.get("name")) is not None
    )


def _extract_identity_pair(
    data: Any, renderer: _BuildRenderer | None = None
) -> _IdPair:
    if not isinstance(data, Mapping):
        return _MISSING_ID_PAIR
    pair: dict[str, Any] = {
        "name": _MISSING_IDENTITY,
        "displayName": _MISSING_IDENTITY,
    }
    for raw_k, val in data.items():
        rk = _try_resolve_key_tokens(raw_k, renderer)
        key = "displayName" if rk == "display_name" else rk
        if isinstance(key, str) and key in pair:
            pair[key] = val
    return pair["name"], pair["displayName"], _tool_container_names(data)


def _has_duplicate_root_identity(
    branch_text: str, renderer: _BuildRenderer | None
) -> bool:
    with contextlib.suppress(yaml.YAMLError):
        root = yaml.compose(branch_text, Loader=Yaml12SafeLoader)
        if not isinstance(root, yaml.MappingNode):
            return False
        keys = [
            "displayName" if rk == "display_name" else rk
            for key_node, _ in root.value
            if isinstance(key_node, yaml.ScalarNode)
            and (rk := _try_resolve_key_tokens(key_node.value, renderer))
            in _IDENTITY_KEYS
        ]
        return len(keys) != len(set(keys))
    return False


def _verify_branch_identity(
    base_ids: _IdPair,
    dyn_kind: str,
    branch_text: str,
    renderer: _BuildRenderer | None,
    *,
    ignore_yaml_error: bool = False,
) -> None:
    if _has_duplicate_root_identity(branch_text, renderer):
        raise BuildError(_IDENTITY_COND_ERR.format(dyn_kind))
    branch_data: Any = None
    with contextlib.suppress(yaml.YAMLError):
        branch_data = yaml.load(branch_text, Loader=Yaml12SafeLoader)
    if not isinstance(branch_data, dict):
        if not ignore_yaml_error:
            raise BuildError(_IDENTITY_COND_ERR.format(dyn_kind))
        return
    if _extract_identity_pair(branch_data, renderer) != base_ids:
        raise BuildError(_IDENTITY_COND_ERR.format(dyn_kind))


def _assert_cond_stack_empty(
    stack: list[_CondFrame], *, inline_line_no: int | None = None
) -> None:
    if not stack:
        return
    unclosed = [f"{{@start{k}_{a}}}" for k, a, _ in stack]
    msg = (
        f"Line {inline_line_no}: Unbalanced inline conditional tag(s): "
        f"{unclosed}"
        if inline_line_no is not None
        else f"Unbalanced conditional tags remain: {unclosed}"
    )
    raise BuildError(msg)


def _find_dangling_tokens(text: str) -> list[str]:
    if "@@" not in text:
        return []
    found: list[str] = []
    for word in text.split():
        for prefix in _TOKEN_PREFIXES:
            idx = word.find(prefix)
            if idx != -1:
                found.append(word[idx:])
                break
    return found


@dataclass(frozen=True)
class _BuildRenderer:
    """Evaluates build-time conditional blocks and ``@@...@@`` tokens."""

    profile_id: str
    channel: str
    disabled_agents: frozenset[str]
    disabled_tools: frozenset[str]
    replacements: dict[str, str]
    env_templates: dict[str, str]
    cond_predicates: dict[str, Callable[[str], bool]]
    allow_resource_conditionals: bool = True

    @classmethod
    def from_context(
        cls,
        p: ProfileIdentity,
        pol: ChannelPolicy,
        env_m: EnvManifest,
        channel: str,
        env: str,
        *,
        allow_resource_conditionals: bool = True,
    ) -> _BuildRenderer:
        reps: dict[str, str] = {
            "@@profile.profile_id@@": p.profile_id,
            "@@profile.display_name@@": p.display_name,
            "@@profile.assistant_title@@": p.assistant_title or "",
            "@@profile.legal_entity@@": p.legal_entity or "",
            "@@profile.tone_guidelines@@": p.tone_guidelines or "",
            "@@build.channel@@": channel,
            "@@build.environment@@": env,
            **{f"@@profile.lexicon.{k}@@": v for k, v in p.lexicon.items()},
            **{f"@@profile.urls.{k}@@": v for k, v in p.urls.items()},
            **{f"@@routing.{k}@@": v for k, v in pol.api_routing.items()},
        }
        tv = {
            "profile": p.profile_id,
            "profile_slug": p.profile_id.replace("_", "-"),
            "env": env,
            "channel": channel,
            "service": "{service}",
        }
        tpls: dict[str, str] = {}
        for k, v in sorted(env_m.templates.items()):
            rendered = _render_env_template(k, v, tv)
            reps[f"@@env.{k}@@"] = rendered.replace("{service}", "")
            tpls[k] = rendered
        preds: dict[str, Callable[[str], bool]] = {
            "Channel": lambda arg: arg == channel,
            "Profile": lambda arg: arg == p.profile_id,
            "AgentEnabled": lambda _: True,
            "ToolEnabled": lambda _: True,
        }
        return cls(
            p.profile_id,
            channel,
            frozenset(),
            frozenset(),
            reps,
            tpls,
            preds,
            allow_resource_conditionals,
        )

    def with_predicates(
        self,
        agent_pred: Callable[[str], bool],
        tool_pred: Callable[[str], bool],
        *,
        disabled_agents: frozenset[str] | None = None,
        disabled_tools: frozenset[str] | None = None,
    ) -> _BuildRenderer:
        da = (
            self.disabled_agents if disabled_agents is None else disabled_agents
        )
        dt = self.disabled_tools if disabled_tools is None else disabled_tools
        preds = {
            **self.cond_predicates,
            "AgentEnabled": agent_pred,
            "ToolEnabled": tool_pred,
        }
        return replace(
            self,
            disabled_agents=da,
            disabled_tools=dt,
            cond_predicates=preds,
            allow_resource_conditionals=True,
        )

    def _eval_cond(self, kind: str, arg: str) -> bool:
        if not self.allow_resource_conditionals and kind in _DYNAMIC_COND_KINDS:
            raise BuildError(
                f"Conditional tag kind '{kind}' is not allowed inside resource "
                "identity fields (displayName/name) or resource-config block "
                "conditionals; use Channel or Profile conditionals instead."
            )
        if kind not in self.cond_predicates:
            raise BuildError(f"Unknown conditional tag kind: {kind}")
        return self.cond_predicates[kind](arg)

    def _apply_cond_tag(
        self, match: re.Match[str], error_msg: str, stack: list[_CondFrame]
    ) -> None:
        action, kind, arg = match.group(1), match.group(2), match.group(3)
        if action == "start":
            stack.append((kind, arg, self._eval_cond(kind, arg)))
            return
        if not stack or stack[-1][0] != kind or stack[-1][1] != arg:
            raise BuildError(error_msg)
        stack.pop()

    def _maybe_apply_block_tag(
        self, line: str, idx: int, stack: list[_CondFrame]
    ) -> bool:
        stripped = line.strip()
        match = _TAG_RE.fullmatch(stripped)
        if match is None or match.group(2) == "Modality":
            return False
        self._apply_cond_tag(
            match,
            f"Line {idx}: Unbalanced or mismatched conditional tag {stripped}.",
            stack,
        )
        return True

    def _process_inline_conditionals(
        self, line: str, line_no: int, outer_active: bool
    ) -> str:
        inline_stack: list[_CondFrame] = []
        parts: list[str] = []
        pos = 0
        for match in _TAG_RE.finditer(line):
            if match.group(2) == "Modality":
                continue
            if outer_active and all(item[2] for item in inline_stack):
                parts.append(line[pos : match.start()])
            pos = match.end()
            self._apply_cond_tag(
                match,
                f"Line {line_no}: Unbalanced or overlapping inline "
                f"conditional tag {match.group(0)}.",
                inline_stack,
            )
        _assert_cond_stack_empty(inline_stack, inline_line_no=line_no)
        if not outer_active:
            return ""
        parts.append(line[pos:])
        return "".join(parts)

    def process_conditional_blocks(self, content: str) -> str:
        if "{@start" not in content and "{@end" not in content:
            return content
        out_lines: list[str] = []
        stack: list[_CondFrame] = []
        for idx, line in enumerate(content.split("\n"), start=1):
            if self._maybe_apply_block_tag(line, idx, stack):
                continue
            outer_active = all(item[2] for item in stack)
            rendered = self._process_inline_conditionals(
                line, idx, outer_active
            )
            if outer_active:
                out_lines.append(rendered)
        _assert_cond_stack_empty(stack)
        return "\n".join(out_lines)

    def _resolve_token(self, token: str, body: str) -> str | None:
        if token in self.replacements:
            return self.replacements[token]
        if body.startswith("env.") and ":" in body:
            env_key, service = body[4:].split(":", 1)
            if (tmpl := self.env_templates.get(env_key)) is not None:
                return tmpl.replace("{service}", service)
        return None

    def substitute_tokens(self, text: str) -> str:
        if "@@" not in text:
            return text
        unresolved: list[str] = []

        def _replace(match: re.Match[str]) -> str:
            token, body = match.group(0), match.group(1)
            val = self._resolve_token(token, body)
            if val is not None:
                return val
            unresolved.append(token)
            return token

        result = _TOKEN_RE.sub(_replace, text)
        unclosed = (
            []
            if unresolved
            else _find_dangling_tokens(_TOKEN_RE.sub(" ", text))
        )
        if unresolved or unclosed:
            label = "Unresolved" if unresolved else "Unresolved or unclosed"
            raise BuildError(
                f"{label} placeholders remain in string: "
                f"{unresolved or unclosed}"
            )
        return result

    def render_string(
        self, text: str, *, evaluate_conditionals: bool = True
    ) -> str:
        if evaluate_conditionals:
            text = self.process_conditional_blocks(text)
        return self.substitute_tokens(text)

    def _render_mapping(
        self, mapping: dict[Any, Any], *, evaluate_conditionals: bool
    ) -> dict[Any, Any]:
        rendered: dict[Any, Any] = {}
        for k, v in mapping.items():
            rk = (
                self.render_string(
                    k, evaluate_conditionals=evaluate_conditionals
                )
                if isinstance(k, str)
                else k
            )
            if rk in rendered:
                raise BuildError(
                    f"Duplicate key '{rk}' after placeholder substitution."
                )
            rendered[rk] = self.render_data(
                v, evaluate_conditionals=evaluate_conditionals
            )
        return rendered

    def render_data(
        self, val: Any, *, evaluate_conditionals: bool = True
    ) -> Any:
        if isinstance(val, dict):
            return self._render_mapping(
                val, evaluate_conditionals=evaluate_conditionals
            )
        if isinstance(val, list):
            return [
                self.render_data(i, evaluate_conditionals=evaluate_conditionals)
                for i in val
            ]
        return (
            self.render_string(val, evaluate_conditionals=evaluate_conditionals)
            if isinstance(val, str)
            else val
        )


def _split_py_string_prefix(raw: str) -> tuple[str, str]:
    idx = 0
    while idx < len(raw) and raw[idx] not in ("'", '"'):
        idx += 1
    if idx >= len(raw):
        return "", ""
    ch = raw[idx]
    return raw[:idx], (
        raw[idx : idx + 3] if raw[idx : idx + 3] == ch * 3 else ch
    )


def _parse_python_or_raise(source: str, path: Path, stage: str) -> None:
    try:
        ast.parse(source, filename=str(path))
    except (SyntaxError, ValueError) as exc:
        raise BuildError(
            f"{path}: invalid Python syntax {stage}: {exc}"
        ) from exc


def _escape_fstring_value(val: str, quote: str, *, is_raw: bool) -> str:
    if is_raw:
        candidate = val.replace("{", "{{").replace("}", "}}")
        parsed: Any = None
        with contextlib.suppress(SyntaxError, ValueError):
            parsed = ast.literal_eval(f"r{quote}{candidate}{quote}")
        # Raw literals cannot escape quotes, so any quote character or a
        # trailing backslash could merge with adjacent body text and close
        # the literal early (body ``""`` + value ``"...`` closes ``"""``).
        unsafe = quote[0] in val or val.endswith("\\") or "\r" in val
        if parsed != candidate or unsafe:
            raise BuildError(
                "Cannot safely substitute value into a raw Python f-string."
            )
        return candidate
    literal = repr(val)
    escaped = literal[1:-1]
    if literal[0] != quote[0]:
        escaped = escaped.replace(quote[0], f"\\{quote[0]}")
    return escaped.replace("{", "{{").replace("}", "}}")


def _substitute_fstring_segment(
    body: str, quote: str, substitute: Callable[[str], str], *, is_raw: bool
) -> str:
    result = _TOKEN_RE.sub(
        lambda m: _escape_fstring_value(
            substitute(m.group(0)), quote, is_raw=is_raw
        ),
        body,
    )
    if unclosed := _find_dangling_tokens(_TOKEN_RE.sub(" ", body)):
        raise BuildError(
            f"Unresolved or unclosed placeholders remain in string: {unclosed}"
        )
    return result


def _render_bytes_literal(val: bytes, substitute: Callable[[str], str]) -> str:
    text = val.decode("latin-1")
    parts: list[bytes] = []
    pos = 0
    for match in _TOKEN_RE.finditer(text):
        parts.append(val[pos : match.start()])
        parts.append(substitute(match.group(0)).encode("utf-8"))
        pos = match.end()
    parts.append(val[pos:])
    out = b"".join(parts)
    if unclosed := _find_dangling_tokens(_TOKEN_RE.sub(" ", text)):
        raise BuildError(
            f"Unresolved or unclosed placeholders remain in string: {unclosed}"
        )
    return repr(out)


def _skip_py_string_literal(body: str, start: int) -> int:
    q = (
        body[start : start + 3]
        if body[start : start + 3] in ('"""', "'''")
        else body[start]
    )
    i = start + len(q)
    while i < len(body):
        if body[i] == "\\":
            i += 2
            continue
        if body.startswith(q, i):
            return i + len(q)
        i += 1
    return len(body)


def _scan_fstring_expr_end(body: str, start: int) -> tuple[int, int | None]:
    depth = 0
    colon_idx: int | None = None
    i = start
    while i < len(body):
        ch = body[i]
        if ch in ("'", '"'):
            i = _skip_py_string_literal(body, i)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if ch == "}" and depth == 0:
                return i, colon_idx
            depth = max(0, depth - 1)
        elif depth == 0 and colon_idx is None and ch == ":":
            colon_idx = i
        i += 1
    return -1, colon_idx


def _split_expr_and_conversion(raw_expr: str) -> tuple[str, str]:
    conv = ""
    expr = raw_expr
    if m := _FSTRING_CONV_RE.search(expr):
        conv = m.group(1)
        expr = expr[: m.start()]
    stripped = expr.rstrip()
    if stripped.endswith("=") and not stripped.endswith(
        ("==", "!=", "<=", ">=")
    ):
        eq_idx = expr.rfind("=")
        return expr[:eq_idx], f"{expr[eq_idx:]}{conv}"
    return expr, conv


def _pick_legacy_expr_quote(val: str, outer_quote: str) -> str | None:
    alt = "'" if outer_quote[0] == '"' else '"'
    for q in (alt, alt * 3):
        if q in val or (len(q) == 1 and "\n" in val) or val.endswith(alt):
            continue
        cand = f"{q}{val}{q}"
        with contextlib.suppress(SyntaxError, ValueError):
            if ast.literal_eval(cand) == val:
                return cand
    return None


def _format_legacy_expr_string(
    val: str, outer_quote: str, path: Path, line_no: int
) -> str:
    if "\\" in val or "\r" in val:
        raise BuildError(
            f"{path}:{line_no}: Backslash is not permitted inside f-string "
            "expression on Python < 3.12."
        )
    if outer_quote in val or (len(outer_quote) == 1 and "\n" in val):
        raise BuildError(
            f"{path}:{line_no}: Cannot safely substitute value containing "
            "outer quote or newline into f-string expression on Python < 3.12."
        )
    if (cand := _pick_legacy_expr_quote(val, outer_quote)) is not None:
        return cand
    raise BuildError(
        f"{path}:{line_no}: Cannot safely substitute value into f-string "
        "expression on Python < 3.12 without backslash or conflicting quote."
    )


def _render_legacy_fstring_expr(
    raw_expr: str,
    outer_quote: str,
    path: Path,
    line_no: int,
    substitute: Callable[[str], str],
) -> str:
    if "@@" not in raw_expr:
        return raw_expr
    expr_src, suffix = _split_expr_and_conversion(raw_expr)
    edits = _collect_python_edits(
        expr_src, path, substitute, legacy_expr_quote=outer_quote
    )
    rendered = expr_src
    for start_off, end_off, repl in reversed(edits):
        rendered = rendered[:start_off] + repl + rendered[end_off:]
    if "\\" in rendered:
        raise BuildError(
            f"{path}:{line_no}: Backslash is not permitted inside f-string "
            "expression on Python < 3.12."
        )
    return f"{rendered}{suffix}"


def _render_legacy_fstring_body(
    body: str,
    quote: str,
    path: Path,
    line_no: int,
    substitute: Callable[[str], str],
    *,
    is_raw: bool,
) -> str:
    parts: list[str] = []
    lit_start = 0
    i = 0
    while i < len(body):
        if body[i : i + 2] in ("{{", "}}"):
            i += 2
            continue
        if body[i] != "{":
            i += 1
            continue
        if i > lit_start:
            parts.append(
                _substitute_fstring_segment(
                    body[lit_start:i], quote, substitute, is_raw=is_raw
                )
            )
        close_idx, colon_idx = _scan_fstring_expr_end(body, i + 1)
        if close_idx < 0:
            raise BuildError(
                f"{path}:{line_no}: invalid Python syntax: unmatched '{{' "
                "in f-string."
            )
        raw_expr = body[
            i + 1 : colon_idx if colon_idx is not None else close_idx
        ]
        rendered_expr = _render_legacy_fstring_expr(
            raw_expr, quote, path, line_no, substitute
        )
        if colon_idx is not None:
            spec = _render_legacy_fstring_body(
                body[colon_idx + 1 : close_idx],
                quote,
                path,
                line_no,
                substitute,
                is_raw=is_raw,
            )
            parts.append(f"{{{rendered_expr}:{spec}}}")
        else:
            parts.append(f"{{{rendered_expr}}}")
        i = lit_start = close_idx + 1
    if lit_start < len(body):
        parts.append(
            _substitute_fstring_segment(
                body[lit_start:], quote, substitute, is_raw=is_raw
            )
        )
    return "".join(parts)


def _render_string_token(
    tok: tokenize.TokenInfo,
    path: Path,
    substitute: Callable[[str], str],
    *,
    legacy_expr_quote: str | None = None,
) -> str:
    prefix, quote = _split_py_string_prefix(tok.string)
    if not quote:
        raise BuildError(f"{path}:{tok.start[0]}: unsupported string literal")
    if "f" not in prefix.lower():
        val = ast.literal_eval(tok.string)
        if isinstance(val, bytes):
            return _render_bytes_literal(val, substitute)
        rendered_val = substitute(val)
        if legacy_expr_quote is not None:
            return _format_legacy_expr_string(
                rendered_val, legacy_expr_quote, path, tok.start[0]
            )
        return repr(rendered_val)
    body = tok.string[len(prefix) + len(quote) : -len(quote)]
    new_body = _render_legacy_fstring_body(
        body,
        quote,
        path,
        tok.start[0],
        substitute,
        is_raw="r" in prefix.lower(),
    )
    return f"{prefix}{quote}{new_body}{quote}"


def _render_non_string_token(
    tok: tokenize.TokenInfo,
    path: Path,
    fstring_stack: list[tuple[str, str]],
    substitute: Callable[[str], str],
) -> str:
    if _FSTRING_MIDDLE is not None and tok.type == _FSTRING_MIDDLE:
        if not fstring_stack:
            raise BuildError(
                f"{path}:{tok.start[0]}: unexpected f-string segment"
            )
        prefix, quote = fstring_stack[-1]
        return _substitute_fstring_segment(
            tok.string, quote, substitute, is_raw="r" in prefix.lower()
        )
    if tok.type == tokenize.COMMENT:
        return substitute(tok.string).replace("\r", " ").replace("\n", " ")
    return substitute(tok.string)


def _advance_fstring_stack(
    tok: tokenize.TokenInfo, fstring_stack: list[tuple[str, str]]
) -> bool:
    if _FSTRING_START is not None and tok.type == _FSTRING_START:
        prefix, quote = _split_py_string_prefix(tok.string)
        if quote:
            fstring_stack.append((prefix, quote))
    elif _FSTRING_END is not None and tok.type == _FSTRING_END:
        if fstring_stack:
            fstring_stack.pop()
    else:
        return False
    return True


def _collect_python_edits(
    text: str,
    path: Path,
    substitute: Callable[[str], str],
    *,
    legacy_expr_quote: str | None = None,
) -> list[tuple[int, int, str]]:
    offsets = list(itertools.accumulate(map(len, io.StringIO(text)), initial=0))
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError) as exc:
        raise BuildError(f"{path}: invalid Python syntax: {exc}") from exc

    edits: list[tuple[int, int, str]] = []
    fstring_stack: list[tuple[str, str]] = []
    for tok in tokens:
        if _advance_fstring_stack(tok, fstring_stack) or "@@" not in tok.string:
            continue
        start_off = offsets[tok.start[0] - 1] + tok.start[1]
        end_off = offsets[tok.end[0] - 1] + tok.end[1]
        replacement = (
            _render_string_token(
                tok, path, substitute, legacy_expr_quote=legacy_expr_quote
            )
            if tok.type == tokenize.STRING
            else _render_non_string_token(tok, path, fstring_stack, substitute)
        )
        edits.append((start_off, end_off, replacement))
    return edits


def _render_python_source(
    source: str, path: Path, renderer: _BuildRenderer
) -> str:
    text = renderer.process_conditional_blocks(source)
    if "@@" not in text:
        _parse_python_or_raise(text, path, "after build")
        return text
    edits = _collect_python_edits(text, path, renderer.substitute_tokens)
    result = text
    for start_off, end_off, replacement in reversed(edits):
        result = result[:start_off] + replacement + result[end_off:]
    _parse_python_or_raise(result, path, "after substitution")
    return result


def _apply_modality_tag(
    match: re.Match[str], line: str, path: Path, line_no: int, stack: list[str]
) -> None:
    tag = match.group(0)
    if tag != line.strip():
        raise BuildError(
            f"{path}:{line_no}: Modality tag {tag} must be on its own line "
            "(found inline)."
        )
    if match.group(1) == "start":
        stack.append(match.group(3))
        return
    if not stack or stack[-1] != match.group(3):
        raise BuildError(
            f"{path}:{line_no}: Unbalanced or mismatched modality tag {tag}."
        )
    stack.pop()


def validate_modalities(content: str, path: Path) -> None:
    """Validate that ``{@startModality_*}`` / ``{@endModality_*}`` balance."""
    stack: list[str] = []
    for line_no, line in enumerate(content.split("\n"), start=1):
        for match in _TAG_RE.finditer(line):
            if match.group(2) == "Modality":
                _apply_modality_tag(match, line, path, line_no, stack)
    if stack:
        raise BuildError(f"{path}: Unbalanced modality tags remain: {stack}")


def _format_locale_blocks(
    cat: ContentBlockCatalog | None,
    pid: str,
    countries: list[str],
    langs: list[str],
) -> list[str]:
    if cat is None:
        return []
    lines: list[str] = []
    for country in sorted(countries):
        for lang in sorted(langs):
            if blocks := cat.blocks_for(pid, country, lang):
                lines.extend(
                    f"[{country}-{lang}] {bk}: {bv}"
                    for bk, bv in sorted(blocks.items())
                )
    return lines


def _build_identity_block(manifests: Manifests, profile_id: str) -> str:
    p, pol = manifests.profile(profile_id), manifests.policy(profile_id)
    lines = [
        f"# Profile: {p.display_name}",
        *(
            f"{lbl}: {val}"
            for lbl, val in (
                ("Title", p.assistant_title),
                ("Legal Entity", p.legal_entity),
                ("Tone", p.tone_guidelines),
            )
            if val
        ),
    ]
    for title, mapping in (("Lexicon", p.lexicon), ("URLs", p.urls)):
        if mapping:
            lines.append(f"{title}:")
            lines.extend(f"  - {k}: {v}" for k, v in sorted(mapping.items()))
    lines.extend(
        _format_locale_blocks(
            manifests.content_blocks,
            profile_id,
            pol.supported_countries,
            p.languages,
        )
    )
    return "\n".join(lines)


def _read_json_strict(path: Path) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: invalid JSON: {exc}") from exc


def _verify_yaml_dynamic_blocks(
    text: str, base_data: Any, stripped: str, renderer: _BuildRenderer
) -> None:
    dyn_tags = sorted(
        {
            (m.group(2), m.group(3))
            for m in _TAG_RE.finditer(text)
            if m.group(2) in _DYNAMIC_COND_KINDS
        }
    )
    if not dyn_tags:
        return
    base_ids = _extract_identity_pair(base_data, renderer)
    for kind, arg in dyn_tags:
        single = renderer.with_predicates(
            lambda a, k=kind, t=arg: k == "AgentEnabled" and a == t,
            lambda a, k=kind, t=arg: k == "ToolEnabled" and a == t,
        )
        branch = single.process_conditional_blocks(text)
        if branch != stripped:
            _verify_branch_identity(base_ids, kind, branch, renderer)
    all_on = renderer.with_predicates(
        lambda _: True, lambda _: True
    ).process_conditional_blocks(text)
    if all_on != stripped:
        _verify_branch_identity(
            base_ids, dyn_tags[0][0], all_on, renderer, ignore_yaml_error=True
        )


def _read_yaml_with_renderer(path: Path, renderer: _BuildRenderer) -> Any:
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: invalid YAML: {exc}") from exc
    has_cond = "{@start" in text or "{@end" in text
    if not renderer.allow_resource_conditionals and has_cond:
        try:
            stripped = renderer.with_predicates(
                lambda _: False, lambda _: False
            ).process_conditional_blocks(text)
            base_data = yaml.load(stripped, Loader=UniqueKeyYaml12SafeLoader)
            _verify_yaml_dynamic_blocks(text, base_data, stripped, renderer)
            return base_data
        except (yaml.YAMLError, BuildError) as exc:
            raise BuildError(f"{path}: {exc}") from exc
    return _parse_yaml_with_conditionals(
        path, text, renderer, has_tokens=has_cond
    )


def _check_inline_dynamic_key(
    raw_key: str, cfg_path: Path, r: _BuildRenderer
) -> None:
    dyn = next(
        m.group(2)
        for m in _TAG_RE.finditer(raw_key)
        if m.group(2) in _DYNAMIC_COND_KINDS
    )
    vals = [
        _wrap(
            cfg_path,
            r.with_predicates(
                lambda _, v=f: v, lambda _, v=f: v
            ).process_conditional_blocks,
            raw_key,
        )
        for f in (False, True)
    ]
    if any(_try_resolve_key_tokens(v, r) in _IDENTITY_KEYS for v in vals):
        raise BuildError(f"{cfg_path}: {_IDENTITY_COND_ERR.format(dyn)}")


def _resolve_identity_key(
    raw_key: Any, cfg_path: Path, renderer: _BuildRenderer
) -> str | None:
    if raw_key in _IDENTITY_KEYS:
        return str(raw_key)
    if not isinstance(raw_key, str) or (
        "@@" not in raw_key and "{@" not in raw_key
    ):
        return None
    if not renderer.allow_resource_conditionals and any(
        m.group(2) in _DYNAMIC_COND_KINDS for m in _TAG_RE.finditer(raw_key)
    ):
        _check_inline_dynamic_key(raw_key, cfg_path, renderer)
        return None
    rendered_key = _wrap(cfg_path, renderer.render_string, raw_key)
    return rendered_key if rendered_key in _IDENTITY_KEYS else None


def _record_identity_ids(identity_key: str, val: Any, ids: set[str]) -> None:
    if not isinstance(val, str) or not val:
        return
    ids.add(val)
    if (
        identity_key == "name"
        and "/" in val
        and (tail := val.rsplit("/", 1)[-1])
    ):
        ids.add(tail)


def _extract_rendered_config_identities(
    data: Mapping[str, Any],
    cfg_path: Path,
    renderer: _BuildRenderer,
    collection: str,
) -> tuple[set[str], _IdPair]:
    ids: set[str] = set()
    pair: dict[str, Any] = {
        "name": _MISSING_IDENTITY,
        "displayName": _MISSING_IDENTITY,
    }
    for raw_key, raw_val in data.items():
        identity_key = _resolve_identity_key(raw_key, cfg_path, renderer)
        if identity_key is None:
            continue
        rendered_val = _wrap(cfg_path, renderer.render_data, raw_val)
        pair[
            "displayName" if identity_key == "display_name" else identity_key
        ] = rendered_val
        _record_identity_ids(identity_key, rendered_val, ids)
    containers = _tool_container_names(
        data, lambda v: _wrap(cfg_path, renderer.render_data, v)
    )
    if collection == "tools":
        has_display = isinstance(pair["displayName"], str) and bool(
            pair["displayName"]
        )
        ids.update(_container_identity_ids(containers, has_display=has_display))
    return ids, (pair["name"], pair["displayName"], containers)


def _reject_symlinks(root: Path, label: str) -> None:
    if root.is_symlink():
        raise BuildError(f"Symlinks are not permitted in {label}: {root}")
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in (*sorted(dirnames), *sorted(filenames)):
            entry = base / name
            if entry.is_symlink():
                raise BuildError(
                    f"Symlinks are not permitted in {label}: {entry}"
                )


def _validate_output_target(
    raw_out: Path, label: str, *, require_marker: bool = False
) -> Path:
    if raw_out.is_symlink():
        raise BuildError(f"Symlinks are not permitted for {label}: {raw_out}")
    res = raw_out.resolve()
    if res.exists() and not res.is_dir():
        raise BuildError(
            f"Output {label} '{res}' already exists and is not a directory."
        )
    marker = res / _BUILD_MARKER_FILE
    missing_marker = marker.is_symlink() or not marker.is_file()
    if (
        require_marker
        and res.exists()
        and any(res.iterdir())
        and missing_marker
    ):
        raise BuildError(
            f"Output directory '{res}' is non-empty and was not created "
            f"by 'cxas build' (missing '{_BUILD_MARKER_FILE}'). "
            "Refusing to overwrite unrelated files."
        )
    return res


def _resolve_input_dirs(
    core_dir: str | Path, manifests_dir: str | Path
) -> tuple[Path, Path]:
    raw_core, raw_manifests = Path(core_dir), Path(manifests_dir)
    _reject_symlinks(raw_core, "core directory")
    _reject_symlinks(raw_manifests, "manifests directory")
    core, manifests = raw_core.resolve(), raw_manifests.resolve()
    if not core.is_dir():
        raise BuildError(
            f"Core directory '{core}' does not exist or is not a directory."
        )
    return core, manifests


def _validate_build_paths(
    core_dir: Path, manifests_path: Path, out_dir: Path
) -> None:
    for label, src in (("core", core_dir), ("manifests", manifests_path)):
        if out_dir == src or out_dir in src.parents or src in out_dir.parents:
            raise BuildError(
                f"Output directory '{out_dir}' must not overlap with {label} "
                f"directory '{src}'."
            )
    _validate_output_target(out_dir, "directory", require_marker=True)


def _paths_overlap(path_a: Path, path_b: Path) -> bool:
    return (
        path_a == path_b or path_a in path_b.parents or path_b in path_a.parents
    )


def _find_safe_subdir(
    candidates: list[tuple[Path, tuple[str, ...]]], *, label: str
) -> Path | None:
    """Resolve the first existing directory candidate, rejecting symlinks."""
    for base, parts in candidates:
        curr = base
        found = True
        for part in parts:
            curr = curr / part
            if curr.is_symlink():
                raise BuildError(
                    f"Symlinks are not permitted in {label}: {curr}"
                )
            if not curr.exists():
                found = False
                break
        if found:
            if not curr.is_dir():
                raise BuildError(
                    f"Expected directory for {label}, got file: {curr}"
                )
            resolved_base = base.resolve()
            resolved_curr = curr.resolve()
            if (
                resolved_curr != resolved_base
                and resolved_base not in resolved_curr.parents
            ):
                raise BuildError(
                    f"Path escapes root ({resolved_base}) for {label}: {curr}"
                )
            return resolved_curr
    return None


def _ensure_tree_writable(root: Path) -> None:
    """Ensure staged output files and dirs are owner-writable."""
    for dirpath, _dirnames, filenames in os.walk(root):
        dp = Path(dirpath)
        with contextlib.suppress(OSError):
            os.chmod(
                dp,
                dp.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR,
            )
        for fname in filenames:
            fp = dp / fname
            if not fp.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(
                        fp, fp.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR
                    )


def _overlay_non_destructive(src_dir: Path, dst_dir: Path) -> None:
    """Copy ``src_dir`` into ``dst_dir`` without overwriting existing files."""
    ignore = shutil.ignore_patterns(*_STAGE_IGNORE_PATTERNS)
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        ignored = ignore(root, dirs + files)
        dirs[:] = sorted(d for d in dirs if d not in ignored)
        rel_root = Path(root).relative_to(src_dir)
        target_root = dst_dir / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for fname in sorted(f for f in files if f not in ignored):
            dst_file = target_root / fname
            if dst_file.exists():
                continue
            shutil.copy2(Path(root) / fname, dst_file)


def _stage_brand_native(
    *,
    core_dir: Path,
    manifests_path: Path,
    profile_id: str,
    out_dir: Path,
    staging_dir: Path,
    has_env_overrides: bool,
) -> None:
    """Stage profile-owned domains as base and overlay shared traits."""
    domains_dir = _find_safe_subdir(
        [
            (core_dir, ("profiles", profile_id, "domains")),
            (manifests_path, ("profiles", profile_id, "domains")),
            (manifests_path.parent, ("profiles", profile_id, "domains")),
        ],
        label=f"profiles/{profile_id}/domains",
    )
    traits_dir = _find_safe_subdir(
        [
            (core_dir, ("traits",)),
            (manifests_path.parent, ("traits",)),
            (manifests_path, ("traits",)),
        ],
        label="traits",
    )
    if domains_dir is None and traits_dir is None:
        raise BuildError(
            f"composition_mode='brand_native' for profile '{profile_id}' "
            f"requires 'profiles/{profile_id}/domains/' or 'traits/' (checked "
            f"under '{core_dir}' and '{manifests_path}')."
        )

    for src_label, src_dir in (
        (f"profiles/{profile_id}/domains", domains_dir),
        ("traits", traits_dir),
    ):
        if src_dir is not None:
            if _paths_overlap(out_dir, src_dir):
                raise BuildError(
                    f"Output directory '{out_dir}' must not overlap with "
                    f"{src_label} directory '{src_dir}'."
                )
            _reject_symlinks(src_dir, src_label)

    # Profile-owned domain files form the base layer (profile always wins).
    if domains_dir is not None:
        _overlay_non_destructive(domains_dir, staging_dir)

    # Shared traits overlay non-destructively (flat CES tree or named packs).
    if traits_dir is not None:
        direct_names = {p.name for p in traits_dir.iterdir()}
        if direct_names & _CES_TOP_LEVEL_ENTRIES:
            _overlay_non_destructive(traits_dir, staging_dir)
        else:
            for pack_dir in sorted(
                p for p in traits_dir.iterdir() if p.is_dir()
            ):
                _overlay_non_destructive(pack_dir, staging_dir)

    if has_env_overrides and not (staging_dir / "environment.json").exists():
        (staging_dir / "environment.json").write_text("{}\n", "utf-8")


def _stage_core_dir(
    core_dir: Path,
    staging_dir: Path,
    manifests_root: Path,
    *,
    has_env_overrides: bool,
) -> None:
    shutil.copytree(
        core_dir,
        staging_dir,
        dirs_exist_ok=True,
        ignore=_stage_ignore(core_dir, manifests_root),
    )
    # Seed environment.json so env_manifest.overrides flows through the normal
    # merge, pruning, and token-substitution pass.
    if has_env_overrides and not (staging_dir / "environment.json").exists():
        (staging_dir / "environment.json").write_text("{}\n", "utf-8")


def _swap_staging_dir(staging_dir: Path, out_dir: Path) -> Path | None:
    backup_dir: Path | None = None
    if out_dir.exists():
        backup_dir = Path(
            tempfile.mkdtemp(prefix=f".{out_dir.name}.bak-", dir=out_dir.parent)
        )
        backup_dir.rmdir()
        out_dir.rename(backup_dir)
    try:
        staging_dir.rename(out_dir)
    except BaseException:
        if backup_dir and backup_dir.exists() and not out_dir.exists():
            backup_dir.rename(out_dir)
        raise
    return backup_dir


def _rollback_swapped_targets(
    swapped: list[tuple[Path, Path | None]],
) -> None:
    for out_dir, backup_dir in reversed(swapped):
        if out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists():
            with contextlib.suppress(OSError):
                backup_dir.rename(out_dir)


def _matches_resource_ref(
    ref: Any, names: frozenset[str], collection: str
) -> bool:
    if not isinstance(ref, str):
        return False
    if ref in names:
        return True
    prefix = f"{collection}/"
    if ref.startswith(prefix) and ref[len(prefix) :] in names:
        return True
    return f"/{collection}/" in ref and ref.rsplit("/", 1)[-1] in names


def _item_matches_disabled(
    item: Any, disabled: frozenset[str], collection: str
) -> bool:
    if isinstance(item, dict):
        return any(
            _matches_resource_ref(item.get(k), disabled, collection)
            for k in (*_DISPLAY_NAME_KEYS, "name")
        )
    return _matches_resource_ref(item, disabled, collection)


def _container_identity_ids(
    containers: tuple[tuple[str, Any], ...], *, has_display: bool
) -> set[str]:
    ids: set[str] = set()
    for key, name in containers:
        if not has_display or key not in _SYSTEM_TOOL_CONTAINERS:
            _record_identity_ids("displayName", name, ids)
    return ids


def _collect_raw_identity_ids(
    data: Mapping[str, Any], collection: str
) -> set[str]:
    ids: set[str] = set()
    for key in _DISPLAY_NAME_KEYS:
        _record_identity_ids("displayName", data.get(key), ids)
    _record_identity_ids("name", data.get("name"), ids)
    if collection == "tools":
        has_display = any(
            isinstance(data.get(k), str) and data.get(k)
            for k in _DISPLAY_NAME_KEYS
        )
        ids.update(
            _container_identity_ids(
                _tool_container_names(data), has_display=has_display
            )
        )
    return ids


def _is_resource_config_file(rel_path: Path, collection: str) -> bool:
    if (
        rel_path.suffix not in CONFIG_EXTENSIONS
        or not rel_path.parts
        or rel_path.parts[0] != collection
    ):
        return False
    if len(rel_path.parts) == 2:  # noqa: PLR2004
        return bool(rel_path.stem)
    return len(rel_path.parts) == 3 and rel_path.stem == rel_path.parts[1]  # noqa: PLR2004


def _assert_rendered_resource_not_disabled(
    data: Any, rel_path: Path, ctx: _StagingContext
) -> None:
    if not isinstance(data, Mapping):
        return
    if _is_resource_config_file(rel_path, "agents"):
        col, disabled = "agents", ctx.renderer.disabled_agents
    elif _is_resource_config_file(rel_path, "tools"):
        col, disabled = "tools", ctx.renderer.disabled_tools
    else:
        return
    expected = ctx.expected_resource_ids.get(rel_path)
    if expected is not None and _extract_identity_pair(data) != expected:
        raise BuildError(
            f"{rel_path}: Conditional tag kind 'AgentEnabled/ToolEnabled' is "
            "not allowed inside resource identity fields (displayName/name); "
            "use Channel or Profile conditionals instead."
        )
    if not disabled:
        return
    raw_ids = _collect_raw_identity_ids(data, col)
    bad = next(
        (i for i in sorted(raw_ids) if _matches_resource_ref(i, disabled, col)),
        None,
    )
    if bad is not None:
        raise BuildError(
            f"{rel_path}: rendered resource identity '{bad}' matches a "
            f"disabled {col[:-1]} for channel '{ctx.channel}'."
        )


def _read_raw_config_identifiers(cfg_path: Path, collection: str) -> set[str]:
    try:
        text = cfg_path.read_text("utf-8")
        data = (
            json.loads(text)
            if cfg_path.suffix == ".json"
            else yaml.load(text, Loader=UniqueKeyYaml12SafeLoader)
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError):
        return set()
    if not isinstance(data, dict):
        return set()
    return _collect_raw_identity_ids(data, collection)


def _matches_any_disabled(
    entry_ids: frozenset[str], disabled_set: frozenset[str], collection: str
) -> bool:
    return any(
        _matches_resource_ref(i, disabled_set, collection) for i in entry_ids
    ) or any(
        _matches_resource_ref(r, entry_ids, collection) for r in disabled_set
    )


def _read_entry_identities(
    cfg_path: Path,
    renderer: _BuildRenderer,
    collection: str,
    *,
    allow_token_error: bool,
) -> tuple[set[str], _IdPair | None]:
    try:
        data = (
            _read_json_strict(cfg_path)
            if cfg_path.suffix == ".json"
            else _read_yaml_with_renderer(cfg_path, renderer)
        )
        if not isinstance(data, Mapping):
            return set(), _MISSING_ID_PAIR
        return _extract_rendered_config_identities(
            data, cfg_path, renderer, collection
        )
    except BuildError as exc:
        if not allow_token_error or any(
            m in str(exc) for m in _ILLEGAL_COND_MARKERS
        ):
            raise
        return set(), None


@dataclass(frozen=True)
class _InspectedResource:
    entry: Path
    cfg_path: Path | None
    matched: bool
    all_ids: set[str]
    surviving_ids: set[str]
    expected_pair: _IdPair | None


def _inspect_resource_entry(
    entry: Path,
    disabled_set: frozenset[str],
    col: str,
    renderer: _BuildRenderer,
) -> _InspectedResource:
    if entry.is_file():
        entry_id, cfg = entry.stem, entry
    else:
        entry_id = entry.name
        cfg = next(
            (
                c
                for s in CONFIG_EXTENSIONS
                if (c := entry / f"{entry.name}{s}").is_file()
            ),
            None,
        )
    raw_ids: set[str] = {entry_id}
    if cfg is None:
        m = _matches_any_disabled(frozenset(raw_ids), disabled_set, col)
        return _InspectedResource(entry, None, m, raw_ids, set(), None)
    raw_ids.update(_read_raw_config_identifiers(cfg, col))
    m_raw = _matches_any_disabled(frozenset(raw_ids), disabled_set, col)
    r_ids, pair = _read_entry_identities(
        cfg, renderer, col, allow_token_error=m_raw
    )
    all_ids = raw_ids | r_ids
    m = m_raw or _matches_any_disabled(frozenset(all_ids), disabled_set, col)
    return _InspectedResource(entry, cfg, m, all_ids, {entry_id} | r_ids, pair)


def _register_unique_identifiers(
    owner_by_id: dict[str, str], entry_name: str, entry_ids: set[str], col: str
) -> None:
    for ident in sorted(entry_ids):
        if "@@" in ident or "{@" in ident:
            continue
        prev = owner_by_id.get(ident)
        if prev is not None and prev != entry_name:
            raise BuildError(
                f"Ambiguous {col} identifier '{ident}' is shared by "
                f"'{prev}' and '{entry_name}'; resource folder names, names, "
                f"and displayNames must be unique within '{col}/'."
            )
        owner_by_id[ident] = entry_name


def _apply_resource_outcome(
    info: _InspectedResource,
    staging_dir: Path,
    pruned: set[str],
    surviving: set[str],
    expected_ids: dict[Path, _IdPair],
) -> None:
    if info.matched:
        pruned.update(info.all_ids)
        if info.entry.is_dir():
            shutil.rmtree(info.entry)
        else:
            info.entry.unlink()
    elif info.cfg_path is not None:
        surviving.update(info.surviving_ids)
        if info.expected_pair is not None:
            rel = info.cfg_path.relative_to(staging_dir)
            expected_ids[rel] = info.expected_pair


def _prune_resource_dir(
    staging_dir: Path,
    disabled: set[str],
    col: str,
    renderer: _BuildRenderer,
    expected_ids: dict[Path, _IdPair],
) -> tuple[frozenset[str], frozenset[str]]:
    res_dir = staging_dir / col
    pruned, surviving = set(disabled), set()
    if not res_dir.exists():
        return frozenset(pruned), frozenset(surviving)
    dis_set, owners, inspected = frozenset(disabled), {}, []
    candidates = sorted(
        p
        for p in res_dir.iterdir()
        if not p.name.startswith(".")
        and (
            p.is_dir()
            or (p.is_file() and p.suffix in CONFIG_EXTENSIONS and p.stem)
        )
    )
    for entry in candidates:
        info = _inspect_resource_entry(entry, dis_set, col, renderer)
        _register_unique_identifiers(owners, entry.name, info.all_ids, col)
        inspected.append(info)
    for info in inspected:
        _apply_resource_outcome(
            info, staging_dir, pruned, surviving, expected_ids
        )
    return frozenset(pruned), frozenset(surviving)


def _validate_entry_agent(
    entry: str | None, ch: str, dis: frozenset[str], surv: frozenset[str]
) -> None:
    if not entry:
        return
    if _matches_resource_ref(entry, dis, "agents"):
        reason = "cannot also be in disabled_agents."
    elif not _matches_resource_ref(entry, surv, "agents"):
        reason = "does not match any surviving agent under 'agents/'."
    else:
        return
    raise BuildError(f"Channel '{ch}' entry_agent '{entry}' {reason}")


def _prune_mapping_key(
    data: ConfigMap,
    key: str,
    disabled: frozenset[str],
    collection: str,
    *,
    allow_dict: bool = False,
) -> bool:
    value = data.get(key)
    if isinstance(value, list):
        filtered: Any = [
            i
            for i in value
            if not _item_matches_disabled(i, disabled, collection)
        ]
    elif allow_dict and isinstance(value, dict):
        filtered = {
            k: v
            for k, v in value.items()
            if not _matches_resource_ref(k, disabled, collection)
        }
    else:
        return False
    if len(filtered) == len(value):
        return False
    data[key] = filtered
    return True


def _prune_transfer_rules(
    data: ConfigMap, key: str, child_key: str, disabled: frozenset[str]
) -> bool:
    rules = data.get(key)
    if not isinstance(rules, list):
        return False
    kept = [
        r
        for r in rules
        if not (
            isinstance(r, dict)
            and _matches_resource_ref(r.get(child_key), disabled, "agents")
        )
    ]
    if len(kept) == len(rules):
        return False
    data[key] = kept
    return True


def _prune_agent_config_refs(data: Any, ctx: _StagingContext) -> bool:
    if not isinstance(data, dict):
        return False
    dis_a = ctx.renderer.disabled_agents
    changed = [
        _prune_mapping_key(data, k, dis_a, "agents")
        for k in _CHILD_AGENT_LIST_KEYS
    ]
    changed.extend(
        _prune_transfer_rules(data, k, child_k, dis_a)
        for k, child_k in _TRANSFER_RULE_KEYS
    )
    changed.append(
        _prune_mapping_key(
            data, "tools", ctx.renderer.disabled_tools, "tools", allow_dict=True
        )
    )
    return any(changed)


def _ensure_dict_section(data: ConfigMap, key: str) -> ConfigMap:
    section = data.get(key)
    if section is None:
        section = {}
        data[key] = section
        return section
    if not isinstance(section, dict):
        raise BuildError(
            f"Expected '{key}' to be an object/mapping, got "
            f"{type(section).__name__}."
        )
    return section


def _validate_existing_root_agent(
    current_root: Any, owner_label: str, ctx: _StagingContext
) -> None:
    if not isinstance(current_root, str) or not current_root.strip():
        raise BuildError(
            f"{owner_label}: rootAgent cannot be empty or null for channel "
            f"'{ctx.channel}' when no replacement entry_agent is configured."
        )
    if _matches_resource_ref(
        current_root, ctx.renderer.disabled_agents, "agents"
    ):
        raise BuildError(
            f"{owner_label}: rootAgent '{current_root}' is disabled for "
            f"channel '{ctx.channel}' and no replacement entry_agent is "
            "configured."
        )
    if not _matches_resource_ref(current_root, ctx.surviving_agents, "agents"):
        raise BuildError(
            f"{owner_label}: rootAgent '{current_root}' does not match any "
            f"surviving agent for channel '{ctx.channel}'."
        )


def _validate_final_root_agent(
    data: Mapping[str, Any],
    core_app_path: Path,
    ctx: _StagingContext,
    root_agent_source: tuple[str, bool] | None,
) -> None:
    if ctx.channel_caps.entry_agent:
        return
    if root_agent_source is not None:
        layer_source, was_nulled = root_agent_source
        owner_label = f"{layer_source} (merged into {core_app_path.name})"
    else:
        owner_label, was_nulled = str(core_app_path), False
    if was_nulled:
        raise BuildError(
            f"{owner_label}: rootAgent cannot be null for channel "
            f"'{ctx.channel}' when no replacement entry_agent is configured."
        )
    if _KEY_ROOT_AGENT in data:
        _validate_existing_root_agent(data[_KEY_ROOT_AGENT], owner_label, ctx)
    elif ctx.surviving_agents:
        raise BuildError(
            f"{owner_label}: App config is missing 'rootAgent' for "
            f"channel '{ctx.channel}'."
        )


def _apply_profile_sections(data: ConfigMap, profile: ProfileIdentity) -> bool:
    updated = False
    if profile.tts_voices:
        audio_cfg = _ensure_dict_section(data, _KEY_AUDIO_PROCESSING_CONFIG)
        audio_cfg[_KEY_SYNTHESIZE_SPEECH_CONFIGS] = {
            lang: {"voice": tts.voice, "speakingRate": tts.speaking_rate}
            for lang, tts in profile.tts_voices.items()
        }
        updated = True
    if profile.languages:
        lang_cfg = _ensure_dict_section(data, _KEY_LANGUAGE_SETTINGS)
        lang_cfg.update(
            {
                "defaultLanguageCode": profile.languages[0],
                "supportedLanguageCodes": profile.languages,
                "enableMultilingualSupport": len(profile.languages) > 1,
            }
        )
        updated = True
    return updated


def _apply_app_layers(
    data: ConfigMap, ctx: _StagingContext
) -> tuple[ConfigMap, tuple[str, bool] | None]:
    merged, root_agent_source = data, None
    for source_label, layer in ctx.app_layers:
        rendered_layer = _wrap(
            Path(source_label),
            ctx.renderer.render_data,
            layer,
            evaluate_conditionals=True,
        )
        try:
            validate_app_overlay_mapping(rendered_layer)
        except ValueError as exc:
            raise BuildError(f"{source_label}: {exc}") from exc
        if _KEY_ROOT_AGENT in rendered_layer:
            root_agent_source = (
                source_label,
                rendered_layer[_KEY_ROOT_AGENT] is None,
            )
        merged = merge_app_config(merged, rendered_layer)
    return merged, root_agent_source


def _finalize_app_config(
    data: ConfigMap, rel_name: str, ctx: _StagingContext
) -> tuple[ConfigMap, bool]:
    if rel_name:
        ctx.core_app_snapshots[rel_name] = copy.deepcopy(data)
    layered = bool(ctx.app_layers)
    if ctx.app_layers:
        data, root_agent_source = _apply_app_layers(data, ctx)
        if rel_name and root_agent_source is not None:
            ctx.root_agent_sources[rel_name] = root_agent_source
    entry = ctx.channel_caps.entry_agent
    root_changed = bool(entry) and data.get(_KEY_ROOT_AGENT) != entry
    if entry:
        data[_KEY_ROOT_AGENT] = entry
    prof_changed = _apply_profile_sections(data, ctx.profile)
    return data, layered or prof_changed or root_changed


def _wrap(path: Path, fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    try:
        return fn(*args, **kwargs)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc


def _env_key_disabled(
    key: Any, col: str, path: Path, renderer: _BuildRenderer
) -> bool:
    disabled = (
        renderer.disabled_agents if col == "agents" else renderer.disabled_tools
    )
    if _matches_resource_ref(key, disabled, col):
        return True
    if not isinstance(key, str):
        return False
    return _matches_resource_ref(
        _wrap(path, renderer.render_string, key), disabled, col
    )


def _any_env_key_disabled(
    vals: list[Any], col: str, path: Path, renderer: _BuildRenderer
) -> bool:
    first_err: BuildError | None = None
    for val in vals:
        try:
            if _env_key_disabled(val, col, path, renderer):
                return True
        except BuildError as exc:
            first_err = first_err or exc
    if first_err is not None:
        raise first_err
    return False


def _env_item_disabled(
    item: Any, col: str, path: Path, renderer: _BuildRenderer
) -> bool:
    if not isinstance(item, dict):
        return _env_key_disabled(item, col, path, renderer)
    disabled = (
        renderer.disabled_agents if col == "agents" else renderer.disabled_tools
    )
    id_vals = [
        val
        for k, val in item.items()
        if _resolve_identity_key(k, path, renderer) is not None
    ]
    if any(_matches_resource_ref(v, disabled, col) for v in id_vals):
        return True
    return _any_env_key_disabled(id_vals, col, path, renderer)


def _prune_env_section(
    raw_v: Any, col: str, path: Path, renderer: _BuildRenderer
) -> Any:
    if isinstance(raw_v, dict):
        return {
            k: v
            for k, v in raw_v.items()
            if not _env_key_disabled(k, col, path, renderer)
        }
    if isinstance(raw_v, list):
        return [
            item
            for item in raw_v
            if not _env_item_disabled(item, col, path, renderer)
        ]
    return raw_v


def _prepare_env_json(data: Any, path: Path, ctx: _StagingContext) -> Any:
    if not isinstance(data, dict):
        raise BuildError(
            f"{path}: expected a JSON object at the top level, "
            f"got {type(data).__name__}."
        )
    prepared = (
        merge_app_config(data, ctx.env_manifest.overrides, delete_none=False)
        if ctx.env_manifest.overrides
        else data
    )
    active = {
        c
        for c, d in (
            ("agents", ctx.renderer.disabled_agents),
            ("tools", ctx.renderer.disabled_tools),
        )
        if d
    }
    for raw_k, raw_v in list(prepared.items()):
        rk = (
            _wrap(path, ctx.renderer.render_string, raw_k)
            if isinstance(raw_k, str)
            else raw_k
        )
        if isinstance(rk, str) and rk in active:
            prepared[raw_k] = _prune_env_section(raw_v, rk, path, ctx.renderer)
    return prepared


def _render_json_file(path: Path, ctx: _StagingContext) -> None:
    rel_path = path.relative_to(ctx.staging_dir)
    is_env = rel_path == Path("environment.json")
    data = _read_json_strict(path)
    if is_env:
        data = _prepare_env_json(data, path, ctx)
    rendered = _wrap(path, ctx.renderer.render_data, data)
    if not is_env and _is_resource_config_file(rel_path, "agents"):
        _prune_agent_config_refs(rendered, ctx)
    _assert_rendered_resource_not_disabled(rendered, rel_path, ctx)
    if rel_path == Path("app.json") and isinstance(rendered, dict):
        rendered, _ = _finalize_app_config(rendered, rel_path.name, ctx)
    try:
        payload = json.dumps(rendered, indent=2, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise BuildError(f"{rel_path}: cannot serialize JSON: {exc}") from exc
    path.write_text(payload + "\n", "utf-8")


def _read_utf8_text(path: Path) -> str:
    try:
        return path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: cannot read UTF-8 text: {exc}") from exc


def _render_text_file(path: Path, ctx: _StagingContext) -> None:
    rel_path = path.relative_to(ctx.staging_dir)
    text = _read_utf8_text(path)
    text = _wrap(path, ctx.renderer.process_conditional_blocks, text)
    is_global = rel_path == _GLOBAL_INSTRUCTION_FILE
    # Split around the identity placeholder so the verbatim identity block
    # is inserted after rendering and never parsed as template syntax.
    parts = [
        _wrap(path, ctx.renderer.substitute_tokens, part)
        for part in (text.split(_IDENTITY_BLOCK_TOKEN) if is_global else [text])
    ]
    template = _IDENTITY_BLOCK_TOKEN.join(parts)
    validate_modalities(template, rel_path)
    if is_global:
        id_block = _build_identity_block(ctx.manifests, ctx.renderer.profile_id)
        template = (
            id_block.join(parts)
            if len(parts) > 1
            else f"{id_block}\n\n{template}"
        )
    path.write_text(template, "utf-8")


def _parse_yaml_with_conditionals(
    path: Path, text: str, renderer: _BuildRenderer, *, has_tokens: bool
) -> Any:
    try:
        if has_tokens and ("{@start" in text or "{@end" in text):
            text = renderer.process_conditional_blocks(text)
        return yaml.load(text, Loader=UniqueKeyYaml12SafeLoader)
    except (yaml.YAMLError, BuildError) as exc:
        raise BuildError(f"{path}: {exc}") from exc


def _apply_yaml_mutations(
    data: Any,
    rel_name: str,
    ctx: _StagingContext,
    *,
    is_agent_cfg: bool,
    is_app_yaml: bool,
) -> tuple[Any, bool]:
    pruned = is_agent_cfg and _prune_agent_config_refs(data, ctx)
    if is_app_yaml and data is None:
        data = {}
    if not (is_app_yaml and isinstance(data, dict)):
        return data, pruned
    data, app_updated = _finalize_app_config(data, rel_name, ctx)
    return data, pruned or app_updated


def _has_template_syntax(text: str) -> bool:
    return "@@" in text or "{@start" in text or "{@end" in text


def _yaml_needs_prune(rel: Path, text: str, renderer: _BuildRenderer) -> bool:
    return (
        _is_resource_config_file(rel, "agents")
        and bool(renderer.disabled_agents or renderer.disabled_tools)
        and any(k in text for k in _AGENT_PRUNE_MARKERS)
    )


def _render_yaml_file(path: Path, ctx: _StagingContext) -> None:
    try:
        text = path.read_text("utf-8")
    except UnicodeDecodeError as exc:
        raise BuildError(f"{path}: file is not valid UTF-8: {exc}") from exc
    rel = path.relative_to(ctx.staging_dir)
    has_tokens = _has_template_syntax(text)
    is_app = rel in (Path("app.yaml"), Path("app.yml"))
    if not (has_tokens or is_app or _yaml_needs_prune(rel, text, ctx.renderer)):
        return
    data = _parse_yaml_with_conditionals(
        path, text, ctx.renderer, has_tokens=has_tokens
    )
    if has_tokens:
        data = _wrap(
            path, ctx.renderer.render_data, data, evaluate_conditionals=False
        )
    _assert_rendered_resource_not_disabled(data, rel, ctx)
    data, modified = _apply_yaml_mutations(
        data,
        rel.name,
        ctx,
        is_agent_cfg=_is_resource_config_file(rel, "agents"),
        is_app_yaml=is_app,
    )
    if has_tokens or modified:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True), "utf-8"
        )


def _render_python_file(path: Path, renderer: _BuildRenderer) -> None:
    text = _read_utf8_text(path)
    if _has_template_syntax(text):
        path.write_text(
            _wrap(path, _render_python_source, text, path, renderer), "utf-8"
        )


def _render_single_file(path: Path, ctx: _StagingContext) -> None:
    suffix = path.suffix
    if suffix == ".json":
        _render_json_file(path, ctx)
    elif suffix == ".txt":
        _render_text_file(path, ctx)
    elif suffix in YAML_EXTENSIONS:
        _render_yaml_file(path, ctx)
    elif suffix == ".py":
        _render_python_file(path, ctx.renderer)


def _compute_base_app_errors(
    core_snapshot: ConfigMap, ctx: _StagingContext
) -> set[str]:
    base_data = copy.deepcopy(core_snapshot)
    if ctx.channel_caps.entry_agent:
        base_data[_KEY_ROOT_AGENT] = ctx.channel_caps.entry_agent
    with contextlib.suppress(BuildError):
        _apply_profile_sections(base_data, ctx.profile)
    return set(validate_app_config_data(base_data, ctx.staging_dir))


def _format_app_validation_error(
    errs: list[str], core_app: Path, src_lbl: str, base_errs: set[str] | None
) -> str:
    if base_errs is None:
        return f"{core_app}: invalid App config: {'; '.join(errs)}"
    core_errs = [e for e in errs if e in base_errs]
    overlay_errs = [e for e in errs if e not in base_errs]
    parts: list[str] = []
    if core_errs:
        parts.append(f"{core_app}: invalid App config: {'; '.join(core_errs)}")
    if overlay_errs:
        parts.append(
            f"{src_lbl} (merged into {core_app.name}): invalid "
            f"App config: {'; '.join(overlay_errs)}"
        )
    return "; ".join(parts)


def _validate_single_app_config(
    app_cfg_path: Path, ctx: _StagingContext
) -> None:
    try:
        data = (
            _read_json_strict(app_cfg_path)
            if app_cfg_path.suffix == ".json"
            else yaml.load(
                app_cfg_path.read_text("utf-8"),
                Loader=UniqueKeyYaml12SafeLoader,
            )
        )
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise BuildError(f"{app_cfg_path}: invalid YAML: {exc}") from exc
    errors = (
        validate_app_config_data(data, ctx.staging_dir)
        if isinstance(data, Mapping)
        else [f"expected a mapping, got {type(data).__name__}"]
    )
    core_app = ctx.core_dir / app_cfg_path.name
    if errors:
        snap = ctx.core_app_snapshots.get(app_cfg_path.name)
        base = (
            _compute_base_app_errors(snap, ctx)
            if ctx.app_layers and snap is not None
            else None
        )
        msg = _format_app_validation_error(
            errors, core_app, ctx.env_source_label, base
        )
        raise BuildError(msg)
    if isinstance(data, Mapping):
        _validate_final_root_agent(
            data, core_app, ctx, ctx.root_agent_sources.get(app_cfg_path.name)
        )


def _validate_final_app_configs(ctx: _StagingContext) -> None:
    paths = [
        c for f in APP_CONFIG_FILENAMES if (c := ctx.staging_dir / f).is_file()
    ]
    if not paths:
        names = ", ".join(APP_CONFIG_FILENAMES)
        if ctx.app_layers:
            raise BuildError(
                f"{ctx.env_source_label}: '{FIELD_ENV_APP}:' overrides "
                f"configured, but no app config ({names}) found in core "
                "directory."
            )
        raise BuildError(
            f"No recognized app manifest ({names}) found in core directory "
            f"'{ctx.core_dir}'."
        )
    for p in paths:
        _validate_single_app_config(p, ctx)


def _write_deployment_manifest(ctx: _StagingContext) -> str:
    dep_dir = ctx.staging_dir / "deployments"
    dep_dir.mkdir(exist_ok=True)
    slug = ctx.channel.lower().replace("_", "-")
    dep_data: ConfigMap = {
        "displayName": f"{ctx.profile.display_name} {ctx.channel}",
        "profileId": ctx.profile.profile_id,
        "channel": ctx.channel,
        "environment": ctx.environment,
        "channelProfile": {"channelType": CHANNEL_PROFILE_TYPES[ctx.channel]},
        "supportedCountries": ctx.policy.supported_countries,
        "supportedLanguages": ctx.profile.languages,
        "supportedModalities": ctx.channel_caps.supported_modalities,
        "deeplinkWidgets": ctx.channel_caps.deeplink_widgets,
    }
    if ctx.channel_caps.entry_agent:
        dep_data["entryAgent"] = ctx.channel_caps.entry_agent
    with open(dep_dir / f"{slug}.yaml", "w", encoding="utf-8") as fh:
        yaml.safe_dump(dep_data, fh, sort_keys=False, allow_unicode=True)
    return slug


def _stage_ignore(
    core_dir: Path, manifests_root: Path
) -> Callable[[str, list[str]], set[str]]:
    """Skip build junk everywhere, but only the manifests dir itself
    (``<core>/manifests`` or the configured manifests root), never nested
    ``tools/manifests/``-style resource folders."""
    base = shutil.ignore_patterns(*_STAGE_IGNORE_PATTERNS)
    core_res, manifests_res = core_dir.resolve(), manifests_root.resolve()

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored = set(base(directory, names))
        cur = Path(directory).resolve()
        for name in names:
            if (
                cur == core_res and name == _CORE_MANIFESTS_DIRNAME
            ) or cur / name == manifests_res:
                ignored.add(name)
        return ignored

    return _ignore


_CONFIG_SUFFIXES = (".json", ".yaml", ".yml")


def _read_config_strict(path: Path) -> Any:
    try:
        text = path.read_text("utf-8")
        if path.suffix.lower() in (".yaml", ".yml"):
            return yaml.load(text, Loader=UniqueKeyYaml12SafeLoader)
        return json.loads(text)
    except (json.JSONDecodeError, yaml.YAMLError, OSError) as exc:
        raise BuildError(f"{path}: invalid config: {exc}") from exc


def _write_config(path: Path, data: dict[str, Any]) -> None:
    if path.suffix.lower() in (".yaml", ".yml"):
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    else:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _find_app_config(out_dir: Path) -> Path | None:
    for suffix in _CONFIG_SUFFIXES:
        candidate = out_dir / f"app{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _iter_resource_configs(out_dir: Path, subdir: str) -> list[Path]:
    base = out_dir / subdir
    if not base.is_dir():
        return []
    found: list[Path] = []
    for res_dir in sorted(base.iterdir()):
        if not res_dir.is_dir():
            continue
        for suffix in _CONFIG_SUFFIXES:
            candidate = res_dir / f"{res_dir.name}{suffix}"
            if candidate.is_file():
                found.append(candidate)
                break
    return found


def _set_model(holder: dict[str, Any], model: str) -> None:
    settings = holder.get("modelSettings")
    if not isinstance(settings, dict):
        settings = {}
    settings["model"] = model
    holder["modelSettings"] = settings


def _apply_model_pins(out_dir: Path, pins: ModelPins | None) -> None:
    """Pins the 3 model slots CES applies (agent, guardrail, data_store)."""
    if pins is None:
        return

    def _rewrite(path: Path, fn: Any) -> None:
        data = _read_config_strict(path)
        if isinstance(data, dict) and fn(data):
            _write_config(path, data)

    if pins.agent:
        app_cfg = _find_app_config(out_dir)
        if app_cfg is not None:
            _rewrite(app_cfg, lambda d: _set_model(d, pins.agent) or True)
        for agent_cfg in _iter_resource_configs(out_dir, "agents"):
            _rewrite(agent_cfg, lambda d: _set_model(d, pins.agent) or True)

    if pins.guardrail:

        def _pin_guardrail(d: dict[str, Any]) -> bool:
            changed = False
            if isinstance(d.get("llmPolicy"), dict):
                _set_model(d["llmPolicy"], pins.guardrail)
                changed = True
            sec = d.get("llmPromptSecurity")
            if isinstance(sec, dict) and isinstance(
                sec.get("customPolicy"), dict
            ):
                _set_model(sec["customPolicy"], pins.guardrail)
                changed = True
            return changed

        gr_base = out_dir / "guardrails"
        if gr_base.is_dir():
            for gr_dir in sorted(gr_base.iterdir()):
                if not gr_dir.is_dir():
                    continue
                for path in sorted(gr_dir.iterdir()):
                    if (
                        path.is_file()
                        and path.suffix.lower() in _CONFIG_SUFFIXES
                    ):
                        _rewrite(path, _pin_guardrail)

    if pins.data_store:

        def _pin_data_store(d: dict[str, Any]) -> bool:
            ds = d.get("dataStoreTool")
            if not isinstance(ds, dict):
                return False
            modality_configs = ds.get("modalityConfigs")
            if not isinstance(modality_configs, list):
                return False
            changed = False
            for cfg in modality_configs:
                if not isinstance(cfg, dict):
                    continue
                for key in ("rewriterConfig", "summarizationConfig"):
                    sub = cfg.get(key)
                    if (
                        isinstance(sub, dict)
                        and sub.get("disabled") is not True
                    ):
                        _set_model(sub, pins.data_store)
                        changed = True
            return changed

        for tool_cfg in _iter_resource_configs(out_dir, "tools"):
            _rewrite(tool_cfg, _pin_data_store)


def _apply_lock_policy(out_dir: Path, locked: bool | None) -> None:
    """Declares the governed lock in app config (applied by ``cxas push``)."""
    app_cfg = _find_app_config(out_dir)
    if locked is None or app_cfg is None:
        return
    data = _read_config_strict(app_cfg)
    if not isinstance(data, dict):
        raise BuildError(f"{app_cfg}: expected mapping at top level")
    data["locked"] = bool(locked)
    _write_config(app_cfg, data)


def _prepare_staging_context(
    core_dir: Path,
    out_dir: Path,
    staging_dir: Path,
    manifests: Manifests,
    target: tuple[str, str, str],
    resolved_mode: CompositionMode,
) -> _StagingContext:
    pid, ch, env = target
    p, pol, env_m = (
        manifests.profile(pid),
        manifests.policy(pid),
        manifests.env(env),
    )
    try:
        caps = pol.channels[ch]
    except KeyError as exc:
        raise BuildError(
            f"Channel {ch} not permitted for profile {pid}."
        ) from exc
    if resolved_mode == "brand_native":
        _stage_brand_native(
            core_dir=core_dir,
            manifests_path=manifests.root,
            profile_id=pid,
            out_dir=out_dir,
            staging_dir=staging_dir,
            has_env_overrides=bool(env_m.overrides),
        )
    else:
        _stage_core_dir(
            core_dir,
            staging_dir,
            manifests.root,
            has_env_overrides=bool(env_m.overrides),
        )
    _ensure_tree_writable(staging_dir)
    known_agents = (
        {a.name for a in (staging_dir / "agents").iterdir() if a.is_dir()}
        if (staging_dir / "agents").is_dir()
        else set()
    )
    known_tools = (
        {t.name for t in (staging_dir / "tools").iterdir() if t.is_dir()}
        if (staging_dir / "tools").is_dir()
        else set()
    )
    prelim = _BuildRenderer.from_context(
        p, pol, env_m, ch, env, allow_resource_conditionals=False
    )
    exp: dict[Path, _IdPair] = {}
    dis_t, _ = _prune_resource_dir(
        staging_dir, set(caps.disabled_tools), "tools", prelim, exp
    )
    dis_a, surv = _prune_resource_dir(
        staging_dir, set(caps.disabled_agents), "agents", prelim, exp
    )
    renderer = prelim.with_predicates(
        lambda a: not _matches_resource_ref(a, dis_a, "agents"),
        lambda a: not _matches_resource_ref(a, dis_t, "tools"),
        disabled_agents=dis_a,
        disabled_tools=dis_t,
    )
    _validate_entry_agent(caps.entry_agent, ch, dis_a, surv)
    env_lbl = str(manifests.root / "envs" / f"{env}.yaml")
    layers = ((env_lbl, env_m.app),) if env_m.app is not None else ()
    return _StagingContext(
        core_dir,
        staging_dir,
        manifests,
        renderer,
        p,
        pol,
        env_m,
        ch,
        env,
        caps,
        env_lbl,
        layers,
        exp,
        surv,
        known_agents=known_agents,
        known_tools=known_tools,
    )


def _run_staging_build(
    ctx: _StagingContext,
    *,
    package_zip: bool,
    native_python_env: bool = False,
) -> tuple[list[str], str]:
    for root, dirs, files in os.walk(ctx.staging_dir):
        dirs.sort()
        root_path = Path(root)
        for fname in sorted(files):
            _render_single_file(root_path / fname, ctx)
    _apply_model_pins(ctx.staging_dir, ctx.env_manifest.models)
    _apply_lock_policy(ctx.staging_dir, ctx.env_manifest.locked)
    profile_ov = ctx.manifests.profile_overrides(ctx.profile.profile_id)
    if profile_ov is not None:
        rendered_identity_block = ctx.renderer.render_string(
            _build_identity_block(ctx.manifests, ctx.profile.profile_id)
        )
        apply_brand_overrides(
            out_dir=ctx.staging_dir,
            brand_id=ctx.profile.profile_id,
            channel=ctx.channel,
            permitted_channels=set(ctx.policy.channels.keys()),
            ov=profile_ov,
            render_fn=ctx.renderer.render_string,
            global_identity_prefix=rendered_identity_block,
            global_identity_block=rendered_identity_block,
            known_agents=ctx.known_agents,
            known_tools=ctx.known_tools,
            validate_modalities_fn=validate_modalities,
        )
    _validate_final_app_configs(ctx)
    warnings = pruned_reference_warnings(
        ctx.staging_dir,
        ctx.renderer.disabled_agents,
        ctx.renderer.disabled_tools,
    )
    slug = _write_deployment_manifest(ctx)
    if (ctx.staging_dir / "python_lib").is_dir() or (
        ctx.staging_dir / "pythonEnvFiles" / "content" / "python_lib"
    ).is_dir():
        try:
            synthesize_python_env_files(ctx.staging_dir)
            bundle_shared_python(
                ctx.staging_dir, native_python_env=native_python_env
            )
        except PythonBundlerError as exc:
            raise BuildError(f"Failed to bundle shared Python: {exc}") from exc
    (ctx.staging_dir / _BUILD_MARKER_FILE).write_text("cxas-build\n", "utf-8")
    if package_zip:
        staged_zip = ctx.staging_dir / f"{ctx.profile.profile_id}_{slug}.zip"
        try:
            package_app_archive(
                ctx.staging_dir,
                staged_zip,
                wrapper_dir="agent",
                native_python_env=native_python_env,
            )
        except (OSError, ValueError, PythonBundlerError) as exc:
            raise BuildError(
                f"Failed to package {staged_zip.name}: {exc}"
            ) from exc
    return warnings, slug


def _validate_target_selection(
    manifests: Manifests, target: tuple[str, str, str]
) -> None:
    pid, ch, env = target
    manifests.profile(pid)
    manifests.env(env)
    if ch not in manifests.policy(pid).channels:
        raise BuildError(f"Channel {ch} not permitted for profile {pid}.")


def _mkdirs_tracked(path: Path, created: list[Path]) -> None:
    """``mkdir -p`` that records each newly created dir (outermost first)."""
    missing = [d for d in (path, *path.parents) if not d.exists()]
    for d in reversed(missing):
        d.mkdir()
        created.append(d)


def _remove_empty_dirs(created: list[Path]) -> None:
    for d in reversed(created):
        with contextlib.suppress(OSError):
            d.rmdir()


def _resolve_composition_mode(
    manifests: Manifests,
    profile_id: str,
    composition_mode: CompositionMode | None,
) -> CompositionMode:
    resolved_mode: CompositionMode = (
        composition_mode
        if composition_mode is not None
        else manifests.profile(profile_id).composition_mode
    )
    if resolved_mode not in COMPOSITION_MODES:
        raise BuildError(
            f"Unknown composition_mode '{resolved_mode}'; expected one of "
            f"{sorted(COMPOSITION_MODES)}."
        )
    return resolved_mode


def _stage_target(
    core_dir: Path,
    manifests: Manifests,
    target: tuple[str, str, str],
    out_dir: Path,
    *,
    package_zip: bool,
    native_python_env: bool = False,
    composition_mode: CompositionMode | None = None,
) -> tuple[Path, BuildReport]:
    pid, ch, env = target
    resolved_mode = _resolve_composition_mode(manifests, pid, composition_mode)
    staging = Path(
        tempfile.mkdtemp(prefix=f".{out_dir.name}.tmp-", dir=out_dir.parent)
    )
    try:
        ctx = _prepare_staging_context(
            core_dir, out_dir, staging, manifests, target, resolved_mode
        )
        warnings, slug = _run_staging_build(
            ctx, package_zip=package_zip, native_python_env=native_python_env
        )
    except BuildError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        # Report source paths, never the random (deleted) staging dir.
        raise BuildError(str(exc).replace(str(staging), str(core_dir))) from exc
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    report = BuildReport(
        profile_id=pid,
        channel=ch,
        environment=env,
        out_dir=out_dir,
        zip_path=out_dir / f"{pid}_{slug}.zip" if package_zip else None,
        composition_mode=resolved_mode,
        warnings=warnings,
    )
    return staging, report


def _build_targets(
    core_dir: Path,
    manifests: Manifests,
    targets: list[tuple[tuple[str, str, str], Path]],
    *,
    package_zip: bool = False,
    native_python_env: bool = False,
    write_lock: bool = False,
    composition_mode: CompositionMode | None = None,
) -> list[BuildReport]:
    """Validate and stage every target, then swap all into place.

    No output directory is touched unless every target staged successfully.
    """
    for target, out_dir in targets:
        _validate_target_selection(manifests, target)
        _resolve_composition_mode(manifests, target[0], composition_mode)
        _validate_build_paths(core_dir, manifests.root, out_dir)
    created: list[Path] = []
    staged: list[tuple[Path, BuildReport]] = []
    swapped: list[tuple[Path, Path | None]] = []
    try:
        for target, out_dir in targets:
            _mkdirs_tracked(out_dir.parent, created)
            staged.append(
                _stage_target(
                    core_dir,
                    manifests,
                    target,
                    out_dir,
                    package_zip=package_zip,
                    native_python_env=native_python_env,
                    composition_mode=composition_mode,
                )
            )
        for idx, (staging, report) in enumerate(staged):
            backup = _swap_staging_dir(staging, report.out_dir)
            swapped.append((report.out_dir, backup))
            staged[idx] = (report.out_dir, report)
        if write_lock:
            for idx, (out_path, report) in enumerate(staged):
                staged[idx] = (
                    out_path,
                    report.model_copy(
                        update={"lockfile_path": write_lockfile(out_path)}
                    ),
                )
    except BaseException:
        _rollback_swapped_targets(swapped)
        for staging, report in staged:
            if staging != report.out_dir:
                shutil.rmtree(staging, ignore_errors=True)
        _remove_empty_dirs(created)
        raise
    for _out_dir, backup in swapped:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
    return [report for _, report in staged]


def build_app(
    core_dir: str | Path,
    manifests_dir: str | Path,
    profile_id: str,
    channel: str,
    environment: str,
    out_dir: str | Path,
    *,
    package_zip: bool = False,
    native_python_env: bool = False,
    write_lock: bool = False,
    composition_mode: CompositionMode | None = None,
) -> BuildReport:
    """Build one CES app for ``(profile_id, channel, environment)``."""
    core, mpath = _resolve_input_dirs(core_dir, manifests_dir)
    out = _validate_output_target(Path(out_dir), "output directory")
    _validate_build_paths(core, mpath, out)
    tgt = (profile_id, channel, environment)
    return _build_targets(
        core,
        load_manifests(mpath),
        [(tgt, out)],
        package_zip=package_zip,
        native_python_env=native_python_env,
        write_lock=write_lock,
        composition_mode=composition_mode,
    )[0]


def build_all(
    core_dir: str | Path,
    manifests_dir: str | Path,
    out_root: str | Path,
    environment: str,
    *,
    package_zip: bool = False,
    native_python_env: bool = False,
    write_locks: bool = False,
    composition_mode: CompositionMode | None = None,
) -> list[BuildReport]:
    """Build every ``(profile_id, channel)`` pair declared in manifests."""
    core, mpath = _resolve_input_dirs(core_dir, manifests_dir)
    if (
        composition_mode is not None
        and composition_mode not in COMPOSITION_MODES
    ):
        raise BuildError(
            f"Unknown composition_mode '{composition_mode}'; expected one of "
            f"{sorted(COMPOSITION_MODES)}."
        )
    out_root_path = _validate_output_target(Path(out_root), "output root")
    manifests = load_manifests(mpath)
    manifests.env(environment)
    targets: list[tuple[tuple[str, str, str], Path]] = []
    for pid, pol in sorted(manifests.policies.items()):
        p_out = _validate_output_target(
            out_root_path / pid, "profile output directory"
        )
        for ch in sorted(pol.channels):
            c_out = _validate_output_target(
                p_out / ch.lower(), "output directory", require_marker=True
            )
            targets.append(((pid, ch, environment), c_out))
    return _build_targets(
        core,
        manifests,
        targets,
        package_zip=package_zip,
        native_python_env=native_python_env,
        write_lock=write_locks,
        composition_mode=composition_mode,
    )
