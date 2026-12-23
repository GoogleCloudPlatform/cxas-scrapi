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

import contextlib
import hashlib
import logging
import os
import shutil
import tempfile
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
from cxas_scrapi.build.output_fs import validate_output_target
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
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
    "compute_sha256",
    "find_matching_deployment",
    "plan_build_targets",
    "planned_distribution_paths",
    "publish_distribution_zips",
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
    dist: DistributionConfig | None, channel: str
) -> tuple[DistributionDeploymentConfig | None, str]:
    """Return ``(deployment, dep_slug)`` matching ``channel`` in ``dist``."""
    if dist is not None:
        for dep_key, dep in sorted(dist.deployments.items()):
            if dep.channel == channel:
                return dep, channel_slug(dep_key)
    return None, channel_slug(channel)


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


def planned_distribution_paths(
    staged_items: list[StagedBuild], out_root: Path
) -> list[Path]:
    """Return every ZIP and descriptor path published for ``staged_items``."""
    paths: list[Path] = []
    for brand, items in _group_by_brand(staged_items).items():
        dest_zips = (
            (out_root / _distribution_zip_name(brand),)
            if items[0].report.deduped
            else tuple(
                out_root / _distribution_zip_name(brand, item.dep_slug)
                for item in items
            )
        )
        for dest_zip in dest_zips:
            paths.extend((dest_zip, artifact_descriptor_path(dest_zip)))
    return paths


def _is_owned_distribution_file(
    name: str, owned_slugs: dict[str, set[str]]
) -> bool:
    for brand, slugs in owned_slugs.items():
        stems = {brand, *(f"{brand}-{slug}" for slug in slugs)}
        for suffix in (".zip", ARTIFACT_DESCRIPTOR_SUFFIX):
            if name.endswith(suffix) and name.removesuffix(suffix) in stems:
                return True
    return False


def _prune_stale_distribution_zips(
    out_root: Path, owned_slugs: dict[str, set[str]], expected: set[Path]
) -> None:
    for entry in sorted(out_root.iterdir()):
        if entry.is_symlink() or not entry.is_file():
            continue
        if not _is_owned_distribution_file(entry.name, owned_slugs):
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


def _publish_deduped_brand(
    brand: str,
    items: list[StagedBuild],
    out_root: Path,
    expected: set[Path],
) -> None:
    first = items[0]
    all_slugs = tuple(item.dep_slug for item in items)
    artifact_name = _distribution_zip_name(brand)
    dest_zip = out_root / artifact_name
    # In-ZIP manifest cannot embed its own ZIP SHA-256; leave bundle_sha256
    # unset inside the archive and record the final SHA in out_dir manifests.
    write_build_manifest(
        first.ctx,
        dest_dir=first.report.out_dir,
        brand_level=True,
        deduped=True,
        bundle_sha256=None,
        artifact_path=artifact_name,
        deployments=all_slugs,
    )
    final_sha = _package_to_out_root(first.report.out_dir, dest_zip)
    for item in items:
        write_build_manifest(
            item.ctx,
            dest_dir=item.report.out_dir,
            deduped=True,
            bundle_sha256=final_sha,
            artifact_path=artifact_name,
            deployments=all_slugs,
        )
        item.report.zip_sha256 = final_sha
        item.report.zip_path = dest_zip
    _record_expected(dest_zip, expected)


def _publish_split_brand(
    brand: str,
    items: list[StagedBuild],
    out_root: Path,
    expected: set[Path],
) -> None:
    for item in items:
        artifact_name = _distribution_zip_name(brand, item.dep_slug)
        dest_zip = out_root / artifact_name
        write_build_manifest(
            item.ctx,
            dest_dir=item.report.out_dir,
            deduped=False,
            bundle_sha256=None,
            artifact_path=artifact_name,
            deployments=(item.dep_slug,),
        )
        final_sha = _package_to_out_root(item.report.out_dir, dest_zip)
        write_build_manifest(
            item.ctx,
            dest_dir=item.report.out_dir,
            deduped=False,
            bundle_sha256=final_sha,
            artifact_path=artifact_name,
            deployments=(item.dep_slug,),
        )
        item.report.zip_sha256 = final_sha
        item.report.zip_path = dest_zip
        _record_expected(dest_zip, expected)


def _snapshot_distribution_targets(
    targets: list[Path], backup_dir: Path
) -> dict[Path, Path | None]:
    """Copy existing regular target files into ``backup_dir`` before publish."""
    backups: dict[Path, Path | None] = {}
    for idx, target in enumerate(targets):
        if target.is_file() and not target.is_symlink():
            backup_file = backup_dir / f"{idx}-{target.name}"
            shutil.copy2(target, backup_file)
            backups[target] = backup_file
        else:
            backups[target] = None
    return backups


def _restore_distribution_targets(
    backups: dict[Path, Path | None],
) -> None:
    """Restore backed-up distribution files and remove newly created ones."""
    for target, backup_file in backups.items():
        with contextlib.suppress(OSError):
            if backup_file is not None:
                os.replace(backup_file, target)
            elif target.exists() and not target.is_symlink():
                target.unlink()


def publish_distribution_zips(
    staged_items: list[StagedBuild], out_root: Path
) -> None:
    """Package and publish distribution ZIPs after all swaps succeed."""
    expected: set[Path] = set()
    grouped = _group_by_brand(staged_items)
    planned = planned_distribution_paths(staged_items, out_root)
    with tempfile.TemporaryDirectory(
        dir=out_root, prefix=".dist-bak-"
    ) as tmp_dir:
        backups = _snapshot_distribution_targets(planned, Path(tmp_dir))
        try:
            for brand, items in grouped.items():
                if items[0].report.deduped:
                    _publish_deduped_brand(brand, items, out_root, expected)
                else:
                    _publish_split_brand(brand, items, out_root, expected)
            # Only build-reserved names are pruned: ``<brand>.zip`` and
            # ``<brand>-<slug>.zip`` for current deployment or BuildChannel
            # slugs.
            owned_slugs = {
                brand: _BUILD_CHANNEL_SLUGS | {item.dep_slug for item in items}
                for brand, items in grouped.items()
            }
            _prune_stale_distribution_zips(out_root, owned_slugs, expected)
        except BaseException:
            _restore_distribution_targets(backups)
            raise
