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

"""Distribution target planning and SHA-deduplicated ZIP publishing."""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from cxas_scrapi.build.manifest_writer import write_build_manifest
from cxas_scrapi.build.manifests import (
    BuildChannel,
    Manifests,
    load_manifests,
    load_manifests_for_env,
)
from cxas_scrapi.build.output_fs import (
    is_build_output,
    iter_real_subdirs,
    validate_output_target,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BuildManifest,
    artifact_descriptor_path,
)
from cxas_scrapi.core.packaging import package_app_archive

if TYPE_CHECKING:
    from cxas_scrapi.build.builder import BuildReport
    from cxas_scrapi.build.context import StagingContext
    from cxas_scrapi.utils.env_distributions import (
        DistributionConfig,
        DistributionDeploymentConfig,
    )
    from cxas_scrapi.utils.envs import ResolvedEnv

__all__ = [
    "BuildTarget",
    "StagedBuild",
    "channel_slug",
    "cleanup_staged_distribution_zips",
    "collect_prior_distribution_artifacts",
    "commit_distribution_zips",
    "compute_sha256",
    "find_matching_deployment",
    "plan_build_targets",
    "stage_distribution_zips",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuildTarget:
    """One resolved build target for ``_build_targets``."""

    profile_id: str
    channel: str
    environment: str
    out_dir: Path
    dep_slug: str
    distribution: DistributionConfig | None = None
    deployment: DistributionDeploymentConfig | None = None


@dataclass
class StagedBuild:
    """Intermediate staged state before atomic directory swap."""

    ctx: StagingContext
    staged_zip: Path | None
    report: BuildReport
    dep_slug: str


def channel_slug(name: str) -> str:
    """Return canonical lowercase hyphenated slug for a channel/deployment."""
    return name.lower().replace("_", "-")


_BUILD_CHANNEL_SLUGS: frozenset[str] = frozenset(
    channel_slug(ch.value) for ch in BuildChannel
)


def _sorted_deployment_keys(brand: str, dist: DistributionConfig) -> list[str]:
    """Return sorted deployment keys, failing on output-slug collisions."""
    by_slug: dict[str, str] = {}
    for dep_key in sorted(dist.deployments):
        slug = channel_slug(dep_key)
        if slug in by_slug:
            raise BuildError(
                f"distributions.{brand}.deployments keys '{by_slug[slug]}' "
                f"and '{dep_key}' map to the same output slug '{slug}'."
            )
        by_slug[slug] = dep_key
    return sorted(dist.deployments)


def compute_sha256(path: Path) -> str:
    """Return hex SHA-256 digest of ``path``."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def find_matching_deployment(
    dist: DistributionConfig | None,
    channel: str,
    *,
    brand: str = "",
    deployment_key: str | None = None,
) -> tuple[DistributionDeploymentConfig | None, str]:
    """Return ``(deployment, dep_slug)`` matching ``channel`` in ``dist``."""
    if dist is None:
        if deployment_key is not None:
            raise BuildError(
                f"Cannot select deployment '{deployment_key}' because "
                f"profile '{brand or 'unknown'}' has no 'distributions:' entry."
            )
        return None, channel_slug(channel)
    if deployment_key is not None:
        dep = dist.deployments.get(deployment_key)
        if dep is None:
            raise BuildError(
                f"Distribution '{brand}' has no deployment '{deployment_key}'."
            )
        if dep.channel != channel:
            raise BuildError(
                f"Distribution '{brand}' deployment '{deployment_key}' "
                f"targets channel '{dep.channel}', expected '{channel}'."
            )
        return dep, channel_slug(deployment_key)
    matches = [
        (k, dep)
        for k, dep in sorted(dist.deployments.items())
        if dep.channel == channel
    ]
    if not matches:
        raise BuildError(
            f"Distribution '{brand}' has no deployment for channel '{channel}'."
        )
    if len(matches) > 1:
        keys = ", ".join(k for k, _ in matches)
        raise BuildError(
            f"Distribution '{brand}' has multiple deployments for channel "
            f"'{channel}' ({keys}); pass deployment= to select one."
        )
    dep_key, dep = matches[0]
    return dep, channel_slug(dep_key)


def plan_build_targets(
    manifests_dir: Path,
    out_root: Path,
    environment: str,
    resolved_env: ResolvedEnv,
) -> tuple[Manifests, list[BuildTarget], Path | None]:
    """Plan all ``BuildTarget`` entries for ``build_all``."""
    targets: list[BuildTarget] = []
    if resolved_env.distributions:
        manifests = load_manifests_for_env(
            resolved_env.project_root,
            resolved_env,
            manifests_root=manifests_dir,
        )
        for brand, dist in sorted(resolved_env.distributions.items()):
            p_out = validate_output_target(
                out_root / brand, "profile output directory"
            )
            for dep_key in _sorted_deployment_keys(brand, dist):
                dep = dist.deployments[dep_key]
                dep_slug = channel_slug(dep_key)
                c_out = validate_output_target(
                    p_out / dep_slug, "output directory", require_marker=True
                )
                targets.append(
                    BuildTarget(
                        profile_id=brand,
                        channel=dep.channel,
                        environment=environment,
                        out_dir=c_out,
                        dep_slug=dep_slug,
                        distribution=dist,
                        deployment=dep,
                    )
                )
        return manifests, targets, out_root

    manifests = load_manifests(manifests_dir)
    for pid, pol in sorted(manifests.policies.items()):
        p_out = validate_output_target(
            out_root / pid, "profile output directory"
        )
        for ch in sorted(pol.channels):
            c_out = validate_output_target(
                p_out / ch.lower(), "output directory", require_marker=True
            )
            targets.append(
                BuildTarget(
                    profile_id=pid,
                    channel=ch,
                    environment=environment,
                    out_dir=c_out,
                    dep_slug=channel_slug(ch),
                )
            )
    return manifests, targets, None


def _group_by_brand(
    staged_items: list[StagedBuild],
) -> dict[str, list[StagedBuild]]:
    grouped: dict[str, list[StagedBuild]] = {}
    for item in staged_items:
        grouped.setdefault(item.report.profile_id, []).append(item)
    return grouped


def _is_brand_deduped(items: list[StagedBuild]) -> bool:
    shas = [item.report.zip_sha256 for item in items]
    return len(set(shas)) == 1 and shas[0] is not None


def _unlink_staged_zip_and_descriptor(staged_zip: Path | None) -> None:
    if staged_zip is None:
        return
    for candidate in (
        staged_zip,
        artifact_descriptor_path(staged_zip),
    ):
        if candidate.exists() or candidate.is_symlink():
            candidate.unlink()


def cleanup_staged_distribution_zips(staged_items: list[StagedBuild]) -> None:
    """Record dedupe decision and remove temporary staged ZIPs before swap."""
    for items in _group_by_brand(staged_items).values():
        deduped = _is_brand_deduped(items)
        for item in items:
            item.report.deduped = deduped
            _unlink_staged_zip_and_descriptor(item.staged_zip)


def _package_to_out_root(src_dir: Path, dest_zip: Path) -> str:
    try:
        package_app_archive(src_dir, dest_zip)
    except (OSError, ValueError) as exc:
        raise BuildError(f"Failed to package {dest_zip.name}: {exc}") from exc
    return compute_sha256(dest_zip)


def _record_expected(dest_zip: Path, expected: set[Path]) -> None:
    expected.add(dest_zip.resolve())
    expected.add(artifact_descriptor_path(dest_zip).resolve())


def _distribution_zip_name(brand: str, slug: str | None = None) -> str:
    return f"{brand}.zip" if slug is None else f"{brand}-{slug}.zip"


def collect_prior_distribution_artifacts(out_root: Path) -> set[str]:
    """Collect ``artifact_path`` filenames from prior built member dirs."""
    artifacts: set[str] = set()
    if not out_root.is_dir() or out_root.is_symlink():
        return artifacts
    for pdir in iter_real_subdirs(out_root):
        for mdir in iter_real_subdirs(pdir):
            mpath = mdir / BUILD_MANIFEST_FILENAME
            try:
                if (
                    not is_build_output(mdir)
                    or mpath.is_symlink()
                    or not mpath.is_file()
                ):
                    continue
                bm = BuildManifest.load_json(mpath)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                logger.warning(
                    "Ignoring unreadable prior build manifest '%s': %s",
                    mpath,
                    exc,
                )
                continue
            ap = bm.artifact_path
            if ap and ap.endswith(".zip") and Path(ap).name == ap:
                artifacts.add(ap)
                artifacts.add(artifact_descriptor_path(ap).name)
    return artifacts


def _is_owned_distribution_file(
    name: str, owned_slugs: dict[str, set[str]], prior_artifacts: set[str]
) -> bool:
    if name in prior_artifacts:
        return True
    for brand, slugs in owned_slugs.items():
        zips = {
            _distribution_zip_name(brand),
            *(_distribution_zip_name(brand, slug) for slug in slugs),
        }
        if name in zips or name in {
            artifact_descriptor_path(z).name for z in zips
        }:
            return True
    return False


def _prune_stale_distribution_zips(
    out_root: Path,
    owned_slugs: dict[str, set[str]],
    prior_artifacts: set[str],
    expected: set[Path],
) -> None:
    for entry in sorted(out_root.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            continue
        if not _is_owned_distribution_file(
            entry.name, owned_slugs, prior_artifacts
        ):
            continue
        if entry.resolve() in expected:
            continue
        try:
            entry.unlink()
        except OSError as exc:
            logger.warning(
                "Could not remove stale distribution file '%s': %s",
                entry,
                exc,
            )


def _stage_deduped_brand(
    brand: str,
    items: list[StagedBuild],
    out_root: Path,
    zip_stage_dir: Path,
    staged_zips: list[tuple[Path, Path]],
) -> None:
    first = items[0]
    all_slugs = tuple(item.dep_slug for item in items)
    artifact_name = _distribution_zip_name(brand)
    stage_zip = zip_stage_dir / artifact_name
    dest_zip = out_root / artifact_name
    # In-ZIP manifest cannot embed its own ZIP SHA-256; leave bundle_sha256
    # unset inside the archive and record the final SHA in staging manifests.
    write_build_manifest(
        first.ctx,
        dest_dir=first.ctx.staging_dir,
        brand_level=True,
        deduped=True,
        bundle_sha256=None,
        artifact_path=artifact_name,
        deployments=all_slugs,
    )
    final_sha = _package_to_out_root(first.ctx.staging_dir, stage_zip)
    for item in items:
        write_build_manifest(
            item.ctx,
            dest_dir=item.ctx.staging_dir,
            deduped=True,
            bundle_sha256=final_sha,
            artifact_path=artifact_name,
            deployments=all_slugs,
        )
        item.report.zip_sha256 = final_sha
        item.report.zip_path = dest_zip
    staged_zips.append((stage_zip, dest_zip))


def _stage_split_brand(
    brand: str,
    items: list[StagedBuild],
    out_root: Path,
    zip_stage_dir: Path,
    staged_zips: list[tuple[Path, Path]],
) -> None:
    for item in items:
        artifact_name = _distribution_zip_name(brand, item.dep_slug)
        stage_zip = zip_stage_dir / artifact_name
        dest_zip = out_root / artifact_name
        write_build_manifest(
            item.ctx,
            dest_dir=item.ctx.staging_dir,
            deduped=False,
            bundle_sha256=None,
            artifact_path=artifact_name,
            deployments=(item.dep_slug,),
        )
        final_sha = _package_to_out_root(item.ctx.staging_dir, stage_zip)
        write_build_manifest(
            item.ctx,
            dest_dir=item.ctx.staging_dir,
            deduped=False,
            bundle_sha256=final_sha,
            artifact_path=artifact_name,
            deployments=(item.dep_slug,),
        )
        item.report.zip_sha256 = final_sha
        item.report.zip_path = dest_zip
        staged_zips.append((stage_zip, dest_zip))


def stage_distribution_zips(
    staged_items: list[StagedBuild],
    out_root: Path,
    zip_stage_dir: Path,
) -> list[tuple[Path, Path]]:
    """Package all distribution ZIPs into ``zip_stage_dir`` before swaps."""
    staged_zips: list[tuple[Path, Path]] = []
    for brand, items in _group_by_brand(staged_items).items():
        if items[0].report.deduped:
            _stage_deduped_brand(
                brand, items, out_root, zip_stage_dir, staged_zips
            )
        else:
            _stage_split_brand(
                brand, items, out_root, zip_stage_dir, staged_zips
            )
    for _stage_zip, dest_zip in staged_zips:
        _validate_dest_not_symlink_or_dir(dest_zip)
        _validate_dest_not_symlink_or_dir(artifact_descriptor_path(dest_zip))
    return staged_zips


def _replace_with_backup(
    src: Path,
    dest: Path,
    token: str,
    backups: list[tuple[Path, Path]],
    moved_dests: list[Path],
) -> None:
    if dest.exists() or dest.is_symlink():
        backup = dest.with_name(f".{dest.name}.bak-{token}")
        os.replace(dest, backup)
        backups.append((dest, backup))
    os.replace(src, dest)
    moved_dests.append(dest)


def _rollback_distribution_zips(
    moved_dests: list[Path], backups: list[tuple[Path, Path]]
) -> None:
    for dest in reversed(moved_dests):
        if dest.exists() or dest.is_symlink():
            try:
                dest.unlink()
            except OSError as exc:
                logger.warning(
                    "Failed to remove partial destination '%s': %s", dest, exc
                )
    for dest, backup in reversed(backups):
        try:
            os.replace(backup, dest)
        except OSError as rb_exc:
            logger.warning(
                "Failed to restore backup '%s' -> '%s': %s",
                backup,
                dest,
                rb_exc,
            )


def _validate_dest_not_symlink_or_dir(dest: Path) -> None:
    if dest.is_symlink():
        raise BuildError(f"Refusing to overwrite symlink '{dest}'.")
    if dest.is_dir():
        raise BuildError(f"Refusing to overwrite directory '{dest}'.")


def _cleanup_backups(backups: list[tuple[Path, Path]]) -> None:
    for _dest, backup in backups:
        if not (backup.exists() or backup.is_symlink()):
            continue
        try:
            backup.unlink()
        except OSError:
            try:
                if not backup.is_symlink():
                    backup.chmod(0o644)
                backup.unlink()
            except OSError as exc:
                logger.warning(
                    "Failed to remove backup file '%s': %s", backup, exc
                )


def commit_distribution_zips(
    staged_items: list[StagedBuild],
    staged_zips: list[tuple[Path, Path]],
    out_root: Path,
    prior_artifacts: set[str],
) -> None:
    """Atomically move staged ZIPs/descriptors into ``out_root`` and prune."""
    for stage_zip, dest_zip in staged_zips:
        stage_art = artifact_descriptor_path(stage_zip)
        if not stage_art.exists():
            raise BuildError(f"Missing staged artifact descriptor: {stage_art}")
        _validate_dest_not_symlink_or_dir(dest_zip)
        _validate_dest_not_symlink_or_dir(artifact_descriptor_path(dest_zip))

    token = uuid.uuid4().hex[:8]
    backups: list[tuple[Path, Path]] = []
    moved_dests: list[Path] = []
    expected: set[Path] = set()
    try:
        for stage_zip, dest_zip in staged_zips:
            stage_art = artifact_descriptor_path(stage_zip)
            dest_art = artifact_descriptor_path(dest_zip)
            _replace_with_backup(
                stage_zip, dest_zip, token, backups, moved_dests
            )
            _replace_with_backup(
                stage_art, dest_art, token, backups, moved_dests
            )
            _record_expected(dest_zip, expected)
    except BaseException:
        _rollback_distribution_zips(moved_dests, backups)
        raise
    _cleanup_backups(backups)
    grouped = _group_by_brand(staged_items)
    owned_slugs = {
        brand: _BUILD_CHANNEL_SLUGS | {item.dep_slug for item in items}
        for brand, items in grouped.items()
    }
    _prune_stale_distribution_zips(
        out_root, owned_slugs, prior_artifacts, expected
    )
