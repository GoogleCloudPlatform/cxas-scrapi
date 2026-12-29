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

"""Profile-based (profile / channel) build lint rules (P001-P006).

These rules validate apps built by ``cxas build --core-dir/--manifests-dir``.
P001 and P004 use build profile context: profile and channel are read from the
bundle's ``deployments/*.yaml`` (emitted by ``cxas build``) unless given via
``cxas lint --profile/--channel``; manifests come from ``--manifests-dir``, or
``<app>/manifests`` / ``<project>/manifests`` / the nearest ancestor
``manifests/`` of a built bundle when present. Without profile
context (and when no explicit ``--manifests-dir`` / ``--profile`` /
``--channel`` was supplied), those two rules are skipped cleanly.
"""

from __future__ import annotations

import math
import re
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import yaml

from cxas_scrapi.build.manifests import (
    ChannelCapabilities,
    ManifestError,
    Manifests,
    load_manifests,
    load_manifests_for_env,
)
from cxas_scrapi.build.template_engine import matches_resource_ref
from cxas_scrapi.build.tokens import (
    MODALITY_KIND,
    TAG_RE,
    find_dangling_tokens,
)
from cxas_scrapi.utils.envs import ENVS_REL_DIR, EnvError, load_env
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
    TOOL_NAME_CONTAINERS,
    iter_category_manifests,
    load_config_dict,
    load_yaml_12,
)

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

_INSTRUCTION_REF_RE = re.compile(
    r"\{@(AGENT|TOOL)[:\s]+([^}]+?)\s*\}", re.IGNORECASE
)
# Model values CES does not treat as a pinned GA model.
_MODEL_ALIASES: frozenset[str] = frozenset({"default", "latest", "auto"})
_DEPRECATED_MODEL_RE = re.compile(r"gemini-(?:1\.|2\.0|2\.5)", re.IGNORECASE)

_FlagFn = Callable[[Path, str, int | None], None]
_ProfileContextResult = tuple[
    Manifests | None, str | None, str | None, str | None
]


def _get_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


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


