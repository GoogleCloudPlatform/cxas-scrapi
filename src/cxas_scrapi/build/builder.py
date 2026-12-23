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

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, Field

from cxas_scrapi.build.app_config import (
    apply_default_model_settings,
    finalize_app_config,
    merge_app_config,
    validate_final_app_configs,
)
from cxas_scrapi.build.brand_variables import compute_brand_variables
from cxas_scrapi.build.config_io import read_json_strict, read_yaml_text
from cxas_scrapi.build.context import StagingContext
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
from cxas_scrapi.build.manifest_writer import (
    write_build_manifest,
    write_deployment_manifest,
)
from cxas_scrapi.build.manifests import (
    Manifests,
    load_manifests,
    load_manifests_for_env,
)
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
from cxas_scrapi.build.tokens import (
    BuildError,
    build_identity_block,
    build_token_replacements,
    find_dangling_tokens,
    validate_modalities,
)
from cxas_scrapi.core.app_tree import is_openapi_schema_document
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.envs import EnvError, load_env
from cxas_scrapi.utils.yaml_utils import YAML_EXTENSIONS, load_yaml_12

if TYPE_CHECKING:
    from collections.abc import Mapping

    from cxas_scrapi.build.manifests import ChannelCapabilities, ChannelPolicy
    from cxas_scrapi.utils.envs import ResolvedEnv

__all__ = [
    "BuildError",
    "BuildReport",
    "build_all",
    "build_app",
]

_GLOBAL_INSTRUCTION_FILE = Path("global_instruction.txt")
_IDENTITY_BLOCK_TOKEN = "@@profile.identity_block@@"
_ENV_JSON_FILE = Path("environment.json")
_APP_JSON_FILE = Path("app.json")
_APP_YAML_FILES = (Path("app.yaml"), Path("app.yml"))
_TEXT_EXTENSIONS = frozenset({".txt", ".md"})
_PYTHON_EXTENSION = ".py"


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
    if caps.disabled_agents or caps.disabled_tools:
        raise BuildError(
            f"Channel '{channel}' for profile '{profile_id}' declares "
            "disabled_agents/disabled_tools, which require pruning support "
            "not enabled in this build."
        )
    if modality is not None and modality not in caps.supported_modalities:
        raise BuildError(
            f"Modality '{modality}' not permitted for profile '{profile_id}' "
            f"channel '{channel}' (allowed: {caps.supported_modalities})."
        )
    return caps


def _prepare_env_json(data: Any, path: Path, ctx: StagingContext) -> Any:
    if not isinstance(data, dict):
        raise BuildError(
            f"{path}: expected a JSON object at the top level, "
            f"got {type(data).__name__}."
        )
    return (
        merge_app_config(data, ctx.env_vars, delete_none=False)
        if ctx.env_vars
        else data
    )


def _render_config_data(path: Path, data: Any, ctx: StagingContext) -> Any:
    try:
        return ctx.render_data(data)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc


def _render_json_file(path: Path, ctx: StagingContext) -> None:
    rel_path = path.relative_to(ctx.staging_dir)
    is_env = rel_path == _ENV_JSON_FILE
    data = read_json_strict(path)
    env_changed = is_env and bool(ctx.env_vars)
    if is_env:
        data = _prepare_env_json(data, path, ctx)
    rendered = _render_config_data(path, data, ctx)
    app_modified = False
    if rel_path == _APP_JSON_FILE and isinstance(rendered, dict):
        rendered, app_modified = finalize_app_config(
            rendered, rel_path.name, ctx
        )
    elif isinstance(rendered, dict):
        app_modified = apply_default_model_settings(rendered, rel_path, ctx)
    if not (env_changed or app_modified or rendered != data):
        return
    try:
        payload = json.dumps(
            rendered, indent=2, allow_nan=False, ensure_ascii=False
        )
    except (TypeError, ValueError) as exc:
        raise BuildError(f"{rel_path}: cannot serialize JSON: {exc}") from exc
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(payload + "\n")


def _read_utf8_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: cannot read UTF-8 text: {exc}") from exc


