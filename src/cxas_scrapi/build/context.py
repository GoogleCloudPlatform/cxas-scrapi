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

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeAlias

from cxas_scrapi.utils.app_layout import ENV_JSON_FILENAME

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.manifests import (
        ChannelCapabilities,
        ChannelPolicy,
        EnvManifest,
        Manifests,
        ProfileIdentity,
    )
    from cxas_scrapi.build.resource_identity import IdentitySnapshot
    from cxas_scrapi.build.template_engine import BuildRenderer
    from cxas_scrapi.core.contracts import PythonLibSummary

ConfigMap: TypeAlias = dict[str, Any]

__all__ = [
    "ENV_JSON_FILENAME",
    "ConfigMap",
    "StagingContext",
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
    brand_variables: dict[str, Any] = field(default_factory=dict)
    root_agent_sources: dict[str, tuple[str, bool]] = field(
        default_factory=dict
    )
    expected_resource_ids: dict[Path, IdentitySnapshot] = field(
        default_factory=dict
    )
    surviving_agents: frozenset[str] = field(default_factory=frozenset)
    python_lib: PythonLibSummary | None = None
