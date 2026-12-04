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

import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from cxas_scrapi.core.app_tree import (
    extract_manifest_file_refs,
    iter_category_manifests,
    resolve_confined_manifest_ref,
)
from cxas_scrapi.core.artifact_lock import artifact_lock
from cxas_scrapi.core.contracts import (
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    BuildManifest,
    MemberSpec,
    artifact_descriptor_path,
    atomic_write_target,
)
from cxas_scrapi.utils.env_vars import (
    resolve_app_env_variables_in_dir,
    resolve_tool_and_toolset_env_vars_in_dir,
)
from cxas_scrapi.utils.tracing.app_config import (
    has_bool_env_var_placeholders,
    resolve_env_booleans_in_dir,
)
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    load_config_text,
)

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
        "pythonEnvFiles",
    }
)
_ROOTS_LOWER = frozenset(r.lower() for r in VALID_ARCHIVE_ROOTS) | {
    BUILD_MANIFEST_FILENAME.lower()
}
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)


@dataclass
class _StagedInputs:
    files: list[Path] = field(default_factory=list)
    dirs: list[Path] = field(default_factory=list)
    schemas: list[Path] = field(default_factory=list)


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Symlinks are not permitted in {label}: {path}")


def _is_hidden_rel_path(rel: Path) -> bool:
    if rel.as_posix() == BUILD_MANIFEST_FILENAME:
        return False
    parts = rel.parts
    if len(parts) >= 2 and parts[:2] == (".github", "workflows"):
        parts = parts[2:]
    return any(p.startswith(".") for p in parts)


def _resolve_confined_entry(path: Path, app_dir: Path, label: str) -> Path:
    """Resolve ``path`` and verify any symlink stays confined in ``app_dir``."""
    if not path.is_symlink():
        return path
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"Invalid symlink in {label} (broken or loop): {path}"
        ) from exc
    if not target.is_relative_to(app_dir):
        raise ValueError(f"Symlink in {label} escapes app directory: {path}")
    if _is_hidden_rel_path(target.relative_to(app_dir)):
        raise ValueError(f"Symlink in {label} targets hidden dot path: {path}")
    return target


