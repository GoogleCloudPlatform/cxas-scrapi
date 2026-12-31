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

"""CLI orchestration and preflight for ``distributions:`` push sync."""

from __future__ import annotations

import contextlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError

from cxas_scrapi.cli import archive_verify as av
from cxas_scrapi.cli import push_common as pc
from cxas_scrapi.cli.app import (
    atomic_push_lock,
    enforce_push_gates,
    fetch_existing_app_state,
)
from cxas_scrapi.cli.app_lock import read_in_zip_build_manifest_json
from cxas_scrapi.collab import metadata as meta
from cxas_scrapi.collab.drift import record_last_push
from cxas_scrapi.collab.metadata import AppMetadataStore, current_user
from cxas_scrapi.core import contracts
from cxas_scrapi.core import deployment_sync as ds
from cxas_scrapi.core.apps import Apps
from cxas_scrapi.core.deployments import Deployments
from cxas_scrapi.core.versions import Versions
from cxas_scrapi.utils.envs import EnvError

if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterator

    from cxas_scrapi.cli.app import ExistingAppState
    from cxas_scrapi.utils.env_distributions import DistributionConfig
    from cxas_scrapi.utils.envs import ResolvedEnv

    _LockState = tuple[bool, dict[str, Any] | None, Callable[[], None]]

__all__ = [
    "DISTRIBUTION_PUSH_ERRORS",
    "PlannedBrandSync",
    "discover_distribution_brand_artifacts",
    "dispatch_distribution_sync_push",
    "preflight_archive_brand_sync",
    "sync_archive_brand_deployments",
]

_PROJECTS_PREFIX = "projects/"
DISTRIBUTION_PUSH_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    EnvError,
    GoogleAPIError,
    GoogleAuthError,
    meta.LockHeldError,
    meta.ConcurrentModificationError,
)


@dataclass(frozen=True)
class PlannedBrandSync:
    """Verified preflight plan for syncing one brand distribution."""

    brand: str
    app_name: str
    draft_member: str | None
    members: tuple[ds.DistributionMemberArtifact, ...]
    content_by_sha: dict[str, bytes]
    has_cxas_metadata: bool = False


def _assert_member_matches(
    m: Any, label: str, brand: str, dep_id: str | None, env: ResolvedEnv
) -> None:
    if m.profile_id != brand:
        err = f"{label} belongs to '{m.profile_id}', expected '{brand}'."
        raise ValueError(err)
    if not pc.member_matches_env(m.environment, env):
        err = f"{label} built for env '{m.environment}', expected '{env.name}'."
        raise ValueError(err)
    if dep_id and m.deployment_id and m.deployment_id != dep_id:
        err = f"{label} targets '{m.deployment_id}', expected '{dep_id}'."
        raise ValueError(err)


def _pick_zip_from_manifest(
    mp: Path, root: Path, brand: str, dep_id: str, env: ResolvedEnv
) -> tuple[Path, str | None, bool]:
    if mp.is_symlink():
        raise ValueError(f"Symlink build manifest not permitted: {mp}")
    bm = contracts.BuildManifest.load_json(mp)
    _assert_member_matches(bm.member, f"Manifest '{mp}'", brand, dep_id, env)
    ap = bm.artifact_path
    if not ap or Path(ap).name != ap:
        err = f"Manifest '{mp}' has no packaged ZIP; rebuild with --zip."
        raise ValueError(err)
    return root / ap, bm.bundle_sha256, False


def _pick_member_zip(
    root: Path, brand: str, key: str, dep_id: str, env: ResolvedEnv
) -> tuple[Path, str | None, bool]:
    slug = contracts.channel_slug(key)
    mp = root / brand / slug / contracts.BUILD_MANIFEST_FILENAME
    if mp.exists() or mp.is_symlink():
        return _pick_zip_from_manifest(mp, root, brand, dep_id, env)
    split, dedup = root / f"{brand}-{slug}.zip", root / f"{brand}.zip"
    if split.exists() and dedup.exists():
        err = f"Ambiguous archives for '{brand}/{key}': {split.name}, {dedup.name}."
        raise ValueError(err)
    if split.exists():
        return split, None, False
    if dedup.exists():
        return dedup, None, True
    err = f"Missing archive for '{brand}/{key}' under '{root}'; run 'cxas build --env {env.name} --out {root} --all --zip'."
    raise FileNotFoundError(err)