def _non_empty_str(raw: Any) -> str | None:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _read_deployment_metadata_full(
    app_root: Path,
) -> tuple[str | None, str | None, str | None]:
    for dep in sorted(app_root.glob("deployments/*.yaml")):
        try:
            data = load_yaml_12(dep.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(data, dict):
            continue
        profile = _non_empty_str(data.get("profileId"))
        if profile is not None:
            return (
                profile,
                _non_empty_str(data.get("channel")),
                _non_empty_str(data.get("environment")),
            )
    return None, None, None


def _find_env_project_root(
    app_root: Path,
    project_root: Path,
    env_name: str,
    *,
    search_ancestors: bool,
) -> Path | None:
    candidates = [app_root, project_root]
    if search_ancestors:
        candidates.extend(app_root.resolve().parents)
    for cand in candidates:
        if (cand / ENVS_REL_DIR / env_name).is_dir():
            return cand
    return None


def _load_env_distribution_manifests(
    app_root: Path,
    project_root: Path,
    env_name: str | None,
    *,
    has_explicit_target: bool,
    search_ancestors: bool,
) -> tuple[Manifests | None, str | None]:
    if not env_name:
        return None, None
    env_root = _find_env_project_root(
        app_root, project_root, env_name, search_ancestors=search_ancestors
    )
    if env_root is None:
        return None, None
    try:
        resolved = load_env(env_name, project_root=env_root)
        if resolved is None or not resolved.distributions:
            return None, None
        return load_manifests_for_env(resolved.project_root, resolved), None
    except (EnvError, ManifestError) as exc:
        err = (
            f"Failed to load manifests for env '{env_name}': {exc}"
            if has_explicit_target
            else None
        )
        return None, err


def _load_context_manifests(
    context: LintContext,
    app_root: Path,
    *,
    has_explicit_target: bool,
    search_ancestors: bool = False,
    dep_env: str | None = None,
) -> tuple[Manifests | None, str | None]:
    if context.manifests_dir is not None:
        manifests_dir = Path(context.manifests_dir)
        if not manifests_dir.is_dir():
            return None, f"Manifests directory not found: {manifests_dir}"
        try:
            return load_manifests(manifests_dir), None
        except ManifestError as exc:
            return (
                None,
                f"Failed to load manifests from '{manifests_dir}': {exc}",
            )

    auto_candidates = [
        app_root / "manifests",
        context.project_root / "manifests",
    ]
    if search_ancestors:
        # `cxas build --out dist/ --all` writes dist/<profile>/<channel>/, so
        # the project's manifests/ normally sits a few levels above the bundle.
        auto_candidates.extend(
            parent / "manifests"
            for parent in app_root.resolve().parents
            if (parent / "manifests" / "profiles").is_dir()
        )
    manifests_dir = next((c for c in auto_candidates if c.is_dir()), None)
    if manifests_dir is None:
        env_manifests, env_err = _load_env_distribution_manifests(
            app_root,
            context.project_root,
            dep_env,
            has_explicit_target=has_explicit_target,
            search_ancestors=search_ancestors,
        )
        if env_manifests is not None or env_err is not None:
            return env_manifests, env_err
        err = (
            "--profile/--channel specified but no manifests directory was "
            "found (pass --manifests-dir)."
            if has_explicit_target
            else None
        )
        return None, err
    try:
        return load_manifests(manifests_dir), None
    except ManifestError as exc:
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


def _resolve_profile_context_uncached(
    context: LintContext,
) -> _ProfileContextResult:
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
    dep_profile, dep_channel, dep_env = _read_deployment_metadata_full(app_root)
    profile = explicit_profile or dep_profile
    channel = explicit_channel or dep_channel

    manifests, load_err = _load_context_manifests(
        context,
        app_root,
        has_explicit_target=bool(explicit_profile or explicit_channel),
        search_ancestors=dep_profile is not None,
        dep_env=dep_env,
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

    if explicit_channel is not None:
        policy = manifests.policies.get(profile)
        if policy is None or explicit_channel not in policy.channels:
            known = sorted(policy.channels) if policy else []
            return (
                None,
                profile,
                explicit_channel,
                (
                    f"Unknown channel '{explicit_channel}' for profile "
                    f"'{profile}'. Known channels: {known}"
                ),
            )

    return manifests, profile, channel, None


def resolve_profile_context_checked(
    context: LintContext,
) -> _ProfileContextResult:
    """Resolve and cache ``(manifests, profile_id, channel, error_message)``.

    Explicitly supplied ``--manifests-dir``, ``--profile``, or ``--channel``
    flags never silently fall back or skip when missing/invalid; they return a
    non-None ``error_message`` so callers fail loudly.
    """
    cache_key = (
        context.manifests_dir,
        context.profile_id,
        context.channel,
        context.app_root or context.project_root,
    )
    cached = context.resolved_profile_context
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    result = _resolve_profile_context_uncached(context)
    context.resolved_profile_context = (cache_key, result)
    return result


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
        "token from this profile's lint.forbidden_tokens."
    )
    default_severity = Severity.ERROR
    experimental = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        manifests, profile_id, _, ctx_err = resolve_profile_context_checked(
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
        explicit_tokens = {
            t for t in profile.lint.forbidden_tokens if t.strip()
        }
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
    experimental = True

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
        for agent_name, agent_cfg in iter_category_manifests(
            app_root, _FIELD_AGENTS
        ):
            tools = (load_config_dict(agent_cfg) or {}).get(_FIELD_TOOLS)
            if isinstance(tools, list) and len(tools) > max_tools:
                results.append(
                    self.make_result(
                        file=_rel(agent_cfg, context),
                        message=(
                            f"Agent '{agent_name}' references "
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
    experimental = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []
        for path in _iter_app_text_files(app_root):
            rel_path = _rel(path, context)
            for line_no, line in enumerate(_read(path).splitlines(), 1):
                for tok in find_dangling_tokens(line):
                    closed = tok.endswith("@@") and len(tok) > 4
                    results.append(
                        self.make_result(
                            file=rel_path,
                            line=line_no,
                            message=(
                                f"Unresolved build tag '{tok}'."
                                if closed
                                else f"Unclosed build tag '{tok}'."
                            ),
                            fix=(
                                "Rebuild with `cxas build` and declare the "
                                "value in the build manifests."
                                if closed
                                else "Close the @@...@@ placeholder and "
                                "rebuild with `cxas build`."
                            ),
                        )
                    )
                for m in TAG_RE.finditer(line):
                    if m.group(2) == MODALITY_KIND:
                        continue
                    results.append(
                        self.make_result(
                            file=rel_path,
                            line=line_no,
                            message=f"Unresolved build tag '{m.group(0)}'.",
                            fix=(
                                "Rebuild with `cxas build` and declare the "
                                "value in the build manifests."
                            ),
                        )
                    )
        return results


def _match_ref_value(
    ref: Any, disabled_names: frozenset[str], collection: str
) -> str | None:
    if isinstance(ref, str) and matches_resource_ref(
        ref, disabled_names, collection
    ):
        return ref.rsplit("/", 1)[-1]
    return None


def _match_ref_item(
    ref: Any, disabled_names: frozenset[str], collection: str
) -> str | None:
    if not isinstance(ref, dict):
        return _match_ref_value(ref, disabled_names, collection)
    for key in _REF_IDENTITY_KEYS:
        matched = _match_ref_value(ref.get(key), disabled_names, collection)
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
        for container_key in TOOL_NAME_CONTAINERS:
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
    disabled_names: frozenset[str],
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
        cfg_data = (
            load_config_dict(cfg_path) or {} if cfg_path is not None else {}
        )
        matched = next(
            (
                hit
                for cand in _resource_entry_candidates(entry_id, cfg_data, kind)
                if (hit := _match_ref_value(cand, disabled_names, collection))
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
    disabled: dict[str, frozenset[str]],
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
    disabled_names: frozenset[str],
    flag: _FlagFn,
) -> None:
    if isinstance(section, dict):
        for res_name in sorted(section):
            matched = _match_ref_value(res_name, disabled_names, collection)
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
    app_root: Path, disabled: dict[str, frozenset[str]], flag: _FlagFn
) -> None:
    env_json = app_root / "environment.json"
    if not env_json.is_file():
        return
    env_data = load_config_dict(env_json) or {}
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
    disabled_names: frozenset[str],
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
            matched = _match_ref_value(key, disabled_names, collection)
            if matched is not None:
                flag(
                    agent_cfg, f"References disabled {kind} '{matched}'.", None
                )


def _check_pruned_transfer_rules(
    agent_cfg: Path,
    data: dict[str, Any],
    disabled_agents: frozenset[str],
    flag: _FlagFn,
) -> None:
    for rules_key, child_key in _TRANSFER_RULE_KEYS:
        rules = data.get(rules_key)
        if not isinstance(rules, list):
            continue
        for item in rules:
            if not isinstance(item, dict):
                continue
            matched = _match_ref_value(
                item.get(child_key), disabled_agents, _FIELD_AGENTS
            )
            if matched is not None:
                flag(
                    agent_cfg,
                    f"Transfer rule references disabled agent '{matched}'.",
                    None,
                )


def _check_pruned_config_refs(
    app_root: Path, disabled: dict[str, frozenset[str]], flag: _FlagFn
) -> None:
    app_cfg = _find_app_config(app_root)
    if app_cfg is not None:
        root_agent = _get_field(
            load_config_dict(app_cfg) or {}, _ROOT_AGENT_KEYS
        )
        matched_root = _match_ref_value(
            root_agent, disabled["agent"], _FIELD_AGENTS
        )
        if matched_root is not None:
            flag(
                app_cfg,
                f"rootAgent references disabled agent '{matched_root}'.",
                None,
            )
    _check_pruned_env_json(app_root, disabled, flag)
    for _, agent_cfg in iter_category_manifests(app_root, _FIELD_AGENTS):
        data = load_config_dict(agent_cfg) or {}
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
    app_root: Path, disabled: dict[str, frozenset[str]], flag: _FlagFn
) -> None:
    for path in _iter_app_text_files(app_root):
        if path.suffix != ".txt":
            continue
        text = _read(path)
        for m in _INSTRUCTION_REF_RE.finditer(text):
            kind = m.group(1).lower()
            ref_name = m.group(2).strip()
            collection = _FIELD_AGENTS if kind == "agent" else _FIELD_TOOLS
            matched = _match_ref_value(ref_name, disabled[kind], collection)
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
    experimental = True

    def _resolve_channel_caps(
        self, file_path: Path, context: LintContext
    ) -> tuple[
        str | None, str | None, ChannelCapabilities | None, list[LintResult]
    ]:
        manifests, profile_id, channel, ctx_err = (
            resolve_profile_context_checked(context)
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
        if manifests is None or profile_id is None or channel is None:
            return None, None, None, []
        policy = manifests.policies.get(profile_id)
        caps = policy.channels.get(channel) if policy else None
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

        disabled: dict[str, frozenset[str]] = {
            "agent": frozenset(caps.disabled_agents),
            "tool": frozenset(caps.disabled_tools) - CES_PLATFORM_SYSTEM_TOOLS,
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
) -> Iterator[tuple[Path, str, Any]]:
    for gr_cfg in _iter_guardrail_configs(app_root):
        data = load_config_dict(gr_cfg) or {}
        llm_policy = _get_field(data, _LLM_POLICY_KEYS)
        if isinstance(llm_policy, dict):
            yield (
                gr_cfg,
                "guardrail llmPolicy",
                _extract_model_value(llm_policy),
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
            )


def _iter_modality_config_slots(
    tool_cfg: Path, cfg: Any
) -> Iterator[tuple[Path, str, Any]]:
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
            )


def _iter_data_store_model_slots(
    app_root: Path,
) -> Iterator[tuple[Path, str, Any]]:
    for _, tool_cfg in iter_category_manifests(app_root, _FIELD_TOOLS):
        ds = _get_field(load_config_dict(tool_cfg) or {}, _DATA_STORE_TOOL_KEYS)
        if not isinstance(ds, dict):
            continue
        modality_configs = _get_field(ds, _MODALITY_CONFIGS_KEYS)
        if not isinstance(modality_configs, list):
            continue
        for cfg in modality_configs:
            yield from _iter_modality_config_slots(tool_cfg, cfg)


def _model_slots(app_root: Path) -> Iterator[tuple[Path, str, Any]]:
    """Yields (file, slot, model_value) for CES-applied slots."""
    app_cfg = _find_app_config(app_root)
    if app_cfg is not None:
        yield (
            app_cfg,
            "app modelSettings",
            _extract_model_value(load_config_dict(app_cfg) or {}),
        )
    for agent_name, agent_cfg in iter_category_manifests(
        app_root, _FIELD_AGENTS
    ):
        yield (
            agent_cfg,
            f"agent '{agent_name}' modelSettings",
            _extract_model_value(load_config_dict(agent_cfg) or {}),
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
    experimental = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []
        for path, slot, model in _model_slots(app_root):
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
                model.strip().lower() in _MODEL_ALIASES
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


def _short_agent_id(ref: str) -> str:
    if "/agents/" in ref:
        return ref.rsplit("/agents/", 1)[-1]
    return ref.removeprefix("agents/")


def _resolve_agent_ref(ref: str, aliases: Mapping[str, str]) -> str | None:
    stripped = ref.strip()
    return aliases.get(stripped) or aliases.get(_short_agent_id(stripped))


def _register_agent_aliases(
    agent_key: str, cfg: Mapping[str, Any], aliases: dict[str, str]
) -> None:
    aliases[agent_key] = agent_key
    disp = _get_field(cfg, _DISPLAY_NAME_KEYS)
    if isinstance(disp, str) and disp.strip():
        aliases.setdefault(disp.strip(), agent_key)
    name = cfg.get("name")
    if not isinstance(name, str) or not name.strip():
        return
    clean_name = name.strip()
    aliases.setdefault(clean_name, agent_key)
    short = _short_agent_id(clean_name)
    if short:
        aliases.setdefault(short, agent_key)


def _collect_transfer_rule_refs(cfg: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    for rules_key, child_key in _TRANSFER_RULE_KEYS:
        rules = cfg.get(rules_key)
        if not isinstance(rules, list):
            continue
        targets = (
            item.get(child_key) for item in rules if isinstance(item, dict)
        )
        refs.extend(
            t.strip() for t in targets if isinstance(t, str) and t.strip()
        )
    return refs


def _collect_agent_outgoing_refs(cfg: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    children = _get_field(cfg, _CHILD_AGENT_KEYS)
    if isinstance(children, list):
        refs.extend(
            item.strip()
            for item in children
            if isinstance(item, str) and item.strip()
        )
    refs.extend(_collect_transfer_rule_refs(cfg))
    return refs


def _build_agent_graph_index(
    manifests: list[tuple[str, Path]],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    aliases: dict[str, str] = {}
    outgoing: dict[str, list[str]] = {}
    for agent_key, agent_cfg in manifests:
        cfg = load_config_dict(agent_cfg) or {}
        _register_agent_aliases(agent_key, cfg, aliases)
        outgoing[agent_key] = _collect_agent_outgoing_refs(cfg)
    return aliases, outgoing


def _reachable_agents(
    root_canonical: str,
    outgoing: Mapping[str, list[str]],
    aliases: Mapping[str, str],
) -> set[str]:
    reachable = {root_canonical}
    queue: deque[str] = deque([root_canonical])
    while queue:
        current = queue.popleft()
        for ref in outgoing.get(current, ()):
            target = _resolve_agent_ref(ref, aliases)
            if target is not None and target not in reachable:
                reachable.add(target)
                queue.append(target)
    return reachable


@rule("structure")
class UnreachableAgent(Rule):
    """P006: every agent under agents/ should be reachable from rootAgent."""

    id = "P006"
    target = "app_config"
    name = "unreachable-agent"
    description = (
        "Every agent under agents/ should be reachable from app.json "
        "rootAgent via childAgents or transferRules (catches agents orphaned "
        "after pruning)."
    )
    default_severity = Severity.WARNING
    experimental = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_data = load_config_dict(file_path, content) or {}
        root_ref = _get_field(app_data, _ROOT_AGENT_KEYS)
        if not isinstance(root_ref, str) or not root_ref.strip():
            return []
        app_root = context.app_root or file_path.parent
        manifests = list(iter_category_manifests(app_root, _FIELD_AGENTS))
        if not manifests:
            return []

        aliases, outgoing = _build_agent_graph_index(manifests)
        root_canonical = _resolve_agent_ref(root_ref, aliases)
        if root_canonical is None:
            return []

        reachable = _reachable_agents(root_canonical, outgoing, aliases)
        return [
            self.make_result(
                file=_rel(agent_cfg, context),
                message=(
                    f"Agent '{agent_key}' is not reachable from rootAgent "
                    f"'{root_ref}' (possibly orphaned after pruning)."
                ),
                fix=(
                    "Reference it from a reachable agent's "
                    "childAgents/transferRules, or add it to disabled_agents "
                    "in channel_policy.yaml."
                ),
            )
            for agent_key, agent_cfg in sorted(manifests, key=lambda m: m[0])
            if agent_key not in reachable
        ]
