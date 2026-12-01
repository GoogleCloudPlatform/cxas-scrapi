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
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, Field

from cxas_scrapi.build.app_config import (
    finalize_app_config,
    merge_app_config,
    validate_final_app_configs,
)
from cxas_scrapi.build.brand_variables import compute_brand_variables
from cxas_scrapi.build.config_io import read_json_strict
from cxas_scrapi.build.context import (
    RenderHooks,
    StagingContext,
    record_provenance,
)
from cxas_scrapi.build.lockfile import write_lockfile
from cxas_scrapi.build.manifest_writer import (
    write_build_manifest,
    write_deployment_manifest,
)
from cxas_scrapi.build.manifests import Manifests, load_manifests
from cxas_scrapi.build.model_pins import apply_model_pins
from cxas_scrapi.build.pruning_hooks import pruning_hooks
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
from cxas_scrapi.build.tokens import (
    BuildError,
    TokenRenderer,
    build_identity_block,
    find_dangling_tokens,
    validate_modalities,
)
from cxas_scrapi.core.app_tree import is_openapi_schema_document
from cxas_scrapi.core.contracts import BUILD_MANIFEST_FILENAME, ProvenanceKind
from cxas_scrapi.core.hooks import PackageHook, PackageHookError
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.core.python_bundler import python_lib_hook
from cxas_scrapi.utils.yaml_utils import YAML_EXTENSIONS

if TYPE_CHECKING:
    from cxas_scrapi.build.manifests import ChannelCapabilities, ChannelPolicy

__all__ = [
    "BuildError",
    "BuildReport",
    "RenderHooks",
    "build_all",
    "build_app",
    "default_hooks",
    "is_build_output",
    "merge_app_config",
]

_GLOBAL_INSTRUCTION_FILE = Path("global_instruction.txt")
_IDENTITY_BLOCK_TOKEN = "@@profile.identity_block@@"
_ENV_JSON_FILE = Path("environment.json")
_APP_JSON_FILE = Path("app.json")
_APP_YAML_FILES = (Path("app.yaml"), Path("app.yml"))
_AGENTS_DIRNAME = "agents"
_TEXT_EXTENSIONS = frozenset({".txt", ".md"})
_PYTHON_EXTENSION = ".py"
MAX_TOTAL_ARCHIVE_BYTES = 32 * 1024 * 1024


class BuildReport(BaseModel):
    """Summary of one built profile/channel CES app."""

    profile_id: str
    channel: str
    environment: str
    out_dir: Path
    zip_path: Path | None = None
    manifest_path: Path | None = None
    lockfile_path: Path | None = None
    warnings: list[str] = Field(default_factory=list)
    brand_variables: dict[str, Any] = Field(default_factory=dict)


def default_hooks() -> RenderHooks:
    """Return the render-pipeline hooks used when none are supplied."""
    return pruning_hooks()


def _resolve_channel_caps(
    pol: ChannelPolicy,
    profile_id: str,
    channel: str,
    *,
    allow_pruning: bool,
) -> ChannelCapabilities:
    try:
        caps = pol.channels[channel]
    except KeyError as exc:
        raise BuildError(
            f"Channel {channel} not permitted for profile {profile_id}."
        ) from exc
    if not allow_pruning and (caps.disabled_agents or caps.disabled_tools):
        raise BuildError(
            f"Channel '{channel}' for profile '{profile_id}' declares "
            "disabled_agents/disabled_tools, which require pruning support "
            "not enabled in this build."
        )
    return caps


def _prepare_env_json(data: Any, path: Path, ctx: StagingContext) -> Any:
    if not isinstance(data, dict):
        raise BuildError(
            f"{path}: expected a JSON object at the top level, "
            f"got {type(data).__name__}."
        )
    prepared = (
        merge_app_config(data, ctx.env_manifest.overrides, delete_none=False)
        if ctx.env_manifest.overrides
        else data
    )
    return ctx.hooks.prepare_env_json(prepared, path, ctx)


