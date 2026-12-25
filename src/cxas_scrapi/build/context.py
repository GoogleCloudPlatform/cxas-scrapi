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

from cxas_scrapi.build.tokens import (
    BuildError,
    substitute_tokens,
    validate_modalities,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.manifests import (
        ChannelCapabilities,
        ChannelPolicy,
        Manifests,
        ProfileIdentity,
    )
    from cxas_scrapi.utils.env_distributions import (
        DistributionConfig,
        DistributionDeploymentConfig,
    )
    from cxas_scrapi.utils.envs import ResolvedEnv

ConfigMap: TypeAlias = dict[str, Any]

__all__ = [
    "ConfigMap",
    "StagingContext",
]


@dataclass(kw_only=True)
class StagingContext:
    """Shared state threaded across staging, rendering, and validation."""

    core_dir: Path
    staging_dir: Path
    manifests: Manifests
    replacements: dict[str, str]
    env_templates: dict[str, str]
    profile: ProfileIdentity
    policy: ChannelPolicy
    resolved_env: ResolvedEnv
    channel: str
    environment: str
    channel_caps: ChannelCapabilities
    env_source_label: str
    distribution: DistributionConfig | None = None
    deployment: DistributionDeploymentConfig | None = None
    env_vars: dict[str, Any] = field(default_factory=dict)
    brand_variables: dict[str, Any] = field(default_factory=dict)
    root_agent_sources: dict[str, tuple[str, bool]] = field(
        default_factory=dict
    )

    def substitute_tokens(self, text: str) -> str:
        """Substitute ``@@...@@`` tokens in ``text``."""
        return substitute_tokens(text, self.replacements, self.env_templates)

    def render_data(self, val: Any) -> Any:
        """Render every string (keys and values) inside nested config data."""
        if isinstance(val, str):
            rendered_str = self.substitute_tokens(val)
            validate_modalities(rendered_str, "<config>")
            return rendered_str
        if isinstance(val, list):
            return [self.render_data(i) for i in val]
        if not isinstance(val, dict):
            return val
        rendered: dict[Any, Any] = {}
        for k, v in val.items():
            rk = self.substitute_tokens(k) if isinstance(k, str) else k
            if rk in rendered:
                raise BuildError(
                    f"Duplicate key '{rk}' after placeholder substitution."
                )
            rendered[rk] = self.render_data(v)
        return rendered
