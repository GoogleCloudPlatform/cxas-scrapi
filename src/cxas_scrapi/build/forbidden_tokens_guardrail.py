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

"""Opt-in runtime ``contentFilter`` guardrail from ``profile.lint``."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from cxas_scrapi.build.config_io import write_config_data
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.utils.app_layout import GUARDRAILS_DIRNAME
from cxas_scrapi.utils.yaml_utils import CONFIG_EXTENSIONS

if TYPE_CHECKING:
    from cxas_scrapi.build.context import ConfigMap
    from cxas_scrapi.build.manifests import ProfileIdentity

__all__ = [
    "FORBIDDEN_TOKENS_GUARDRAIL_ID",
    "FORBIDDEN_TOKENS_GUARDRAIL_REL",
    "MATCH_TYPE_WORD_BOUNDARY",
    "attach_forbidden_tokens_guardrail",
    "resolved_forbidden_tokens",
    "synthesize_forbidden_tokens_guardrail",
]

FORBIDDEN_TOKENS_GUARDRAIL_ID = "profile_forbidden_tokens"
FORBIDDEN_TOKENS_GUARDRAIL_REL = Path(
    GUARDRAILS_DIRNAME,
    FORBIDDEN_TOKENS_GUARDRAIL_ID,
    f"{FORBIDDEN_TOKENS_GUARDRAIL_ID}.json",
)
MATCH_TYPE_WORD_BOUNDARY = "WORD_BOUNDARY_STRING_MATCH"
_GUARDRAIL_DESC = (
    "Build-synthesized content filter blocking forbidden profile tokens."
)
_FALLBACK_TEXT = "I'm sorry, I can't share that information."


def resolved_forbidden_tokens(profile: ProfileIdentity) -> list[str]:
    """Return deduplicated non-blank tokens when runtime guardrail is active."""
    if not profile.lint.enforce_runtime_guardrail:
        return []
    toks = (t for raw in profile.lint.forbidden_tokens if (t := raw.strip()))
    return list(dict.fromkeys(toks))


def attach_forbidden_tokens_guardrail(
    data: ConfigMap, profile: ProfileIdentity
) -> bool:
    """Append ``profile_forbidden_tokens`` to ``data['guardrails']``."""
    changed = False
    if resolved_forbidden_tokens(profile):
        match data.get(GUARDRAILS_DIRNAME):
            case None:
                data[GUARDRAILS_DIRNAME] = [FORBIDDEN_TOKENS_GUARDRAIL_ID]
                changed = True
            case list() as guardrails:
                if FORBIDDEN_TOKENS_GUARDRAIL_ID not in guardrails:
                    guardrails.append(FORBIDDEN_TOKENS_GUARDRAIL_ID)
                    changed = True
            case bad:
                raise BuildError(
                    f"Expected '{GUARDRAILS_DIRNAME}' to be a list, got "
                    f"{type(bad).__name__}."
                )
    return changed


def synthesize_forbidden_tokens_guardrail(
    staging_dir: Path, profile: ProfileIdentity
) -> Path | None:
    """Write ``guardrails/profile_forbidden_tokens/...json`` when active."""
    tokens = resolved_forbidden_tokens(profile)
    if not tokens:
        return None
    gr_root = staging_dir / GUARDRAILS_DIRNAME
    gr_dir = gr_root / FORBIDDEN_TOKENS_GUARDRAIL_ID
    for existing in (
        gr_dir,
        *(
            gr_root / f"{FORBIDDEN_TOKENS_GUARDRAIL_ID}{ext}"
            for ext in CONFIG_EXTENSIONS
        ),
    ):
        if existing.exists() or existing.is_symlink():
            raise BuildError(
                f"Cannot synthesize '{FORBIDDEN_TOKENS_GUARDRAIL_ID}' "
                f"guardrail: '{existing}' already exists."
            )
    try:
        gr_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BuildError(
            f"Cannot create guardrail directory '{gr_dir}': {exc}"
        ) from exc
    gr_path = staging_dir / FORBIDDEN_TOKENS_GUARDRAIL_REL
    write_config_data(
        gr_path,
        {
            "displayName": FORBIDDEN_TOKENS_GUARDRAIL_ID,
            "description": _GUARDRAIL_DESC,
            "enabled": True,
            "contentFilter": {
                "bannedContentsInAgentResponse": tokens,
                "matchType": MATCH_TYPE_WORD_BOUNDARY,
            },
            "action": {
                "respondImmediately": {"responses": [{"text": _FALLBACK_TEXT}]}
            },
        },
    )
    return gr_path