def _is_same_path(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _validate_wrapper_dir(wrapper_dir: str) -> PurePosixPath:
    posix = PurePosixPath(wrapper_dir)
    if (
        not wrapper_dir
        or "\\" in wrapper_dir
        or posix.is_absolute()
        or not posix.parts
        or any(p in {"", ".", ".."} or ":" in p for p in posix.parts)
    ):
        raise ValueError(f"Invalid wrapper_dir '{wrapper_dir}'.")
    return posix


def _stage_tree_file(
    entry: Path, target: Path, dst_f: Path, staged: _StagedInputs
) -> None:
    staged.files.append(entry)
    if target != entry:
        staged.files.append(target)
    dst_f.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(target, dst_f)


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
    target = _resolve_confined_entry(entry, app_dir, "archive source")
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
    staged.dirs.append(src)
    if resolved_src != src:
        staged.dirs.append(resolved_src)
    for entry in sorted(src.iterdir(), key=lambda p: p.name):
        _copy_tree_entry(entry, dst, app_dir, staged, active)


def _load_manifest_dict(path: Path) -> dict[str, Any] | None:
    if path.suffix.lower() not in CONFIG_EXTENSIONS:
        return None
    try:
        # Read-only inspection uses YAML 1.2 boolean rules so unquoted values
        # like `openApiSchema: NO` are discovered as strings, not `False`.
        data = load_config_text(
            path, path.read_text(encoding="utf-8"), yaml12=True
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _has_dot_segment(ref: str) -> bool:
    parts = PurePosixPath(ref.replace("\\", "/")).parts
    return any(p.startswith(".") and p not in (".", "..") for p in parts)


def _copy_staged_ref(
    app_dir: Path, temp_dir: Path, resolved: Path, staged: _StagedInputs
) -> bool:
    physical = resolved.resolve()
    staged.schemas.extend(
        p for p in (resolved, physical) if p not in staged.schemas
    )
    dst = temp_dir / resolved.relative_to(app_dir)
    if dst.exists():
        return False
    _stage_tree_file(resolved, physical, dst, staged)
    return True


def _stage_resolved_ref(
    app_dir: Path,
    temp_dir: Path,
    ref: str,
    src_manifest_dir: Path,
    rel_label: str,
    kind: str,
    *,
    required: bool,
    staged: _StagedInputs,
) -> bool:
    if _has_dot_segment(ref):
        raise ValueError(
            f"Referenced {kind} '{ref}' in '{rel_label}' cannot reference "
            "hidden dotfiles or dot-directories."
        )
    resolved = resolve_confined_manifest_ref(
        app_dir,
        ref,
        src_manifest_dir,
        label=rel_label,
        kind=kind,
        required=required,
        reject_escape=True,
    )
    if resolved is None:
        return False
    rel_target = resolved.resolve().relative_to(app_dir)
    if _is_hidden_rel_path(rel_target):
        raise ValueError(
            f"Referenced {kind} '{ref}' in '{rel_label}' resolves to hidden "
            f"dot path '{rel_target.as_posix()}'."
        )
    return _copy_staged_ref(app_dir, temp_dir, resolved, staged)


def _stage_single_manifest_refs(
    app_dir: Path,
    temp_dir: Path,
    category: str,
    fpath: Path,
    staged: _StagedInputs,
) -> bool:
    data = _load_manifest_dict(fpath)
    if data is None:
        return False
    manifest_rel = fpath.relative_to(temp_dir)
    src_manifest_dir = app_dir / manifest_rel.parent
    rel_label = manifest_rel.as_posix()
    added = False
    for ref, kind, required in extract_manifest_file_refs(category, data):
        if _stage_resolved_ref(
            app_dir,
            temp_dir,
            ref,
            src_manifest_dir,
            rel_label,
            kind,
            required=required,
            staged=staged,
        ):
            added = True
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


def _resolve_root_entry(
    app_dir: Path, root_name: str
) -> tuple[Path, Path] | None:
    cur = app_dir
    for part in PurePosixPath(root_name).parts:
        cur = cur / part
        if cur.is_symlink():
            _resolve_confined_entry(cur, app_dir, "archive source")
        elif not cur.exists():
            return None
    target = _resolve_confined_entry(cur, app_dir, "archive source")
    return cur, target


def _stage_optional_build_manifest(
    app_dir: Path, temp_dir: Path, staged: _StagedInputs
) -> None:
    manifest_src = app_dir / BUILD_MANIFEST_FILENAME
    if not (manifest_src.exists() or manifest_src.is_symlink()):
        return
    manifest_target = _resolve_confined_entry(
        manifest_src, app_dir, "archive source"
    )
    if manifest_target.is_file():
        _stage_tree_file(
            manifest_src,
            manifest_target,
            temp_dir / BUILD_MANIFEST_FILENAME,
            staged,
        )


def _stage_archive_dir(
    app_dir: Path, temp_dir: Path, env_file: Path | None
) -> _StagedInputs:
    staged = _StagedInputs()
    for root_name in sorted(VALID_ARCHIVE_ROOTS):
        resolved_root = _resolve_root_entry(app_dir, root_name)
        if resolved_root is None:
            continue
        cur, target = resolved_root
        dst = temp_dir / root_name
        if target.is_dir():
            _copy_filtered_tree(cur, dst, app_dir, staged)
        elif target.is_file():
            _stage_tree_file(cur, target, dst, staged)

    _stage_optional_build_manifest(app_dir, temp_dir, staged)
    if env_file is not None:
        shutil.copyfile(env_file, temp_dir / "environment.json")
        staged.files.append(env_file)
    return staged


def _validate_output_path_within_app_dir(
    target_path: Path, label: str, app_dir: Path, schemas: list[Path]
) -> None:
    if not target_path.is_relative_to(app_dir):
        return
    rel = target_path.relative_to(app_dir)
    if not rel.parts:
        raise ValueError(f"{label} '{target_path}' aliases app_dir.")
    rel_l = rel.as_posix().lower()
    protected = set(_ROOTS_LOWER) | {
        candidate.relative_to(app_dir).as_posix().lower()
        for schema in schemas
        for candidate in (schema, schema.resolve())
        if candidate.is_relative_to(app_dir)
    }
    if rel.parts[0].lower() in _ROOTS_LOWER or any(
        rel_l == r or rel_l.startswith(f"{r}/") or r.startswith(f"{rel_l}/")
        for r in protected
    ):
        raise ValueError(
            f"{label} '{target_path}' cannot be placed inside an "
            f"archived input path ('{rel.as_posix()}')."
        )


def _find_output_target_conflict(
    target_path: Path, app_dir: Path, staged: _StagedInputs
) -> str | None:
    if target_path.is_dir():
        return "is an existing directory"
    if any(target_path.is_relative_to(d.resolve()) for d in staged.dirs):
        return "cannot be placed inside an archived directory"
    if target_path.exists():
        for src in (app_dir, *staged.files, *staged.dirs, *staged.schemas):
            if _is_same_path(target_path, src):
                return f"aliases input path '{src}'"
    return None


def _validate_output_zip_target(
    output_zip: Path, desc_path: Path, app_dir: Path, staged: _StagedInputs
) -> None:
    if _is_same_path(output_zip, desc_path):
        raise ValueError(
            f"output_zip '{output_zip}' aliases artifact descriptor "
            f"'{desc_path}'."
        )
    for target_path, label in (
        (output_zip, "output_zip"),
        (desc_path, "artifact descriptor"),
    ):
        _validate_output_path_within_app_dir(
            target_path, label, app_dir, staged.schemas
        )
        if reason := _find_output_target_conflict(target_path, app_dir, staged):
            raise ValueError(f"{label} '{target_path}' {reason}.")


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


def _resolve_staged_env(
    temp_dir: Path,
    resolved_env_vars: list[str] | None,
    resolved_tool_env_vars: list[str] | None = None,
) -> None:
    resolved = resolve_app_env_variables_in_dir(temp_dir)
    if resolved_env_vars is not None:
        resolved_env_vars.extend(resolved)
    resolve_env_booleans_in_dir(str(temp_dir))
    if has_bool_env_var_placeholders(str(temp_dir)):
        raise ValueError(
            "Unresolved boolean '$env_var' placeholder(s) remain in app "
            "config after applying environment.json."
        )
    resolved_tools = resolve_tool_and_toolset_env_vars_in_dir(temp_dir)
    if resolved_tool_env_vars is not None:
        resolved_tool_env_vars.extend(resolved_tools)


def _write_deterministic_zip(
    output_zip: Path, temp_dir: Path, prefix: PurePosixPath | None
) -> str:
    entries = sorted(
        (
            (prefix / rel if prefix else rel).as_posix(),
            p,
        )
        for p in temp_dir.rglob("*")
        if p.is_file()
        for rel in (PurePosixPath(p.relative_to(temp_dir).as_posix()),)
    )
    with atomic_write_target(output_zip) as tmp_zip:
        with zipfile.ZipFile(
            tmp_zip, "w", compression=zipfile.ZIP_DEFLATED
        ) as zf:
            for arcname, fpath in entries:
                info = zipfile.ZipInfo(filename=arcname, date_time=_ZIP_EPOCH)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, fpath.read_bytes())
        zip_sha256 = hashlib.sha256(tmp_zip.read_bytes()).hexdigest()
    return zip_sha256


def _load_build_manifest_metadata(
    app_dir: Path,
) -> tuple[MemberSpec | None, str]:
    manifest_path = app_dir / BUILD_MANIFEST_FILENAME
    if manifest_path.is_symlink():
        _resolve_confined_entry(manifest_path, app_dir, "archive source")
    if not manifest_path.exists():
        return None, ""
    if not manifest_path.is_file():
        raise ValueError(
            f"Invalid {BUILD_MANIFEST_FILENAME}: expected a regular file."
        )
    try:
        raw_bytes = manifest_path.read_bytes()
        manifest = BuildManifest.load_json(manifest_path)
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        raise ValueError(f"Invalid {BUILD_MANIFEST_FILENAME}: {exc}") from exc
    return manifest.member, hashlib.sha256(raw_bytes).hexdigest()


def _write_artifact_descriptor(
    desc_path: Path,
    zip_sha256: str,
    member: MemberSpec | None,
    build_manifest_sha256: str,
) -> Path:
    descriptor = ArtifactDescriptor(
        member=member,
        zip_sha256=zip_sha256,
        build_manifest_sha256=build_manifest_sha256,
    )
    descriptor.save_json(desc_path)
    return desc_path


def _stage_and_resolve(
    resolved_app_dir: Path,
    output_zip: Path,
    desc_path: Path,
    temp_dir: Path,
    resolved_env_file: Path | None,
    *,
    resolve_env: bool,
    resolved_env_vars: list[str] | None,
    resolved_tool_env_vars: list[str] | None,
) -> _StagedInputs:
    staged = _stage_archive_dir(resolved_app_dir, temp_dir, resolved_env_file)
    _stage_manifest_references(resolved_app_dir, temp_dir, staged)
    _validate_output_zip_target(output_zip, desc_path, resolved_app_dir, staged)
    _validate_staged_env_file(temp_dir)
    if resolve_env:
        _resolve_staged_env(
            temp_dir,
            resolved_env_vars,
            resolved_tool_env_vars,
        )
        if _stage_manifest_references(resolved_app_dir, temp_dir, staged):
            _validate_output_zip_target(
                output_zip, desc_path, resolved_app_dir, staged
            )
            extra = resolve_tool_and_toolset_env_vars_in_dir(temp_dir)
            if resolved_tool_env_vars is not None:
                seen = set(resolved_tool_env_vars)
                resolved_tool_env_vars.extend(
                    label for label in extra if label not in seen
                )
    return staged


def _resolve_strict_path(
    path: Path, *, missing_label: str, invalid_label: str
) -> Path:
    try:
        return Path(path).resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"{missing_label} not found: {path}") from exc
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Invalid {invalid_label} path: {path}") from exc


