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

"""Deterministic Profile-Based Build engine for CXAS."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from cxas_scrapi.build.app_config import (
    merge_app_config,
    validate_final_app_configs,
)
from cxas_scrapi.build.brand_variables import compute_brand_variables
from cxas_scrapi.build.context import ENV_JSON_FILENAME, StagingContext
from cxas_scrapi.build.file_renderer import (
    extract_app_resource_name,
    render_single_file,
)
from cxas_scrapi.build.manifest_writer import (
    write_build_manifest,
    write_deployment_manifest,
)
from cxas_scrapi.build.manifests import Manifests, load_manifests
from cxas_scrapi.build.resource_pruning import (
    PruneResult,
    prune_resource_dir,
    validate_entry_agent,
)
from cxas_scrapi.build.staging import (
    BUILD_MARKER_FILE,
    collect_manifest_referenced_files,
    is_build_output,
    is_in_archive_roots,
    make_tree_writable,
    mkdirs_tracked,
    prune_stale_build_outputs,
    remove_empty_dirs,
    resolve_input_dirs,
    rollback_swapped_targets,
    stage_ignore,
    swap_staging_dir,
    validate_build_paths,
    validate_output_target,
)
from cxas_scrapi.build.template_engine import (
    AGENTS_DIR,
    TOOLS_DIR,
    BuildRenderer,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    PrunedResources,
)
from cxas_scrapi.core.packaging import package_app_archive

if TYPE_CHECKING:
    from cxas_scrapi.build.manifests import ChannelCapabilities, ChannelPolicy
    from cxas_scrapi.build.resource_identity import ResourceIdentity

__all__ = [
    "BuildError",
    "BuildReport",
    "build_all",
    "build_app",
    "is_build_output",
    "merge_app_config",
]


class BuildReport(BaseModel):
    """Summary of one built profile/channel CES app."""

    profile_id: str
    channel: str
    environment: str
    out_dir: Path
    zip_path: Path | None = None
    manifest_path: Path | None = None
    warnings: list[str] = Field(default_factory=list)
    brand_variables: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class _StagedPruning:
    agents: PruneResult
    tools: PruneResult
    expected_ids: dict[Path, ResourceIdentity]
    has_agents: bool


def _resolve_channel_caps(
    pol: ChannelPolicy, profile_id: str, channel: str
) -> ChannelCapabilities:
    try:
        return pol.channels[channel]
    except KeyError as exc:
        raise BuildError(
            f"Channel {channel} not permitted for profile {profile_id}."
        ) from exc


def _prune_staged_collections(
    staging_dir: Path,
    caps: ChannelCapabilities,
    prelim: BuildRenderer,
) -> _StagedPruning:
    exp: dict[Path, ResourceIdentity] = {}
    tools_res = (
        prune_resource_dir(
            staging_dir, set(caps.disabled_tools), TOOLS_DIR, prelim, exp
        )
        if caps.disabled_tools
        else PruneResult()
    )
    if caps.disabled_agents:
        agents_res = prune_resource_dir(
            staging_dir, set(caps.disabled_agents), AGENTS_DIR, prelim, exp
        )
        return _StagedPruning(
            agents=agents_res,
            tools=tools_res,
            expected_ids=exp,
            has_agents=bool(agents_res.surviving_ids),
        )
    agents_dir = staging_dir / AGENTS_DIR
    has_agents = agents_dir.is_dir() and any(agents_dir.iterdir())
    return _StagedPruning(
        agents=PruneResult(),
        tools=tools_res,
        expected_ids=exp,
        has_agents=has_agents,
    )


def _prepare_staging_context(
    core_dir: Path,
    staging_dir: Path,
    manifests: Manifests,
    target: tuple[str, str, str],
) -> StagingContext:
    pid, ch, env = target
    p, pol, env_m = (
        manifests.profile(pid),
        manifests.policy(pid),
        manifests.env(env),
    )
    caps = _resolve_channel_caps(pol, pid, ch)
    shutil.copytree(
        core_dir,
        staging_dir,
        dirs_exist_ok=True,
        ignore=stage_ignore(core_dir, manifests.root),
    )
    make_tree_writable(staging_dir)
    if env_m.overrides and not (staging_dir / ENV_JSON_FILENAME).exists():
        (staging_dir / ENV_JSON_FILENAME).write_text("{}\n", "utf-8")
    prelim = BuildRenderer.from_context(
        p, pol, env_m, ch, env, allow_resource_conditionals=False
    )
    app_name = extract_app_resource_name(staging_dir, prelim)
    if app_name is not None:
        prelim = replace(prelim, app_resource_name=app_name)
    pruning = _prune_staged_collections(staging_dir, caps, prelim)
    renderer = prelim.with_disabled(
        pruning.agents.disabled_ids, pruning.tools.disabled_ids
    )
    final_app_name = extract_app_resource_name(staging_dir, renderer)
    if final_app_name != renderer.app_resource_name:
        renderer = replace(
            prelim, app_resource_name=final_app_name
        ).with_disabled(pruning.agents.disabled_ids, pruning.tools.disabled_ids)
    if caps.disabled_agents:
        validate_entry_agent(
            caps.entry_agent,
            ch,
            pruning.agents.disabled_ids,
            pruning.agents.surviving_ids,
            app_resource_name=renderer.app_resource_name,
        )
    env_lbl = str(manifests.root / "envs" / f"{env}.yaml")
    layers = ((env_lbl, env_m.app),) if env_m.app is not None else ()
    return StagingContext(
        core_dir=core_dir,
        staging_dir=staging_dir,
        manifests=manifests,
        renderer=renderer,
        profile=p,
        policy=pol,
        env_manifest=env_m,
        channel=ch,
        environment=env,
        channel_caps=caps,
        env_source_label=env_lbl,
        app_layers=layers,
        has_agents=pruning.has_agents,
        pruned=PrunedResources(
            agents=tuple(sorted(pruning.agents.removed_ids)),
            tools=tuple(sorted(pruning.tools.removed_ids)),
        ),
        brand_variables=compute_brand_variables(p, ch, env),
        expected_resource_ids=pruning.expected_ids,
        surviving_agents=pruning.agents.surviving_ids,
    )


def _run_staging_build(
    ctx: StagingContext, *, package_zip: bool
) -> tuple[list[str], str]:
    warnings: list[str] = []
    for root, dirs, files in os.walk(ctx.staging_dir):
        dirs.sort()
        root_path = Path(root)
        for fname in sorted(files):
            fpath = root_path / fname
            if is_in_archive_roots(fpath.relative_to(ctx.staging_dir)):
                warnings.extend(render_single_file(fpath, ctx))
    extra_files = sorted(collect_manifest_referenced_files(ctx.staging_dir))
    for fpath in extra_files:
        warnings.extend(render_single_file(fpath, ctx))
    validate_final_app_configs(ctx, extra_files=extra_files)
    slug = write_deployment_manifest(ctx)
    (ctx.staging_dir / BUILD_MARKER_FILE).write_text("cxas-build\n", "utf-8")
    write_build_manifest(ctx)
    if package_zip:
        staged_zip = ctx.staging_dir / f"{ctx.profile.profile_id}_{slug}.zip"
        try:
            package_app_archive(
                ctx.staging_dir, staged_zip, wrapper_dir="agent"
            )
        except (OSError, ValueError) as exc:
            raise BuildError(
                f"Failed to package {staged_zip.name}: {exc}"
            ) from exc
    return warnings, slug


def _stage_target(
    core_dir: Path,
    manifests: Manifests,
    target: tuple[str, str, str],
    out_dir: Path,
    staging: Path,
    *,
    package_zip: bool,
) -> tuple[Path, BuildReport]:
    pid, ch, env = target
    try:
        ctx = _prepare_staging_context(core_dir, staging, manifests, target)
        warnings, slug = _run_staging_build(ctx, package_zip=package_zip)
    except BuildError as exc:
        # Report source paths, never the temporary staging dir.
        raise BuildError(str(exc).replace(str(staging), str(core_dir))) from exc
    report = BuildReport(
        profile_id=pid,
        channel=ch,
        environment=env,
        out_dir=out_dir,
        zip_path=out_dir / f"{pid}_{slug}.zip" if package_zip else None,
        manifest_path=out_dir / BUILD_MANIFEST_FILENAME,
        warnings=warnings,
        brand_variables=dict(ctx.brand_variables),
    )
    return staging, report


def _create_staging_dir(out_dir: Path, created: list[Path]) -> Path:
    try:
        mkdirs_tracked(out_dir.parent, created)
        return Path(
            tempfile.mkdtemp(prefix=f".{out_dir.name}.tmp-", dir=out_dir.parent)
        )
    except OSError as exc:
        raise BuildError(
            f"Cannot prepare staging directory under '{out_dir.parent}': {exc}"
        ) from exc


def _build_targets(
    core_dir: Path,
    manifests: Manifests,
    targets: list[tuple[tuple[str, str, str], Path]],
    *,
    package_zip: bool = False,
) -> list[BuildReport]:
    """Validate and stage every target, then swap all into place.

    No output directory is touched unless every target staged successfully.
    """
    for (pid, ch, env), out_dir in targets:
        manifests.profile(pid)
        manifests.env(env)
        _resolve_channel_caps(manifests.policy(pid), pid, ch)
        validate_build_paths(core_dir, manifests.root, out_dir)
    if not targets:
        return []
    created: list[Path] = []
    staging_dirs: list[Path] = []
    staged: list[tuple[Path, BuildReport]] = []
    swapped: list[tuple[Path, Path | None]] = []
    try:
        for target, out_dir in targets:
            # Stage as a sibling of out_dir so the final swap is a
            # same-directory (same-filesystem) rename.
            staging_dir = _create_staging_dir(out_dir, created)
            staging_dirs.append(staging_dir)
            staged.append(
                _stage_target(
                    core_dir,
                    manifests,
                    target,
                    out_dir,
                    staging_dir,
                    package_zip=package_zip,
                )
            )
        for idx, (staging, report) in enumerate(staged):
            backup = swap_staging_dir(staging, report.out_dir)
            swapped.append((report.out_dir, backup))
            staged[idx] = (report.out_dir, report)
    except BaseException:
        rollback_swapped_targets(swapped)
        for staging_dir in staging_dirs:
            make_tree_writable(staging_dir)
            shutil.rmtree(staging_dir, ignore_errors=True)
        remove_empty_dirs(created)
        raise
    for _out_dir, backup in swapped:
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
    return [report for _, report in staged]


def build_app(
    core_dir: str | Path,
    manifests_dir: str | Path,
    profile_id: str,
    channel: str,
    environment: str,
    out_dir: str | Path,
    *,
    package_zip: bool = False,
) -> BuildReport:
    """Build one CES app for ``(profile_id, channel, environment)``."""
    core, mpath = resolve_input_dirs(core_dir, manifests_dir)
    out = validate_output_target(Path(out_dir), "output directory")
    validate_build_paths(core, mpath, out)
    tgt = (profile_id, channel, environment)
    return _build_targets(
        core,
        load_manifests(mpath),
        [(tgt, out)],
        package_zip=package_zip,
    )[0]


def build_all(
    core_dir: str | Path,
    manifests_dir: str | Path,
    out_root: str | Path,
    environment: str,
    *,
    package_zip: bool = False,
) -> list[BuildReport]:
    """Build every ``(profile_id, channel)`` pair declared in manifests."""
    core, mpath = resolve_input_dirs(core_dir, manifests_dir)
    out_root_path = validate_output_target(Path(out_root), "output root")
    validate_build_paths(core, mpath, out_root_path, require_marker=False)
    manifests = load_manifests(mpath)
    manifests.env(environment)
    targets: list[tuple[tuple[str, str, str], Path]] = []
    for pid, pol in sorted(manifests.policies.items()):
        p_out = validate_output_target(
            out_root_path / pid, "profile output directory"
        )
        for ch in sorted(pol.channels):
            c_out = validate_output_target(
                p_out / ch.lower(), "output directory", require_marker=True
            )
            targets.append(((pid, ch, environment), c_out))
    reports = _build_targets(
        core,
        manifests,
        targets,
        package_zip=package_zip,
    )
    prune_stale_build_outputs(
        out_root_path, {out_dir.resolve() for _, out_dir in targets}
    )
    return reports
