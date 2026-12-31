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
from cxas_scrapi.build.forbidden_tokens_guardrail import (
    FORBIDDEN_TOKENS_GUARDRAIL_REL,
    resolved_forbidden_tokens,
)
from cxas_scrapi.build.template_engine import find_unrendered_conditionals
from cxas_scrapi.build.tokens import find_dangling_tokens
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME, is_build_output
from cxas_scrapi.utils.app_layout import (
    AGENTS_DIRNAME,
    FIELD_MODEL,
    TOOLS_DIRNAME,
    find_app_config,
    iter_data_store_model_holders,
    iter_guardrail_configs,
    iter_guardrail_model_holders,
)
from cxas_scrapi.utils.lint_rules.profile_context import (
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
    MODEL_SETTINGS_KEYS,
    iter_category_manifests,
    load_config_dict,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from pathlib import Path

    from cxas_scrapi.build.manifests import Manifests, ProfileIdentity

__all__ = [
    "AgentToolCountCap",
    "BrandTokenLeak",
    "PinnedGaModels",
    "PrunedResourcesAbsent",
    "UnreachableAgent",
    "UnresolvedBuildTags",
    "resolve_profile_context_checked",
]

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


def _app_rel_posix(path: Path, app_root_res: Path) -> str | None:
    try:
        return path.resolve().relative_to(app_root_res).as_posix()
    except ValueError:
        return None


def _scan_file_for_brand_leaks(
    rule_obj: Rule,
    path: Path,
    profile_id: str,
    patterns: Mapping[str, re.Pattern[str]],
    context: LintContext,
) -> list[LintResult]:
    strings = extract_file_strings(path)
    results: list[LintResult] = []
    for tok, pat in patterns.items():
        hit = _find_token(pat, strings)
        if hit is not None:
            found, line = hit
            results.append(
                rule_obj.make_result(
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


def _build_brand_leak_patterns(
    profile: ProfileIdentity, manifests: Manifests
) -> dict[str, re.Pattern[str]]:
    sister_tokens = {
        val
        for _, val in collect_foreign_identity_tokens(
            profile, manifests.profiles, case_insensitive_exempt=True
        )
    }
    explicit_tokens = {t for t in profile.lint.forbidden_tokens if t.strip()}
    tokens = sister_tokens | explicit_tokens
    return {tok: _compile_token_pattern(tok) for tok in sorted(tokens)}


def _scan_app_for_brand_leaks(
    rule_obj: Rule,
    app_root: Path,
    profile_id: str,
    patterns: Mapping[str, re.Pattern[str]],
    context: LintContext,
    *,
    skip_rel: str | None,
) -> list[LintResult]:
    app_root_res = app_root.resolve()
    results: list[LintResult] = []
    for path in iter_app_text_files(app_root, include_python=True):
        if (
            skip_rel is not None
            and _app_rel_posix(path, app_root_res) == skip_rel
        ):
            continue
        results.extend(
            _scan_file_for_brand_leaks(
                rule_obj, path, profile_id, patterns, context
            )
        )
    return results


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
        patterns = _build_brand_leak_patterns(profile, manifests)
        if not patterns:
            return []
        app_root = context.app_root or file_path.parent
        skip_rel = (
            FORBIDDEN_TOKENS_GUARDRAIL_REL.as_posix()
            if resolved_forbidden_tokens(profile)
            else None
        )
        return _scan_app_for_brand_leaks(
            self, app_root, profile_id, patterns, context, skip_rel=skip_rel
        )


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


def _iter_holder_models(holder: Any) -> Iterator[Any]:
    if not isinstance(holder, dict):
        return
    for ms_key in MODEL_SETTINGS_KEYS:
        ms = holder.get(ms_key)
        if isinstance(ms, dict) and FIELD_MODEL in ms:
            yield ms[FIELD_MODEL]


def _iter_nested_model_slots(
    paths: Iterable[Path],
    holders_of: Callable[
        [Mapping[str, Any]], Iterator[tuple[str, dict[str, Any]]]
    ],
) -> Iterator[tuple[Path, str, Any]]:
    for cfg_path in paths:
        for label, holder in holders_of(load_config_dict(cfg_path) or {}):
            for model in _iter_holder_models(holder):
                yield cfg_path, label, model


def _model_slots(app_root: Path) -> Iterator[tuple[Path, str, Any]]:
    """Yields (file, slot, model_value) for CES-applied slots."""
    app_cfg = find_app_config(app_root)
    if app_cfg is not None:
        for model in _iter_holder_models(load_config_dict(app_cfg) or {}):
            yield app_cfg, "app modelSettings", model
    for agent_name, agent_cfg in iter_category_manifests(
        app_root, AGENTS_DIRNAME
    ):
        for model in _iter_holder_models(load_config_dict(agent_cfg) or {}):
            yield agent_cfg, f"agent '{agent_name}' modelSettings", model
    yield from _iter_nested_model_slots(
        iter_guardrail_configs(app_root), iter_guardrail_model_holders
    )
    yield from _iter_nested_model_slots(
        (p for _, p in iter_category_manifests(app_root, TOOLS_DIRNAME)),
        iter_data_store_model_holders,
    )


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
                            "Pin via `models.{agent,guardrail,data_store}` "
                            "or `models.default.{agent,guardrail,data_store}`, "
                            "set `modelSettings.model` to a concrete GA model, "
                            "or remove it to use the CES default."
                        ),
                    )
                )
        return results