def _assert_in_zip_coverage(
    ver: av.VerifiedArchive,
    slugs: set[str],
    label: str,
    *,
    allow_single: bool = False,
) -> None:
    raw = read_in_zip_build_manifest_json(ver.app_content)
    in_zip = contracts.BuildManifest.from_dict(raw) if raw is not None else None
    single = allow_single and len(slugs) == 1
    if in_zip is None:
        if single:
            return
        bn = contracts.BUILD_MANIFEST_FILENAME
        raise ValueError(f"Archive '{ver.zip_path.name}' lacks '{bn}'.")
    covered = in_zip.deduped or slugs.issubset(set(in_zip.deployments))
    if covered or (single and not in_zip.deployments):
        return
    raise ValueError(
        f"Archive '{ver.zip_path.name}' does not cover all deployments for "
        f"'{label}' (deduped={in_zip.deduped}); use --deployment or --app-dir."
    )


def _load_member_archive(
    root: Path,
    brand: str,
    key: str,
    dep_id: str,
    env: ResolvedEnv,
    cache: dict[Path, Any],
) -> av.VerifiedArchive:
    zp, exp_sha, need_dedupe = _pick_member_zip(root, brand, key, dep_id, env)
    if zp.is_symlink():
        raise ValueError(f"Symlink archive is not permitted: {zp}")
    if not zp.is_file():
        raise FileNotFoundError(f"Archive file not found: {zp}")
    res = zp.resolve(strict=True)
    if not res.is_relative_to(root):
        raise ValueError(f"Archive path escapes '{root}': {zp}")
    if res not in cache:
        cache[res] = av.load_verified_archive(str(zp))
    ver = cache[res]
    if exp_sha and ver.descriptor.zip_sha256 != exp_sha:
        raise ValueError(f"Manifest SHA-256 mismatch for '{zp.name}'.")
    if (m := ver.descriptor.member) is not None:
        _assert_member_matches(m, f"Archive '{zp.name}'", brand, dep_id, env)
    if need_dedupe:
        _assert_in_zip_coverage(ver, {contracts.channel_slug(key)}, key)
    return ver


def _discover_single_brand(
    env: ResolvedEnv,
    root: Path,
    brand: str,
    dist: DistributionConfig,
    cache: dict[Path, Any],
    gcp: tuple[str | None, str | None],
) -> PlannedBrandSync:
    app = pc.format_distribution_app_resource(
        env, brand, explicit_project_id=gcp[0], explicit_location=gcp[1]
    )
    members, by_sha, has_cxas = [], {}, False
    for k, d in sorted(dist.deployments.items()):
        v = _load_member_archive(root, brand, k, d.deployment_id, env, cache)
        sha = v.descriptor.zip_sha256
        by_sha[sha], has_cxas = v.app_content, has_cxas or v.has_cxas_metadata
        m = ds.DistributionMemberArtifact(
            k, d.deployment_id, d.channel, d.modality, v.zip_path, sha
        )
        members.append(m)
    ds.plan_brand_upload_groups(members, draft_member=dist.draft_member)
    return PlannedBrandSync(
        brand, app, dist.draft_member, tuple(members), by_sha, has_cxas
    )


def discover_distribution_brand_artifacts(
    env: ResolvedEnv,
    out_dir: Path,
    *,
    explicit_project_id: str | None = None,
    explicit_location: str | None = None,
) -> list[PlannedBrandSync]:
    """Discover and SHA-verify all distribution brand archives under ``out_dir``."""
    if not env.distributions:
        raise ValueError(f"Environment '{env.name}' has no 'distributions:'.")
    if not out_dir.is_dir():
        raise FileNotFoundError(f"Build output directory not found: {out_dir}")
    root, cache = out_dir.resolve(), {}
    gcp, items = (
        (explicit_project_id, explicit_location),
        sorted(env.distributions.items()),
    )
    return [
        _discover_single_brand(env, root, b, d, cache, gcp) for b, d in items
    ]


