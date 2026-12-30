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

"""Deterministic ZIP packaging utilities for CXAS apps."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import warnings
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from cxas_scrapi.core.app_tree import (
    extract_manifest_file_refs,
    iter_category_manifests,
    load_manifest_mapping,
    resolve_app_dir,
    resolve_app_root_entry,
    resolve_confined_app_entry,
    resolve_strict_path,
    resolve_visible_manifest_ref,
)
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    BuildManifest,
    MemberSpec,
)
from cxas_scrapi.utils.env_vars import (
    resolve_app_env_variables_in_dir,
    resolve_tool_and_toolset_env_vars_in_dir,
    validate_tool_and_toolset_env_vars,
)
from cxas_scrapi.utils.tracing.app_config import (
    has_bool_env_var_placeholders,
    resolve_env_booleans_in_dir,
)
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES

if TYPE_CHECKING:
    from collections.abc import Iterator

VALID_ARCHIVE_ROOTS: frozenset[str] = frozenset(
    {
        "app.yaml",
        "app.yml",
        "app.json",
        "global_instruction.txt",
        "environment.json",
        "agents",
        "tools",
        "examples",
        "guardrails",
        "toolsets",
        "evaluations",
        "evaluationDatasets",
        "evaluationExpectations",
        ".github/workflows",
    }
)
_ROOTS_LOWER = frozenset(r.lower() for r in VALID_ARCHIVE_ROOTS) | {
    BUILD_MANIFEST_FILENAME.lower()
}
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_ARCHIVE_WRAPPER_DIR = PurePosixPath("agent")
_IS_WINDOWS = sys.platform == "win32"
_DIR_LOCK_FALLBACK_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("EBADF", "EOPNOTSUPP", "ENOTSUP", "EINVAL", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
)


@dataclass
class _StagedInputs:
    files: list[Path] = field(default_factory=list)
    dirs: list[Path] = field(default_factory=list)
    schemas: list[Path] = field(default_factory=list)
    manifest_refs: set[tuple[Path, str]] = field(default_factory=set)
    relative_schemas: dict[Path, Path] = field(default_factory=dict)
    member: MemberSpec | None = None


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Symlinks are not permitted in {label}: {path}")


def _is_same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _stage_tree_file(
    entry: Path, target: Path, dst_f: Path, staged: _StagedInputs
) -> None:
    staged.files.append(entry)
    if target != entry:
        staged.files.append(target)
    dst_f.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target, dst_f)
    dst_f.chmod(
        stat.S_IMODE(dst_f.stat().st_mode) | stat.S_IRUSR | stat.S_IWUSR
    )


def _copy_tree_entry(
    entry: Path,
    dst: Path,
    app_dir: Path,
    staged: _StagedInputs,
    active: frozenset[Path],
) -> None:
    name = entry.name
    if name.startswith(".") or name == "__pycache__":
        return
    target = resolve_confined_app_entry(entry, app_dir, "archive source")
    if target.is_dir():
        if target in active:
            raise ValueError(
                f"Symlink loop detected in archive source: {entry}"
            )
        _copy_filtered_tree(entry, dst / name, app_dir, staged, active)
    elif target.is_file() and not name.endswith((".pyc", ".pyo")):
        _stage_tree_file(entry, target, dst / name, staged)


def _copy_filtered_tree(
    src: Path,
    dst: Path,
    app_dir: Path,
    staged: _StagedInputs,
    ancestors: frozenset[Path] | None = None,
) -> None:
    resolved_src = src.resolve(strict=True)
    if resolved_src == app_dir:
        raise ValueError(f"Symlink loop detected in archive source: {src}")
    active = (
        ancestors | {resolved_src}
        if ancestors is not None
        else frozenset({app_dir, resolved_src})
    )
    dst.mkdir(parents=True, exist_ok=True)
    dst.chmod(stat.S_IMODE(dst.stat().st_mode) | stat.S_IRWXU)
    staged.dirs.append(src)
    if resolved_src != src:
        staged.dirs.append(resolved_src)
    for entry in sorted(src.iterdir(), key=lambda p: p.name):
        _copy_tree_entry(entry, dst, app_dir, staged, active)


def _copy_staged_ref(
    app_dir: Path, temp_dir: Path, resolved: Path, staged: _StagedInputs
) -> None:
    physical = resolved.resolve()
    staged.schemas.extend(
        p for p in (resolved, physical) if p not in staged.schemas
    )
    dst = temp_dir / resolved.relative_to(app_dir)
    if not dst.exists():
        _stage_tree_file(resolved, physical, dst, staged)


def _stage_single_manifest_refs(
    app_dir: Path,
    temp_dir: Path,
    category: str,
    fpath: Path,
    staged: _StagedInputs,
) -> bool:
    data = load_manifest_mapping(fpath)
    if data is None:
        return False
    manifest_rel = fpath.relative_to(temp_dir)
    added = False
    for ref, kind, required in extract_manifest_file_refs(category, data):
        resolved = resolve_visible_manifest_ref(
            app_dir, manifest_rel, ref, kind, required=required
        )
        if resolved is not None:
            _copy_staged_ref(app_dir, temp_dir, resolved, staged)
            if kind == "OpenAPI schema" and resolved != app_dir / ref:
                staged.relative_schemas[fpath] = (
                    temp_dir / resolved.relative_to(app_dir)
                )
            key = (fpath, ref)
            if key not in staged.manifest_refs:
                added = True
                staged.manifest_refs.add(key)
    return added


def _stage_manifest_references(
    app_dir: Path, temp_dir: Path, staged: _StagedInputs
) -> bool:
    added = False
    for app_name in APP_CONFIG_FILENAMES:
        app_cfg = temp_dir / app_name
        if app_cfg.is_file() and _stage_single_manifest_refs(
            app_dir, temp_dir, "app", app_cfg, staged
        ):
            added = True
    for cat in ("agents", "tools", "toolsets", "guardrails"):
        for _, fpath in iter_category_manifests(temp_dir, cat):
            if _stage_single_manifest_refs(
                app_dir, temp_dir, cat, fpath, staged
            ):
                added = True
    return added


def _stage_build_manifest(
    app_dir: Path, temp_dir: Path, staged: _StagedInputs
) -> None:
    manifest_src = app_dir / BUILD_MANIFEST_FILENAME
    if not (manifest_src.exists() or manifest_src.is_symlink()):
        return
    manifest_target = resolve_confined_app_entry(
        manifest_src, app_dir, "archive source"
    )
    if not manifest_target.is_file():
        raise ValueError(
            f"Invalid {BUILD_MANIFEST_FILENAME}: expected a regular file."
        )
    staged_manifest = temp_dir / BUILD_MANIFEST_FILENAME
    try:
        raw_bytes = manifest_target.read_bytes()
        staged_manifest.write_bytes(raw_bytes)
        manifest = BuildManifest.load_json(staged_manifest)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as e:
        raise ValueError(f"Invalid {BUILD_MANIFEST_FILENAME}: {e}") from e
    staged.files.append(manifest_src)
    if manifest_target != manifest_src:
        staged.files.append(manifest_target)
    staged.member = manifest.member


def _stage_archive_dir(
    app_dir: Path, temp_dir: Path, env_file: Path | None
) -> _StagedInputs:
    staged = _StagedInputs()
    _stage_build_manifest(app_dir, temp_dir, staged)
    for root_name in sorted(VALID_ARCHIVE_ROOTS):
        resolved_root = resolve_app_root_entry(app_dir, root_name)
        if resolved_root is None:
            continue
        cur, target = resolved_root
        dst = temp_dir / root_name
        if target.is_dir():
            _copy_filtered_tree(cur, dst, app_dir, staged)
        elif target.is_file():
            _stage_tree_file(cur, target, dst, staged)
    if env_file is not None:
        _stage_tree_file(
            env_file, env_file, temp_dir / "environment.json", staged
        )
    return staged


def _validate_output_target_within_app_dir(
    target: Path, label: str, app_dir: Path, staged: _StagedInputs
) -> None:
    if not target.is_relative_to(app_dir):
        return
    rel = target.relative_to(app_dir)
    if not rel.parts:
        raise ValueError(f"{label} '{target}' aliases app_dir.")
    rel_l = rel.as_posix().lower()
    protected = set(_ROOTS_LOWER) | {
        candidate.relative_to(app_dir).as_posix().lower()
        for path in (*staged.files, *staged.schemas)
        for candidate in (path, path.resolve())
        if candidate.is_relative_to(app_dir)
    }
    if rel.parts[0].lower() in _ROOTS_LOWER or any(
        rel_l == r or rel_l.startswith(f"{r}/") or r.startswith(f"{rel_l}/")
        for r in protected
    ):
        raise ValueError(
            f"{label} '{target}' cannot be placed inside an "
            f"archived input path ('{rel.as_posix()}')."
        )


def _validate_output_target(
    target: Path, label: str, app_dir: Path, staged: _StagedInputs
) -> None:
    _validate_output_target_within_app_dir(target, label, app_dir, staged)
    if any(
        target.is_relative_to(resolved) or resolved.is_relative_to(target)
        for staged_dir in staged.dirs
        for resolved in (staged_dir.resolve(),)
    ):
        raise ValueError(
            f"{label} '{target}' cannot be placed inside an archived directory."
        )
    if not target.exists():
        return
    for src in (app_dir, *staged.files, *staged.dirs, *staged.schemas):
        if _is_same_path(target, src):
            raise ValueError(f"{label} '{target}' aliases input path '{src}'.")


def _validate_output_targets(
    output_zip: Path, desc_path: Path, app_dir: Path, staged: _StagedInputs
) -> None:
    _validate_output_target(output_zip, "output_zip", app_dir, staged)
    _validate_output_target(desc_path, "artifact descriptor", app_dir, staged)


def _validate_staged_env_file(temp_dir: Path) -> None:
    env_path = temp_dir / "environment.json"
    if not env_path.is_file():
        return
    try:
        data = json.loads(env_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid environment.json: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(
            "Invalid environment.json: expected a JSON object at top level, "
            f"got {type(data).__name__}."
        )


def _resolve_staged_env(temp_dir: Path) -> None:
    app_yml, app_yaml = temp_dir / "app.yml", temp_dir / "app.yaml"
    # env_vars.py and tracing/app_config.py only look up app.json / app.yaml.
    alias_yml = (
        app_yml.is_file()
        and not (temp_dir / "app.json").is_file()
        and not app_yaml.is_file()
    )
    if alias_yml:
        app_yml.rename(app_yaml)
    try:
        resolve_app_env_variables_in_dir(temp_dir)
        resolve_env_booleans_in_dir(str(temp_dir))
        if has_bool_env_var_placeholders(str(temp_dir)):
            raise ValueError(
                "Unresolved boolean '$env_var' placeholder(s) remain in app "
                "config after applying environment.json."
            )
    finally:
        if alias_yml and app_yaml.exists():
            app_yaml.rename(app_yml)
    resolve_tool_and_toolset_env_vars_in_dir(temp_dir)


def _umask_file_mode(parent_dir: Path) -> int:
    with tempfile.TemporaryDirectory(dir=parent_dir) as probe_dir:
        probe = Path(probe_dir) / "probe"
        probe.touch()
        return stat.S_IMODE(probe.stat().st_mode)


def _cleanup_paths(*paths: Path | None) -> None:
    for path in paths:
        if path is None:
            continue
        try:
            path.unlink()
        except PermissionError:
            with contextlib.suppress(OSError):
                os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
                path.unlink()
        except OSError:
            pass


def _create_sibling_temp(target: Path, suffix: str = ".tmp") -> Path:
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=suffix, dir=target.parent
    )
    os.close(fd)
    return Path(tmp_name)


def _flock_fd(fd: int, *, acquire: bool) -> None:
    if _IS_WINDOWS:
        # Windows msvcrt.LK_LOCK retries for up to ~10s under contention.
        os.lseek(fd, 0, os.SEEK_SET)
        mode = msvcrt.LK_LOCK if acquire else msvcrt.LK_UNLCK
        msvcrt.locking(fd, mode, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX if acquire else fcntl.LOCK_UN)


def _fallback_lock_path(output_zip: Path) -> Path:
    desc_name = output_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX).name
    return output_zip.with_name(f".{desc_name}.lock")


def _open_sibling_lock_file(output_zip: Path) -> int:
    lock_path = _fallback_lock_path(output_zip)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    return os.open(lock_path, flags, 0o600)


def _acquire_fd_lock(fd: int) -> int:
    try:
        _flock_fd(fd, acquire=True)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def _artifact_publish_lock(output_zip: Path) -> Iterator[None]:
    if _IS_WINDOWS:
        fd = _acquire_fd_lock(_open_sibling_lock_file(output_zip))
    else:
        dir_fd = os.open(
            output_zip.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            fd = _acquire_fd_lock(dir_fd)
        except OSError as exc:
            if exc.errno not in _DIR_LOCK_FALLBACK_ERRNOS:
                raise
            fd = _acquire_fd_lock(_open_sibling_lock_file(output_zip))
    try:
        yield
    finally:
        try:
            with contextlib.suppress(OSError):
                _flock_fd(fd, acquire=False)
        finally:
            os.close(fd)


def _backup_existing_zip(output_zip: Path) -> Path:
    backup_zip = _create_sibling_temp(output_zip, suffix=".bak")
    try:
        backup_zip.unlink()
        try:
            os.link(output_zip, backup_zip)
        except OSError:
            shutil.copy2(output_zip, backup_zip)
    except BaseException:
        _cleanup_paths(backup_zip)
        raise
    return backup_zip


def _report_rollback_failure(
    exc: BaseException,
    output_zip: Path,
    backup: Path | None,
    rb_exc: OSError,
) -> None:
    saved = f"; previous ZIP preserved at {backup}" if backup else ""
    note = f"rollback of {output_zip} failed: {rb_exc}{saved}"
    warnings.warn(note, RuntimeWarning, stacklevel=2)
    if isinstance(exc, OSError):
        if exc.errno is not None and exc.strerror is not None:
            raise type(exc)(
                exc.errno, f"{exc.strerror} ({note})", exc.filename
            ) from exc
        raise OSError(f"{exc} ({note})") from exc
    if hasattr(exc, "add_note"):
        exc.add_note(note)


def _rollback_after_publish_error(
    exc: BaseException,
    output_zip: Path,
    tmp_zip: Path,
    tmp_desc: Path | None,
    backup_zip: Path | None,
    zip_mode: int | None = None,
) -> None:
    backup = backup_zip if backup_zip and backup_zip.exists() else None
    try:
        if _IS_WINDOWS and output_zip.exists():
            with contextlib.suppress(OSError):
                os.chmod(output_zip, stat.S_IWRITE | stat.S_IREAD)
        if backup is not None:
            os.replace(backup, output_zip)
            if _IS_WINDOWS and zip_mode is not None:
                os.chmod(output_zip, zip_mode)
        else:
            output_zip.unlink(missing_ok=True)
    except OSError as rb_exc:
        _report_rollback_failure(exc, output_zip, backup, rb_exc)
    finally:
        _cleanup_paths(tmp_zip, tmp_desc)


def _stage_zip_file(tmp_zip: Path, temp_dir: Path) -> str:
    entries = sorted(
        ((_ARCHIVE_WRAPPER_DIR / rel).as_posix(), p)
        for p in temp_dir.rglob("*")
        if p.is_file()
        for rel in (PurePosixPath(p.relative_to(temp_dir).as_posix()),)
    )
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, fpath in entries:
            info = zipfile.ZipInfo(filename=arcname, date_time=_ZIP_EPOCH)
            info.create_system = 3
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, fpath.read_bytes())
    return hashlib.sha256(tmp_zip.read_bytes()).hexdigest()


def _replace_published_file(src: Path, dst: Path, mode: int) -> None:
    if _IS_WINDOWS:
        if dst.exists():
            with contextlib.suppress(OSError):
                os.chmod(dst, stat.S_IMODE(dst.stat().st_mode) | stat.S_IWRITE)
        os.replace(src, dst)
        os.chmod(dst, mode)
    else:
        os.replace(src, dst)


def _resolve_publish_modes(
    output_zip: Path, desc_path: Path
) -> tuple[int, int]:
    for target, label in (
        (output_zip, "output_zip"),
        (desc_path, "artifact descriptor"),
    ):
        if target.is_dir():
            raise IsADirectoryError(
                f"{label} target is an existing directory: {target}"
            )
        if target.exists() and not target.is_file():
            raise ValueError(f"{label} target is not a regular file: {target}")
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    default_mode = _umask_file_mode(output_zip.parent)
    zip_mode, desc_mode = (
        stat.S_IMODE(p.stat().st_mode) if p.exists() else default_mode
        for p in (output_zip, desc_path)
    )
    return zip_mode, desc_mode


def _commit_staged_artifacts(
    output_zip: Path,
    desc_path: Path,
    tmp_zip: Path,
    tmp_desc: Path,
) -> None:
    backup_zip: Path | None = None
    zip_replaced = False
    zip_mode: int | None = None
    try:
        with _artifact_publish_lock(output_zip):
            try:
                zip_mode, desc_mode = _resolve_publish_modes(
                    output_zip, desc_path
                )
                if not _IS_WINDOWS:
                    # Apply target mode pre-replace on POSIX (no mode window).
                    os.chmod(tmp_zip, zip_mode)
                    os.chmod(tmp_desc, desc_mode)
                if output_zip.exists():
                    backup_zip = _backup_existing_zip(output_zip)
                _replace_published_file(tmp_zip, output_zip, zip_mode)
                zip_replaced = True
                _replace_published_file(tmp_desc, desc_path, desc_mode)
            except BaseException as exc:
                if zip_replaced:
                    _rollback_after_publish_error(
                        exc,
                        output_zip,
                        tmp_zip,
                        tmp_desc,
                        backup_zip,
                        zip_mode,
                    )
                else:
                    _cleanup_paths(tmp_zip, tmp_desc, backup_zip)
                raise
            _cleanup_paths(backup_zip)
    except BaseException:
        if not zip_replaced:
            _cleanup_paths(tmp_zip, tmp_desc, backup_zip)
        raise


def _publish_zip_and_descriptor(
    output_zip: Path,
    desc_path: Path,
    temp_dir: Path,
    staged: _StagedInputs,
) -> None:
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = _create_sibling_temp(output_zip)
    tmp_desc: Path | None = None
    try:
        zip_sha256 = _stage_zip_file(tmp_zip, temp_dir)
        descriptor = ArtifactDescriptor(
            member=staged.member,
            zip_sha256=zip_sha256,
        )
        tmp_desc = _create_sibling_temp(desc_path)
        tmp_desc.write_text(
            descriptor.to_json(), encoding="utf-8", newline="\n"
        )
    except BaseException:
        _cleanup_paths(tmp_zip, tmp_desc)
        raise
    _commit_staged_artifacts(output_zip, desc_path, tmp_zip, tmp_desc)


def _stage_and_resolve(
    resolved_app_dir: Path,
    output_zip: Path,
    desc_path: Path,
    temp_dir: Path,
    resolved_env_file: Path | None,
) -> _StagedInputs:
    staged = _stage_archive_dir(resolved_app_dir, temp_dir, resolved_env_file)
    _stage_manifest_references(resolved_app_dir, temp_dir, staged)
    _validate_output_targets(output_zip, desc_path, resolved_app_dir, staged)
    _validate_staged_env_file(temp_dir)
    _resolve_staged_env(temp_dir)
    prior_refs = staged.manifest_refs.copy()
    if _stage_manifest_references(resolved_app_dir, temp_dir, staged):
        _validate_output_targets(
            output_zip, desc_path, resolved_app_dir, staged
        )
        changed = {path for path, _ in staged.manifest_refs - prior_refs}
        resolve_tool_and_toolset_env_vars_in_dir(temp_dir, manifests=changed)
    if staged.relative_schemas:
        # CES substitutes URLs in these verbatim schemas during import.
        env_path = temp_dir / "environment.json"
        env = (
            json.loads(env_path.read_text("utf-8"))
            if env_path.is_file()
            else {}
        )
        _, _, issues = validate_tool_and_toolset_env_vars(
            temp_dir,
            env,
            manifests=set(staged.relative_schemas),
            schema_paths=staged.relative_schemas,
        )
        if issues:
            raise ValueError("; ".join(issue.message for issue in issues))
    return staged


def _resolve_input_env_file(env_file: Path | None) -> Path | None:
    if env_file is None:
        return None
    resolved = resolve_strict_path(
        env_file, missing_label="Environment file", invalid_label="env_file"
    )
    if not resolved.is_file():
        raise FileNotFoundError(f"Environment file not found: {resolved}")
    return resolved


def package_app_archive(
    app_dir: Path,
    output_zip: Path,
    env_file: Path | None = None,
) -> Path:
    """Create a deterministic ZIP archive under ``agent/`` with descriptor.

    Writes a sibling ``.artifact.json`` alongside ``output_zip``. Files without
    ``$env_var`` placeholders are copied into the archive byte-verbatim.
    Manifests containing ``$env_var`` placeholders are rewritten via
    ``cxas_scrapi.utils.env_vars`` and boolean YAML 1.1 resolvers (matching
    ``cxas push``).
    """
    raw_output_zip = Path(output_zip)
    _reject_symlink(raw_output_zip, "output_zip")
    resolved_app_dir = resolve_app_dir(app_dir)
    output_zip = raw_output_zip.resolve()
    desc_path = output_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    _reject_symlink(desc_path, "artifact descriptor")
    if _is_same_path(output_zip, desc_path):
        raise ValueError(
            f"output_zip '{output_zip}' cannot alias artifact descriptor "
            f"'{desc_path}'."
        )
    resolved_env_file = _resolve_input_env_file(env_file)
    with tempfile.TemporaryDirectory() as tmp:
        temp_dir = Path(tmp)
        staged = _stage_and_resolve(
            resolved_app_dir,
            output_zip,
            desc_path,
            temp_dir,
            resolved_env_file,
        )
        _publish_zip_and_descriptor(output_zip, desc_path, temp_dir, staged)
    return output_zip
