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

"""Per-target build state threaded across staging, rendering, and validation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeAlias

from cxas_scrapi.build.config_io import read_yaml_text
from cxas_scrapi.core.contracts import (
    ProvenanceEntry,
    ProvenanceKind,
    PrunedResources,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.manifests import (
        ChannelCapabilities,
        ChannelPolicy,
        EnvManifest,
        Manifests,
        ProfileIdentity,
    )
    from cxas_scrapi.build.tokens import TokenRenderer

ConfigMap: TypeAlias = dict[str, Any]
AppLayer: TypeAlias = tuple[str, Mapping[str, Any]]

__all__ = [
    "AppLayer",
    "ConfigMap",
    "RenderHooks",
    "StagingContext",
    "record_provenance",
]


def _keep_context(ctx: StagingContext) -> StagingContext:
    return ctx


def _keep_env_json(data: ConfigMap, _path: Path, _ctx: StagingContext) -> Any:
    return data


def _load_yaml(path: Path, text: str, _ctx: StagingContext) -> Any:
    return read_yaml_text(path, text)


def _never(_text: Any, _path: Path, _ctx: StagingContext) -> bool:
    return False


def _no_warnings(_text: str, _path: Path, _ctx: StagingContext) -> list[str]:
    return []


def _no_kinds(_text: str) -> tuple[ProvenanceKind, ...]:
    return ()


def _accept_root_agent(_root: str, _owner: str, _ctx: StagingContext) -> None:
    return None


@dataclass(frozen=True)
class RenderHooks:
    """Extension points of the render pipeline."""

    allow_pruning: bool = False
    prepare_staging: Callable[[StagingContext], StagingContext] = _keep_context
    prepare_env_json: Callable[[ConfigMap, Path, StagingContext], ConfigMap] = (
        _keep_env_json
    )
    load_yaml: Callable[[Path, str, StagingContext], Any] = _load_yaml
    yaml_needs_render: Callable[[str, Path, StagingContext], bool] = _never
    yaml_needs_inspection: Callable[[str, Path, StagingContext], bool] = _never
    finish_resource_config: Callable[[Any, Path, StagingContext], bool] = _never
    text_warnings: Callable[[str, Path, StagingContext], list[str]] = (
        _no_warnings
    )
    text_provenance_kinds: Callable[[str], tuple[ProvenanceKind, ...]] = (
        _no_kinds
    )
    validate_root_agent: Callable[[str, str, StagingContext], None] = (
        _accept_root_agent
    )


@dataclass(kw_only=True)
class StagingContext:
    """Shared state threaded across staging, rendering, and validation."""

    core_dir: Path
    staging_dir: Path
    manifests: Manifests
    renderer: TokenRenderer
    profile: ProfileIdentity
    policy: ChannelPolicy
    env_manifest: EnvManifest
    channel: str
    environment: str
    channel_caps: ChannelCapabilities
    env_source_label: str
    app_layers: tuple[AppLayer, ...] = ()
    hooks: RenderHooks = field(default_factory=RenderHooks)
    has_agents: bool = False
    pruned: PrunedResources = field(default_factory=PrunedResources)
    brand_variables: dict[str, Any] = field(default_factory=dict)
    root_agent_sources: dict[str, tuple[str, bool]] = field(
        default_factory=dict
    )
    provenance: dict[str, list[ProvenanceEntry]] = field(default_factory=dict)
    python_lib: dict[str, Any] | None = None


def record_provenance(
    ctx: StagingContext,
    rel_posix: str,
    source_path: str,
    kind: ProvenanceKind,
    locator: str = "*",
) -> None:
    entry = ProvenanceEntry(locator=locator, source_path=source_path, kind=kind)
    entries = ctx.provenance.setdefault(rel_posix, [])
    if entry not in entries:
        entries.append(entry)
