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


"""Filesystem helpers for ``cxas build``: input/output validation,
symlink rejection, ignore rules, and atomic output-dir swap."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.config_io import read_config_data
from cxas_scrapi.build.context import ENV_JSON_FILENAME
from cxas_scrapi.build.manifests import BuildChannel
from cxas_scrapi.build.resource_identity import DISPLAY_NAME_KEYS
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.app_tree import (
    TOOL_NAME_CONTAINERS,
    extract_manifest_file_refs,
    iter_category_manifests,
    parse_openapi_schema_file_ref,
    resolve_visible_manifest_ref,
)
from cxas_scrapi.core.artifact_lock import artifact_lock, sibling_lock_path
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    BUILD_MARKER_FILE,
    BuildManifest,
    is_build_output,
)
from cxas_scrapi.core.packaging import VALID_ARCHIVE_ROOTS
from cxas_scrapi.utils.env_vars import ENV_VAR_PLACEHOLDER
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "BUILD_MARKER_FILE",
    "collect_manifest_referenced_files",
    "is_build_output",
    "is_in_archive_roots",
    "iter_real_subdirs",
    "make_tree_writable",
    "mkdirs_tracked",
    "prune_stale_build_outputs",
    "remove_empty_dirs",
    "resolve_input_dirs",
    "rollback_swapped_targets",
    "stage_ignore",
    "swap_staging_dir",
    "validate_build_paths",
    "validate_output_target",
]

logger = logging.getLogger(__name__)

_STAGE_IGNORE_PATTERNS = ("__pycache__", "*.pyc", ".DS_Store")
_CORE_MANIFESTS_DIRNAME = "manifests"
_ARCHIVE_ROOT_PARTS: tuple[tuple[str, ...], ...] = tuple(
    PurePosixPath(r).parts for r in sorted(VALID_ARCHIVE_ROOTS)
)
_MANIFEST_REF_CATEGORIES: tuple[str, ...] = (
    "agents",
    "tools",
    "toolsets",
    "guardrails",
)
_VALID_CHANNEL_DIR_NAMES: frozenset[str] = frozenset(
    name
    for ch in BuildChannel
    for name in (ch.value.lower(), ch.value.lower().replace("_", "-"))
)
_OPENAPI_SCHEMA_KEYS: tuple[str, ...] = ("openApiSchema", "open_api_schema")
_CATEGORY_OPENAPI_SECTIONS: dict[str, tuple[str, ...]] = {
    "tools": ("openApiTool", "open_api_tool"),
    "toolsets": ("openApiToolset", "open_api_toolset"),
}


def is_in_archive_roots(rel_path: Path) -> bool:
    """Return True if ``rel_path`` lies under ``VALID_ARCHIVE_ROOTS``."""
    parts = rel_path.parts
    return any(
        len(parts) >= len(root) and parts[: len(root)] == root
        for root in _ARCHIVE_ROOT_PARTS
    )


def _get_mapping_field(mapping: dict[str, Any], keys: tuple[str, ...]) -> Any:
    return next((mapping[key] for key in keys if key in mapping), None)


def _load_env_json_map(root_res: Path) -> dict[str, Any]:
    env_path = root_res / ENV_JSON_FILENAME
    if not env_path.is_file():
        return {}
    try:
        loaded = json.loads(env_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _iter_resource_env_keys(
    category: str, entry: str, data: dict[str, Any]
) -> list[str]:
    raw: list[Any] = [data.get(k) for k in DISPLAY_NAME_KEYS]
    if category == "tools":
        raw.extend(
            sub.get("name")
            for k in TOOL_NAME_CONTAINERS
            if isinstance((sub := data.get(k)), dict)
        )
    raw.append(entry)
    return list(
        dict.fromkeys(s for v in raw if isinstance(v, str) and (s := v.strip()))
    )


def _extract_env_openapi_schema_ref(
    category: str,
    entry: str,
    data: dict[str, Any],
    env_data: dict[str, Any],
) -> str | None:
    if category not in _CATEGORY_OPENAPI_SECTIONS:
        return None
    section_keys = _CATEGORY_OPENAPI_SECTIONS[category]
    section = _get_mapping_field(data, section_keys)
    if (
        not isinstance(section, dict)
        or _get_mapping_field(section, _OPENAPI_SCHEMA_KEYS)
        != ENV_VAR_PLACEHOLDER
    ):
        return None
    cat_env = env_data.get(category)
    if not isinstance(cat_env, dict):
        return None
    spec = next(
        (
            cat_env[k]
            for k in _iter_resource_env_keys(category, entry, data)
            if k in cat_env
        ),
        None,
    )
    if not isinstance(spec, dict):
        return None
    env_sec = _get_mapping_field(spec, section_keys)
    if not isinstance(env_sec, dict):
        return None
    return parse_openapi_schema_file_ref(
        _get_mapping_field(env_sec, _OPENAPI_SCHEMA_KEYS)
    )


def _resolve_and_record_ref(
    root_dir: Path,
    root_res: Path,
    manifest_rel: Path,
    ref: str,
    kind: str,
    out: set[Path],
) -> None:
    try:
        resolved = resolve_visible_manifest_ref(
            root_res,
            manifest_rel,
            ref,
            kind,
            required=False,
        )
    except ValueError as exc:
        raise BuildError(str(exc)) from exc
    if resolved is None:
        return
    rel = resolved.resolve().relative_to(root_res)
    if not is_in_archive_roots(rel):
        out.add(root_dir / rel)


def _collect_refs_from_manifest(
    root_dir: Path,
    root_res: Path,
    category: str,
    entry: str,
    fpath: Path,
    env_data: dict[str, Any],
    out: set[Path],
) -> None:
    data = read_config_data(fpath)
    if not isinstance(data, dict):
        return
    manifest_rel = fpath.relative_to(root_res)
    refs = [
        (ref, kind)
        for ref, kind, _ in extract_manifest_file_refs(category, data)
    ]
    env_ref = _extract_env_openapi_schema_ref(category, entry, data, env_data)
    if env_ref is not None:
        refs.append((env_ref, "OpenAPI schema"))
    for ref, kind in refs:
        _resolve_and_record_ref(
            root_dir, root_res, manifest_rel, ref, kind, out
        )


def collect_manifest_referenced_files(root_dir: Path) -> set[Path]:
    """Return confined files outside ``VALID_ARCHIVE_ROOTS`` referenced by
    app or category manifests under ``root_dir``."""
    root_res = root_dir.resolve()
    env_data = _load_env_json_map(root_res)
    referenced: set[Path] = set()
    for app_name in APP_CONFIG_FILENAMES:
        app_cfg = root_res / app_name
        if app_cfg.is_file():
            _collect_refs_from_manifest(
                root_dir,
                root_res,
                "app",
                app_cfg.stem,
                app_cfg,
                env_data,
                referenced,
            )
    for cat in _MANIFEST_REF_CATEGORIES:
        for entry, fpath in iter_category_manifests(root_res, cat):
            _collect_refs_from_manifest(
                root_dir, root_res, cat, entry, fpath, env_data, referenced
            )
    return referenced


def _reject_symlinks(root: Path, label: str) -> None:
    if root.is_symlink():
        raise BuildError(f"Symlinks are not permitted in {label}: {root}")
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in (*sorted(dirnames), *sorted(filenames)):
            entry = base / name
            if entry.is_symlink():
                raise BuildError(
                    f"Symlinks are not permitted in {label}: {entry}"
                )


def validate_output_target(
    raw_out: Path, label: str, *, require_marker: bool = False
) -> Path:
    if raw_out.is_symlink():
        raise BuildError(f"Symlinks are not permitted for {label}: {raw_out}")
    res = raw_out.resolve()
    if res.exists() and not res.is_dir():
        raise BuildError(
            f"Output {label} '{res}' already exists and is not a directory."
        )
    missing_marker = not is_build_output(res)
    if (
        require_marker
        and res.exists()
        and any(res.iterdir())
        and missing_marker
    ):
        raise BuildError(
            f"Output directory '{res}' is non-empty and was not created "
            f"by 'cxas build' (missing '{BUILD_MARKER_FILE}'). "
            "Refusing to overwrite unrelated files."
        )
    return res


def resolve_input_dirs(
    core_dir: str | Path, manifests_dir: str | Path
) -> tuple[Path, Path]:
    raw_core, raw_manifests = Path(core_dir), Path(manifests_dir)
    _reject_symlinks(raw_core, "core directory")
    _reject_symlinks(raw_manifests, "manifests directory")
    core, manifests = raw_core.resolve(), raw_manifests.resolve()
    if not core.is_dir():
        raise BuildError(
            f"Core directory '{core}' does not exist or is not a directory."
        )
    return core, manifests


def validate_build_paths(
    core_dir: Path,
    manifests_path: Path,
    out_dir: Path,
    *,
    require_marker: bool = True,
) -> None:
    for label, src in (("core", core_dir), ("manifests", manifests_path)):
        if out_dir == src or out_dir in src.parents or src in out_dir.parents:
            raise BuildError(
                f"Output directory '{out_dir}' must not overlap with {label} "
                f"directory '{src}'."
            )
    validate_output_target(out_dir, "directory", require_marker=require_marker)


def make_tree_writable(root: Path) -> None:
    """Ensure owner write/traverse bits on staged copies of a core tree."""
    if not root.exists():
        return
    dir_bits = stat.S_IWUSR | stat.S_IXUSR
    with contextlib.suppress(OSError):
        os.chmod(root, stat.S_IMODE(root.lstat().st_mode) | dir_bits)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name, bits in (
            *((d, dir_bits) for d in dirnames),
            *((f, stat.S_IWUSR) for f in filenames),
        ):
            entry = base / name
            with contextlib.suppress(OSError):
                mode = entry.lstat().st_mode
                if not stat.S_ISLNK(mode):
                    os.chmod(entry, stat.S_IMODE(mode) | bits)


def swap_staging_dir(staging_dir: Path, out_dir: Path) -> Path | None:
    backup_dir: Path | None = None
    if out_dir.exists():
        backup_dir = Path(
            tempfile.mkdtemp(prefix=f".{out_dir.name}.bak-", dir=out_dir.parent)
        )
        backup_dir.rmdir()
        out_dir.rename(backup_dir)
    try:
        staging_dir.rename(out_dir)
    except BaseException:
        if backup_dir and backup_dir.exists() and not out_dir.exists():
            backup_dir.rename(out_dir)
        raise
    return backup_dir


def rollback_swapped_targets(
    swapped: list[tuple[Path, Path | None]],
) -> None:
    for out_dir, backup_dir in reversed(swapped):
        if out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists():
            with contextlib.suppress(OSError):
                backup_dir.rename(out_dir)


def stage_ignore(
    core_dir: Path, manifests_root: Path
) -> Callable[[str, list[str]], set[str]]:
    """Skip build junk everywhere, but only the manifests dir itself
    (``<core>/manifests`` or the configured manifests root), never nested
    ``tools/manifests/``-style resource folders."""
    base = shutil.ignore_patterns(*_STAGE_IGNORE_PATTERNS)
    core_res, manifests_res = core_dir.resolve(), manifests_root.resolve()

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored = set(base(directory, names))
        cur = Path(directory).resolve()
        for name in names:
            if (
                cur == core_res and name == _CORE_MANIFESTS_DIRNAME
            ) or cur / name == manifests_res:
                ignored.add(name)
        return ignored

    return _ignore


def mkdirs_tracked(path: Path, created: list[Path]) -> None:
    """``mkdir -p`` that records each newly created dir (outermost first)."""
    missing = [d for d in (path, *path.parents) if not d.exists()]
    for d in reversed(missing):
        try:
            d.mkdir()
        except FileExistsError:
            if not d.is_dir():
                raise
        else:
            created.append(d)


def remove_empty_dirs(created: list[Path]) -> None:
    """Remove build-created dirs (innermost first), skipping non-empty ones."""
    for d in reversed(created):
        with contextlib.suppress(OSError):
            d.rmdir()


def iter_real_subdirs(root: Path) -> list[Path]:
    """Return sorted non-symlink subdirectories under ``root``, skipping
    unreadable entries."""
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        logger.warning("Failed to inspect output directory '%s': %s", root, exc)
        return []
    subdirs: list[Path] = []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_dir() and not entry.is_symlink():
                subdirs.append(entry)
        except OSError as exc:
            logger.warning(
                "Failed to inspect output directory '%s': %s", entry, exc
            )
    return subdirs


def _is_distribution_member_dir(d: Path) -> bool:
    """Return True if ``d`` holds a build manifest for a distribution member
    (``member.deployment_id`` set) of the profile named by its parent dir."""
    manifest_path = d / BUILD_MANIFEST_FILENAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return False
    try:
        member = BuildManifest.load_json(manifest_path).member
    except (UnicodeDecodeError, ValueError) as exc:
        logger.warning("Ignoring unreadable '%s': %s", manifest_path, exc)
        return False
    return member.deployment_id is not None and member.profile_id == (
        d.parent.name
    )


def _is_stale_channel_dir(d: Path, active_targets: set[Path]) -> bool:
    try:
        if d.resolve() in active_targets or not is_build_output(d):
            return False
        return (
            d.name in _VALID_CHANNEL_DIR_NAMES or _is_distribution_member_dir(d)
        )
    except OSError as exc:
        logger.warning("Failed to inspect output directory '%s': %s", d, exc)
        return False


def _remove_stale_dir(path: Path, *, rmtree: bool) -> bool:
    try:
        if rmtree:
            shutil.rmtree(path)
        else:
            path.rmdir()
    except OSError as exc:
        logger.warning(
            "Failed to remove stale build output '%s': %s", path, exc
        )
        return False
    return True


def _unlink_member_sibling_lock(member_dir: Path) -> None:
    lock_file = sibling_lock_path(member_dir)
    with contextlib.suppress(OSError):
        if lock_file.is_file() and not lock_file.is_symlink():
            lock_file.unlink()


def _remove_profile_dir_if_empty(profile_dir: Path) -> bool:
    try:
        is_empty = not any(profile_dir.iterdir())
    except OSError as exc:
        logger.warning(
            "Failed to inspect profile output dir '%s': %s",
            profile_dir,
            exc,
        )
        return False
    return is_empty and _remove_stale_dir(profile_dir, rmtree=False)


def _prune_profile_dir(profile_dir: Path, active_targets: set[Path]) -> None:
    stale = [
        d
        for d in iter_real_subdirs(profile_dir)
        if _is_stale_channel_dir(d, active_targets)
    ]
    for member_dir in stale:
        # Remove the lock file and emptied profile dir while holding the lock,
        # so waiters detect the orphaned inode and never race a holder of a
        # newer lock file or directory.
        with artifact_lock(member_dir):
            if not _remove_stale_dir(member_dir, rmtree=True):
                continue
            _unlink_member_sibling_lock(member_dir)
            profile_removed = _remove_profile_dir_if_empty(profile_dir)
        if os.name == "nt":
            # Windows refuses to unlink an open file, so retry once released;
            # that refusal also protects any lock file another caller has open.
            _unlink_member_sibling_lock(member_dir)
            profile_removed = _remove_profile_dir_if_empty(profile_dir)
        if profile_removed:
            return


def prune_stale_build_outputs(
    out_root: Path, active_targets: set[Path]
) -> None:
    """Remove stale ``cxas build`` channel dirs under ``out_root``.

    Only removes ``<profile>/<channel>`` subdirectories that carry a regular
    ``.cxas-build-output`` marker, are no longer in ``active_targets``, and
    either match a known :class:`BuildChannel` directory name (``web``,
    ``voice_telephony`` or hyphenated ``voice-telephony``) or hold a
    ``.cxas-build-manifest.json`` recording a distribution ``deployment_id``
    for that profile. Custom directories, unrelated user files, and symlinks
    are never touched.
    """
    if not out_root.is_dir() or out_root.is_symlink():
        return
    for profile_dir in iter_real_subdirs(out_root):
        _prune_profile_dir(profile_dir, active_targets)