def _render_text_file(path: Path, ctx: StagingContext) -> None:
    rel_path = path.relative_to(ctx.staging_dir)
    text = _read_utf8_text(path)
    is_global = rel_path == _GLOBAL_INSTRUCTION_FILE
    # Split around the identity placeholder so the verbatim identity block
    # is inserted after rendering and never parsed as template syntax.
    try:
        segments = text.split(_IDENTITY_BLOCK_TOKEN) if is_global else [text]
        parts = [ctx.substitute_tokens(part) for part in segments]
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    template = _IDENTITY_BLOCK_TOKEN.join(parts)
    validate_modalities(template, rel_path)
    if is_global:
        id_block = build_identity_block(ctx.manifests, ctx.profile.profile_id)
        template = (
            id_block.join(parts)
            if len(parts) > 1
            else f"{id_block}\n\n{template}"
        )
    elif template == text:
        return
    path.write_bytes(template.encode("utf-8"))


def _render_yaml_file(path: Path, ctx: StagingContext) -> None:
    text = _read_utf8_text(path)
    data = read_yaml_text(path, text)
    rel = path.relative_to(ctx.staging_dir)
    is_app = rel in _APP_YAML_FILES
    rendered = _render_config_data(path, data, ctx)
    token_changed = rendered != data
    data = rendered
    modified = False
    if is_app:
        data = {} if data is None else data
        if isinstance(data, dict):
            data, modified = finalize_app_config(data, rel.name, ctx)
    elif isinstance(data, dict):
        modified = apply_default_model_settings(data, rel, ctx)
    if token_changed or modified:
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


def _render_extensionless_openapi(path: Path, ctx: StagingContext) -> bool:
    try:
        text = path.read_text("utf-8")
        is_json = text.lstrip().startswith("{")
        data = json.loads(text) if is_json else load_yaml_12(text)
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return False
    if not is_openapi_schema_document(data):
        return False
    (_render_json_file if is_json else _render_yaml_file)(path, ctx)
    return True


def _check_unrendered_tokens(path: Path) -> None:
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError):
        return
    dangling = find_dangling_tokens(text)
    if dangling:
        hint = (
            " (if this is an extensionless OpenAPI schema, verify YAML/JSON "
            "syntax and quote @@...@@ scalars)"
            if not path.suffix
            else ""
        )
        raise BuildError(
            f"{path}: Unresolved token(s) in unrendered file: "
            + ", ".join(sorted(set(dangling)))
            + hint
        )


def _render_single_file(path: Path, ctx: StagingContext) -> None:
    suffix = path.suffix.lower()
    if suffix == ".json":
        _render_json_file(path, ctx)
        return
    if suffix in _TEXT_EXTENSIONS:
        _render_text_file(path, ctx)
        return
    if suffix in YAML_EXTENSIONS:
        _render_yaml_file(path, ctx)
        return
    if suffix == _PYTHON_EXTENSION or (
        not suffix and _render_extensionless_openapi(path, ctx)
    ):
        return
    _check_unrendered_tokens(path)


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
    """Deep-merge env layers in order (later layers win)."""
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
    if env_vars and not (staging_dir / _ENV_JSON_FILE).exists():
        with (staging_dir / _ENV_JSON_FILE).open(
            "w", encoding="utf-8", newline="\n"
        ) as fh:
            fh.write("{}\n")
    env_lbl = str(resolved_env.source_path)
    # Only ``env_vars:`` strings are ``{placeholder}`` templates; sibling
    # ``environment.json`` values are literal and may contain braces.
    replacements, env_templates = build_token_replacements(
        p, pol, config_vars, ch, env, literal_env_vars=file_vars
    )
    return StagingContext(
        core_dir=core_dir,
        staging_dir=staging_dir,
        manifests=manifests,
        replacements=replacements,
        env_templates=env_templates,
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
    )


