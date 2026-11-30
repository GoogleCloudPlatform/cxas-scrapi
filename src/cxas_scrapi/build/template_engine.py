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

"""Template conditional-block and ``@@...@@`` token engine."""

from __future__ import annotations

import re
import string
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeAlias

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from cxas_scrapi.build.manifests import (
        ChannelPolicy,
        EnvManifest,
        Manifests,
        ProfileIdentity,
    )

_CondFrame: TypeAlias = tuple[str, str, bool]

_ALLOWED_ENV_TEMPLATE_VARS = frozenset(
    {"profile", "profile_slug", "env", "channel", "service"}
)
_TAG_RE = re.compile(r"\{@(start|end)([A-Za-z][A-Za-z0-9]*)_([^}]+)\}")
_TOKEN_RE = re.compile(r"@@([^@\s]+)@@")
_TOKEN_PREFIXES = ("@@profile.", "@@env.", "@@routing.", "@@build.")
_MENTION_RE = re.compile(r"\{@(AGENT|TOOL):\s*([^}]+?)\s*\}")
_DYNAMIC_COND_KINDS = frozenset({"AgentEnabled", "ToolEnabled"})


class BuildError(Exception):
    """Raised when building a profile/channel app fails."""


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
        if name is None:
            continue
        if conv is not None or spec or name not in _ALLOWED_ENV_TEMPLATE_VARS:
            raise BuildError(
                f"Invalid placeholder '{{{name}}}' in env template '{key}'; "
                f"allowed: {sorted(_ALLOWED_ENV_TEMPLATE_VARS)}"
            )
        parts.append(values[name])
    return "".join(parts)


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
            match = _TAG_RE.fullmatch(stripped)
            if match is not None and match.group(2) != "Modality":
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

    def substitute_tokens(self, text: str) -> str:
        if "@@" not in text:
            return text
        unresolved: list[str] = []

        def _replace(match: re.Match[str]) -> str:
            token, body = match.group(0), match.group(1)
            if token in self.replacements:
                return self.replacements[token]
            if body.startswith("env.") and ":" in body:
                env_key, service = body[4:].split(":", 1)
                if (tmpl := self.env_templates.get(env_key)) is not None:
                    return tmpl.replace("{service}", service)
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


def validate_modalities(content: str, path: Path) -> None:
    """Validate that ``{@startModality_*}`` / ``{@endModality_*}`` balance."""
    stack: list[str] = []
    modality_tags = (
        (line_no, line, match)
        for line_no, line in enumerate(content.split("\n"), start=1)
        for match in _TAG_RE.finditer(line)
        if match.group(2) == "Modality"
    )
    for line_no, line, match in modality_tags:
        tag = match.group(0)
        if tag != line.strip():
            raise BuildError(
                f"{path}:{line_no}: Modality tag {tag} must be on its own line "
                "(found inline)."
            )
        if match.group(1) == "start":
            stack.append(match.group(3))
            continue
        if not stack or stack[-1] != match.group(3):
            raise BuildError(
                f"{path}:{line_no}: Unbalanced or mismatched modality tag "
                f"{tag}."
            )
        stack.pop()
    if stack:
        raise BuildError(f"{path}: Unbalanced modality tags remain: {stack}")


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
    if (cat := manifests.content_blocks) is not None:
        lines.extend(
            f"[{country}-{lang}] {bk}: {bv}"
            for country in sorted(pol.supported_countries)
            for lang in sorted(p.languages)
            for bk, bv in sorted(
                (cat.blocks_for(profile_id, country, lang) or {}).items()
            )
        )
    return "\n".join(lines)


def _collect_pruned_mentions(
    text: str, rel_path: Path, renderer: _BuildRenderer
) -> list[str]:
    disabled_by_tag = {
        "AGENT": ("agent", renderer.disabled_agents),
        "TOOL": ("tool", renderer.disabled_tools),
    }
    found: set[tuple[str, str]] = set()
    for match in _MENTION_RE.finditer(text):
        label, disabled = disabled_by_tag[match.group(1)]
        if _matches_resource_ref(match.group(2), disabled, f"{label}s"):
            found.add((label, match.group(2)))
    return [
        f"{rel_path} mentions pruned {label} {name}"
        for label, name in sorted(found)
    ]
