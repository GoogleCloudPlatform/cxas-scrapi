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
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from cxas_scrapi.build.manifests import (
        ChannelPolicy,
        Manifests,
        ProfileIdentity,
    )

__all__ = [
    "MODALITY_KIND",
    "TAG_RE",
    "BuildError",
    "build_identity_block",
    "build_token_replacements",
    "find_dangling_tokens",
    "substitute_tokens",
    "validate_modalities",
]

_ALLOWED_ENV_TEMPLATE_VARS = frozenset(
    {"profile", "profile_slug", "env", "channel", "service"}
)
_SERVICE_PLACEHOLDER = "{service}"
_ENV_TOKEN_PREFIX = "env."
# ``{@start<Kind>_<arg>}`` / ``{@end<Kind>_<arg>}`` block tags.
TAG_RE = re.compile(r"\{@(start|end)([A-Z][A-Za-z0-9]*)_([^}\r\n]+)\}")
_TOKEN_RE = re.compile(r"@@([^@\s]+)@@")
_TOKEN_PREFIXES = ("@@profile.", "@@env.", "@@routing.", "@@build.")
MODALITY_KIND = "Modality"
_MODALITY_MARKER_RE = re.compile(rf"\{{@(?:start|end){MODALITY_KIND}")


class BuildError(ValueError):
    """Raised when building a profile/channel app fails."""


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


