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
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from cxas_scrapi.build.app_config import (
    merge_app_config,
    validate_final_app_configs,
)
from cxas_scrapi.build.brand_variables import compute_brand_variables
from cxas_scrapi.build.config_io import read_json_strict
from cxas_scrapi.build.context import ENV_JSON_FILENAME, StagingContext
from cxas_scrapi.build.distribution import (
    BuildTarget,
    StagedBuild,
    cleanup_staged_distribution_zips,
    collect_prior_distribution_artifacts,
    commit_distribution_zips,
    compute_sha256,
    find_matching_deployment,
    plan_build_targets,
    stage_distribution_zips,
)
from cxas_scrapi.build.file_renderer import (
    extract_app_resource_name,
    render_single_file,
)
from cxas_scrapi.build.forbidden_tokens_guardrail import (
    synthesize_forbidden_tokens_guardrail,
)
from cxas_scrapi.build.manifest_writer import (
    write_build_manifest,
    write_deployment_manifest,
)
from cxas_scrapi.build.manifests import (
    Manifests,
    load_manifests,
    load_manifests_for_env,
)
from cxas_scrapi.build.model_pins import apply_model_pins, extract_model_pins
from cxas_scrapi.build.output_fs import (
    BUILD_MARKER_FILE,
    collect_manifest_referenced_files,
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
from cxas_scrapi.build.resource_pruning import (
    prune_resource_dir,
    validate_entry_agent,
)
from cxas_scrapi.build.template_engine import (
    AGENTS_DIR,
    TOOLS_DIR,
    BuildRenderer,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.artifact_lock import artifact_lock
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    artifact_descriptor_path,
    write_utf8_lf,
)
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.core.python_bundler import (
    PythonBundlerError,
    bundle_python_lib,
)
from cxas_scrapi.utils.app_layout import FIELD_MODEL
from cxas_scrapi.utils.envs import EnvError, load_env

if TYPE_CHECKING:
    from collections.abc import Mapping

    from cxas_scrapi.build.manifests import ChannelCapabilities, ChannelPolicy
    from cxas_scrapi.build.resource_identity import IdentitySnapshot
    from cxas_scrapi.utils.envs import ResolvedEnv

__all__ = [
    "BuildError",
    "BuildReport",
    "build_all",
    "build_app",
]

MAX_TOTAL_ARCHIVE_BYTES = 32 * 1024 * 1024


class BuildReport(BaseModel):
    """Summary of one built profile/channel CES app."""

    profile_id: str
    channel: str
    environment: str
    out_dir: Path
    zip_path: Path | None = None
    zip_sha256: str | None = None
    deduped: bool = False
    manifest_path: Path | None = None
    warnings: list[str] = Field(default_factory=list)
    brand_variables: dict[str, Any] = Field(default_factory=dict)


def _resolve_channel_caps(
    pol: ChannelPolicy,
    profile_id: str,
    channel: str,
    *,
    modality: str | None = None,
) -> ChannelCapabilities:
    try:
        caps = pol.channels[channel]
    except KeyError as exc:
        raise BuildError(
            f"Channel {channel} not permitted for profile {profile_id}."
        ) from exc
    if modality is not None and modality not in caps.supported_modalities:
        raise BuildError(
            f"Modality '{modality}' not permitted for profile '{profile_id}' "
            f"channel '{channel}' (allowed: {caps.supported_modalities})."
        )
    return caps


def _load_build_env(
    environment: str,
    *,
    start_dir: Path,
    project_root: Path | None = None,
) -> ResolvedEnv:
    try:
        resolved = load_env(
            environment, start_dir=start_dir, project_root=project_root
        )
    except EnvError as exc:
        raise BuildError(str(exc)) from exc
    if resolved is None:
        raise BuildError(f"Environment '{environment}' could not be resolved.")
    return resolved


def _read_env_file_layer(resolved_env: ResolvedEnv) -> dict[str, Any]:
    env_file = resolved_env.env_file
    if env_file is None or not env_file.is_file():
        return {}
    file_data = read_json_strict(env_file)
    if not isinstance(file_data, dict):
        raise BuildError(f"{env_file}: expected a JSON object at top level.")
    return file_data


def _merge_env_layers(*layers: Mapping[str, Any] | None) -> dict[str, Any]:
    """Deep-merge env layers in order, preserving ``None`` tombstones."""
    merged: dict[str, Any] = {}
    for layer in layers:
        if layer:
            merged = merge_app_config(merged, layer, delete_none=False)
    return merged


def _prepare_staging_context(
    core_dir: Path,
    staging_dir: Path,
    manifests: Manifests,
    resolved_env: ResolvedEnv,
    target: BuildTarget,
) -> StagingContext:
    pid, ch, env = target.profile_id, target.channel, target.environment
    p, pol = manifests.profile(pid), manifests.policy(pid)
    modality = target.deployment.modality if target.deployment else None
    caps = _resolve_channel_caps(pol, pid, ch, modality=modality)
    shutil.copytree(
        core_dir,
        staging_dir,
        dirs_exist_ok=True,
        ignore=stage_ignore(core_dir, manifests.root),
    )
    make_tree_writable(staging_dir)
    file_vars = _read_env_file_layer(resolved_env)
    dist_vars = target.distribution.env_vars if target.distribution else None
    config_vars = _merge_env_layers(resolved_env.env_vars, dist_vars)
    env_vars = _merge_env_layers(file_vars, resolved_env.env_vars, dist_vars)
    if (
        merge_app_config({}, env_vars, delete_none=True)
        and not (staging_dir / ENV_JSON_FILENAME).exists()
    ):
        write_utf8_lf(staging_dir / ENV_JSON_FILENAME, "{}\n")
    prelim = BuildRenderer.from_context(
        p,
        pol,
        config_vars,
        ch,
        env,
        literal_env_vars=file_vars,
        allow_resource_conditionals=False,
    )
    app_name = extract_app_resource_name(staging_dir, prelim)
    if app_name is not None:
        prelim = replace(prelim, app_resource_name=app_name)
    expected_ids: dict[Path, IdentitySnapshot] = {}
    tools_res = prune_resource_dir(
        staging_dir, set(caps.disabled_tools), TOOLS_DIR, prelim, expected_ids
    )
    agents_res = prune_resource_dir(
        staging_dir, set(caps.disabled_agents), AGENTS_DIR, prelim, expected_ids
    )
    renderer = prelim.with_disabled(
        agents_res.disabled_ids, tools_res.disabled_ids
    )
    if caps.disabled_agents:
        validate_entry_agent(
            caps.entry_agent,
            ch,
            agents_res.disabled_ids,
            agents_res.surviving_ids,
            app_resource_name=renderer.app_resource_name,
        )
    env_lbl = str(resolved_env.source_path)
    model_pins = extract_model_pins(
        resolved_env, render_text=renderer.render_string
    )
    return StagingContext(
        core_dir=core_dir,
        staging_dir=staging_dir,
        manifests=manifests,
        renderer=renderer,
        profile=p,
        policy=pol,
        resolved_env=resolved_env,
        channel=ch,
        environment=env,
        channel_caps=caps,
        env_source_label=env_lbl,
        distribution=target.distribution,
        deployment=target.deployment,
        env_vars=env_vars,
        brand_variables=compute_brand_variables(
            p, ch, env, include_channel=target.distribution is None
        ),
        expected_resource_ids=expected_ids,
        surviving_agents=agents_res.surviving_ids,
        model_pins=model_pins,
    )


def _check_zip_archive_size(zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        total_bytes = sum(info.file_size for info in zf.infolist())
    if total_bytes > MAX_TOTAL_ARCHIVE_BYTES:
        raise BuildError(
            f"Archive {zip_path.name} exceeds total archive budget: "
            f"{total_bytes} bytes > {MAX_TOTAL_ARCHIVE_BYTES} bytes."
        )


def _check_staged_zip_sizes(staged_zips: list[tuple[Path, Path]]) -> None:
    """Re-check distribution ZIPs, which also carry the build manifest."""
    for stage_zip, _dest_zip in staged_zips:
        _check_zip_archive_size(stage_zip)


def _bundle_staged_python_lib(
    ctx: StagingContext,
    warnings: list[str],
    *,
    native_python_env: bool,
    package_zip: bool,
) -> tuple[list[Path], list[tuple[str, str]]]:
    try:
        report = bundle_python_lib(
            ctx.staging_dir, native_python_env=native_python_env
        )
    except PythonBundlerError as exc:
        raise BuildError(f"Shared Python bundling failed: {exc}") from exc
    if native_python_env and package_zip:
        warnings.append(
            "pythonEnvFiles/ is not packaged into ZIP archives under "
            "--native-python-env; upload pythonEnvFiles/ separately."
        )
    ctx.python_lib = (
        report.summary()
        if report.python_lib_present or report.bundled_bytes
        else None
    )
    return list(report.python_lib_files), list(report.bundled_sources)


def _package_staged_zip(ctx: StagingContext, slug: str) -> Path:
    staged_zip = ctx.staging_dir / f"{ctx.profile.profile_id}_{slug}.zip"
    try:
        package_app_archive(ctx.staging_dir, staged_zip)
    except (OSError, ValueError) as exc:
        raise BuildError(f"Failed to package {staged_zip.name}: {exc}") from exc
    _check_zip_archive_size(staged_zip)
    return staged_zip


def _deployment_sets_model(ctx: StagingContext) -> bool:
    if ctx.deployment is None or not ctx.deployment.model_settings:
        return False
    rendered = ctx.renderer.render_config(
        ctx.deployment.model_settings,
        f"{ctx.env_source_label}: deployment.model_settings",
    )
    raw = rendered.get(FIELD_MODEL)
    return isinstance(raw, str) and bool(raw.strip())


def _run_staging_build(
    ctx: StagingContext,
    *,
    package_zip: bool,
    content_only_zip: bool = False,
    native_python_env: bool = False,
) -> tuple[list[str], str, Path | None]:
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
    synthesize_forbidden_tokens_guardrail(ctx.staging_dir, ctx.profile)
    apply_model_pins(
        ctx.staging_dir,
        ctx.model_pins,
        pin_app=not _deployment_sets_model(ctx),
    )
    python_lib_files, bundled_sources = _bundle_staged_python_lib(
        ctx,
        warnings,
        native_python_env=native_python_env,
        package_zip=package_zip,
    )
    # ``python_lib/`` ships inside bundled entrypoints, so validate it too.
    validate_final_app_configs(
        ctx,
        extra_files=[*extra_files, *python_lib_files],
        extra_sources=bundled_sources,
    )
    slug = write_deployment_manifest(ctx)
    write_utf8_lf(ctx.staging_dir / BUILD_MARKER_FILE, "cxas-build\n")
    if not content_only_zip:
        write_build_manifest(ctx)
    staged_zip = _package_staged_zip(ctx, slug) if package_zip else None
    return warnings, slug, staged_zip


def _stage_target(
    core_dir: Path,
    manifests: Manifests,
    resolved_env: ResolvedEnv,
    target: BuildTarget,
    staging: Path,
    *,
    package_zip: bool,
    content_only_zip: bool = False,
    native_python_env: bool = False,
) -> StagedBuild:
    try:
        ctx = _prepare_staging_context(
            core_dir, staging, manifests, resolved_env, target
        )
        warnings, slug, staged_zip = _run_staging_build(
            ctx,
            package_zip=package_zip,
            content_only_zip=content_only_zip,
            native_python_env=native_python_env,
        )
    except BuildError as exc:
        # Report source paths, never the temporary staging dir.
        raise type(exc)(str(exc).replace(str(staging), str(core_dir))) from exc
    zip_sha = compute_sha256(staged_zip) if staged_zip is not None else None
    report = BuildReport(
        profile_id=target.profile_id,
        channel=target.channel,
        environment=target.environment,
        out_dir=target.out_dir,
        zip_path=(
            target.out_dir / f"{target.profile_id}_{slug}.zip"
            if package_zip
            else None
        ),
        zip_sha256=zip_sha,
        manifest_path=target.out_dir / BUILD_MANIFEST_FILENAME,
        warnings=warnings,
        brand_variables=dict(ctx.brand_variables),
    )
    return StagedBuild(
        ctx=ctx,
        staged_zip=staged_zip,
        report=report,
        dep_slug=target.dep_slug,
    )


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


def _validate_targets(
    core_dir: Path, manifests: Manifests, targets: list[BuildTarget]
) -> None:
    for tgt in targets:
        manifests.profile(tgt.profile_id)
        modality = tgt.deployment.modality if tgt.deployment else None
        _resolve_channel_caps(
            manifests.policy(tgt.profile_id),
            tgt.profile_id,
            tgt.channel,
            modality=modality,
        )
        validate_build_paths(core_dir, manifests.root, tgt.out_dir)


def _commit_staged_targets(
    staged_items: list[StagedBuild],
    swapped: list[tuple[Path, Path | None]],
    dedupe_root: Path | None,
    staged_zips: list[tuple[Path, Path]],
) -> None:
    lock_paths = [item.report.out_dir for item in staged_items]
    if dedupe_root is not None:
        for _stage_zip, dest_zip in staged_zips:
            lock_paths.extend((dest_zip, artifact_descriptor_path(dest_zip)))
    with artifact_lock(*lock_paths):
        prior_artifacts = (
            collect_prior_distribution_artifacts(dedupe_root)
            if dedupe_root is not None
            else set()
        )
        try:
            for item in staged_items:
                backup = swap_staging_dir(
                    item.ctx.staging_dir, item.report.out_dir
                )
                swapped.append((item.report.out_dir, backup))
            if dedupe_root is not None:
                commit_distribution_zips(
                    staged_items,
                    staged_zips,
                    dedupe_root,
                    prior_artifacts,
                )
        except BaseException:
            rollback_swapped_targets(swapped)
            swapped.clear()
            raise


def _cleanup_failed_build(
    swapped: list[tuple[Path, Path | None]],
    staging_dirs: list[Path],
    created: list[Path],
) -> None:
    if swapped:
        with artifact_lock(*(out_dir for out_dir, _ in swapped)):
            rollback_swapped_targets(swapped)
    for staging_dir in staging_dirs:
        make_tree_writable(staging_dir)
        shutil.rmtree(staging_dir, ignore_errors=True)
    remove_empty_dirs(created)


def _build_targets(
    core_dir: Path,
    manifests: Manifests,
    resolved_env: ResolvedEnv,
    targets: list[BuildTarget],
    *,
    package_zip: bool = False,
    dedupe_out_root: Path | None = None,
    native_python_env: bool = False,
) -> list[BuildReport]:
    """Validate and stage every target, then swap all into place.

    No output directory is touched unless every target staged successfully.
    """
    _validate_targets(core_dir, manifests, targets)
    if not targets:
        return []
    dedupe_root = dedupe_out_root if package_zip else None
    created: list[Path] = []
    staging_dirs: list[Path] = []
    staged_items: list[StagedBuild] = []
    swapped: list[tuple[Path, Path | None]] = []
    zip_stage_dir: Path | None = None
    try:
        for tgt in targets:
            # Stage as a sibling of out_dir so the final swap is a
            # same-directory (same-filesystem) rename.
            staging_dir = _create_staging_dir(tgt.out_dir, created)
            staging_dirs.append(staging_dir)
            staged_items.append(
                _stage_target(
                    core_dir,
                    manifests,
                    resolved_env,
                    tgt,
                    staging_dir,
                    package_zip=package_zip,
                    content_only_zip=dedupe_root is not None,
                    native_python_env=native_python_env,
                )
            )
        staged_zips: list[tuple[Path, Path]] = []
        if dedupe_root is not None:
            cleanup_staged_distribution_zips(staged_items)
            mkdirs_tracked(dedupe_root, created)
            zip_stage_dir = Path(
                tempfile.mkdtemp(dir=dedupe_root, prefix=".tmp-dist-zips-")
            )
            staging_dirs.append(zip_stage_dir)
            staged_zips = stage_distribution_zips(
                staged_items, dedupe_root, zip_stage_dir
            )
            _check_staged_zip_sizes(staged_zips)
        _commit_staged_targets(staged_items, swapped, dedupe_root, staged_zips)
    except BaseException:
        _cleanup_failed_build(swapped, staging_dirs, created)
        raise
    finally:
        if zip_stage_dir is not None:
            shutil.rmtree(zip_stage_dir, ignore_errors=True)
    for _out_dir, backup in swapped:
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
    return [item.report for item in staged_items]


def build_app(
    core_dir: str | Path,
    manifests_dir: str | Path,
    profile_id: str,
    channel: str,
    environment: str,
    out_dir: str | Path,
    *,
    package_zip: bool = False,
    project_root: str | Path | None = None,
    deployment: str | None = None,
    native_python_env: bool = False,
) -> BuildReport:
    """Build one CES app for ``(profile_id, channel, environment)``."""
    core, mpath = resolve_input_dirs(core_dir, manifests_dir)
    out = validate_output_target(Path(out_dir), "output directory")
    validate_build_paths(core, mpath, out)
    pinned_root = Path(project_root) if project_root is not None else None
    start_dir = pinned_root if pinned_root is not None else mpath.parent
    resolved_env = _load_build_env(
        environment, start_dir=start_dir, project_root=pinned_root
    )
    manifests = (
        load_manifests_for_env(
            resolved_env.project_root, resolved_env, manifests_root=mpath
        )
        if resolved_env.distributions
        else load_manifests(mpath)
    )
    dist = resolved_env.distributions.get(profile_id)
    dep, dep_slug = find_matching_deployment(
        dist, channel, brand=profile_id, deployment_key=deployment
    )
    tgt = BuildTarget(
        profile_id=profile_id,
        channel=channel,
        environment=resolved_env.name,
        out_dir=out,
        dep_slug=dep_slug,
        distribution=dist,
        deployment=dep,
    )
    return _build_targets(
        core,
        manifests,
        resolved_env,
        [tgt],
        package_zip=package_zip,
        native_python_env=native_python_env,
    )[0]


def build_all(
    core_dir: str | Path,
    manifests_dir: str | Path,
    out_root: str | Path,
    environment: str,
    *,
    package_zip: bool = False,
    project_root: str | Path | None = None,
    native_python_env: bool = False,
) -> list[BuildReport]:
    """Build every distribution or ``(profile_id, channel)`` pair for env."""
    core, mpath = resolve_input_dirs(core_dir, manifests_dir)
    out_root_path = validate_output_target(Path(out_root), "output root")
    validate_build_paths(core, mpath, out_root_path, require_marker=False)
    pinned_root = Path(project_root) if project_root is not None else None
    start_dir = pinned_root if pinned_root is not None else mpath.parent
    resolved_env = _load_build_env(
        environment, start_dir=start_dir, project_root=pinned_root
    )
    manifests, targets, dedupe_root = plan_build_targets(
        mpath, out_root_path, resolved_env.name, resolved_env
    )
    reports = _build_targets(
        core,
        manifests,
        resolved_env,
        targets,
        package_zip=package_zip,
        dedupe_out_root=dedupe_root,
        native_python_env=native_python_env,
    )
    prune_stale_build_outputs(
        out_root_path, {tgt.out_dir.resolve() for tgt in targets}
    )
    return reports
