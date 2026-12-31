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

from typing import TYPE_CHECKING

import yaml

from cxas_scrapi.build.manifests import CHANNEL_PROFILE_TYPES
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BuildManifest,
    MemberSpec,
    channel_slug,
    write_utf8_lf,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.context import ConfigMap, StagingContext

__all__ = ["write_build_manifest", "write_deployment_manifest"]


def write_deployment_manifest(ctx: StagingContext) -> str:
    dep_dir = ctx.staging_dir / "deployments"
    try:
        dep_dir.mkdir(exist_ok=True)
    except OSError as exc:
        raise BuildError(
            f"Cannot create deployments directory '{dep_dir}': {exc}"
        ) from exc
    slug = channel_slug(ctx.channel)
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
    write_utf8_lf(
        dep_dir / f"{slug}.yaml",
        yaml.safe_dump(dep_data, sort_keys=False, allow_unicode=True),
    )
    return slug


def write_build_manifest(
    ctx: StagingContext,
    *,
    dest_dir: Path | None = None,
    brand_level: bool = False,
    deduped: bool | None = None,
    bundle_sha256: str | None = None,
    artifact_path: str | None = None,
    deployments: tuple[str, ...] = (),
) -> Path:
    app_id = (
        ctx.distribution.app_id
        if ctx.distribution is not None
        else ctx.resolved_env.app_id
    )
    dep_id: str | None = None
    if not brand_level:
        dep_id = (
            ctx.deployment.deployment_id
            if ctx.deployment is not None
            else ctx.channel_caps.deployment_id
        )
    pins_dict = ctx.model_pins.to_dict() if ctx.model_pins is not None else None
    lock_policy = (
        ctx.resolved_env.locked if ctx.resolved_env.locked_configured else None
    )
    manifest = BuildManifest(
        member=MemberSpec(
            profile_id=ctx.profile.profile_id,
            environment=ctx.environment,
            channel=None if brand_level else ctx.channel,
            app_id=app_id,
            deployment_id=dep_id,
        ),
        deduped=deduped,
        bundle_sha256=bundle_sha256,
        artifact_path=artifact_path,
        deployments=deployments,
        python_lib=ctx.python_lib,
        model_pins=pins_dict or None,
        lock_policy=lock_policy,
    )
    target_dir = dest_dir if dest_dir is not None else ctx.staging_dir
    manifest_path = target_dir / BUILD_MANIFEST_FILENAME
    manifest.save_json(manifest_path)
    return manifest_path
