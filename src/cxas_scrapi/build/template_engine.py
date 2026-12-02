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
    "DYNAMIC_COND_KINDS",
    "BuildRenderer",
    "collect_pruned_mentions",
    "find_unrendered_conditionals",
    "matches_resource_ref",
]

_CondFrame: TypeAlias = tuple[str, str, bool]
_AnyDict: TypeAlias = dict[Any, Any]
_AnyList: TypeAlias = list[Any]
_DataAndBool: TypeAlias = tuple[Any, bool]

_MENTION_RE = re.compile(r"\{@(AGENT|TOOL):\s*([^}]+?)\s*\}")
DYNAMIC_COND_KINDS = frozenset({"AgentEnabled", "ToolEnabled"})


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
    """Return non-Modality conditional block tags found in ``text``."""
    if "{@start" not in text and "{@end" not in text:
        return []
    return [
        m.group(0) for m in TAG_RE.finditer(text) if m.group(2) != MODALITY_KIND
    ]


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
        *,
        disabled_agents: frozenset[str] | None = None,
        disabled_tools: frozenset[str] | None = None,
    ) -> BuildRenderer:
        da = (
            disabled_agents
            if disabled_agents is not None
            else self.disabled_agents
        )
        dt = (
            disabled_tools
            if disabled_tools is not None
            else self.disabled_tools
        )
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
        if not self.allow_resource_conditionals and kind in DYNAMIC_COND_KINDS:
            raise BuildError(
                f"Conditional tag kind '{kind}' is not allowed inside resource "
                "identity fields (displayName/name) or resource-config block "
                "conditionals; use Channel or Profile conditionals instead."
            )
        if kind not in self.cond_predicates:
            raise BuildError(f"Unknown conditional tag kind: {kind}")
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
            raise BuildError(error_msg)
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
            raise BuildError(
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
        stripped = line.strip()
        outer_active = all(item[2] for item in stack)
        match = TAG_RE.fullmatch(stripped)
        if match is not None and match.group(2) != MODALITY_KIND:
            err = (
                f"Line {idx}: Unbalanced or mismatched conditional tag "
                f"{stripped}."
            )
            return None, self._apply_cond_tag(
                match, err, stack, parent_active=outer_active
            )
        rendered, inline_kept = self._process_inline_conditionals(
            line, idx, outer_active
        )
        return (rendered if outer_active else None), inline_kept

    def eval_conditional_blocks(self, content: str) -> tuple[str, bool]:
        """Evaluate conditional blocks and report if any branch was kept."""
        if "{@start" not in content and "{@end" not in content:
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
            raise BuildError(f"Unbalanced conditional tags remain: {unclosed}")
        return "\n".join(out_lines), kept

    def prepare_text(self, text: str) -> str:
        rendered, _ = self.eval_conditional_blocks(text)
        return rendered

    def _render_string_with_status(self, text: str) -> tuple[str, bool]:
        prepared, kept = self.eval_conditional_blocks(text)
        return self.substitute_tokens(prepared), kept

    def _render_mapping_with_status(
        self, mapping: _AnyDict
    ) -> tuple[_AnyDict, bool]:
        rendered: _AnyDict = {}
        kept = False
        for k, v in mapping.items():
            if isinstance(k, str):
                rk, k_kept = self._render_string_with_status(k)
                kept |= k_kept
            else:
                rk = k
            rv, v_kept = self.render_data_with_status(v)
            kept |= v_kept
            self._put_unique_key(rendered, rk, rv)
        return rendered, kept

    def render_data_with_status(self, val: Any) -> _DataAndBool:
        """Render nested config data and report whether any branch was kept."""
        match val:
            case dict():
                return self._render_mapping_with_status(val)
            case list():
                items: _AnyList = []
                kept = False
                for item in val:
                    rv, i_kept = self.render_data_with_status(item)
                    kept |= i_kept
                    items.append(rv)
                return items, kept
            case str():
                return self._render_string_with_status(val)
            case _:
                return val, False


def _scan_mentions_in_text(
    text: str, renderer: BuildRenderer, found: set[tuple[str, str]]
) -> None:
    if "{@" not in text:
        return
    disabled_by_tag = {
        "AGENT": ("agent", renderer.disabled_agents),
        "TOOL": ("tool", renderer.disabled_tools),
    }
    for match in _MENTION_RE.finditer(text):
        label, disabled = disabled_by_tag[match.group(1)]
        if matches_resource_ref(
            match.group(2),
            disabled,
            f"{label}s",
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