def _run_staging_build(
    ctx: StagingContext,
    *,
    package_zip: bool,
    content_only_zip: bool = False,
) -> tuple[str, Path | None]:
    for root, dirs, files in os.walk(ctx.staging_dir):
        dirs.sort()
        root_path = Path(root)
        for fname in sorted(files):
            fpath = root_path / fname
            if is_in_archive_roots(fpath.relative_to(ctx.staging_dir)):
                _render_single_file(fpath, ctx)
    extra_files = sorted(collect_manifest_referenced_files(ctx.staging_dir))
    for fpath in extra_files:
        _render_single_file(fpath, ctx)
    validate_final_app_configs(ctx, extra_files=extra_files)
    slug = write_deployment_manifest(ctx)
    with (ctx.staging_dir / BUILD_MARKER_FILE).open(
        "w", encoding="utf-8", newline="\n"
    ) as fh:
        fh.write("cxas-build\n")
    if not content_only_zip:
        write_build_manifest(ctx)
    staged_zip: Path | None = None
    if package_zip:
        staged_zip = ctx.staging_dir / f"{ctx.profile.profile_id}_{slug}.zip"
        try:
            package_app_archive(ctx.staging_dir, staged_zip)
        except (OSError, ValueError) as exc:
            raise BuildError(
                f"Failed to package {staged_zip.name}: {exc}"
            ) from exc
    return slug, staged_zip


def _stage_target(
    core_dir: Path,
    manifests: Manifests,
    resolved_env: ResolvedEnv,
    target: BuildTarget,
    staging: Path,
    *,
    package_zip: bool,
    content_only_zip: bool = False,
) -> StagedBuild:
    try:
        ctx = _prepare_staging_context(
            core_dir, staging, manifests, resolved_env, target
        )
        slug, staged_zip = _run_staging_build(
            ctx,
            package_zip=package_zip,
            content_only_zip=content_only_zip,
        )
    except BuildError as exc:
        # Report source paths, never the temporary staging dir.
        raise BuildError(str(exc).replace(str(staging), str(core_dir))) from exc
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


def _cleanup_failed_build(
    swapped: list[tuple[Path, Path | None]],
    staging_dirs: list[Path],
    created: list[Path],
) -> None:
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
) -> list[BuildReport]:
    """Validate and stage every target, then swap all into place.

    No output directory is touched unless every target staged successfully.
    """
    _validate_targets(core_dir, manifests, targets)
    if not targets:
        return []
    created: list[Path] = []
    staging_dirs: list[Path] = []
    staged_items: list[StagedBuild] = []
    swapped: list[tuple[Path, Path | None]] = []
    is_dedupe = package_zip and dedupe_out_root is not None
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
                    content_only_zip=is_dedupe,
                )
            )
        staged_zips: list[tuple[Path, Path]] = []
        prior_artifacts: set[str] = set()
        if is_dedupe and dedupe_out_root is not None:
            prior_artifacts = collect_prior_distribution_artifacts(
                dedupe_out_root
            )
            cleanup_staged_distribution_zips(staged_items)
            dedupe_out_root.mkdir(parents=True, exist_ok=True)
            zip_stage_dir = Path(
                tempfile.mkdtemp(dir=dedupe_out_root, prefix=".tmp-dist-zips-")
            )
            staged_zips = stage_distribution_zips(
                staged_items, dedupe_out_root, zip_stage_dir
            )
        for item in staged_items:
            backup = swap_staging_dir(item.ctx.staging_dir, item.report.out_dir)
            swapped.append((item.report.out_dir, backup))
        if is_dedupe and dedupe_out_root is not None:
            commit_distribution_zips(
                staged_items, staged_zips, dedupe_out_root, prior_artifacts
            )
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
        environment=environment,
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
    )[0]


def build_all(
    core_dir: str | Path,
    manifests_dir: str | Path,
    out_root: str | Path,
    environment: str,
    *,
    package_zip: bool = False,
    project_root: str | Path | None = None,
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
        mpath, out_root_path, environment, resolved_env
    )
    reports = _build_targets(
        core,
        manifests,
        resolved_env,
        targets,
        package_zip=package_zip,
        dedupe_out_root=dedupe_root,
    )
    prune_stale_build_outputs(
        out_root_path, {tgt.out_dir.resolve() for tgt in targets}
    )
    return reports
