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

"""Polymorphic (profile / channel) build lint rules (P001-P005).

These rules validate apps built by ``cxas build --core-dir/--manifests-dir``.
P001 and P004 use build profile context: profile and channel are read from the
bundle's ``deployments/*.yaml`` (emitted by ``cxas build``) unless given via
``cxas lint --profile/--channel``; manifests come from ``--manifests-dir``, or
``<app>/manifests`` / ``<project>/manifests`` when present. Without profile
context (and when no explicit ``--manifests-dir`` / ``--profile`` /
``--channel`` was supplied), those two rules are skipped cleanly.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from cxas_scrapi.utils.linter import (
    CES_PLATFORM_SYSTEM_TOOLS,
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
)
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    YAML_EXTENSIONS,
    Yaml12SafeLoader,
)

_PROFILE_ID_RE = re.compile(r"^[a-z0-9_-]{2,64}$")
_TEXT_SUFFIXES = (".txt", ".json", ".yaml", ".yml", ".py")
# Build metadata written by `cxas build`; never pushed (not an archive root).
_NON_APP_DIRS = frozenset({"deployments", "evals", "manifests"})

_DISPLAY_NAME_KEYS: tuple[str, str] = ("displayName", "display_name")
_REF_IDENTITY_KEYS: tuple[str, ...] = (*_DISPLAY_NAME_KEYS, "name")
_ROOT_AGENT_KEYS: tuple[str, str] = ("rootAgent", "root_agent")
_CHILD_AGENT_KEYS: tuple[str, str] = ("childAgents", "child_agents")
_TRANSFER_RULE_KEYS: tuple[tuple[str, str], ...] = (
    ("transferRules", "childAgent"),
    ("transfer_rules", "child_agent"),
)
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
_MODEL_SETTINGS_KEYS: tuple[str, str] = ("modelSettings", "model_settings")
_LLM_POLICY_KEYS: tuple[str, str] = ("llmPolicy", "llm_policy")
_LLM_PROMPT_SECURITY_KEYS: tuple[str, str] = (
    "llmPromptSecurity",
    "llm_prompt_security",
)
_CUSTOM_POLICY_KEYS: tuple[str, str] = ("customPolicy", "custom_policy")
_DATA_STORE_TOOL_KEYS: tuple[str, str] = ("dataStoreTool", "data_store_tool")
_MODALITY_CONFIGS_KEYS: tuple[str, str] = (
    "modalityConfigs",
    "modality_configs",
)
_MODALITY_TYPE_KEYS: tuple[str, str] = ("modalityType", "modality_type")
_REWRITER_CONFIG_KEYS: tuple[str, str] = ("rewriterConfig", "rewriter_config")
_SUMMARIZATION_CONFIG_KEYS: tuple[str, str] = (
    "summarizationConfig",
    "summarization_config",
)
_FIELD_MODEL: str = "model"
_FIELD_DISABLED: str = "disabled"
_FIELD_TOOLS: str = "tools"
_FIELD_AGENTS: str = "agents"


def _get_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


_UNRESOLVED_PLACEHOLDER_RE = re.compile(r"@@[A-Za-z0-9_.:\-]+@@")
_DANGLING_PLACEHOLDER_RE = re.compile(
    r"@@(?:profile|brand|env|routing|build)\.[A-Za-z0-9_.:\-]+"
)
_UNRESOLVED_COND_TAG_RE = re.compile(
    r"\{@(?:start|end)(?:Channel|Profile|Brand|AgentEnabled|ToolEnabled)_[^}]+\}"
)
_INSTRUCTION_REF_RE = re.compile(
    r"\{@(AGENT|TOOL)[:\s]+([^}]+?)\s*\}", re.IGNORECASE
)

# Model values CES does not treat as a pinned GA model.
MODEL_ALIASES: frozenset[str] = frozenset({"default", "latest", "auto"})
_DEPRECATED_MODEL_RE = re.compile(r"gemini-(?:1\.|2\.0|2\.5)", re.IGNORECASE)


@dataclass(frozen=True)
class _ProfileInfo:
    profile_id: str
    display_name: str
    forbidden_tokens: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ChannelCapsInfo:
    disabled_agents: tuple[str, ...] = ()
    disabled_tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class _PolicyInfo:
    profile_id: str
    channels: dict[str, _ChannelCapsInfo] = field(default_factory=dict)


@dataclass(frozen=True)
class _LintManifests:
    profiles: dict[str, _ProfileInfo]
    policies: dict[str, _PolicyInfo]

    def profile(self, profile_id: str) -> _ProfileInfo:
        return self.profiles[profile_id]


def _load_lint_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.load(
            path.read_text(encoding="utf-8"), Loader=Yaml12SafeLoader
        )
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{path}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping at the top level")
    return data


def _load_profile_identity(p_dir: Path) -> _ProfileInfo:
    id_path = p_dir / "identity.yaml"
    if not id_path.is_file():
        raise ValueError(f"Missing '{id_path}'")
    id_data = _load_lint_yaml(id_path)
    pid = id_data.get("profile_id")
    display = id_data.get("display_name")
    if not isinstance(pid, str) or pid != p_dir.name:
        raise ValueError(
            f"{id_path}: profile_id '{pid}' does not match '{p_dir.name}'"
        )
    if not isinstance(display, str) or not display:
        raise ValueError(f"{id_path}: display_name must be non-empty")
    raw_forbidden = id_data.get("forbidden_tokens") or []
    if not isinstance(raw_forbidden, list) or not all(
        isinstance(t, str) for t in raw_forbidden
    ):
        raise ValueError(
            f"{id_path}: forbidden_tokens must be a list of strings"
        )
    return _ProfileInfo(
        profile_id=pid,
        display_name=display,
        forbidden_tokens=tuple(raw_forbidden),
    )


def _parse_channel_caps(
    pol_path: Path, ch_name: Any, ch_cfg: Any
) -> _ChannelCapsInfo:
    if not isinstance(ch_name, str) or not isinstance(ch_cfg, dict):
        raise ValueError(f"{pol_path}: invalid channel '{ch_name}'")
    da = ch_cfg.get("disabled_agents") or []
    dt = ch_cfg.get("disabled_tools") or []
    if not isinstance(da, list) or not isinstance(dt, list):
        raise ValueError(
            f"{pol_path}: disabled_agents/disabled_tools must be lists"
        )
    return _ChannelCapsInfo(
        disabled_agents=tuple(str(x) for x in da),
        disabled_tools=tuple(str(x) for x in dt),
    )


def _load_channel_policy(p_dir: Path) -> _PolicyInfo | None:
    pol_path = p_dir / "channel_policy.yaml"
    if not pol_path.is_file():
        return None
    pol_data = _load_lint_yaml(pol_path)
    pol_pid = pol_data.get("profile_id")
    if not isinstance(pol_pid, str) or pol_pid != p_dir.name:
        raise ValueError(
            f"{pol_path}: profile_id '{pol_pid}' does not match '{p_dir.name}'"
        )
    raw_channels = pol_data.get("channels")
    if not isinstance(raw_channels, dict) or not raw_channels:
        raise ValueError(f"{pol_path}: channels must be a non-empty mapping")
    channels = {
        ch_name: _parse_channel_caps(pol_path, ch_name, ch_cfg)
        for ch_name, ch_cfg in raw_channels.items()
    }
    return _PolicyInfo(profile_id=pol_pid, channels=channels)


def _load_lint_manifests(root: Path) -> _LintManifests:
    """Lightweight leaf manifest loader avoiding ``utils -> build`` imports."""
    if not root.is_dir():
        raise ValueError(f"Manifests root '{root}' is not a directory")
    profiles_dir = root / "profiles"
    if not profiles_dir.is_dir():
        raise ValueError(f"Missing '{profiles_dir}' directory")

    profiles: dict[str, _ProfileInfo] = {}
    policies: dict[str, _PolicyInfo] = {}
    for p_dir in sorted(p for p in profiles_dir.iterdir() if p.is_dir()):
        if not _PROFILE_ID_RE.fullmatch(p_dir.name):
            raise ValueError(f"Invalid profile directory '{p_dir.name}'")
        info = _load_profile_identity(p_dir)
        profiles[info.profile_id] = info
        policy = _load_channel_policy(p_dir)
        if policy is not None:
            policies[policy.profile_id] = policy
    return _LintManifests(profiles=profiles, policies=policies)


def _iter_app_text_files(app_root: Path) -> Iterator[Path]:
    for path in sorted(app_root.rglob("*")):
        if not path.is_file() or path.suffix not in _TEXT_SUFFIXES:
            continue
        rel_parts = path.relative_to(app_root).parts
        if rel_parts and rel_parts[0] in _NON_APP_DIRS:
            continue
        if any(
            part.startswith(".") or part == "__pycache__" for part in rel_parts
        ):
            continue
        yield path


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _load_config(path: Path) -> dict[str, Any]:
    """Load a JSON or YAML mapping file, returning ``{}`` on error/non-dict."""
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() in YAML_EXTENSIONS:
            data = yaml.load(text, Loader=Yaml12SafeLoader)
        else:
            data = json.loads(text)
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _find_app_config(app_root: Path) -> Path | None:
    for name in APP_CONFIG_FILENAMES:
        candidate = app_root / name
        if candidate.is_file():
            return candidate
    return None


def _find_resource_config(res_dir: Path) -> Path | None:
    """Find ``<res_dir>/<res_dir.name>.{json,yaml,yml}`` (preferring JSON)."""
    for suffix in CONFIG_EXTENSIONS:
        candidate = res_dir / f"{res_dir.name}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _is_flat_config(entry: Path) -> bool:
    return (
        entry.is_file()
        and entry.suffix.lower() in CONFIG_EXTENSIONS
        and bool(entry.stem)
    )


def _iter_resource_configs(app_root: Path, subdir: str) -> Iterator[Path]:
    """Yield one config path per resource entry under ``app_root/subdir``."""
    base = app_root / subdir
    if not base.is_dir():
        return
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            cfg = _find_resource_config(entry)
            if cfg is not None:
                yield cfg
        elif _is_flat_config(entry):
            yield entry


def _iter_guardrail_configs(app_root: Path) -> Iterator[Path]:
    """Yield guardrail config files under ``app_root/guardrails/``."""
    base = app_root / "guardrails"
    if not base.is_dir():
        return
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if _is_flat_config(entry):
            yield entry
            continue
        if not entry.is_dir():
            continue
        preferred = _find_resource_config(entry)
        if preferred is not None:
            yield preferred
            continue
        for path in sorted(entry.iterdir()):
            if (
                not path.name.startswith(".")
                and path.is_file()
                and path.suffix.lower() in CONFIG_EXTENSIONS
            ):
                yield path


def _rel(path: Path, context: LintContext) -> str:
    try:
        return str(path.relative_to(context.project_root))
    except ValueError:
        return str(path)


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def read_deployment_metadata(app_root: Path) -> tuple[str | None, str | None]:
    for dep in sorted(app_root.glob("deployments/*.yaml")):
        try:
            data = (
                yaml.load(
                    dep.read_text(encoding="utf-8"), Loader=Yaml12SafeLoader
                )
                or {}
            )
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(data, dict):
            continue
        raw_profile = data.get("profileId")
        raw_channel = data.get("channel")
        if isinstance(raw_profile, str) and raw_profile.strip():
            channel = (
                raw_channel.strip()
                if isinstance(raw_channel, str) and raw_channel.strip()
                else None
            )
            return raw_profile.strip(), channel
    return None, None


def _load_context_manifests(
    context: LintContext,
    app_root: Path,
    *,
    has_explicit_target: bool,
) -> tuple[_LintManifests | None, str | None]:
    if context.manifests_dir is not None:
        manifests_dir = Path(context.manifests_dir)
        if not manifests_dir.is_dir():
            return None, f"Manifests directory not found: {manifests_dir}"
        try:
            return _load_lint_manifests(manifests_dir), None
        except ValueError as exc:
            return (
                None,
                f"Failed to load manifests from '{manifests_dir}': {exc}",
            )

    auto_candidates = (
        app_root / "manifests",
        context.project_root / "manifests",
    )
    manifests_dir = next((c for c in auto_candidates if c.is_dir()), None)
    if manifests_dir is None:
        err = (
            "--profile/--channel specified but no manifests directory was "
            "found (pass --manifests-dir)."
            if has_explicit_target
            else None
        )
        return None, err
    try:
        return _load_lint_manifests(manifests_dir), None
    except ValueError as exc:
        err = (
            f"Failed to load manifests from '{manifests_dir}': {exc}"
            if has_explicit_target
            else None
        )
        return None, err


def _parse_explicit_flag(raw: Any, label: str) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, str) or not raw.strip():
        return None, f"{label} must be a non-empty string."
    return raw.strip(), None


def _resolve_profile_context_checked(
    context: LintContext,
) -> tuple[_LintManifests | None, str | None, str | None, str | None]:
    """Resolve ``(manifests, profile_id, channel, error_message)``.

    Explicitly supplied ``--manifests-dir``, ``--profile``, or ``--channel``
    flags never silently fall back or skip when missing/invalid; they return a
    non-None ``error_message`` so callers fail loudly.
    """
    explicit_profile, prof_err = _parse_explicit_flag(
        context.profile_id, "Profile ID"
    )
    if prof_err:
        return None, None, None, prof_err
    explicit_channel, chan_err = _parse_explicit_flag(
        context.channel, "Channel"
    )
    if chan_err:
        return None, explicit_profile, None, chan_err

    app_root = context.app_root or context.project_root
    dep_profile, dep_channel = read_deployment_metadata(app_root)
    profile = explicit_profile or dep_profile
    channel = explicit_channel or dep_channel

    manifests, load_err = _load_context_manifests(
        context,
        app_root,
        has_explicit_target=bool(explicit_profile or explicit_channel),
    )
    if manifests is None:
        return None, profile, channel, load_err

    if not profile:
        err = (
            "Could not determine profile ID from deployments/*.yaml "
            "(pass --profile)."
            if context.manifests_dir is not None or explicit_channel
            else None
        )
        return None, None, channel, err

    if profile not in manifests.profiles:
        err = (
            f"Unknown profile '{profile}'. Known profiles: "
            f"{sorted(manifests.profiles)}"
            if explicit_profile or context.manifests_dir is not None
            else None
        )
        return None, profile, channel, err

    return manifests, profile, channel, None


def resolve_profile_context(
    context: LintContext,
) -> tuple[_LintManifests | None, str | None, str | None]:
    """Returns (manifests, profile_id, channel) or Nones when unavailable."""
    manifests, profile, channel, _err = _resolve_profile_context_checked(
        context
    )
    return manifests, profile, channel


def _parse_positive_int(raw: Any, default: int) -> int:
    """Parse a strictly positive integer option, rejecting bools/infinities."""
    if isinstance(raw, bool):
        return default
    if isinstance(raw, float) and not math.isfinite(raw):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return val if val > 0 else default


@rule("structure")
class BrandTokenLeak(Rule):
    """P001: no sister-profile or forbidden token in a built profile app."""

    id = "P001"
    target = "app_config"
    name = "brand-token-leak"
    description = (
        "Built app must not contain a sister profile's display_name or a "
        "token from this profile's forbidden_tokens."
    )
    default_severity = Severity.ERROR
    requires_profiles = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        manifests, profile_id, _, ctx_err = _resolve_profile_context_checked(
            context
        )
        if ctx_err:
            return [
                self.make_result(
                    file=_rel(file_path, context),
                    message=ctx_err,
                    fix=(
                        "Pass a valid --manifests-dir and --profile matching "
                        "manifests/profiles/."
                    ),
                )
            ]
        if manifests is None or profile_id is None:
            return []
        profile = manifests.profile(profile_id)
        own_name = profile.display_name.casefold()
        sister_tokens = {
            other.display_name
            for other_id, other in manifests.profiles.items()
            if other_id != profile_id
            and other.display_name.strip()
            and other.display_name.casefold() not in own_name
        }
        explicit_tokens = {t for t in profile.forbidden_tokens if t.strip()}
        tokens = sister_tokens | explicit_tokens
        if not tokens:
            return []
        patterns = {
            tok: re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(tok)}(?![A-Za-z0-9])",
                re.IGNORECASE,
            )
            for tok in sorted(tokens)
        }
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []
        for path in _iter_app_text_files(app_root):
            text = _read(path)
            for tok, pat in patterns.items():
                m = pat.search(text)
                if m:
                    results.append(
                        self.make_result(
                            file=_rel(path, context),
                            line=_line_of(text, m.start()),
                            message=(
                                f"Profile '{profile_id}' app contains "
                                f"forbidden token '{tok}' "
                                f"(found '{m.group(0)}')."
                            ),
                            fix=(
                                "Template the text with @@profile.*@@ tokens "
                                "in core/ or move it into the right profile's "
                                "manifests."
                            ),
                        )
                    )
        return results


@rule("structure")
class AgentToolCountCap(Rule):
    """P002: keep each agent's tool list under a configurable cap."""

    id = "P002"
    target = "app_config"
    name = "agent-tool-count-cap"
    description = (
        "An agent should not reference more than `max_tools` tools "
        "(default 20; configure via cxaslint.yaml options.P002.max_tools)."
    )
    default_severity = Severity.WARNING
    requires_profiles = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        raw_opts = context.options.get(self.id)
        raw_cap = (
            raw_opts.get("max_tools", 20) if isinstance(raw_opts, dict) else 20
        )
        max_tools = _parse_positive_int(raw_cap, default=20)
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []
        for agent_cfg in _iter_resource_configs(app_root, "agents"):
            tools = _load_config(agent_cfg).get("tools")
            if isinstance(tools, list) and len(tools) > max_tools:
                results.append(
                    self.make_result(
                        file=_rel(agent_cfg, context),
                        message=(
                            f"Agent '{agent_cfg.stem}' references "
                            f"{len(tools)} tools (cap {max_tools})."
                        ),
                        fix="Split the agent or move tools into toolsets.",
                    )
                )
        return results


