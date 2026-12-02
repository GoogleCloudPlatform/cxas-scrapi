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

"""``@@...@@`` token rendering, modality-tag validation and the global
identity block for ``cxas build``."""

from __future__ import annotations

import re
import string
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from cxas_scrapi.build.manifests import (
        ChannelPolicy,
        EnvManifest,
        Manifests,
        ProfileIdentity,
    )

__all__ = [
    "MODALITY_KIND",
    "TAG_RE",
    "BuildError",
    "TokenRenderer",
    "build_identity_block",
    "find_dangling_tokens",
    "render_env_template",
    "validate_modalities",
]

_ALLOWED_ENV_TEMPLATE_VARS = frozenset(
    {"profile", "profile_slug", "env", "channel", "service"}
)
_SERVICE_PLACEHOLDER = "{service}"
_ENV_TOKEN_PREFIX = "env."
# ``{@start<Kind>_<arg>}`` / ``{@end<Kind>_<arg>}`` block tags.
TAG_RE = re.compile(r"\{@(start|end)([A-Za-z][A-Za-z0-9]*)_([^}\r\n]+)\}")
_TOKEN_RE = re.compile(r"@@([^@\s]+)@@")
_TOKEN_PREFIXES = ("@@profile.", "@@env.", "@@routing.", "@@build.")
MODALITY_KIND = "Modality"
_MODALITY_MARKER_RE = re.compile(rf"\{{@(?:start|end){MODALITY_KIND}")


class BuildError(ValueError):
    """Raised when building a profile/channel app fails."""


