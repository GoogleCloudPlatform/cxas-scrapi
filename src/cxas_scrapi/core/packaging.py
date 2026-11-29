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

import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

import yaml

from cxas_scrapi.utils.yaml_utils import Yaml12SafeLoader

# Standard CES app archive roots plus pythonEnvFiles.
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
_VALID_ARCHIVE_ROOTS_LOWER: frozenset[str] = frozenset(
    root.lower() for root in VALID_ARCHIVE_ROOTS
)
_OPENAPI_SECTION_KEYS: tuple[str, ...] = (
    "openApiTool",
    "open_api_tool",
    "openApiToolset",
    "open_api_toolset",
)
_OPENAPI_SCHEMA_KEYS: tuple[str, ...] = ("openApiSchema", "open_api_schema")

_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_EXCLUDED_DIR_NAMES = frozenset({"__pycache__"})
_EXCLUDED_FILE_NAMES = frozenset({".DS_Store"})


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Symlinks are not permitted in {label}: {path}")


def _validate_wrapper_dir(wrapper_dir: str) -> PurePosixPath:
    """Validate that ``wrapper_dir`` is a safe relative archive prefix."""
    if not wrapper_dir or "\\" in wrapper_dir:
        raise ValueError(
            f"Invalid wrapper_dir '{wrapper_dir}': must be a non-empty "
            "relative POSIX path without backslashes."
        )
    posix = PurePosixPath(wrapper_dir)
    if (
        posix.is_absolute()
        or not posix.parts
        or any(part in {"", ".", ".."} or ":" in part for part in posix.parts)
    ):
        raise ValueError(
            f"Invalid wrapper_dir '{wrapper_dir}': path traversal and "
            "absolute paths are not permitted."
        )
    return posix


def _copy_filtered_files(
    root_path: Path, dst_dir: Path, files: list[str]
) -> None:
    for fname in sorted(files):
        if (
            fname.startswith(".")
            or fname in _EXCLUDED_FILE_NAMES
            or fname.endswith((".pyc", ".pyo"))
        ):
            continue
        src_fpath = root_path / fname
        _reject_symlink(src_fpath, "archive source")
        dst_fpath = dst_dir / fname
        dst_fpath.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_fpath, dst_fpath)


def _copy_filtered_tree(src: Path, dst: Path) -> None:
    """Copy a directory tree while skipping hidden entries and bytecode."""
    for root, dirs, files in os.walk(src, followlinks=False):
        root_path = Path(root)
        rel_root = root_path.relative_to(src)
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".") and d not in _EXCLUDED_DIR_NAMES
        )
        for dirname in dirs:
            _reject_symlink(root_path / dirname, "archive source")
        _copy_filtered_files(root_path, dst / rel_root, files)


def _check_root_ancestors(app_dir: Path, root_name: str) -> Path:
    current = app_dir
    for part in PurePosixPath(root_name).parts:
        current = current / part
        _reject_symlink(current, "archive source")
    return current


def _stage_one_openapi_schema(
    app_dir: Path, app_resolved: Path, temp_dir: Path, schema_ref: str
) -> None:
    normalized = schema_ref.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if (
        Path(schema_ref).is_absolute()
        or normalized.startswith("/")
        or ".." in posix.parts
    ):
        return
    current = app_dir
    for part in posix.parts:
        if part in ("", "."):
            continue
        current = current / part
        _reject_symlink(current, "archive source")
    resolved = current.resolve()
    if not resolved.is_relative_to(app_resolved) or not resolved.is_file():
        return
    dst = temp_dir / resolved.relative_to(app_resolved)
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(resolved, dst)


def _stage_referenced_openapi_schemas(app_dir: Path, temp_dir: Path) -> None:
    app_resolved = app_dir.resolve()
    for category in ("tools", "toolsets"):
        cat_dir = temp_dir / category
        if not cat_dir.is_dir():
            continue
        for cur, subdirs, fnames in os.walk(cat_dir):
            subdirs.sort()
            for fname in sorted(fnames):
                schema_ref = _extract_openapi_schema_ref(Path(cur) / fname)
                if schema_ref is not None:
                    _stage_one_openapi_schema(
                        app_dir, app_resolved, temp_dir, schema_ref
                    )


