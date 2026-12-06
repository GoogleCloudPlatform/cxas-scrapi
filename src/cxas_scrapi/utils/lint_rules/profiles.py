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
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.tokens import (
    MODALITY_KIND,
    TAG_RE,
    find_dangling_tokens,
)
from cxas_scrapi.utils.app_layout import (
    AGENTS_DIRNAME,
    CHILD_AGENT_LIST_KEYS,
    FIELD_MODEL,
    ROOT_AGENT_KEYS,
    TOOLS_DIRNAME,
    TRANSFER_RULE_KEYS,
    find_app_config,
    iter_data_store_model_holders,
    iter_guardrail_configs,
    iter_guardrail_model_holders,
)
from cxas_scrapi.utils.lint_rules.pruned_refs import (
    check_pruned_resources,
    iter_app_text_files,
    line_of,
    read_text_safe,
)
from cxas_scrapi.utils.linter import (
    CES_PLATFORM_SYSTEM_TOOLS,
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
)
from cxas_scrapi.utils.profile_context import (
    read_deployment_metadata,
    resolve_profile_context_checked,
)
from cxas_scrapi.utils.yaml_utils import (
    DISPLAY_NAME_KEYS,
    MODEL_SETTINGS_KEYS,
    get_field,
    iter_category_manifests,
    load_config_dict,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from cxas_scrapi.build.manifests import ChannelCapabilities

# Model values CES does not treat as a pinned GA model.
_MODEL_ALIASES: frozenset[str] = frozenset({"default", "latest", "auto"})
_DEPRECATED_MODEL_RE = re.compile(r"gemini-(?:1\.|2\.0|2\.5)", re.IGNORECASE)

__all__ = [
    "AgentToolCountCap",
    "BrandTokenLeak",
    "PinnedGaModels",
    "PrunedResourcesAbsent",
    "UnreachableAgent",
    "UnresolvedBuildTags",
    "read_deployment_metadata",
    "resolve_profile_context_checked",
]


def _rel(path: Path, context: LintContext) -> str:
    try:
        return str(path.relative_to(context.project_root))
    except ValueError:
        return str(path)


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
        for path in iter_app_text_files(app_root):
            text = read_text_safe(path)
            for tok, pat in patterns.items():
                m = pat.search(text)
                if m:
                    results.append(
                        self.make_result(
                            file=_rel(path, context),
                            line=line_of(text, m.start()),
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
            app_root, AGENTS_DIRNAME
        ):
            tools = (load_config_dict(agent_cfg) or {}).get(TOOLS_DIRNAME)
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
        for path in iter_app_text_files(app_root):
            rel_path = _rel(path, context)
            lines = read_text_safe(path).splitlines()
            for line_no, line in enumerate(lines, 1):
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

        check_pruned_resources(app_root, profile_id, channel, disabled, _flag)
        return results


def _extract_model_values(holder: Any) -> Iterator[Any]:
    if not isinstance(holder, dict):
        return
    for key in MODEL_SETTINGS_KEYS:
        ms = holder.get(key)
        if isinstance(ms, dict) and FIELD_MODEL in ms:
            yield ms[FIELD_MODEL]


def _iter_guardrail_model_slots(
    app_root: Path,
) -> Iterator[tuple[Path, str, Any]]:
    for gr_cfg in iter_guardrail_configs(app_root):
        for slot, holder in iter_guardrail_model_holders(
            load_config_dict(gr_cfg) or {}
        ):
            for model in _extract_model_values(holder):
                yield gr_cfg, slot, model


def _iter_data_store_model_slots(
    app_root: Path,
) -> Iterator[tuple[Path, str, Any]]:
    for _, tool_cfg in iter_category_manifests(app_root, TOOLS_DIRNAME):
        for slot, holder in iter_data_store_model_holders(
            load_config_dict(tool_cfg) or {}
        ):
            for model in _extract_model_values(holder):
                yield tool_cfg, slot, model


def _model_slots(app_root: Path) -> Iterator[tuple[Path, str, Any]]:
    """Yields (file, slot, model_value) for CES-applied slots."""
    app_cfg = find_app_config(app_root)
    if app_cfg is not None:
        for model in _extract_model_values(load_config_dict(app_cfg) or {}):
            yield app_cfg, "app modelSettings", model
    for agent_name, agent_cfg in iter_category_manifests(
        app_root, AGENTS_DIRNAME
    ):
        for model in _extract_model_values(load_config_dict(agent_cfg) or {}):
            yield agent_cfg, f"agent '{agent_name}' modelSettings", model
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
    disp = get_field(cfg, DISPLAY_NAME_KEYS)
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
    for rules_key, child_key in TRANSFER_RULE_KEYS:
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
    children = get_field(cfg, CHILD_AGENT_LIST_KEYS)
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
        root_ref = get_field(app_data, ROOT_AGENT_KEYS)
        if not isinstance(root_ref, str) or not root_ref.strip():
            return []
        app_root = context.app_root or file_path.parent
        manifests = list(iter_category_manifests(app_root, AGENTS_DIRNAME))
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
