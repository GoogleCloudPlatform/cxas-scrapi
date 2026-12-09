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


"""Build-output manifest writers: deployment manifest and
``.cxas-build-manifest.json`` emission."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.build.manifests import CHANNEL_PROFILE_TYPES
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    MANIFEST_LOCKED_KEY,
    BuildManifest,
    MemberSpec,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.context import ConfigMap, StagingContext
    from cxas_scrapi.build.manifests import EnvManifest

__all__ = ["write_build_manifest", "write_deployment_manifest"]


def write_deployment_manifest(ctx: StagingContext) -> str:
    dep_dir = ctx.staging_dir / "deployments"
    try:
        dep_dir.mkdir(exist_ok=True)
    except OSError as exc:
        raise BuildError(
            f"Cannot create deployments directory '{dep_dir}': {exc}"
        ) from exc
    slug = ctx.channel.lower().replace("_", "-")
    dep_data: ConfigMap = {
        "displayName": f"{ctx.profile.display_name} {ctx.channel}",
        "profileId": ctx.profile.profile_id,
        "channel": ctx.channel,
        "environment": ctx.environment,
        "channelProfile": {"channelType": CHANNEL_PROFILE_TYPES[ctx.channel]},
        "supportedCountries": ctx.policy.supported_countries,
        "supportedLanguages": ctx.profile.settings.languages,
        "supportedModalities": ctx.channel_caps.supported_modalities,
        "deeplinkWidgets": ctx.channel_caps.deeplink_widgets,
    }
    if ctx.channel_caps.entry_agent:
        dep_data["entryAgent"] = ctx.channel_caps.entry_agent
    with open(dep_dir / f"{slug}.yaml", "w", encoding="utf-8") as fh:
        yaml.safe_dump(dep_data, fh, sort_keys=False, allow_unicode=True)
    return slug


def _manifest_model_pins(env: EnvManifest) -> dict[str, Any] | None:
    """Pinned model slots recorded in the build manifest (``None`` if unset)."""
    if env.models is None:
        return None
    return env.models.model_dump(exclude_none=True) or None


def _manifest_lock_policy(env: EnvManifest) -> dict[str, Any] | None:
    """Governed lock declaration applied by ``cxas push --governed-lock``."""
    if env.locked is None:
        return None
    return {MANIFEST_LOCKED_KEY: env.locked}


def write_build_manifest(ctx: StagingContext) -> Path:
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id=ctx.profile.profile_id,
            channel=ctx.channel,
            environment=ctx.environment,
        ),
        model_pins=_manifest_model_pins(ctx.env_manifest),
        lock_policy=_manifest_lock_policy(ctx.env_manifest),
        python_lib=ctx.python_lib,
    )
    manifest_path = ctx.staging_dir / BUILD_MANIFEST_FILENAME
    manifest.save_json(manifest_path)
    return manifest_path