def _record_text_transform_provenance(
    ctx: StagingContext, rel_posix: str, raw_text: str
) -> None:
    src_path = f"core/{rel_posix}"
    if "@@" in raw_text:
        record_provenance(ctx, rel_posix, src_path, ProvenanceKind.TOKEN)
    for kind in ctx.hooks.text_provenance_kinds(raw_text):
        record_provenance(ctx, rel_posix, src_path, kind)


def _render_config_data(path: Path, data: Any, ctx: StagingContext) -> Any:
    try:
        return ctx.renderer.render_data(data)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc


def _render_json_file(path: Path, ctx: StagingContext) -> None:
    rel_path = path.relative_to(ctx.staging_dir)
    rel_posix = rel_path.as_posix()
    is_env = rel_path == _ENV_JSON_FILE
    data = read_json_strict(path)
    if is_env:
        data = _prepare_env_json(data, path, ctx)
        record_provenance(
            ctx,
            rel_posix,
            f"manifests/envs/{ctx.environment}.yaml",
            ProvenanceKind.ENV,
        )
    else:
        _record_text_transform_provenance(
            ctx, rel_posix, path.read_text("utf-8")
        )
    rendered = _render_config_data(path, data, ctx)
    if not is_env:
        ctx.hooks.finish_resource_config(rendered, rel_path, ctx)
    if rel_path == _APP_JSON_FILE and isinstance(rendered, dict):
        rendered, _ = finalize_app_config(rendered, rel_path.name, ctx)
    try:
        payload = json.dumps(
            rendered, indent=2, allow_nan=False, ensure_ascii=False
        )
    except (TypeError, ValueError) as exc:
        raise BuildError(f"{rel_path}: cannot serialize JSON: {exc}") from exc
    path.write_text(payload + "\n", "utf-8")


def _read_utf8_text(path: Path) -> str:
    try:
        return path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: cannot read UTF-8 text: {exc}") from exc


def _render_text_file(path: Path, ctx: StagingContext) -> list[str]:
    rel_path = path.relative_to(ctx.staging_dir)
    rel_posix = rel_path.as_posix()
    text = _read_utf8_text(path)
    _record_text_transform_provenance(ctx, rel_posix, text)
    is_global = rel_path == _GLOBAL_INSTRUCTION_FILE
    # Split around the identity placeholder so the verbatim identity block
    # is inserted after rendering and never parsed as template syntax.
    try:
        text = ctx.renderer.prepare_text(text)
        segments = text.split(_IDENTITY_BLOCK_TOKEN) if is_global else [text]
        parts = [ctx.renderer.substitute_tokens(part) for part in segments]
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    template = _IDENTITY_BLOCK_TOKEN.join(parts)
    warnings = ctx.hooks.text_warnings(template, rel_path, ctx)
    validate_modalities(template, rel_path)
    if is_global:
        id_block = build_identity_block(ctx.manifests, ctx.renderer.profile_id)
        template = (
            id_block.join(parts)
            if len(parts) > 1
            else f"{id_block}\n\n{template}"
        )
        record_provenance(
            ctx,
            rel_posix,
            f"manifests/profiles/{ctx.profile.profile_id}/identity.yaml",
            ProvenanceKind.MERGED,
        )
    path.write_text(template, "utf-8")
    return warnings