def _resolve_input_app_dir(app_dir: Path) -> Path:
    resolved = _resolve_strict_path(
        app_dir, missing_label="App directory", invalid_label="app_dir"
    )
    if not resolved.is_dir():
        raise FileNotFoundError(f"App directory not found: {resolved}")
    for name in APP_CONFIG_FILENAMES:
        candidate = resolved / name
        if candidate.is_symlink():
            _resolve_confined_entry(candidate, resolved, "archive source")
    if not any((resolved / name).is_file() for name in APP_CONFIG_FILENAMES):
        names = ", ".join(APP_CONFIG_FILENAMES)
        raise ValueError(
            f"No recognized app manifest ({names}) found in {resolved}."
        )
    return resolved


def _resolve_input_env_file(env_file: Path | None) -> Path | None:
    if env_file is None:
        return None
    resolved = _resolve_strict_path(
        env_file, missing_label="Environment file", invalid_label="env_file"
    )
    if not resolved.is_file():
        raise FileNotFoundError(f"Environment file not found: {resolved}")
    return resolved


def package_app_archive(
    app_dir: Path,
    output_zip: Path,
    env_file: Path | None = None,
    *,
    wrapper_dir: str | None = None,
    resolve_env: bool = True,
    resolved_env_vars: list[str] | None = None,
    resolved_tool_env_vars: list[str] | None = None,
) -> Path:
    """Create a deterministic ZIP archive and sibling ``.artifact.json``.

    Files without ``$env_var`` placeholders are copied into the archive
    byte-verbatim. When ``resolve_env`` is True, manifests containing
    ``$env_var`` placeholders are rewritten via the existing
    ``cxas_scrapi.utils.env_vars`` and boolean YAML 1.1 resolvers
    (matching ``cxas push``).
    """
    raw_output_zip = Path(output_zip)
    _reject_symlink(raw_output_zip, "output_zip")
    _reject_symlink(
        artifact_descriptor_path(raw_output_zip),
        "artifact descriptor",
    )
    resolved_app_dir = _resolve_input_app_dir(app_dir)
    output_zip = raw_output_zip.resolve()
    desc_path = artifact_descriptor_path(output_zip)
    _reject_symlink(desc_path, "artifact descriptor")
    resolved_env_file = _resolve_input_env_file(env_file)
    member, build_manifest_sha256 = _load_build_manifest_metadata(
        resolved_app_dir
    )
    prefix = (
        _validate_wrapper_dir(wrapper_dir) if wrapper_dir is not None else None
    )

    with tempfile.TemporaryDirectory() as tmp:
        temp_dir = Path(tmp)
        _stage_and_resolve(
            resolved_app_dir,
            output_zip,
            desc_path,
            temp_dir,
            resolved_env_file,
            resolve_env=resolve_env,
            resolved_env_vars=resolved_env_vars,
            resolved_tool_env_vars=resolved_tool_env_vars,
        )
        with artifact_lock(output_zip, desc_path):
            _reject_symlink(output_zip, "output_zip")
            _reject_symlink(desc_path, "artifact descriptor")
            zip_sha256 = _write_deterministic_zip(output_zip, temp_dir, prefix)
            _write_artifact_descriptor(
                desc_path, zip_sha256, member, build_manifest_sha256
            )
    return output_zip
