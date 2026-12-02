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

"""Conditional-block template engine layered on top of token rendering."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeAlias

from cxas_scrapi.build.tokens import (
    MODALITY_KIND,
    TAG_RE,
    BuildError,
    TokenRenderer,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cxas_scrapi.build.manifests import (
        ChannelPolicy,
        EnvManifest,
        ProfileIdentity,
    )

__all__ = [
    "AGENTS_DIR",
    "DYNAMIC_COND_KINDS",
    "IDENTITY_COND_ERROR_TEMPLATE",
    "TOOLS_DIR",
    "BuildRenderer",
    "ConditionalSyntaxError",
    "RenderResult",
    "collect_pruned_mentions",
    "find_unrendered_conditionals",
    "has_conditional_markers",
    "matches_resource_ref",
]

_CondFrame: TypeAlias = tuple[str, str, bool]

AGENTS_DIR = "agents"
TOOLS_DIR = "tools"
_COND_START = "{@start"
_COND_END = "{@end"
_MALFORMED_COND_RE = re.compile(r"\{@(?:start|end)[^\r\n}]*\}?")
_MENTION_RE = re.compile(r"\{@(AGENT|TOOL):\s*([^}]+?)\s*\}")
DYNAMIC_COND_KINDS = frozenset({"AgentEnabled", "ToolEnabled"})
IDENTITY_COND_ERROR_TEMPLATE = (
    "Conditional tag kind '{}' is not allowed inside resource identity fields "
    "(displayName/name); use Channel or Profile conditionals instead."
)


class ConditionalSyntaxError(BuildError):
    """Raised for malformed, unknown, or disallowed conditional tags."""


@dataclass(frozen=True)
class RenderResult:
    """Result of rendering nested config data with provenance flags."""

    value: Any
    cond_kept: bool = False
    tokens_substituted: bool = False


def has_conditional_markers(text: str) -> bool:
    """Return True if ``text`` contains any conditional block delimiter."""
    return _COND_START in text or _COND_END in text


def matches_resource_ref(
    ref: Any,
    names: frozenset[str],
    collection: str,
    *,
    app_resource_name: str | None = None,
) -> bool:
    """Return True if ``ref`` identifies any entry in ``names``."""
    if not isinstance(ref, str) or not names:
        return False
    rel_prefix = f"{collection}/"
    full_prefix = (
        f"{app_resource_name}/{collection}/" if app_resource_name else ""
    )
    return (
        ref in names
        or (
            ref.startswith(rel_prefix) and ref.removeprefix(rel_prefix) in names
        )
        or (
            bool(full_prefix)
            and ref.startswith(full_prefix)
            and ref.removeprefix(full_prefix) in names
        )
    )


def find_unrendered_conditionals(text: str) -> list[str]:
    """Return non-Modality or malformed conditional tags found in ``text``."""
    if not has_conditional_markers(text):
        return []
    found = [
        m.group(0) for m in TAG_RE.finditer(text) if m.group(2) != MODALITY_KIND
    ]
    residual = TAG_RE.sub("", text)
    if has_conditional_markers(residual):
        found.extend(m.group(0) for m in _MALFORMED_COND_RE.finditer(residual))
    return found


@dataclass(frozen=True)
class BuildRenderer(TokenRenderer):
    """Evaluates build-time conditional blocks, then ``@@...@@`` tokens."""

    disabled_agents: frozenset[str]
    disabled_tools: frozenset[str]
    cond_predicates: dict[str, Callable[[str], bool]]
    allow_resource_conditionals: bool = True
    app_resource_name: str | None = None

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
        app_resource_name: str | None = None,
    ) -> BuildRenderer:
        reps, tpls = cls.build_replacements(p, pol, env_m, channel, env)
        preds: dict[str, Callable[[str], bool]] = {
            "Channel": lambda arg: arg == channel,
            "Profile": lambda arg: arg == p.profile_id,
            "AgentEnabled": lambda _: True,
            "ToolEnabled": lambda _: True,
        }
        return cls(
            profile_id=p.profile_id,
            channel=channel,
            replacements=reps,
            env_templates=tpls,
            disabled_agents=frozenset(),
            disabled_tools=frozenset(),
            cond_predicates=preds,
            allow_resource_conditionals=allow_resource_conditionals,
            app_resource_name=app_resource_name,
        )

    def with_predicates(
        self,
        agent_pred: Callable[[str], bool],
        tool_pred: Callable[[str], bool],
    ) -> BuildRenderer:
        """Return a copy with custom ``AgentEnabled``/``ToolEnabled`` probes."""
        preds = {
            **self.cond_predicates,
            "AgentEnabled": agent_pred,
            "ToolEnabled": tool_pred,
        }
        return replace(
            self, cond_predicates=preds, allow_resource_conditionals=True
        )

    def with_disabled(
        self,
        disabled_agents: frozenset[str],
        disabled_tools: frozenset[str],
    ) -> BuildRenderer:
        """Return a copy with resource conditionals derived from pruned IDs."""
        app_name = self.app_resource_name
        return replace(
            self.with_predicates(
                lambda a: (
                    not matches_resource_ref(
                        a,
                        disabled_agents,
                        AGENTS_DIR,
                        app_resource_name=app_name,
                    )
                ),
                lambda t: (
                    not matches_resource_ref(
                        t, disabled_tools, TOOLS_DIR, app_resource_name=app_name
                    )
                ),
            ),
            disabled_agents=disabled_agents,
            disabled_tools=disabled_tools,
        )

    def _eval_cond(self, kind: str, arg: str) -> bool:
        if not self.allow_resource_conditionals and kind in DYNAMIC_COND_KINDS:
            raise ConditionalSyntaxError(
                IDENTITY_COND_ERROR_TEMPLATE.format(kind)
            )
        if kind not in self.cond_predicates:
            raise ConditionalSyntaxError(
                f"Unknown conditional tag kind: {kind}"
            )
        return self.cond_predicates[kind](arg)

    def _apply_cond_tag(
        self,
        match: re.Match[str],
        error_msg: str,
        stack: list[_CondFrame],
        *,
        parent_active: bool,
    ) -> bool:
        action, kind, arg = match.group(1), match.group(2), match.group(3)
        if action == "start":
            active = self._eval_cond(kind, arg)
            stack.append((kind, arg, active))
            return parent_active and active
        if not stack or stack[-1][0] != kind or stack[-1][1] != arg:
            raise ConditionalSyntaxError(error_msg)
        stack.pop()
        return False

    def _process_inline_conditionals(
        self, line: str, line_no: int, outer_active: bool
    ) -> tuple[str, bool]:
        inline_stack: list[_CondFrame] = []
        parts: list[str] = []
        pos = 0
        kept = False
        for match in TAG_RE.finditer(line):
            if match.group(2) == MODALITY_KIND:
                continue
            inline_active = outer_active and all(
                item[2] for item in inline_stack
            )
            if inline_active:
                parts.append(line[pos : match.start()])
            pos = match.end()
            err = (
                f"Line {line_no}: Unbalanced or overlapping inline "
                f"conditional tag {match.group(0)}."
            )
            kept |= self._apply_cond_tag(
                match, err, inline_stack, parent_active=inline_active
            )
        if inline_stack:
            unclosed = [f"{{@start{k}_{a}}}" for k, a, _ in inline_stack]
            raise ConditionalSyntaxError(
                f"Line {line_no}: Unbalanced inline conditional tag(s): "
                f"{unclosed}"
            )
        if not outer_active:
            return "", False
        parts.append(line[pos:])
        return "".join(parts), kept

    def _eval_line(
        self, idx: int, line: str, stack: list[_CondFrame]
    ) -> tuple[str | None, bool]:
        outer_active = all(item[2] for item in stack)
        if not has_conditional_markers(line):
            return (line if outer_active else None), False
        stripped = line.strip()
        match = TAG_RE.fullmatch(stripped)
        if match is not None and match.group(2) != MODALITY_KIND:
            err = (
                f"Line {idx}: Unbalanced or mismatched conditional tag "
                f"{stripped}."
            )
            return None, self._apply_cond_tag(
                match, err, stack, parent_active=outer_active
            )
        if has_conditional_markers(TAG_RE.sub("", line)):
            raise ConditionalSyntaxError(
                f"Line {idx}: Malformed conditional tag on line: {stripped!r}."
            )
        rendered, inline_kept = self._process_inline_conditionals(
            line, idx, outer_active
        )
        return (rendered if outer_active else None), inline_kept

    def eval_conditional_blocks(self, content: str) -> tuple[str, bool]:
        """Evaluate conditional blocks and report if any branch was kept."""
        if not has_conditional_markers(content):
            return content, False
        out_lines: list[str] = []
        stack: list[_CondFrame] = []
        kept = False
        for idx, line in enumerate(content.split("\n"), start=1):
            rendered, line_kept = self._eval_line(idx, line, stack)
            kept |= line_kept
            if rendered is not None:
                out_lines.append(rendered)
        if stack:
            unclosed = [f"{{@start{k}_{a}}}" for k, a, _ in stack]
            raise ConditionalSyntaxError(
                f"Unbalanced conditional tags remain: {unclosed}"
            )
        return "\n".join(out_lines), kept

    def prepare_text(self, text: str) -> str:
        rendered, _ = self.eval_conditional_blocks(text)
        return rendered

    def _render_string_with_status(self, text: str) -> RenderResult:
        prepared, kept = self.eval_conditional_blocks(text)
        rendered = self.substitute_tokens(prepared)
        return RenderResult(rendered, kept, rendered != prepared)

    def _render_mapping_with_status(
        self, mapping: dict[Any, Any]
    ) -> RenderResult:
        rendered: dict[Any, Any] = {}
        kept = False
        tokens = False
        for k, v in mapping.items():
            if isinstance(k, str):
                k_res = self._render_string_with_status(k)
                rk = k_res.value
                kept |= k_res.cond_kept
                tokens |= k_res.tokens_substituted
            else:
                rk = k
            v_res = self.render_data_with_status(v)
            kept |= v_res.cond_kept
            tokens |= v_res.tokens_substituted
            self._put_unique_key(rendered, rk, v_res.value)
        return RenderResult(rendered, kept, tokens)

    def render_data_with_status(self, val: Any) -> RenderResult:
        """Render nested config data and report branch/token provenance."""
        if isinstance(val, dict):
            return self._render_mapping_with_status(val)
        if isinstance(val, list):
            items: list[Any] = []
            kept = False
            tokens = False
            for item in val:
                i_res = self.render_data_with_status(item)
                kept |= i_res.cond_kept
                tokens |= i_res.tokens_substituted
                items.append(i_res.value)
            return RenderResult(items, kept, tokens)
        if isinstance(val, str):
            return self._render_string_with_status(val)
        return RenderResult(val)


def _scan_mentions_in_text(
    text: str, renderer: BuildRenderer, found: set[tuple[str, str]]
) -> None:
    if "{@" not in text:
        return
    disabled_by_tag = {
        "AGENT": ("agent", AGENTS_DIR, renderer.disabled_agents),
        "TOOL": ("tool", TOOLS_DIR, renderer.disabled_tools),
    }
    for match in _MENTION_RE.finditer(text):
        label, collection, disabled = disabled_by_tag[match.group(1)]
        if matches_resource_ref(
            match.group(2),
            disabled,
            collection,
            app_resource_name=renderer.app_resource_name,
        ):
            found.add((label, match.group(2)))


def _walk_data_mentions(
    val: Any, renderer: BuildRenderer, found: set[tuple[str, str]]
) -> None:
    match val:
        case str():
            _scan_mentions_in_text(val, renderer, found)
        case dict():
            for item in val.values():
                _walk_data_mentions(item, renderer, found)
        case list():
            for item in val:
                _walk_data_mentions(item, renderer, found)


def collect_pruned_mentions(
    target: Any, rel_path: Path, renderer: BuildRenderer
) -> list[str]:
    """Warn about ``{@AGENT: ...}`` / ``{@TOOL: ...}`` refs to pruned items."""
    if not (renderer.disabled_agents or renderer.disabled_tools):
        return []
    found: set[tuple[str, str]] = set()
    _walk_data_mentions(target, renderer, found)
    return [
        f"{rel_path} mentions pruned {label} {name}"
        for label, name in sorted(found)
    ]
