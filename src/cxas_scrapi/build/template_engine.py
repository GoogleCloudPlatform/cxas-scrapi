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
    build_token_replacements,
    substitute_tokens,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from cxas_scrapi.build.manifests import (
        ChannelPolicy,
        ProfileIdentity,
    )

__all__ = [
    "AGENTS_DIR",
    "DYNAMIC_COND_KINDS",
    "IDENTITY_COND_ERROR_TEMPLATE",
    "TOOLS_DIR",
    "BuildRenderer",
    "ConditionalSyntaxError",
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
_MALFORMED_COND_RE = re.compile(r"\{@(?:start|end)(?![a-z])[^\r\n}]*\}?")
_MENTION_RE = re.compile(r"\{@(AGENT|TOOL):\s*([^}]+?)\s*\}")
DYNAMIC_COND_KINDS = frozenset({"AgentEnabled", "ToolEnabled"})
IDENTITY_COND_ERROR_TEMPLATE = (
    "Conditional tag kind '{}' is not allowed inside resource identity fields "
    "(displayName/name) or mapping keys; use Channel or Profile "
    "conditionals instead."
)


class ConditionalSyntaxError(BuildError):
    """Raised for malformed, unknown, or disallowed conditional tags."""


def _always_true(_: str) -> bool:
    return True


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
    found.extend(m.group(0) for m in _MALFORMED_COND_RE.finditer(residual))
    return found


@dataclass(frozen=True)
class BuildRenderer:
    """Evaluates build-time conditional blocks, then ``@@...@@`` tokens."""

    profile_id: str
    channel: str
    replacements: dict[str, str]
    env_templates: dict[str, str]
    disabled_agents: frozenset[str] = frozenset()
    disabled_tools: frozenset[str] = frozenset()
    agent_pred: Callable[[str], bool] = _always_true
    tool_pred: Callable[[str], bool] = _always_true
    allow_resource_conditionals: bool = True
    app_resource_name: str | None = None

    @classmethod
    def from_context(
        cls,
        p: ProfileIdentity,
        pol: ChannelPolicy,
        env_vars: Mapping[str, Any],
        channel: str,
        env: str,
        *,
        allow_resource_conditionals: bool = True,
        app_resource_name: str | None = None,
        literal_env_vars: Mapping[str, Any] | None = None,
    ) -> BuildRenderer:
        reps, tpls = build_token_replacements(
            p, pol, env_vars, channel, env, literal_env_vars=literal_env_vars
        )
        return cls(
            profile_id=p.profile_id,
            channel=channel,
            replacements=reps,
            env_templates=tpls,
            allow_resource_conditionals=allow_resource_conditionals,
            app_resource_name=app_resource_name,
        )

    def with_predicates(
        self,
        agent_pred: Callable[[str], bool],
        tool_pred: Callable[[str], bool],
    ) -> BuildRenderer:
        """Return a copy with custom ``AgentEnabled``/``ToolEnabled`` probes."""
        return replace(
            self,
            agent_pred=agent_pred,
            tool_pred=tool_pred,
            allow_resource_conditionals=True,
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

    def substitute_tokens(self, text: str) -> str:
        """Substitute ``@@...@@`` placeholders in ``text``."""
        return substitute_tokens(text, self.replacements, self.env_templates)

    def _eval_cond(self, kind: str, arg: str) -> bool:
        if not self.allow_resource_conditionals and kind in DYNAMIC_COND_KINDS:
            raise ConditionalSyntaxError(
                IDENTITY_COND_ERROR_TEMPLATE.format(kind)
            )
        match kind:
            case "Channel":
                return arg == self.channel
            case "Profile":
                return arg == self.profile_id
            case "AgentEnabled":
                return self.agent_pred(arg)
            case "ToolEnabled":
                return self.tool_pred(arg)
            case _:
                raise ConditionalSyntaxError(
                    f"Unknown conditional tag kind: {kind}"
                )

    def _apply_cond_tag(
        self,
        match: re.Match[str],
        error_msg: str,
        stack: list[_CondFrame],
    ) -> None:
        action, kind, arg = match.group(1), match.group(2), match.group(3)
        if action == "start":
            stack.append((kind, arg, self._eval_cond(kind, arg)))
            return
        if not stack or stack[-1][0] != kind or stack[-1][1] != arg:
            raise ConditionalSyntaxError(error_msg)
        stack.pop()

    def _process_inline_conditionals(
        self, line: str, line_no: int, marks: list[tuple[int, str]]
    ) -> str:
        inline_stack: list[_CondFrame] = []
        parts: list[str] = []
        pos = width = 0
        for match in TAG_RE.finditer(line):
            if match.group(2) == MODALITY_KIND:
                continue
            if all(item[2] for item in inline_stack):
                parts.append(line[pos : match.start()])
                width += len(parts[-1])
                if match[2] in DYNAMIC_COND_KINDS:
                    marks.append((width, match[2]))
            pos = match.end()
            err = (
                f"Line {line_no}: Unbalanced or overlapping inline "
                f"conditional tag {match.group(0)}."
            )
            self._apply_cond_tag(match, err, inline_stack)
        if inline_stack:
            unclosed = [f"{{@start{k}_{a}}}" for k, a, _ in inline_stack]
            raise ConditionalSyntaxError(
                f"Line {line_no}: Unbalanced inline conditional tag(s): "
                f"{unclosed}"
            )
        parts.append(line[pos:])
        return "".join(parts)

    def _eval_line(
        self,
        idx: int,
        line: str,
        stack: list[_CondFrame],
        marks: list[tuple[int, str]],
    ) -> str | None:
        outer_active = all(item[2] for item in stack)
        if not has_conditional_markers(line):
            return line if outer_active else None
        stripped = line.strip()
        match = TAG_RE.fullmatch(stripped)
        if match is not None and match.group(2) != MODALITY_KIND:
            err = (
                f"Line {idx}: Unbalanced or mismatched conditional tag "
                f"{stripped}."
            )
            self._apply_cond_tag(match, err, stack)
            return None
        if _MALFORMED_COND_RE.search(TAG_RE.sub("", line)):
            raise ConditionalSyntaxError(
                f"Line {idx}: Malformed conditional tag on line: {stripped!r}."
            )
        rendered = self._process_inline_conditionals(line, idx, marks)
        return rendered if outer_active else None

    def eval_conditional_blocks(
        self,
        content: str,
        *,
        dynamic_offsets: list[tuple[int, str]] | None = None,
    ) -> str:
        """Evaluate blocks, optionally tracking inline resource tags."""
        if not has_conditional_markers(content):
            return content
        out_lines: list[str] = []
        stack: list[_CondFrame] = []
        offset = 0
        for idx, line in enumerate(content.split("\n"), start=1):
            marks: list[tuple[int, str]] = []
            rendered = self._eval_line(idx, line, stack, marks)
            if rendered is not None:
                out_lines.append(rendered)
                if dynamic_offsets is not None:
                    dynamic_offsets.extend(
                        (offset + col, kind) for col, kind in marks
                    )
                    offset += len(rendered) + 1
        if stack:
            unclosed = [f"{{@start{k}_{a}}}" for k, a, _ in stack]
            raise ConditionalSyntaxError(
                f"Unbalanced conditional tags remain: {unclosed}"
            )
        return "\n".join(out_lines)

    def render_string(self, text: str) -> str:
        """Evaluate conditional blocks, then substitute ``@@...@@`` tokens."""
        return self.substitute_tokens(self.eval_conditional_blocks(text))

    def _render_key(self, key: Any) -> Any:
        if not isinstance(key, str):
            return key
        if not has_conditional_markers(key):
            return self.render_string(key)
        # AgentEnabled/ToolEnabled are never allowed inside mapping keys.
        key_renderer = replace(self, allow_resource_conditionals=False)
        try:
            return key_renderer.render_string(key)
        except ConditionalSyntaxError as exc:
            raise ConditionalSyntaxError(f"Mapping key {key!r}: {exc}") from exc

    def _render_mapping(self, mapping: dict[Any, Any]) -> dict[Any, Any]:
        rendered: dict[Any, Any] = {}
        for k, v in mapping.items():
            rk = self._render_key(k)
            if rk in rendered:
                raise BuildError(
                    f"Duplicate key '{rk}' after placeholder substitution."
                )
            rendered[rk] = self.render_data(v)
        return rendered

    def render_data(self, val: Any) -> Any:
        """Render every string (keys and values) inside nested config data."""
        if isinstance(val, dict):
            return self._render_mapping(val)
        if isinstance(val, list):
            return [self.render_data(item) for item in val]
        return self.render_string(val) if isinstance(val, str) else val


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