def _validate_archive_sync_version(
    prepared: av.PreparedArchivePush, target_app: str | None
) -> None:
    if prepared.create_version:
        return
    if prepared.pin_version is None:
        err = "--sync-deployments with --archive requires --create-version or a concrete app_version."
        raise ValueError(err)
    if target_app is None:
        err = "Cannot sync deployments when importing a new app without --create-version."
        raise ValueError(err)
    pin_app = prepared.pin_version.rsplit(contracts.VERSIONS_SEGMENT, 1)[0]
    if target_app.startswith(_PROJECTS_PREFIX) and pin_app != target_app:
        err = f"app_version '{prepared.pin_version}' belongs to another app."
        raise ValueError(err)


def preflight_archive_brand_sync(
    prepared: av.PreparedArchivePush,
    push_env: pc.PushEnvContext | ResolvedEnv | None,
    *,
    target_app_name: str | None = None,
    check_version: bool = True,
) -> tuple[str, list[ds.DistributionMemberArtifact]]:
    """Validate archive brand coverage and pin version before upload."""
    env = push_env.env if isinstance(push_env, pc.PushEnvContext) else push_env
    if env is None or not env.distributions:
        err = "--sync-deployments with --archive requires --env with 'distributions:'."
        raise ValueError(err)
    if check_version:
        _validate_archive_sync_version(prepared, target_app_name)
    v, m = prepared.verified, prepared.verified.descriptor.member
    if m is None or m.profile_id not in env.distributions:
        err = f"Archive '{v.zip_path.name}' does not map to a brand in '{env.name}'."
        raise ValueError(err)
    brand = m.profile_id
    _assert_member_matches(m, f"Archive '{v.zip_path.name}'", brand, None, env)
    dist = env.distributions[brand]
    slugs = {contracts.channel_slug(k) for k in dist.deployments}
    _assert_in_zip_coverage(v, slugs, brand, allow_single=True)
    sha, cls = v.descriptor.zip_sha256, ds.DistributionMemberArtifact
    items = sorted(dist.deployments.items())
    return brand, [
        cls(k, d.deployment_id, d.channel, d.modality, v.zip_path, sha)
        for k, d in items
    ]


def _make_brand_uploader(
    apps: Apps,
    plan: PlannedBrandSync,
    store: AppMetadataStore,
    ex: ExistingAppState,
    holder: list[_LockState | None],
) -> Callable[[bytes, bool], str | None]:
    def _restore(
        push_lock: dict[str, Any] | None, *, create_version: bool
    ) -> None:
        desired: dict[str, Any] = {}
        if ex.exists or push_lock is not None:
            raw, _ = pc.preserved_cxas_metadata(
                ex.metadata,
                active_lock=push_lock,
                create_version=create_version,
                was_natively_locked=ex.native_locked,
            )
            desired = meta.decode_cxas_keys(raw)
        if desired or plan.has_cxas_metadata:
            chk = not plan.has_cxas_metadata

            def _apply(current: dict[str, Any]) -> None:
                current.clear()
                current.update(desired)

            store.update(_apply, check_lock=chk)

    def _upload(content: bytes, overwrite: bool) -> str | None:
        state = holder[0]
        if state is None:
            raise RuntimeError("Upload invoked outside atomic_push_lock.")
        ignore_lock, push_lock, clear_ephemeral = state
        app = plan.app_name
        imp = pc.upload_app_bytes(
            apps,
            content,
            target_app_name=app,
            identifier=app,
            overwrite=overwrite,
            ignore_app_lock=ignore_lock,
            on_warnings=lambda _a: _restore(push_lock, create_version=False),
        )
        _restore(push_lock, create_version=True)
        clear_ephemeral()
        return imp

    return _upload