def build_token_replacements(
    p: ProfileIdentity,
    pol: ChannelPolicy,
    env_vars: Mapping[str, Any],
    channel: str,
    env: str,
    *,
    literal_env_vars: Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``(replacements, env_templates)`` for a build target.

    ``env_vars`` string values are parsed as ``{placeholder}`` templates;
    ``literal_env_vars`` string values (e.g. a sibling ``environment.json``)
    are exposed verbatim as ``@@env.<key>@@`` unless ``env_vars`` overrides
    the same key (including a ``null`` tombstone, which removes the token).
    """
    pv = p.profile_variables
    reps: dict[str, str] = {
        "@@profile.profile_id@@": p.profile_id,
        "@@profile.display_name@@": p.display_name,
        "@@profile.assistant_title@@": pv.assistant_title or "",
        "@@profile.legal_entity@@": pv.legal_entity or "",
        "@@profile.tone_guidelines@@": pv.tone_guidelines or "",
        "@@build.channel@@": channel,
        "@@build.environment@@": env,
        **{f"@@profile.lexicon.{k}@@": v for k, v in pv.lexicon.items()},
        **{f"@@profile.urls.{k}@@": v for k, v in pv.urls.items()},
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
    for k, v in sorted((literal_env_vars or {}).items()):
        if isinstance(v, str) and k not in env_vars:
            reps[f"@@{_ENV_TOKEN_PREFIX}{k}@@"] = v
    for k, v in sorted(env_vars.items()):
        if not isinstance(v, str):
            continue
        rendered = _render_env_template(k, v, tv)
        if _SERVICE_PLACEHOLDER in rendered:
            tpls[k] = rendered
            continue
        reps[f"@@{_ENV_TOKEN_PREFIX}{k}@@"] = rendered
    return reps, tpls


def _resolve_env_token(
    token: str,
    env_body: str,
    replacements: Mapping[str, str],
    env_templates: Mapping[str, str],
) -> str | None:
    if ":" in env_body:
        env_key, service = env_body.split(":", 1)
        if (tmpl := env_templates.get(env_key)) is not None:
            if not service:
                raise BuildError(
                    f"Env token '{token}' requires a non-empty "
                    "':service' suffix."
                )
            return tmpl.replace(_SERVICE_PLACEHOLDER, service)
        if f"@@{_ENV_TOKEN_PREFIX}{env_key}@@" in replacements:
            raise BuildError(
                f"Env template '{env_key}' does not contain a "
                f"'{_SERVICE_PLACEHOLDER}' placeholder; unexpected "
                f"':service' suffix in '{token}'."
            )
        return None
    if env_body in env_templates:
        raise BuildError(
            f"Env template '{env_body}' requires a ':service' suffix "
            f"(use '@@{_ENV_TOKEN_PREFIX}{env_body}:<service>@@', "
            f"got '{token}')."
        )
    return None


def substitute_tokens(
    text: str,
    replacements: Mapping[str, str],
    env_templates: Mapping[str, str],
) -> str:
    """Substitute ``@@...@@`` tokens in ``text`` using ``replacements``."""
    if "@@" not in text:
        return text
    unresolved: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        token, body = match.group(0), match.group(1)
        if token in replacements:
            return replacements[token]
        if (
            body.startswith(_ENV_TOKEN_PREFIX)
            and (
                resolved := _resolve_env_token(
                    token,
                    body.removeprefix(_ENV_TOKEN_PREFIX),
                    replacements,
                    env_templates,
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
            f"{label} placeholders remain in string: {unresolved or unclosed}"
        )
    return result


def _apply_modality_tag(
    stack: list[str],
    line_no: int,
    line: str,
    match: re.Match[str],
    path: Path,
) -> bool:
    if match.group(2) != MODALITY_KIND:
        return False
    tag = match.group(0)
    if tag != line.strip():
        raise BuildError(
            f"{path}:{line_no}: Modality tag {tag} must be on its own line "
            "(found inline)."
        )
    if match.group(1) == "start":
        stack.append(match.group(3))
        return True
    if not stack or stack[-1] != match.group(3):
        raise BuildError(
            f"{path}:{line_no}: Unbalanced or mismatched modality tag {tag}."
        )
    stack.pop()
    return True


def validate_modalities(content: str, path: Path) -> None:
    """Validate that ``{@startModality_*}`` / ``{@endModality_*}`` balance."""
    if MODALITY_KIND not in content:
        return
    stack: list[str] = []
    found_modality_tag = False
    for line_no, line in enumerate(content.split("\n"), start=1):
        if MODALITY_KIND not in line:
            continue
        if _MODALITY_MARKER_RE.search(TAG_RE.sub("", line)):
            raise BuildError(
                f"{path}:{line_no}: Malformed modality tag on line: "
                f"{line.strip()!r}."
            )
        for match in TAG_RE.finditer(line):
            if _apply_modality_tag(stack, line_no, line, match, path):
                found_modality_tag = True
    if stack:
        raise BuildError(f"{path}: Unbalanced modality tags remain: {stack}")
    if found_modality_tag:
        # Syntax/balance checks run first for clearer error messages; balanced
        # modality blocks still fail closed until #614 implements pruning.
        raise BuildError(
            f"{path}: '{{@startModality_*}}' modality blocks are not supported "
            "yet; fail closed until modality pruning is implemented."
        )


def build_identity_block(manifests: Manifests, profile_id: str) -> str:
    p, pol = manifests.profile(profile_id), manifests.policy(profile_id)
    pv = p.profile_variables
    lines = [
        f"# Profile: {p.display_name}",
        *(
            f"{lbl}: {val}"
            for lbl, val in (
                ("Title", pv.assistant_title),
                ("Legal Entity", pv.legal_entity),
                ("Tone", pv.tone_guidelines),
            )
            if val
        ),
    ]
    for title, mapping in (("Lexicon", pv.lexicon), ("URLs", pv.urls)):
        if mapping:
            lines.append(f"{title}:")
            lines.extend(f"  - {k}: {v}" for k, v in sorted(mapping.items()))
    if (cat := manifests.content_blocks) is not None:
        lines.extend(
            f"[{country}-{lang}] {bk}: {bv}"
            for country in sorted(pol.supported_countries)
            for lang in sorted(p.settings.languages)
            for bk, bv in sorted(
                (cat.blocks_for(profile_id, country, lang) or {}).items()
            )
        )
    return "\n".join(lines)