def _render_yaml_file(path: Path, ctx: StagingContext) -> None:
    text = _read_utf8_text(path)
    rel = path.relative_to(ctx.staging_dir)
    is_app = rel in _APP_YAML_FILES
    hook_needs_render = ctx.hooks.yaml_needs_render(text, rel, ctx)
    needs_render = "@@" in text or hook_needs_render
    needs_inspect = ctx.hooks.yaml_needs_inspection(text, rel, ctx)
    if not (needs_render or is_app or needs_inspect):
        return
    data = ctx.hooks.load_yaml(path, text, ctx)
    rel_posix = rel.as_posix()
    for kind in ctx.hooks.text_provenance_kinds(text):
        record_provenance(ctx, rel_posix, f"core/{rel_posix}", kind)
    data_changed = hook_needs_render
    if needs_render:
        rendered = _render_config_data(path, data, ctx)
        token_changed = rendered != data
        data = rendered
        if token_changed:
            record_provenance(
                ctx, rel_posix, f"core/{rel_posix}", ProvenanceKind.TOKEN
            )
        data_changed = data_changed or token_changed
    modified = ctx.hooks.finish_resource_config(data, rel, ctx)
    if is_app and isinstance(data, (dict, type(None))):
        data, app_updated = finalize_app_config(data or {}, rel.name, ctx)
        modified = modified or app_updated
    if data_changed or modified:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True), "utf-8"
        )


def _render_extensionless_openapi(path: Path, ctx: StagingContext) -> bool:
    try:
        text = path.read_text("utf-8")
        is_json = text.lstrip().startswith("{")
        data = (
            json.loads(text)
            if is_json
            else ctx.hooks.load_yaml(path, text, ctx)
        )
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
        raise BuildError(
            f"{path}: Unresolved token(s) in unrendered file: "
            + ", ".join(sorted(set(dangling)))
        )


def _render_single_file(path: Path, ctx: StagingContext) -> list[str]:
    suffix = path.suffix.lower()
    if suffix == ".json":
        _render_json_file(path, ctx)
    elif suffix in _TEXT_EXTENSIONS:
        return _render_text_file(path, ctx)
    elif suffix in YAML_EXTENSIONS:
        _render_yaml_file(path, ctx)
    elif suffix == _PYTHON_EXTENSION or (
        not suffix and _render_extensionless_openapi(path, ctx)
    ):
        return []
    else:
        _check_unrendered_tokens(path)
    return []


def _prepare_staging_context(
    core_dir: Path,
    staging_dir: Path,
    manifests: Manifests,
    target: tuple[str, str, str],
    hooks: RenderHooks,
) -> StagingContext:
    pid, ch, env = target
    p, pol, env_m = (
        manifests.profile(pid),
        manifests.policy(pid),
        manifests.env(env),
    )
    caps = _resolve_channel_caps(
        pol, pid, ch, allow_pruning=hooks.allow_pruning
    )
    shutil.copytree(
        core_dir,
        staging_dir,
        dirs_exist_ok=True,
        ignore=stage_ignore(core_dir, manifests.root),
    )
    make_tree_writable(staging_dir)
    if env_m.overrides and not (staging_dir / _ENV_JSON_FILE).exists():
        (staging_dir / _ENV_JSON_FILE).write_text("{}\n", "utf-8")
    env_lbl = str(manifests.root / "envs" / f"{env}.yaml")
    layers = ((env_lbl, env_m.app),) if env_m.app is not None else ()
    agents_dir = staging_dir / _AGENTS_DIRNAME
    ctx = StagingContext(
        core_dir=core_dir,
        staging_dir=staging_dir,
        manifests=manifests,
        renderer=TokenRenderer.from_context(p, pol, env_m, ch, env),
        profile=p,
        policy=pol,
        env_manifest=env_m,
        channel=ch,
        environment=env,
        channel_caps=caps,
        env_source_label=env_lbl,
        app_layers=layers,
        hooks=hooks,
        has_agents=agents_dir.is_dir() and any(agents_dir.iterdir()),
        brand_variables=compute_brand_variables(p, ch, env),
    )
    return hooks.prepare_staging(ctx)