def _sync_planned_brand(
    plan: PlannedBrandSync, args: Any, env: ResolvedEnv, *, is_ephemeral: bool
) -> ds.BrandDeploymentSyncResult:
    app, parts, caller = plan.app_name, plan.app_name.split("/"), current_user()
    apps = Apps(project_id=parts[1], location=parts[3])
    want_lock = bool(getattr(args, "with_lock", False)) or (
        bool(env.locked) and not is_ephemeral
    )
    ex = fetch_existing_app_state(apps, app)
    store = AppMetadataStore(app, apps=apps, user=caller)
    shared: dict[str, Any] = {
        "meta_store": store,
        "with_lock": want_lock,
        "active_lock": ex.active_lock,
        "caller": caller,
    }
    enforce_push_gates(
        app_name=app,
        existing_meta=ex.metadata,
        is_natively_locked=ex.native_locked,
        on_console_diff=getattr(args, "on_console_diff", None) or "warn",
        app_exists=ex.exists,
        **shared,
    )
    holder: list[_LockState | None] = [None]

    @contextlib.contextmanager
    def _group_lock() -> Iterator[None]:
        with atomic_push_lock(
            was_natively_locked=ex.native_locked, **shared
        ) as state:
            holder[0] = state
            try:
                yield
            finally:
                holder[0] = None

    res = ds.sync_distribution_brand(
        plan.brand,
        app,
        plan.members,
        versions_client=Versions(app_name=app, creds=apps.creds),
        deployments_client=Deployments(app_name=app, creds=apps.creds),
        draft_member=plan.draft_member,
        version_display_prefix=getattr(args, "version_name", None),
        version_description=getattr(args, "version_description", None),
        overwrite=bool(getattr(args, "overwrite", True)),
        upload_bytes_fn=_make_brand_uploader(apps, plan, store, ex, holder),
        content_by_sha=plan.content_by_sha,
        group_context=_group_lock,
    )
    try:
        record_last_push(res.app_name, store=store, user=caller)
    except DISTRIBUTION_PUSH_ERRORS as exc:
        msg = f"Warning: Could not record cxas.last_push: {exc}"
        print(msg, file=sys.stderr)
    return res


def dispatch_distribution_sync_push(
    args: argparse.Namespace,
    push_env: pc.PushEnvContext,
    *,
    explicit_project_id: str | None = None,
    explicit_location: str | None = None,
) -> list[ds.BrandDeploymentSyncResult]:
    """Verify all built distribution archives, upload serially, and sync."""
    env = push_env.env
    if env is None or not env.distributions:
        err = "Error: Distribution sync requires --env with 'distributions:'."
        print(err, file=sys.stderr)
        sys.exit(1)
    pc.guard_push_protected(env, args, already_guarded=push_env.already_guarded)
    try:
        results: list[ds.BrandDeploymentSyncResult] = []
        out = Path(push_env.app_dir)
        plans = discover_distribution_brand_artifacts(
            env,
            out,
            explicit_project_id=explicit_project_id,
            explicit_location=explicit_location,
        )
        for plan in plans:
            res = _sync_planned_brand(
                plan, args, env, is_ephemeral=push_env.is_ephemeral
            )
            results.append(res)
            msg = f"Synced brand '{res.brand}' ({res.app_name}): {len(res.upload_order)} version(s), {len(res.created)} created, {len(res.updated)} updated."
            print(msg)
        return results
    except DISTRIBUTION_PUSH_ERRORS as exc:
        err = f"Failed to sync distribution deployments: {exc}"
        print(err, file=sys.stderr)
        sys.exit(1)


def sync_archive_brand_deployments(
    prepared: av.PreparedArchivePush,
    push_env: pc.PushEnvContext | ResolvedEnv | None,
    apps_client: Apps,
    app_name: str,
    concrete_version: str,
) -> tuple[list[str], list[str]]:
    """Fan out one verified deduped archive version to all brand deployments."""
    brand, members = preflight_archive_brand_sync(
        prepared, push_env, check_version=False
    )
    deps_cli = Deployments(app_name=app_name, creds=apps_client.creds)
    created, updated = ds.pin_distribution_deployments(
        brand, app_name, members, concrete_version, deployments_client=deps_cli
    )
    msg = f"Synced brand '{brand}' deployments to {concrete_version}: {len(created)} created, {len(updated)} updated."
    print(msg)
    return created, updated
