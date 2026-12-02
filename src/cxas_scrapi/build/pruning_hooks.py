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

"""``RenderHooks`` implementation adding conditional blocks and
disabled-resource pruning to the build pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.context import ConfigMap, RenderHooks, StagingContext
from cxas_scrapi.build.resource_identity import (
    ResourceIdentity,
    assert_rendered_resource_not_disabled,
    is_resource_config_file,
    read_config_data,
    render_string_for_path,
)
from cxas_scrapi.build.resource_pruning import (
    AGENT_PRUNE_MARKERS,
    prune_agent_config_refs,
    prune_env_section,
    prune_resource_dir,
    validate_entry_agent,
)
from cxas_scrapi.build.template_engine import (
    BuildRenderer,
    collect_pruned_mentions,
    matches_resource_ref,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import ProvenanceKind, PrunedResources

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["PruningContext", "pruning_hooks"]

_COND_START = "{@start"
_COND_END = "{@end"
_COLLECTION_AGENTS = "agents"
_COLLECTION_TOOLS = "tools"


@dataclass(kw_only=True)
class PruningContext(StagingContext):
    """Staging context extended with pruning state and a conditional-aware
    :class:`BuildRenderer`."""

    expected_resource_ids: dict[Path, ResourceIdentity] = field(
        default_factory=dict
    )
    surviving_agents: frozenset[str] = frozenset()


def _pctx(ctx: StagingContext) -> PruningContext:
    if not isinstance(ctx, PruningContext) or not isinstance(
        ctx.renderer, BuildRenderer
    ):
        raise TypeError("pruning hooks require a PruningContext")
    return ctx


def _prepare_staging(ctx: StagingContext) -> StagingContext:
    caps = ctx.channel_caps
    prelim = BuildRenderer.from_context(
        ctx.profile,
        ctx.policy,
        ctx.env_manifest,
        ctx.channel,
        ctx.environment,
        allow_resource_conditionals=False,
    )
    exp: dict[Path, ResourceIdentity] = {}
    dis_t, _ = prune_resource_dir(
        ctx.staging_dir,
        set(caps.disabled_tools),
        _COLLECTION_TOOLS,
        prelim,
        exp,
    )
    dis_a, surv = prune_resource_dir(
        ctx.staging_dir,
        set(caps.disabled_agents),
        _COLLECTION_AGENTS,
        prelim,
        exp,
    )
    renderer = prelim.with_predicates(
        lambda a: not matches_resource_ref(a, dis_a, _COLLECTION_AGENTS),
        lambda a: not matches_resource_ref(a, dis_t, _COLLECTION_TOOLS),
        disabled_agents=dis_a,
        disabled_tools=dis_t,
    )
    validate_entry_agent(caps.entry_agent, ctx.channel, dis_a, surv)
    base = {f.name: getattr(ctx, f.name) for f in fields(StagingContext)}
    base.update(
        renderer=renderer,
        has_agents=bool(surv),
        pruned=PrunedResources(
            agents=tuple(sorted(dis_a)), tools=tuple(sorted(dis_t))
        ),
    )
    return PruningContext(
        **base, expected_resource_ids=exp, surviving_agents=surv
    )


def _prepare_env_json(
    prepared: ConfigMap, path: Path, ctx: StagingContext
) -> ConfigMap:
    renderer = _pctx(ctx).renderer
    disabled_sections: set[str] = set()
    if renderer.disabled_agents:
        disabled_sections.add(_COLLECTION_AGENTS)
    if renderer.disabled_tools:
        disabled_sections.add(_COLLECTION_TOOLS)
    if not disabled_sections:
        return prepared
    for raw_k, raw_v in prepared.items():
        rendered_k = (
            render_string_for_path(renderer, raw_k, path)
            if isinstance(raw_k, str)
            else raw_k
        )
        if isinstance(rendered_k, str) and rendered_k in disabled_sections:
            prepared[raw_k] = prune_env_section(
                raw_v, rendered_k, path, renderer
            )
    return prepared


def _load_yaml(path: Path, _text: str, ctx: StagingContext) -> Any:
    return read_config_data(path, _pctx(ctx).renderer)


def _yaml_needs_render(text: str, _rel: Path, _ctx: StagingContext) -> bool:
    return _COND_START in text or _COND_END in text


def _yaml_needs_inspection(text: str, rel: Path, ctx: StagingContext) -> bool:
    renderer = _pctx(ctx).renderer
    return (
        is_resource_config_file(rel, _COLLECTION_AGENTS)
        and bool(renderer.disabled_agents or renderer.disabled_tools)
        and any(k in text for k in AGENT_PRUNE_MARKERS)
    )


def _finish_resource_config(data: Any, rel: Path, ctx: StagingContext) -> bool:
    pctx = _pctx(ctx)
    renderer = pctx.renderer
    assert_rendered_resource_not_disabled(
        data, rel, renderer, pctx.expected_resource_ids, ctx.channel
    )
    return is_resource_config_file(
        rel, _COLLECTION_AGENTS
    ) and prune_agent_config_refs(data, renderer)


def _text_warnings(text: str, rel: Path, ctx: StagingContext) -> list[str]:
    return collect_pruned_mentions(text, rel, _pctx(ctx).renderer)


def _text_provenance_kinds(raw_text: str) -> tuple[ProvenanceKind, ...]:
    return (ProvenanceKind.CONDITIONAL_KEPT,) if _COND_START in raw_text else ()


def _validate_root_agent(
    current_root: str, owner_label: str, ctx: StagingContext
) -> None:
    pctx = _pctx(ctx)
    if matches_resource_ref(
        current_root, pctx.renderer.disabled_agents, _COLLECTION_AGENTS
    ):
        raise BuildError(
            f"{owner_label}: rootAgent '{current_root}' is disabled for "
            f"channel '{ctx.channel}' and no replacement entry_agent is "
            "configured."
        )
    if not matches_resource_ref(
        current_root, pctx.surviving_agents, _COLLECTION_AGENTS
    ):
        raise BuildError(
            f"{owner_label}: rootAgent '{current_root}' does not match any "
            f"surviving agent for channel '{ctx.channel}'."
        )


def pruning_hooks() -> RenderHooks:
    """Hooks enabling conditional blocks and disabled-resource pruning."""
    return RenderHooks(
        allow_pruning=True,
        prepare_staging=_prepare_staging,
        prepare_env_json=_prepare_env_json,
        load_yaml=_load_yaml,
        yaml_needs_render=_yaml_needs_render,
        yaml_needs_inspection=_yaml_needs_inspection,
        finish_resource_config=_finish_resource_config,
        text_warnings=_text_warnings,
        text_provenance_kinds=_text_provenance_kinds,
        validate_root_agent=_validate_root_agent,
    )