def render_env_template(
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


def find_dangling_tokens(text: str) -> list[str]:
    if "@@" not in text:
        return []
    found = [match.group() for match in _TOKEN_RE.finditer(text)]
    for word in _TOKEN_RE.sub(" ", text).split():
        for prefix in _TOKEN_PREFIXES:
            idx = word.find(prefix)
            if idx != -1:
                found.append(word[idx:])
                break
    return found


@dataclass(frozen=True)
class TokenRenderer:
    """Substitutes ``@@...@@`` tokens in strings and nested config data."""

    profile_id: str
    channel: str
    replacements: dict[str, str]
    env_templates: dict[str, str]

    @staticmethod
    def build_replacements(
        p: ProfileIdentity,
        pol: ChannelPolicy,
        env_m: EnvManifest,
        channel: str,
        env: str,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Return ``(replacements, env_templates)`` for a build target."""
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
            "service": _SERVICE_PLACEHOLDER,
        }
        tpls: dict[str, str] = {}
        for k, v in sorted(env_m.templates.items()):
            rendered = render_env_template(k, v, tv)
            if _SERVICE_PLACEHOLDER in rendered:
                tpls[k] = rendered
            else:
                reps[f"@@{_ENV_TOKEN_PREFIX}{k}@@"] = rendered
        return reps, tpls

    @classmethod
    def from_context(
        cls,
        p: ProfileIdentity,
        pol: ChannelPolicy,
        env_m: EnvManifest,
        channel: str,
        env: str,
    ) -> TokenRenderer:
        reps, tpls = cls.build_replacements(p, pol, env_m, channel, env)
        return cls(p.profile_id, channel, reps, tpls)

    def _resolve_env_token(self, token: str, env_body: str) -> str | None:
        if ":" in env_body:
            env_key, service = env_body.split(":", 1)
            if (tmpl := self.env_templates.get(env_key)) is not None:
                if not service:
                    raise BuildError(
                        f"Env token '{token}' requires a non-empty "
                        "':service' suffix."
                    )
                return tmpl.replace(_SERVICE_PLACEHOLDER, service)
            if f"@@{_ENV_TOKEN_PREFIX}{env_key}@@" in self.replacements:
                raise BuildError(
                    f"Env template '{env_key}' does not contain a "
                    f"'{_SERVICE_PLACEHOLDER}' placeholder; unexpected "
                    f"':service' suffix in '{token}'."
                )
            return None
        if env_body in self.env_templates:
            raise BuildError(
                f"Env template '{env_body}' requires a ':service' suffix "
                f"(use '@@{_ENV_TOKEN_PREFIX}{env_body}:<service>@@', "
                f"got '{token}')."
            )
        return None

    def substitute_tokens(self, text: str) -> str:
        if "@@" not in text:
            return text
        unresolved: list[str] = []

        def _replace(match: re.Match[str]) -> str:
            token, body = match.group(0), match.group(1)
            if token in self.replacements:
                return self.replacements[token]
            if (
                body.startswith(_ENV_TOKEN_PREFIX)
                and (
                    resolved := self._resolve_env_token(
                        token, body.removeprefix(_ENV_TOKEN_PREFIX)
                    )
                )
                is not None
            ):
                return resolved
            unresolved.append(token)
            return token

        result = _TOKEN_RE.sub(_replace, text)
        unclosed = (
            [] if unresolved else find_dangling_tokens(_TOKEN_RE.sub(" ", text))
        )
        if unresolved or unclosed:
            label = "Unresolved" if unresolved else "Unresolved or unclosed"
            raise BuildError(
                f"{label} placeholders remain in string: "
                f"{unresolved or unclosed}"
            )
        return result

    def prepare_text(self, text: str) -> str:
        """Structural pass before token substitution (no-op by default)."""
        return text

    def render_string(self, text: str) -> str:
        """Run structural text preparation, then substitute tokens."""
        return self.substitute_tokens(self.prepare_text(text))

    def _put_unique_key(
        self, rendered: dict[Any, Any], key: Any, value: Any
    ) -> None:
        if key in rendered:
            raise BuildError(
                f"Duplicate key '{key}' after placeholder substitution."
            )
        rendered[key] = value

    def _render_mapping(self, mapping: dict[Any, Any]) -> dict[Any, Any]:
        rendered: dict[Any, Any] = {}
        for k, v in mapping.items():
            rk = self.render_string(k) if isinstance(k, str) else k
            self._put_unique_key(rendered, rk, self.render_data(v))
        return rendered

    def render_data(self, val: Any) -> Any:
        """Render every string (keys and values) inside nested config data."""
        if isinstance(val, dict):
            return self._render_mapping(val)
        if isinstance(val, list):
            return [self.render_data(i) for i in val]
        return self.render_string(val) if isinstance(val, str) else val


def _apply_modality_tag(
    stack: list[str],
    line_no: int,
    line: str,
    match: re.Match[str],
    path: Path,
) -> None:
    if match.group(2) != MODALITY_KIND:
        return
    tag = match.group(0)
    if tag != line.strip():
        raise BuildError(
            f"{path}:{line_no}: Modality tag {tag} must be on its own line "
            "(found inline)."
        )
    if match.group(1) == "start":
        stack.append(match.group(3))
        return
    if not stack or stack[-1] != match.group(3):
        raise BuildError(
            f"{path}:{line_no}: Unbalanced or mismatched modality tag {tag}."
        )
    stack.pop()


def validate_modalities(content: str, path: Path) -> None:
    """Validate that ``{@startModality_*}`` / ``{@endModality_*}`` balance."""
    if MODALITY_KIND not in content:
        return
    stack: list[str] = []
    for line_no, line in enumerate(content.split("\n"), start=1):
        if MODALITY_KIND not in line:
            continue
        if _MODALITY_MARKER_RE.search(TAG_RE.sub("", line)):
            raise BuildError(
                f"{path}:{line_no}: Malformed modality tag on line: "
                f"{line.strip()!r}."
            )
        for match in TAG_RE.finditer(line):
            _apply_modality_tag(stack, line_no, line, match, path)
    if stack:
        raise BuildError(f"{path}: Unbalanced modality tags remain: {stack}")


def build_identity_block(manifests: Manifests, profile_id: str) -> str:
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