@rule("structure")
class UnresolvedBuildTags(Rule):
    """P003: no unresolved profile build template tags in built output."""

    id = "P003"
    target = "app_config"
    name = "unresolved-build-tags"
    description = (
        "Built app must not contain unresolved @@...@@ placeholders or "
        "{@start/end(Channel|Profile|AgentEnabled|ToolEnabled)_...} tags."
    )
    default_severity = Severity.ERROR
    requires_profiles = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []
        for path in _iter_app_text_files(app_root):
            # `cxas build` copies .py files verbatim (brand.* app variables
            # replace token rendering), so Python is never tag-resolved.
            if path.suffix == ".py":
                continue
            text = _read(path)
            matched_spans: list[tuple[int, int]] = []
            for pat in (_UNRESOLVED_PLACEHOLDER_RE, _UNRESOLVED_COND_TAG_RE):
                for m in pat.finditer(text):
                    matched_spans.append((m.start(), m.end()))
                    results.append(
                        self.make_result(
                            file=_rel(path, context),
                            line=_line_of(text, m.start()),
                            message=f"Unresolved build tag '{m.group(0)}'.",
                            fix=(
                                "Rebuild with `cxas build` and declare the "
                                "value in the build manifests."
                            ),
                        )
                    )
            for m in _DANGLING_PLACEHOLDER_RE.finditer(text):
                if any(s <= m.start() < e for s, e in matched_spans):
                    continue
                results.append(
                    self.make_result(
                        file=_rel(path, context),
                        line=_line_of(text, m.start()),
                        message=f"Unclosed build tag '{m.group(0)}'.",
                        fix=(
                            "Close the @@...@@ placeholder and rebuild with "
                            "`cxas build`."
                        ),
                    )
                )
        return results


