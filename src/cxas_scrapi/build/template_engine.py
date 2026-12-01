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

from cxas_scrapi.build.tokens import TAG_RE, BuildError, TokenRenderer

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
    "matches_resource_ref",
]

_CondFrame: TypeAlias = tuple[str, str, bool]

_MENTION_RE = re.compile(r"\{@(AGENT|TOOL):\s*([^}]+?)\s*\}")
DYNAMIC_COND_KINDS = frozenset({"AgentEnabled", "ToolEnabled"})
_MODALITY_KIND = "Modality"


def matches_resource_ref(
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


@dataclass(frozen=True)
class BuildRenderer(TokenRenderer):
    """Evaluates build-time conditional blocks, then ``@@...@@`` tokens."""

    disabled_agents: frozenset[str]
    disabled_tools: frozenset[str]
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
        self, match: re.Match[str], error_msg: str, stack: list[_CondFrame]
    ) -> None:
        action, kind, arg = match.group(1), match.group(2), match.group(3)
        if action == "start":
            stack.append((kind, arg, self._eval_cond(kind, arg)))
            return
        if not stack or stack[-1][0] != kind or stack[-1][1] != arg:
            raise BuildError(error_msg)
        stack.pop()

    def _process_inline_conditionals(
        self, line: str, line_no: int, outer_active: bool
    ) -> str:
        inline_stack: list[_CondFrame] = []
        parts: list[str] = []
        pos = 0
        for match in TAG_RE.finditer(line):
            if match.group(2) == _MODALITY_KIND:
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
        if inline_stack:
            unclosed = [f"{{@start{k}_{a}}}" for k, a, _ in inline_stack]
            raise BuildError(
                f"Line {line_no}: Unbalanced inline conditional tag(s): "
                f"{unclosed}"
            )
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
            stripped = line.strip()
            match = TAG_RE.fullmatch(stripped)
            if match is not None and match.group(2) != _MODALITY_KIND:
                self._apply_cond_tag(
                    match,
                    f"Line {idx}: Unbalanced or mismatched conditional tag "
                    f"{stripped}.",
                    stack,
                )
                continue
            outer_active = all(item[2] for item in stack)
            rendered = self._process_inline_conditionals(
                line, idx, outer_active
            )
            if outer_active:
                out_lines.append(rendered)
        if stack:
            unclosed = [f"{{@start{k}_{a}}}" for k, a, _ in stack]
            raise BuildError(f"Unbalanced conditional tags remain: {unclosed}")
        return "\n".join(out_lines)

    def render_string(
        self, text: str, *, evaluate_conditionals: bool = True
    ) -> str:
        if evaluate_conditionals:
            text = self.process_conditional_blocks(text)
        return self.substitute_tokens(text)

    def prepare_text(self, text: str) -> str:
        return self.process_conditional_blocks(text)

    def _render_mapping(
        self, mapping: dict[Any, Any], *, evaluate_conditionals: bool = True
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


def collect_pruned_mentions(
    text: str, rel_path: Path, renderer: BuildRenderer
) -> list[str]:
    disabled_by_tag = {
        "AGENT": ("agent", renderer.disabled_agents),
        "TOOL": ("tool", renderer.disabled_tools),
    }
    found: set[tuple[str, str]] = set()
    for match in _MENTION_RE.finditer(text):
        label, disabled = disabled_by_tag[match.group(1)]
        if matches_resource_ref(match.group(2), disabled, f"{label}s"):
            found.add((label, match.group(2)))
    return [
        f"{rel_path} mentions pruned {label} {name}"
        for label, name in sorted(found)
    ]