def _check_zip_archive_size(zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        total_bytes = sum(info.file_size for info in zf.infolist())
    if total_bytes > MAX_TOTAL_ARCHIVE_BYTES:
        raise BuildError(
            f"Archive {zip_path.name} exceeds total archive budget: "
            f"{total_bytes} bytes > {MAX_TOTAL_ARCHIVE_BYTES} bytes."
        )


def _run_package_hooks(ctx: StagingContext, hooks: list[PackageHook]) -> None:
    """Run post-stage hooks; merge their reports into the build manifest."""
    for hook in hooks:
        try:
            report = hook(ctx.staging_dir)
        except PackageHookError as exc:
            raise BuildError(f"Package hook failed: {exc}") from exc
        if report:
            ctx.python_lib = {**(ctx.python_lib or {}), **dict(report)}


def _run_staging_build(
    ctx: StagingContext, *, package_zip: bool, native_python_env: bool = False
) -> tuple[list[str], str]:
    warnings: list[str] = []
    for root, dirs, files in os.walk(ctx.staging_dir):
        dirs.sort()
        root_path = Path(root)
        for fname in sorted(files):
            fpath = root_path / fname
            if is_in_archive_roots(fpath.relative_to(ctx.staging_dir)):
                warnings.extend(_render_single_file(fpath, ctx))
    extra_files = sorted(collect_manifest_referenced_files(ctx.staging_dir))
    for fpath in extra_files:
        warnings.extend(_render_single_file(fpath, ctx))
    apply_model_pins(ctx.staging_dir, ctx.env_manifest.models)
    validate_final_app_configs(ctx, extra_files=extra_files)
    slug = write_deployment_manifest(ctx)
    _run_package_hooks(
        ctx, [python_lib_hook(native_python_env=native_python_env)]
    )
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
        _check_zip_archive_size(staged_zip)
    return warnings, slug


def _stage_target(
    core_dir: Path,
    manifests: Manifests,
    target: tuple[str, str, str],
    out_dir: Path,
    staging: Path,
    *,
    package_zip: bool,
    hooks: RenderHooks,
    native_python_env: bool = False,
) -> tuple[Path, BuildReport]:
    pid, ch, env = target
    try:
        ctx = _prepare_staging_context(
            core_dir, staging, manifests, target, hooks
        )
        warnings, slug = _run_staging_build(
            ctx, package_zip=package_zip, native_python_env=native_python_env
        )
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


def _attach_lockfiles(
    reports: list[BuildReport], *, write_locks: bool
) -> list[BuildReport]:
    """Write one sibling ``<out>.lock.json`` per swapped-in build output."""
    if write_locks:
        for report in reports:
            report.lockfile_path = write_lockfile(report.out_dir)
    return reports


def _build_targets(
    core_dir: Path,
    manifests: Manifests,
    targets: list[tuple[tuple[str, str, str], Path]],
    *,
    package_zip: bool = False,
    hooks: RenderHooks,
    native_python_env: bool = False,
    write_locks: bool = False,
) -> list[BuildReport]:
    """Validate and stage every target, then swap all into place.

    No output directory is touched unless every target staged successfully.
    """
    for (pid, ch, env), out_dir in targets:
        manifests.profile(pid)
        manifests.env(env)
        _resolve_channel_caps(
            manifests.policy(pid), pid, ch, allow_pruning=hooks.allow_pruning
        )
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
                    hooks=hooks,
                    native_python_env=native_python_env,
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
    return _attach_lockfiles(
        [report for _, report in staged], write_locks=write_locks
    )


def build_app(
    core_dir: str | Path,
    manifests_dir: str | Path,
    profile_id: str,
    channel: str,
    environment: str,
    out_dir: str | Path,
    *,
    package_zip: bool = False,
    hooks: RenderHooks | None = None,
    native_python_env: bool = False,
    write_locks: bool = False,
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
        hooks=hooks or default_hooks(),
        native_python_env=native_python_env,
        write_locks=write_locks,
    )[0]


def build_all(
    core_dir: str | Path,
    manifests_dir: str | Path,
    out_root: str | Path,
    environment: str,
    *,
    package_zip: bool = False,
    hooks: RenderHooks | None = None,
    native_python_env: bool = False,
    write_locks: bool = False,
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
        hooks=hooks or default_hooks(),
        native_python_env=native_python_env,
        write_locks=write_locks,
    )
    prune_stale_build_outputs(
        out_root_path, {out_dir.resolve() for _, out_dir in targets}
    )
    return reports
