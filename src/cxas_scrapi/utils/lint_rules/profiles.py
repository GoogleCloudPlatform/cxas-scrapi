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

These rules validate apps built by ``cxas build``. P001 and P004 use build
profile context: profile, channel, and environment are read from the bundle's
``deployments/*.yaml`` unless overridden via ``cxas lint --profile/--channel``;
manifests are resolved in order:
1. explicit ``--manifests-dir``,
2. ``envs/<name>/config.yaml`` (or ``envs/.local/<name>.yaml``)
   ``distributions:`` via ``load_env`` + ``load_manifests_for_env``,
3. ``manifests/profiles/`` under the app, project root, or nearest ancestor.

Without profile context (and when no explicit ``--manifests-dir``,
``--profile``, or ``--channel`` was supplied), P001 and P004 skip cleanly. P004
and P006 live in ``profile_pruning.py`` and are imported here so
``build_registry()`` registers all six rules when
``CXAS_EXPERIMENTAL_PROFILES=1``.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.brand_variables import (
    collect_foreign_identity_tokens,
    extract_file_strings,
)
from cxas_scrapi.build.template_engine import find_unrendered_conditionals
from cxas_scrapi.build.tokens import find_dangling_tokens
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME, is_build_output
from cxas_scrapi.utils.lint_rules.profile_context import (
    FIELD_AGENTS,
    FIELD_DISABLED,
    FIELD_MODEL,
    FIELD_TOOLS,
    find_app_config,
    find_resource_config,
    is_flat_config,
    iter_app_text_files,
    line_of,
    read_deployment_metadata,
    read_text_safe,
    rel_path,
    resolve_profile_context_checked,
)
from cxas_scrapi.utils.lint_rules.profile_pruning import (
    PrunedResourcesAbsent,
    UnreachableAgent,
)
from cxas_scrapi.utils.linter import (
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
)
from cxas_scrapi.utils.yaml_utils import (
    CONFIG_EXTENSIONS,
    DATA_STORE_SUBCONFIG_KEYS,
    DATA_STORE_TOOL_KEYS,
    LLM_POLICY_KEYS,
    MODALITY_CONFIGS_KEYS,
    MODEL_SETTINGS_KEYS,
    get_field,
    iter_category_manifests,
    load_config_dict,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

__all__ = [
    "AgentToolCountCap",
    "BrandTokenLeak",
    "PinnedGaModels",
    "PrunedResourcesAbsent",
    "UnreachableAgent",
    "UnresolvedBuildTags",
    "resolve_profile_context_checked",
]

_LLM_PROMPT_SECURITY_KEYS: tuple[str, str] = (
    "llmPromptSecurity",
    "llm_prompt_security",
)
_CUSTOM_POLICY_KEYS: tuple[str, str] = ("customPolicy", "custom_policy")
_MODALITY_TYPE_KEYS: tuple[str, str] = ("modalityType", "modality_type")

# Latin, Greek, and Cyrillic only: CJK/kana/Hangul text has no word spaces.
_IDENT_CHAR = r"[0-9A-Za-z_\u00C0-\u024F\u0370-\u052F\u1E00-\u1FFF]"

# Model values CES does not treat as a pinned GA model.
_MODEL_ALIASES: frozenset[str] = frozenset({"default", "latest", "auto"})
_DEPRECATED_MODEL_RE = re.compile(r"gemini-(?:1\.|2\.0)", re.IGNORECASE)


def _compile_token_pattern(tok: str) -> re.Pattern[str]:
    pre = rf"(?<!{_IDENT_CHAR})" if re.match(_IDENT_CHAR, tok) else ""
    post = rf"(?!{_IDENT_CHAR})" if re.search(rf"{_IDENT_CHAR}\Z", tok) else ""
    return re.compile(f"{pre}{re.escape(tok)}{post}", re.IGNORECASE)


def _find_token(
    pattern: re.Pattern[str], strings: list[str]
) -> tuple[str, int | None] | None:
    """Return ``(matched_text, line)`` for the first match in ``strings``.

    ``strings`` is ``extract_file_strings`` output: the line is only known for
    a match in the raw text (first entry), not in a parsed config string.
    """
    for idx, text in enumerate(strings):
        m = pattern.search(text)
        if m:
            return m.group(0), line_of(text, m.start()) if idx == 0 else None
    return None


def _iter_guardrail_dir_configs(entry: Path) -> Iterator[Path]:
    preferred = find_resource_config(entry)
    if preferred is not None:
        yield preferred
        return
    for path in sorted(entry.iterdir()):
        if (
            not path.name.startswith(".")
            and path.is_file()
            and path.suffix.lower() in CONFIG_EXTENSIONS
        ):
            yield path


def _iter_guardrail_configs(app_root: Path) -> Iterator[Path]:
    """Yield guardrail config files under ``app_root/guardrails/``."""
    base = app_root / "guardrails"
    if not base.is_dir():
        return
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if is_flat_config(entry):
            yield entry
        elif entry.is_dir():
            yield from _iter_guardrail_dir_configs(entry)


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
        "Built app must not contain a sister profile's identity value "
        "(display_name, legal_entity, assistant_title, urls) or a token "
        "from this profile's lint.forbidden_tokens."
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
                    file=rel_path(file_path, context),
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
        sister_tokens = {
            val
            for _, val in collect_foreign_identity_tokens(
                profile, manifests.profiles, case_insensitive_exempt=True
            )
        }
        explicit_tokens = {
            t for t in profile.lint.forbidden_tokens if t.strip()
        }
        tokens = sister_tokens | explicit_tokens
        if not tokens:
            return []
        patterns = {tok: _compile_token_pattern(tok) for tok in sorted(tokens)}
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []
        for path in iter_app_text_files(app_root, include_python=True):
            strings = extract_file_strings(path)
            for tok, pat in patterns.items():
                hit = _find_token(pat, strings)
                if hit is not None:
                    found, line = hit
                    results.append(
                        self.make_result(
                            file=rel_path(path, context),
                            line=line,
                            message=(
                                f"Profile '{profile_id}' app contains "
                                f"forbidden token '{tok}' "
                                f"(found '{found}')."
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
            app_root, FIELD_AGENTS
        ):
            tools = (load_config_dict(agent_cfg) or {}).get(FIELD_TOOLS)
            if isinstance(tools, list) and len(tools) > max_tools:
                results.append(
                    self.make_result(
                        file=rel_path(agent_cfg, context),
                        message=(
                            f"Agent '{agent_name}' references "
                            f"{len(tools)} tools (cap {max_tools})."
                        ),
                        fix="Split the agent or move tools into toolsets.",
                    )
                )
        return results


def _is_built_or_profile_target(app_root: Path, context: LintContext) -> bool:
    if (
        is_build_output(app_root)
        or (app_root / BUILD_MANIFEST_FILENAME).is_file()
        or context.manifests_dir is not None
        or context.profile_id is not None
        or context.channel is not None
    ):
        return True
    return read_deployment_metadata(app_root).profile_id is not None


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
        if not _is_built_or_profile_target(app_root, context):
            return []
        results: list[LintResult] = []
        for path in iter_app_text_files(app_root, include_python=False):
            rel = rel_path(path, context)
            for line_no, line in enumerate(
                read_text_safe(path).splitlines(), 1
            ):
                for tok in find_dangling_tokens(line):
                    closed = tok.endswith("@@") and len(tok) > 4
                    results.append(
                        self.make_result(
                            file=rel,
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
                for tag in find_unrendered_conditionals(line):
                    results.append(
                        self.make_result(
                            file=rel,
                            line=line_no,
                            message=f"Unresolved build tag '{tag}'.",
                            fix=(
                                "Rebuild with `cxas build` and declare the "
                                "value in the build manifests."
                            ),
                        )
                    )
        return results


def _extract_model_value(holder: Any) -> Any:
    if not isinstance(holder, dict):
        return None
    ms = get_field(holder, MODEL_SETTINGS_KEYS)
    if not isinstance(ms, dict):
        return None
    return ms.get(FIELD_MODEL)


def _iter_guardrail_model_slots(
    app_root: Path,
) -> Iterator[tuple[Path, str, Any]]:
    for gr_cfg in _iter_guardrail_configs(app_root):
        data = load_config_dict(gr_cfg) or {}
        sec = get_field(data, _LLM_PROMPT_SECURITY_KEYS)
        custom = (
            get_field(sec, _CUSTOM_POLICY_KEYS)
            if isinstance(sec, dict)
            else None
        )
        for label, policy in (
            ("guardrail llmPolicy", get_field(data, LLM_POLICY_KEYS)),
            ("guardrail llmPromptSecurity.customPolicy", custom),
        ):
            if isinstance(policy, dict):
                yield gr_cfg, label, _extract_model_value(policy)


def _iter_modality_config_slots(
    tool_cfg: Path, cfg: Any
) -> Iterator[tuple[Path, str, Any]]:
    if not isinstance(cfg, dict):
        return
    modality = get_field(cfg, _MODALITY_TYPE_KEYS) or "?"
    for key_pair in DATA_STORE_SUBCONFIG_KEYS:
        sub = get_field(cfg, key_pair)
        if isinstance(sub, dict) and sub.get(FIELD_DISABLED) is not True:
            yield (
                tool_cfg,
                f"data store {modality} {key_pair[0]}",
                _extract_model_value(sub),
            )


def _iter_data_store_model_slots(
    app_root: Path,
) -> Iterator[tuple[Path, str, Any]]:
    for _, tool_cfg in iter_category_manifests(app_root, FIELD_TOOLS):
        ds = get_field(load_config_dict(tool_cfg) or {}, DATA_STORE_TOOL_KEYS)
        if not isinstance(ds, dict):
            continue
        modality_configs = get_field(ds, MODALITY_CONFIGS_KEYS)
        if not isinstance(modality_configs, list):
            continue
        for cfg in modality_configs:
            yield from _iter_modality_config_slots(tool_cfg, cfg)


def _model_slots(app_root: Path) -> Iterator[tuple[Path, str, Any]]:
    """Yields (file, slot, model_value) for CES-applied slots."""
    app_cfg = find_app_config(app_root)
    if app_cfg is not None:
        yield (
            app_cfg,
            "app modelSettings",
            _extract_model_value(load_config_dict(app_cfg) or {}),
        )
    for agent_name, agent_cfg in iter_category_manifests(
        app_root, FIELD_AGENTS
    ):
        yield (
            agent_cfg,
            f"agent '{agent_name}' modelSettings",
            _extract_model_value(load_config_dict(agent_cfg) or {}),
        )
    yield from _iter_guardrail_model_slots(app_root)
    yield from _iter_data_store_model_slots(app_root)


def _model_slot_problem(slot: str, model: Any) -> str | None:
    if not isinstance(model, str) or not model.strip():
        return f"{slot}: model must be a non-empty string, got {model!r}"
    if model.strip().lower() in _MODEL_ALIASES or "latest" in model.lower():
        return f"{slot}: '{model}' is an alias, pin a GA model"
    if _DEPRECATED_MODEL_RE.search(model):
        return f"{slot}: '{model}' is a deprecated model"
    return None


@rule("structure")
class PinnedGaModels(Rule):
    """P005: CES-applied model slots must be pinned to non-deprecated models."""

    id = "P005"
    target = "app_config"
    name = "pinned-ga-models"
    description = (
        "Explicit agent, LLM guardrail, and data-store rewriter/summarizer "
        "models must not be an alias (default/latest/auto) or a deprecated "
        "gemini-1.x/2.0 model."
    )
    default_severity = Severity.ERROR
    experimental = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_root = context.app_root or file_path.parent
        results: list[LintResult] = []
        for path, slot, model in _model_slots(app_root):
            if model is None:
                # No explicit model: CES applies its own default. Not flagged
                # so plain apps keep linting clean; pin via env models.default.
                continue
            problem = _model_slot_problem(slot, model)
            if problem:
                results.append(
                    self.make_result(
                        file=rel_path(path, context),
                        message=problem + ".",
                        fix=(
                            "Set `modelSettings.model` directly to a concrete "
                            "GA model, or remove it to inherit "
                            "`models.default.{agent,guardrail,data_store}` "
                            "(or the CES default)."
                        ),
                    )
                )
        return results