_FlagFn = Callable[[Path, str, int | None], None]


def _matches_disabled_ref(
    ref: Any, disabled_names: set[str], collection: str
) -> str | None:
    if not isinstance(ref, str):
        return None
    if ref in disabled_names:
        return ref
    prefix = f"{collection}/"
    if ref.startswith(prefix):
        tail = ref[len(prefix) :]
        if tail in disabled_names:
            return tail
    if f"/{collection}/" in ref:
        tail = ref.rsplit("/", 1)[-1]
        if tail in disabled_names:
            return tail
    return None


def _match_ref_item(
    ref: Any, disabled_names: set[str], collection: str
) -> str | None:
    if not isinstance(ref, dict):
        return _matches_disabled_ref(ref, disabled_names, collection)
    for key in _REF_IDENTITY_KEYS:
        matched = _matches_disabled_ref(
            ref.get(key), disabled_names, collection
        )
        if matched is not None:
            return matched
    return None


def _resource_entry_candidates(
    entry_id: str, data: dict[str, Any], kind: str
) -> list[str]:
    candidates = [entry_id]
    for key in _REF_IDENTITY_KEYS:
        val = data.get(key)
        if isinstance(val, str):
            candidates.append(val)
    if kind == "tool":
        for container_key in _TOOL_NAME_CONTAINERS:
            sub = data.get(container_key)
            cname = sub.get("name") if isinstance(sub, dict) else None
            if isinstance(cname, str):
                candidates.append(cname)
    return candidates


