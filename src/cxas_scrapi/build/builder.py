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
    finalize_app_config,
    merge_app_config,
    validate_final_app_configs,
)
from cxas_scrapi.build.brand_variables import compute_brand_variables
from cxas_scrapi.build.config_io import read_json_strict, read_yaml_text
from cxas_scrapi.build.context import StagingContext, record_provenance
from cxas_scrapi.build.manifest_writer import (
    write_build_manifest,
    write_deployment_manifest,
)
from cxas_scrapi.build.manifests import Manifests, load_manifests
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
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.utils.yaml_utils import YAML_EXTENSIONS, load_yaml_12

if TYPE_CHECKING:
    from cxas_scrapi.build.manifests import ChannelCapabilities, ChannelPolicy

__all__ = [
    "BuildError",
    "BuildReport",
    "build_all",
    "build_app",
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


def _resolve_channel_caps(
    pol: ChannelPolicy, profile_id: str, channel: str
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
    return caps


def _prepare_env_json(data: Any, path: Path, ctx: StagingContext) -> Any:
    if not isinstance(data, dict):
        raise BuildError(
            f"{path}: expected a JSON object at the top level, "
            f"got {type(data).__name__}."
        )
    return (
        merge_app_config(data, ctx.env_manifest.overrides, delete_none=False)
        if ctx.env_manifest.overrides
        else data
    )


def _record_text_transform_provenance(
    ctx: StagingContext, rel_posix: str, raw_text: str
) -> None:
    if "@@" in raw_text:
        record_provenance(
            ctx, rel_posix, f"core/{rel_posix}", ProvenanceKind.TOKEN
        )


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
    env_changed = is_env and bool(ctx.env_manifest.overrides)
    if is_env:
        data = _prepare_env_json(data, path, ctx)
        if env_changed:
            record_provenance(
                ctx,
                rel_posix,
                f"manifests/envs/{ctx.environment}.yaml",
                ProvenanceKind.ENV,
            )
    rendered = _render_config_data(path, data, ctx)
    if rendered != data:
        record_provenance(
            ctx, rel_posix, f"core/{rel_posix}", ProvenanceKind.TOKEN
        )
    app_modified = False
    if rel_path == _APP_JSON_FILE and isinstance(rendered, dict):
        rendered, app_modified = finalize_app_config(
            rendered, rel_path.name, ctx
        )
    if not (env_changed or app_modified or rendered != data):
        return
    try:
        payload = json.dumps(
            rendered, indent=2, allow_nan=False, ensure_ascii=False
        )
    except (TypeError, ValueError) as exc:
        raise BuildError(f"{rel_path}: cannot serialize JSON: {exc}") from exc
    path.write_text(payload + "\n", "utf-8")


def _read_utf8_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: cannot read UTF-8 text: {exc}") from exc


def _render_text_file(path: Path, ctx: StagingContext) -> None:
    rel_path = path.relative_to(ctx.staging_dir)
    rel_posix = rel_path.as_posix()
    text = _read_utf8_text(path)
    _record_text_transform_provenance(ctx, rel_posix, text)
    is_global = rel_path == _GLOBAL_INSTRUCTION_FILE
    # Split around the identity placeholder so the verbatim identity block
    # is inserted after rendering and never parsed as template syntax.
    try:
        segments = text.split(_IDENTITY_BLOCK_TOKEN) if is_global else [text]
        parts = [ctx.renderer.substitute_tokens(part) for part in segments]
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    template = _IDENTITY_BLOCK_TOKEN.join(parts)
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
    elif template == text:
        return
    path.write_bytes(template.encode("utf-8"))


def _render_yaml_file(path: Path, ctx: StagingContext) -> None:
    text = _read_utf8_text(path)
    data = read_yaml_text(path, text)
    rel = path.relative_to(ctx.staging_dir)
    has_tokens = "@@" in text
    is_app = rel in _APP_YAML_FILES
    if not (has_tokens or is_app):
        return
    token_changed = False
    if has_tokens:
        rendered = _render_config_data(path, data, ctx)
        token_changed = rendered != data
        data = rendered
        if token_changed:
            rel_posix = rel.as_posix()
            record_provenance(
                ctx, rel_posix, f"core/{rel_posix}", ProvenanceKind.TOKEN
            )
    modified = False
    if is_app:
        data = {} if data is None else data
        if isinstance(data, dict):
            data, modified = finalize_app_config(data, rel.name, ctx)
    if token_changed or modified:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True), "utf-8"
        )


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
    elif suffix in _TEXT_EXTENSIONS:
        _render_text_file(path, ctx)
    elif suffix in YAML_EXTENSIONS:
        _render_yaml_file(path, ctx)
    elif suffix == _PYTHON_EXTENSION or (
        not suffix and _render_extensionless_openapi(path, ctx)
    ):
        return
    else:
        _check_unrendered_tokens(path)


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
    if env_m.overrides and not (staging_dir / _ENV_JSON_FILE).exists():
        (staging_dir / _ENV_JSON_FILE).write_text("{}\n", "utf-8")
    env_lbl = str(manifests.root / "envs" / f"{env}.yaml")
    layers = ((env_lbl, env_m.app),) if env_m.app is not None else ()
    agents_dir = staging_dir / _AGENTS_DIRNAME
    return StagingContext(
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
        has_agents=agents_dir.is_dir() and any(agents_dir.iterdir()),
        brand_variables=compute_brand_variables(p, ch, env),
    )


def _run_staging_build(ctx: StagingContext, *, package_zip: bool) -> str:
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
    return slug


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
        slug = _run_staging_build(ctx, package_zip=package_zip)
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
