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


"""Build-output provenance: deployment manifest, input/output hashes and the
``.cxas-build-manifest.json`` emission."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.build.context import (
    ConfigMap,
    StagingContext,
    record_provenance,
)
from cxas_scrapi.build.manifests import (
    CHANNEL_POLICY_FILENAME,
    CHANNEL_PROFILE_TYPES,
    CONTENT_BLOCKS_FILENAME,
    ENVS_DIR_NAME,
    IDENTITY_FILENAME,
    LOCALES_DIR_NAME,
    PROFILES_DIR_NAME,
)
from cxas_scrapi.build.staging import is_build_output, stage_ignore
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    MANIFEST_LOCKED_KEY,
    BuildManifest,
    MemberSpec,
    ProvenanceEntry,
    ProvenanceKind,
    SourceInfo,
)

if TYPE_CHECKING:
    from cxas_scrapi.build.manifests import EnvManifest

__all__ = ["write_build_manifest", "write_deployment_manifest"]

_STAGING_TMP_MARKER = ".tmp-"
_WORKFLOWS_PARTS: tuple[str, str] = (".github", "workflows")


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
        "supportedLanguages": ctx.profile.languages,
        "supportedModalities": ctx.channel_caps.supported_modalities,
        "deeplinkWidgets": ctx.channel_caps.deeplink_widgets,
    }
    if ctx.channel_caps.entry_agent:
        dep_data["entryAgent"] = ctx.channel_caps.entry_agent
    with open(dep_dir / f"{slug}.yaml", "w", encoding="utf-8") as fh:
        yaml.safe_dump(dep_data, fh, sort_keys=False, allow_unicode=True)
    record_provenance(
        ctx,
        f"deployments/{slug}.yaml",
        f"manifests/profiles/{ctx.profile.profile_id}/channel_policy.yaml",
        ProvenanceKind.GENERATED,
    )
    return slug


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=5,
    )


def _build_excluded_dirs(
    staging_dir: Path | None, out_dir: Path | None
) -> tuple[Path, ...]:
    dirs: list[Path] = []
    if staging_dir is not None:
        resolved_staging = staging_dir.resolve()
        dirs.append(resolved_staging)
        if (
            out_dir is None
            and resolved_staging.name.startswith(".")
            and _STAGING_TMP_MARKER in resolved_staging.name
        ):
            inferred = resolved_staging.name[1:].rsplit(_STAGING_TMP_MARKER, 1)[
                0
            ]
            if inferred:
                dirs.append(resolved_staging.parent / inferred)
    if out_dir is not None:
        dirs.append(out_dir.resolve())
    return tuple(dirs)


def _parse_porcelain_z_paths(raw: str) -> list[tuple[str, str]]:
    it = iter(raw.split("\0"))
    results: list[tuple[str, str]] = []
    for entry in it:
        if len(entry) < 4:
            continue
        status, path_str = entry[:2], entry[3:]
        results.append((status, path_str))
        if "R" in status or "C" in status:
            orig = next(it, "")
            if orig:
                results.append((status, orig))
    return results


def _is_entry_ignored(
    status: str,
    entry_path: Path,
    repo_root: Path,
    excluded: tuple[Path, ...],
) -> bool:
    if any(entry_path.is_relative_to(excl) for excl in excluded):
        return True
    if status != "??":
        return False
    return any(
        is_build_output(parent)
        for parent in entry_path.parents
        if parent != repo_root and parent.is_relative_to(repo_root)
    )


def _collect_git_source_info(
    root: Path,
    *,
    staging_dir: Path | None = None,
    out_dir: Path | None = None,
) -> SourceInfo:
    try:
        sha_proc = _run_git(root, "rev-parse", "HEAD")
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            return SourceInfo()
        git_sha = sha_proc.stdout.strip()
        status_proc = _run_git(
            root, "status", "--porcelain", "--untracked-files=all", "-z"
        )
        if status_proc.returncode != 0:
            return SourceInfo(git_sha=git_sha, dirty=None)
        top_proc = _run_git(root, "rev-parse", "--show-toplevel")
        excluded = _build_excluded_dirs(staging_dir, out_dir)
        if top_proc.returncode == 0 and top_proc.stdout.strip():
            repo_root = Path(top_proc.stdout.strip()).resolve()
            dirty = any(
                not _is_entry_ignored(
                    status,
                    (repo_root / rel_path.rstrip("/")).resolve(),
                    repo_root,
                    excluded,
                )
                for status, rel_path in _parse_porcelain_z_paths(
                    status_proc.stdout
                )
            )
        else:
            dirty = bool(status_proc.stdout.strip())
        return SourceInfo(git_sha=git_sha, dirty=dirty)
    except (OSError, subprocess.SubprocessError):
        return SourceInfo()


def _collect_input_hashes(ctx: StagingContext) -> dict[str, str]:
    hashes: dict[str, str] = {}
    ignore_fn = stage_ignore(ctx.core_dir, ctx.manifests.root)
    for dirpath, dirnames, filenames in os.walk(ctx.core_dir):
        ignored = ignore_fn(dirpath, [*dirnames, *filenames])
        dirnames[:] = sorted(d for d in dirnames if d not in ignored)
        base = Path(dirpath)
        for fname in sorted(f for f in filenames if f not in ignored):
            fpath = base / fname
            if fpath.is_file():
                rel = fpath.relative_to(ctx.core_dir).as_posix()
                hashes[f"core/{rel}"] = _sha256_file(fpath)

    pid = ctx.profile.profile_id
    manifest_candidates = (
        Path(PROFILES_DIR_NAME) / pid / IDENTITY_FILENAME,
        Path(PROFILES_DIR_NAME) / pid / CHANNEL_POLICY_FILENAME,
        Path(ENVS_DIR_NAME) / f"{ctx.environment}.yaml",
        Path(LOCALES_DIR_NAME) / CONTENT_BLOCKS_FILENAME,
    )
    for rel_m in manifest_candidates:
        mpath = ctx.manifests.root / rel_m
        if mpath.is_file():
            hashes[f"manifests/{rel_m.as_posix()}"] = _sha256_file(mpath)
    return dict(sorted(hashes.items()))


def _collect_output_hashes(staging_dir: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for fpath in sorted(staging_dir.rglob("*")):
        if not fpath.is_file():
            continue
        rel = fpath.relative_to(staging_dir)
        parts = (
            rel.parts[2:] if rel.parts[:2] == _WORKFLOWS_PARTS else rel.parts
        )
        if any(part.startswith(".") for part in parts):
            continue
        hashes[rel.as_posix()] = _sha256_file(fpath)
    return hashes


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
    outputs = _collect_output_hashes(ctx.staging_dir)
    provenance: dict[str, tuple[ProvenanceEntry, ...]] = {}
    for rel_posix in outputs:
        recorded = ctx.provenance.get(rel_posix)
        if recorded:
            provenance[rel_posix] = tuple(recorded)
        else:
            provenance[rel_posix] = (
                ProvenanceEntry(
                    locator="*",
                    source_path=f"core/{rel_posix}",
                    kind=ProvenanceKind.VERBATIM,
                ),
            )

    manifest = BuildManifest(
        member=MemberSpec(
            profile_id=ctx.profile.profile_id,
            channel=ctx.channel,
            environment=ctx.environment,
        ),
        source=_collect_git_source_info(
            ctx.core_dir, staging_dir=ctx.staging_dir
        ),
        inputs=_collect_input_hashes(ctx),
        outputs=outputs,
        pruned=ctx.pruned,
        tokens=dict(sorted(ctx.renderer.replacements.items())),
        brand_variables=dict(sorted(ctx.brand_variables.items())),
        provenance=provenance,
        model_pins=_manifest_model_pins(ctx.env_manifest),
        lock_policy=_manifest_lock_policy(ctx.env_manifest),
        python_lib=ctx.python_lib,
    )
    manifest_path = ctx.staging_dir / BUILD_MANIFEST_FILENAME
    manifest.save_json(manifest_path)
    return manifest_path
