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

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeAlias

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
    from cxas_scrapi.build.resource_identity import ResourceIdentity
    from cxas_scrapi.build.template_engine import BuildRenderer

ConfigMap: TypeAlias = dict[str, Any]
AppLayer: TypeAlias = tuple[str, Mapping[str, Any]]
ENV_JSON_FILENAME = "environment.json"

__all__ = [
    "ENV_JSON_FILENAME",
    "AppLayer",
    "ConfigMap",
    "StagingContext",
    "record_provenance",
]


@dataclass(kw_only=True)
class StagingContext:
    """Shared state threaded across staging, rendering, and validation."""

    core_dir: Path
    staging_dir: Path
    manifests: Manifests
    renderer: BuildRenderer
    profile: ProfileIdentity
    policy: ChannelPolicy
    env_manifest: EnvManifest
    channel: str
    environment: str
    channel_caps: ChannelCapabilities
    env_source_label: str
    app_layers: tuple[AppLayer, ...] = ()
    pruned: PrunedResources = field(default_factory=PrunedResources)
    brand_variables: dict[str, Any] = field(default_factory=dict)
    root_agent_sources: dict[str, tuple[str, bool]] = field(
        default_factory=dict
    )
    provenance: dict[str, list[ProvenanceEntry]] = field(default_factory=dict)
    expected_resource_ids: dict[Path, ResourceIdentity] = field(
        default_factory=dict
    )
    surviving_agents: frozenset[str] = field(default_factory=frozenset)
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