def _check_pruned_resource_dir(
    sub_dir: Path,
    kind: str,
    collection: str,
    profile_id: str,
    channel: str,
    disabled_names: set[str],
    flag: _FlagFn,
) -> None:
    for entry in sorted(sub_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            entry_id, cfg_path = entry.name, _find_resource_config(entry)
        elif _is_flat_config(entry):
            entry_id, cfg_path = entry.stem, entry
        else:
            continue
        cfg_data = _load_config(cfg_path) if cfg_path is not None else {}
        matched = next(
            (
                hit
                for cand in _resource_entry_candidates(entry_id, cfg_data, kind)
                if (
                    hit := _matches_disabled_ref(
                        cand, disabled_names, collection
                    )
                )
                is not None
            ),
            None,
        )
        if matched is not None:
            flag(
                entry,
                f"{kind.title()} '{matched}' is disabled for "
                f"{profile_id}/{channel} but present.",
                None,
            )


def _check_pruned_resource_entries(
    app_root: Path,
    profile_id: str,
    channel: str,
    disabled: dict[str, set[str]],
    flag: _FlagFn,
) -> None:
    for kind, sub in (("agent", _FIELD_AGENTS), ("tool", _FIELD_TOOLS)):
        sub_dir = app_root / sub
        if sub_dir.is_dir():
            _check_pruned_resource_dir(
                sub_dir, kind, sub, profile_id, channel, disabled[kind], flag
            )


def _check_pruned_env_section(
    env_json: Path,
    section: Any,
    kind: str,
    collection: str,
    disabled_names: set[str],
    flag: _FlagFn,
) -> None:
    if isinstance(section, dict):
        for res_name in sorted(section):
            matched = _matches_disabled_ref(
                res_name, disabled_names, collection
            )
            if matched is not None:
                flag(
                    env_json,
                    f"environment.json references disabled {kind} '{matched}'.",
                    None,
                )
    elif isinstance(section, list):
        for item in section:
            matched = _match_ref_item(item, disabled_names, collection)
            if matched is not None:
                flag(
                    env_json,
                    f"environment.json references disabled {kind} '{matched}'.",
                    None,
                )


def _check_pruned_env_json(
    app_root: Path, disabled: dict[str, set[str]], flag: _FlagFn
) -> None:
    env_json = app_root / "environment.json"
    if not env_json.is_file():
        return
    env_data = _load_config(env_json)
    for kind, section_key in (("agent", _FIELD_AGENTS), ("tool", _FIELD_TOOLS)):
        _check_pruned_env_section(
            env_json,
            env_data.get(section_key),
            kind,
            section_key,
            disabled[kind],
            flag,
        )


def _check_pruned_ref_collection(
    agent_cfg: Path,
    refs: Any,
    kind: str,
    collection: str,
    disabled_names: set[str],
    flag: _FlagFn,
) -> None:
    if isinstance(refs, list):
        for ref in refs:
            matched = _match_ref_item(ref, disabled_names, collection)
            if matched is not None:
                flag(
                    agent_cfg, f"References disabled {kind} '{matched}'.", None
                )
    elif isinstance(refs, dict):
        for key in sorted(refs):
            matched = _matches_disabled_ref(key, disabled_names, collection)
            if matched is not None:
                flag(
                    agent_cfg, f"References disabled {kind} '{matched}'.", None
                )


def _check_pruned_transfer_rules(
    agent_cfg: Path,
    data: dict[str, Any],
    disabled_agents: set[str],
    flag: _FlagFn,
) -> None:
    for rules_key, child_key in _TRANSFER_RULE_KEYS:
        rules = data.get(rules_key)
        if not isinstance(rules, list):
            continue
        for item in rules:
            if not isinstance(item, dict):
                continue
            matched = _matches_disabled_ref(
                item.get(child_key), disabled_agents, _FIELD_AGENTS
            )
            if matched is not None:
                flag(
                    agent_cfg,
                    f"Transfer rule references disabled agent '{matched}'.",
                    None,
                )


def _check_pruned_config_refs(
    app_root: Path, disabled: dict[str, set[str]], flag: _FlagFn
) -> None:
    app_cfg = _find_app_config(app_root)
    if app_cfg is not None:
        root_agent = _get_field(_load_config(app_cfg), _ROOT_AGENT_KEYS)
        matched_root = _matches_disabled_ref(
            root_agent, disabled["agent"], _FIELD_AGENTS
        )
        if matched_root is not None:
            flag(
                app_cfg,
                f"rootAgent references disabled agent '{matched_root}'.",
                None,
            )
    _check_pruned_env_json(app_root, disabled, flag)
    for agent_cfg in _iter_resource_configs(app_root, _FIELD_AGENTS):
        data = _load_config(agent_cfg)
        _check_pruned_ref_collection(
            agent_cfg,
            data.get(_FIELD_TOOLS),
            "tool",
            _FIELD_TOOLS,
            disabled["tool"],
            flag,
        )
        _check_pruned_ref_collection(
            agent_cfg,
            _get_field(data, _CHILD_AGENT_KEYS),
            "agent",
            _FIELD_AGENTS,
            disabled["agent"],
            flag,
        )
        _check_pruned_transfer_rules(agent_cfg, data, disabled["agent"], flag)


def _check_pruned_instruction_refs(
    app_root: Path, disabled: dict[str, set[str]], flag: _FlagFn
) -> None:
    for path in _iter_app_text_files(app_root):
        if path.suffix != ".txt":
            continue
        text = _read(path)
        for m in _INSTRUCTION_REF_RE.finditer(text):
            kind = m.group(1).lower()
            ref_name = m.group(2).strip()
            collection = _FIELD_AGENTS if kind == "agent" else _FIELD_TOOLS
            matched = _matches_disabled_ref(
                ref_name, disabled[kind], collection
            )
            if matched is not None:
                flag(
                    path,
                    f"Instruction references disabled {kind} '{matched}'.",
                    _line_of(text, m.start()),
                )


@rule("structure")
class PrunedResourcesAbsent(Rule):
    """P004: channel-disabled agents/tools are fully absent."""

    id = "P004"
    target = "app_config"
    name = "pruned-resources-absent"
    description = (
        "Agents/tools disabled for the profile's channel (channel_policy.yaml) "
        "must not exist or be referenced in the built app."
    )
    default_severity = Severity.ERROR
    requires_profiles = True

    def _resolve_channel_caps(
        self, file_path: Path, context: LintContext
    ) -> tuple[
        str | None, str | None, _ChannelCapsInfo | None, list[LintResult]
    ]:
        manifests, profile_id, channel, ctx_err = (
            _resolve_profile_context_checked(context)
        )
        if ctx_err:
            return (
                None,
                None,
                None,
                [
                    self.make_result(
                        file=_rel(file_path, context),
                        message=ctx_err,
                        fix=(
                            "Pass a valid --manifests-dir, --profile, and "
                            "--channel matching manifests/profiles/."
                        ),
                    )
                ],
            )
        if manifests is None or profile_id is None:
            return None, None, None, []
        if channel is None:
            if context.channel is None:
                return None, None, None, []
            return (
                None,
                None,
                None,
                [
                    self.make_result(
                        file=_rel(file_path, context),
                        message="Channel must be a non-empty string.",
                        fix="Pass a valid --channel from channel_policy.yaml.",
                    )
                ],
            )
        policy = manifests.policies.get(profile_id)
        caps = policy.channels.get(channel) if policy else None
        if caps is None and context.channel is not None:
            known = sorted(policy.channels) if policy else []
            return (
                None,
                None,
                None,
                [
                    self.make_result(
                        file=_rel(file_path, context),
                        message=(
                            f"Unknown channel '{channel}' for profile "
                            f"'{profile_id}'. Known channels: {known}"
                        ),
                        fix=(
                            "Pass a valid --channel declared in "
                            "channel_policy.yaml."
                        ),
                    )
                ],
            )
        return profile_id, channel, caps, []

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        profile_id, channel, caps, setup_errors = self._resolve_channel_caps(
            file_path, context
        )
        if (
            setup_errors
            or caps is None
            or profile_id is None
            or channel is None
        ):
            return setup_errors

        disabled = {
            "agent": set(caps.disabled_agents),
            "tool": set(caps.disabled_tools) - CES_PLATFORM_SYSTEM_TOOLS,
        }
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []

        def _flag(path: Path, msg: str, line: int | None = None) -> None:
            results.append(
                self.make_result(
                    file=_rel(path, context),
                    line=line,
                    message=msg,
                    fix=(
                        "Rebuild with `cxas build`; remove the reference "
                        "from core/ or guard it with "
                        "{@startAgentEnabled_x}/{@startToolEnabled_x}."
                    ),
                )
            )

        _check_pruned_resource_entries(
            app_root, profile_id, channel, disabled, _flag
        )
        _check_pruned_config_refs(app_root, disabled, _flag)
        _check_pruned_instruction_refs(app_root, disabled, _flag)
        return results


def _extract_model_value(holder: Any) -> Any:
    if not isinstance(holder, dict):
        return None
    ms = _get_field(holder, _MODEL_SETTINGS_KEYS)
    if not isinstance(ms, dict):
        return None
    return ms.get(_FIELD_MODEL)


def _iter_guardrail_model_slots(
    app_root: Path,
) -> Iterator[tuple[Path, str, Any, bool]]:
    for gr_cfg in _iter_guardrail_configs(app_root):
        data = _load_config(gr_cfg)
        llm_policy = _get_field(data, _LLM_POLICY_KEYS)
        if isinstance(llm_policy, dict):
            yield (
                gr_cfg,
                "guardrail llmPolicy",
                _extract_model_value(llm_policy),
                True,
            )
        sec = _get_field(data, _LLM_PROMPT_SECURITY_KEYS)
        custom = (
            _get_field(sec, _CUSTOM_POLICY_KEYS)
            if isinstance(sec, dict)
            else None
        )
        if isinstance(custom, dict):
            yield (
                gr_cfg,
                "guardrail llmPromptSecurity.customPolicy",
                _extract_model_value(custom),
                True,
            )


def _iter_modality_config_slots(
    tool_cfg: Path, cfg: Any
) -> Iterator[tuple[Path, str, Any, bool]]:
    if not isinstance(cfg, dict):
        return
    modality = _get_field(cfg, _MODALITY_TYPE_KEYS) or "?"
    for key_pair in (_REWRITER_CONFIG_KEYS, _SUMMARIZATION_CONFIG_KEYS):
        sub = _get_field(cfg, key_pair)
        if isinstance(sub, dict) and sub.get(_FIELD_DISABLED) is not True:
            yield (
                tool_cfg,
                f"data store {modality} {key_pair[0]}",
                _extract_model_value(sub),
                True,
            )


def _iter_data_store_model_slots(
    app_root: Path,
) -> Iterator[tuple[Path, str, Any, bool]]:
    for tool_cfg in _iter_resource_configs(app_root, _FIELD_TOOLS):
        ds = _get_field(_load_config(tool_cfg), _DATA_STORE_TOOL_KEYS)
        if not isinstance(ds, dict):
            continue
        modality_configs = _get_field(ds, _MODALITY_CONFIGS_KEYS)
        if not isinstance(modality_configs, list):
            continue
        for cfg in modality_configs:
            yield from _iter_modality_config_slots(tool_cfg, cfg)


def _model_slots(app_root: Path) -> Iterator[tuple[Path, str, Any, bool]]:
    """Yields (file, slot, model_value, required) for CES-applied slots."""
    app_cfg = _find_app_config(app_root)
    app = _load_config(app_cfg) if app_cfg is not None else {}
    app_model = _extract_model_value(app)
    if app_cfg is not None and app_model is not None:
        yield app_cfg, "app modelSettings", app_model, True
    for agent_cfg in _iter_resource_configs(app_root, _FIELD_AGENTS):
        model = _extract_model_value(_load_config(agent_cfg))
        yield (
            agent_cfg,
            f"agent '{agent_cfg.stem}' modelSettings",
            model,
            app_model is None,
        )
    yield from _iter_guardrail_model_slots(app_root)
    yield from _iter_data_store_model_slots(app_root)


@rule("structure")
class PinnedGaModels(Rule):
    """P005: CES-applied model slots must be pinned to non-deprecated models."""

    id = "P005"
    target = "app_config"
    name = "pinned-ga-models"
    description = (
        "Explicit agent, LLM guardrail, and data-store rewriter/summarizer "
        "models must not be an alias (default/latest/auto) or a deprecated "
        "gemini-1.x/2.0/2.5 model."
    )
    default_severity = Severity.ERROR
    requires_profiles = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []
        for path, slot, model, _required in _model_slots(app_root):
            problem = None
            if model is None:
                # No explicit model: CES applies its own default. Not flagged
                # so plain apps keep linting clean; pin via env `models:`.
                continue
            if not isinstance(model, str) or not model.strip():
                problem = (
                    f"{slot}: model must be a non-empty string, got {model!r}"
                )
            elif (
                model.strip().lower() in MODEL_ALIASES
                or "latest" in model.lower()
            ):
                problem = f"{slot}: '{model}' is an alias, pin a GA model"
            elif _DEPRECATED_MODEL_RE.search(model):
                problem = f"{slot}: '{model}' is a deprecated model"
            if problem:
                results.append(
                    self.make_result(
                        file=_rel(path, context),
                        message=problem + ".",
                        fix=(
                            "Pin models in the env manifest `models:` block "
                            "(agent / guardrail / data_store)."
                        ),
                    )
                )
        return results