def _stage_archive_dir(
    app_dir: Path, temp_dir: Path, env_file: Path | None
) -> None:
    """Copy allowed CES roots and optional ``env_file`` into ``temp_dir``."""
    for root_name in sorted(VALID_ARCHIVE_ROOTS):
        src_path = _check_root_ancestors(app_dir, root_name)
        if not src_path.exists():
            continue
        dst_path = temp_dir / root_name
        if src_path.is_dir():
            _copy_filtered_tree(src_path, dst_path)
        elif src_path.is_file():
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_path)

    _stage_referenced_openapi_schemas(app_dir, temp_dir)

    if env_file is not None:
        shutil.copy2(env_file, temp_dir / "environment.json")


def _is_same_path(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _iter_archived_input_paths(
    resolved_app_dir: Path,
) -> tuple[list[Path], list[Path]]:
    files: list[Path] = []
    dirs: list[Path] = []
    for root_name in sorted(VALID_ARCHIVE_ROOTS):
        src = resolved_app_dir / root_name
        if src.is_symlink() or not src.exists():
            continue
        if src.is_file():
            files.append(src)
            continue
        if not src.is_dir():
            continue
        dirs.append(src)
        for cur, subdirs, fnames in os.walk(src, followlinks=False):
            cur_path = Path(cur)
            subdirs[:] = [d for d in subdirs if not (cur_path / d).is_symlink()]
            dirs.extend(cur_path / d for d in subdirs)
            files.extend(
                fpath
                for fname in fnames
                if not (fpath := cur_path / fname).is_symlink()
            )
    return files, dirs


def _extract_openapi_schema_ref(manifest_path: Path) -> str | None:
    if manifest_path.suffix.lower() not in (".json", ".yaml", ".yml"):
        return None
    try:
        raw = manifest_path.read_text(encoding="utf-8")
        data = (
            json.loads(raw)
            if manifest_path.suffix.lower() == ".json"
            else yaml.load(raw, Loader=Yaml12SafeLoader)
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    for oa_key in _OPENAPI_SECTION_KEYS:
        oa = data.get(oa_key)
        if not isinstance(oa, dict):
            continue
        for schema_key in _OPENAPI_SCHEMA_KEYS:
            val = oa.get(schema_key)
            if isinstance(val, str):
                stripped = val.strip()
                if (
                    stripped
                    and "\n" not in val
                    and not stripped.startswith(("{", "["))
                ):
                    return stripped
    return None


def _iter_referenced_openapi_schemas(
    resolved_app_dir: Path, archived_files: list[Path]
) -> list[Path]:
    schemas: list[Path] = []
    for fpath in archived_files:
        rel_parts = fpath.relative_to(resolved_app_dir).parts
        if not rel_parts or rel_parts[0] not in ("tools", "toolsets"):
            continue
        schema_ref = _extract_openapi_schema_ref(fpath)
        if schema_ref is None:
            continue
        candidate = resolved_app_dir / schema_ref
        if candidate.exists() and not candidate.is_symlink():
            schemas.append(candidate)
    return schemas


def _check_output_zip_relative_path(
    output_zip: Path,
    resolved_app_dir: Path,
    referenced_schemas: list[Path],
) -> None:
    if not output_zip.is_relative_to(resolved_app_dir):
        return
    rel = output_zip.relative_to(resolved_app_dir)
    rel_posix = rel.as_posix()
    rel_lower = rel_posix.lower()
    first_lower = rel.parts[0].lower()
    protected_lower = set(_VALID_ARCHIVE_ROOTS_LOWER)
    for schema_path in referenced_schemas:
        resolved_schema = schema_path.resolve()
        if resolved_schema.is_relative_to(resolved_app_dir):
            protected_lower.add(
                resolved_schema.relative_to(resolved_app_dir).as_posix().lower()
            )
    if (
        first_lower in _VALID_ARCHIVE_ROOTS_LOWER
        or rel_lower in protected_lower
        or any(
            rel_lower.startswith(f"{root_lower}/")
            or root_lower.startswith(f"{rel_lower}/")
            for root_lower in protected_lower
        )
    ):
        raise ValueError(
            f"output_zip '{output_zip}' cannot be placed inside an archived "
            f"input path ('{rel_posix}')."
        )


def _check_output_zip_samefile(
    output_zip: Path,
    resolved_app_dir: Path,
    resolved_env_file: Path | None,
    archived_files: list[Path],
    archived_dirs: list[Path],
    referenced_schemas: list[Path],
) -> None:
    if output_zip.parent.exists():
        for archived_dir in archived_dirs:
            if _is_same_path(output_zip.parent, archived_dir):
                raise ValueError(
                    f"output_zip '{output_zip}' cannot be placed inside an "
                    f"archived directory ('{archived_dir}')."
                )
    if not output_zip.exists():
        return
    protected: list[Path] = [resolved_app_dir]
    if resolved_env_file is not None:
        protected.append(resolved_env_file)
    protected.extend(archived_files)
    protected.extend(archived_dirs)
    protected.extend(referenced_schemas)
    for src_path in protected:
        if _is_same_path(output_zip, src_path):
            raise ValueError(
                f"output_zip '{output_zip}' aliases input path '{src_path}'."
            )


def _validate_output_zip_target(
    output_zip: Path,
    resolved_app_dir: Path,
    resolved_env_file: Path | None,
) -> None:
    if output_zip == resolved_app_dir or (
        resolved_env_file is not None and output_zip == resolved_env_file
    ):
        raise ValueError(
            f"output_zip '{output_zip}' cannot alias app_dir or env_file."
        )
    archived_files, archived_dirs = _iter_archived_input_paths(resolved_app_dir)
    referenced_schemas = _iter_referenced_openapi_schemas(
        resolved_app_dir, archived_files
    )
    _check_output_zip_relative_path(
        output_zip, resolved_app_dir, referenced_schemas
    )
    _check_output_zip_samefile(
        output_zip,
        resolved_app_dir,
        resolved_env_file,
        archived_files,
        archived_dirs,
        referenced_schemas,
    )


def _resolve_staged_env(
    temp_dir: Path,
    resolved_env_vars: list[str] | None,
    resolved_tool_env_vars: list[str] | None = None,
    *,
    source_app_dir: Path | None = None,
) -> None:
    """Resolve ``$env_var`` defaults, booleans, and tool/toolset configs."""
    # Local import: cxas_scrapi.utils imports core.apps, avoiding
    # circular import chains during package initialization.
    from cxas_scrapi.utils.env_vars import (  # noqa: PLC0415
        resolve_app_env_variables_in_dir,
        resolve_tool_and_toolset_env_vars_in_dir,
    )
    from cxas_scrapi.utils.tracing.app_config import (  # noqa: PLC0415
        has_bool_env_var_placeholders,
        resolve_env_booleans_in_dir,
    )

    resolved = resolve_app_env_variables_in_dir(temp_dir, yaml12=True)
    if resolved_env_vars is not None:
        resolved_env_vars.extend(resolved)
    resolve_env_booleans_in_dir(str(temp_dir), yaml12=True)
    if has_bool_env_var_placeholders(str(temp_dir), yaml12=True):
        raise ValueError(
            "Unresolved boolean '$env_var' placeholder(s) remain in app "
            "config after applying environment.json."
        )
    resolved_tools = resolve_tool_and_toolset_env_vars_in_dir(
        temp_dir, source_app_dir=source_app_dir, yaml12=True
    )
    if resolved_tool_env_vars is not None:
        resolved_tool_env_vars.extend(resolved_tools)


def _collect_archive_entries(
    temp_dir: Path, wrapper_prefix: PurePosixPath | None
) -> list[tuple[str, Path]]:
    """Collect sorted ``(arcname, file_path)`` pairs from ``temp_dir``."""
    entries: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(temp_dir):
        dirs.sort()
        for fname in sorted(files):
            fpath = Path(root) / fname
            rel_posix = PurePosixPath(fpath.relative_to(temp_dir).as_posix())
            if wrapper_prefix is not None:
                rel_posix = wrapper_prefix / rel_posix
            entries.append((rel_posix.as_posix(), fpath))
    entries.sort(key=lambda item: item[0])
    return entries


def _write_deterministic_zip(
    output_zip: Path, entries: list[tuple[str, Path]]
) -> None:
    """Write normalized ZIP entries with fixed epoch and permissions."""
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(
        output_zip, "w", compression=zipfile.ZIP_DEFLATED
    ) as zf:
        for arcname, fpath in entries:
            info = zipfile.ZipInfo(filename=arcname, date_time=_ZIP_EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, fpath.read_bytes())


def package_app_archive(
    app_dir: Path,
    output_zip: Path,
    env_file: Path | None = None,
    *,
    wrapper_dir: str | None = None,
    resolve_env: bool = True,
    resolved_env_vars: list[str] | None = None,
    resolved_tool_env_vars: list[str] | None = None,
    source_app_dir: Path | None = None,
) -> Path:
    """Creates a deterministic ZIP archive from ``app_dir``.

    Includes only directories and files matching ``VALID_ARCHIVE_ROOTS`` at the
    top level of ``app_dir``. Sorts entries and normalizes ZIP metadata so
    identical inputs produce byte-identical archives.

    When ``resolve_env`` is True (or ``resolved_env_vars`` /
    ``resolved_tool_env_vars`` is provided), ``"$env_var"`` variable defaults,
    boolean environment overrides, and tool/toolset ``"$env_var"`` placeholders
    in the staged app are resolved from the staged ``environment.json`` (after
    ``env_file`` is applied). If ``resolved_env_vars`` or
    ``resolved_tool_env_vars`` is a list, resolved app variable names and
    tool/toolset placeholders are appended to them respectively. Raises
    ``ValueError`` if a placeholder cannot be resolved, a symlink is
    encountered, or ``wrapper_dir`` is unsafe.
    """
    raw_app_dir = Path(app_dir)
    _reject_symlink(raw_app_dir, "app_dir")
    resolved_app_dir = raw_app_dir.resolve()
    raw_output_zip = Path(output_zip)
    _reject_symlink(raw_output_zip, "output_zip")
    output_zip = raw_output_zip.resolve()

    if not resolved_app_dir.is_dir():
        raise FileNotFoundError(f"App directory not found: {resolved_app_dir}")

    resolved_env_file: Path | None = None
    if env_file is not None:
        raw_env_file = Path(env_file)
        _reject_symlink(raw_env_file, "env_file")
        resolved_env_file = raw_env_file.resolve()
        if not resolved_env_file.is_file():
            raise FileNotFoundError(
                f"Environment file not found: {resolved_env_file}"
            )

    _validate_output_zip_target(output_zip, resolved_app_dir, resolved_env_file)

    wrapper_prefix = (
        _validate_wrapper_dir(wrapper_dir) if wrapper_dir is not None else None
    )

    with tempfile.TemporaryDirectory() as temp_dir_str:
        temp_dir = Path(temp_dir_str)
        _stage_archive_dir(resolved_app_dir, temp_dir, resolved_env_file)
        if (
            resolve_env
            or resolved_env_vars is not None
            or resolved_tool_env_vars is not None
        ):
            _resolve_staged_env(
                temp_dir,
                resolved_env_vars,
                resolved_tool_env_vars,
                source_app_dir=(
                    Path(source_app_dir).resolve()
                    if source_app_dir is not None
                    else resolved_app_dir
                ),
            )
        entries = _collect_archive_entries(temp_dir, wrapper_prefix)
        _write_deterministic_zip(output_zip, entries)

    return output_zip
