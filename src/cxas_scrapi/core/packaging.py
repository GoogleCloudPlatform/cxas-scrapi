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
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import yaml

from cxas_scrapi.utils.env_vars import (
    extract_openapi_schema_file_ref,
    has_bool_env_var_placeholders,
    iter_category_manifests,
    resolve_app_env_variables_in_dir,
    resolve_env_booleans_in_dir,
    resolve_tool_and_toolset_env_vars_in_dir,
)
from cxas_scrapi.utils.yaml_utils import (
    CONFIG_EXTENSIONS,
    load_config_text,
    resolve_confined_path,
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
_ROOTS_LOWER = frozenset(r.lower() for r in VALID_ARCHIVE_ROOTS)
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)


@dataclass
class _StagedInputs:
    files: list[Path] = field(default_factory=list)
    dirs: list[Path] = field(default_factory=list)
    schemas: list[Path] = field(default_factory=list)


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Symlinks are not permitted in {label}: {path}")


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


def _copy_filtered_tree(src: Path, dst: Path, staged: _StagedInputs) -> None:
    staged.dirs.append(src)
    for root, dirs, files in os.walk(src, followlinks=False):
        rpath, rel_root = Path(root), Path(root).relative_to(src)
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".") and d != "__pycache__"
        )
        for d in dirs:
            _reject_symlink(rpath / d, "archive source")
            staged.dirs.append(rpath / d)
        for fname in sorted(files):
            if fname.startswith(".") or fname.endswith((".pyc", ".pyo")):
                continue
            src_f, dst_f = rpath / fname, dst / rel_root / fname
            _reject_symlink(src_f, "archive source")
            staged.files.append(src_f)
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_f, dst_f)


def _extract_openapi_schema_ref(path: Path, *, yaml12: bool) -> str | None:
    if path.suffix.lower() not in CONFIG_EXTENSIONS:
        return None
    try:
        data = load_config_text(
            path, path.read_text(encoding="utf-8"), yaml12=yaml12
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError):
        return None
    return (
        extract_openapi_schema_file_ref(data)
        if isinstance(data, dict)
        else None
    )


def _is_outside_app_ref(ref: str) -> bool:
    norm = ref.replace("\\", "/")
    return (
        Path(ref).is_absolute()
        or norm.startswith("/")
        or ".." in PurePosixPath(norm).parts
    )


def _stage_manifest_openapi_schema(
    app_dir: Path,
    temp_dir: Path,
    fpath: Path,
    staged: _StagedInputs,
    *,
    yaml12: bool,
) -> None:
    ref = _extract_openapi_schema_ref(fpath, yaml12=yaml12)
    if ref is None:
        return
    if _is_outside_app_ref(ref):
        cand = app_dir / ref
        try:
            if cand.exists():
                staged.schemas.append(cand.resolve())
        except OSError:
            pass
        return
    resolved = resolve_confined_path(app_dir, ref, label="archive source")
    if not resolved.is_file():
        if (fpath.parent / ref).is_file():
            return
        rel_manifest = fpath.relative_to(temp_dir).as_posix()
        raise ValueError(
            f"Referenced OpenAPI schema '{ref}' in '{rel_manifest}' "
            "was not found."
        )
    staged.schemas.append(resolved)
    dst = temp_dir / resolved.relative_to(app_dir)
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(resolved, dst)
        staged.files.append(resolved)


def _stage_openapi_schemas(
    app_dir: Path, temp_dir: Path, staged: _StagedInputs, *, yaml12: bool
) -> None:
    for cat in ("tools", "toolsets"):
        for _, fpath in iter_category_manifests(temp_dir, cat):
            _stage_manifest_openapi_schema(
                app_dir, temp_dir, fpath, staged, yaml12=yaml12
            )


def _stage_archive_dir(
    app_dir: Path, temp_dir: Path, env_file: Path | None, *, yaml12: bool
) -> _StagedInputs:
    staged = _StagedInputs()
    for root_name in sorted(VALID_ARCHIVE_ROOTS):
        cur = app_dir
        for part in PurePosixPath(root_name).parts:
            cur = cur / part
            _reject_symlink(cur, "archive source")
        if not cur.exists():
            continue
        dst = temp_dir / root_name
        if cur.is_dir():
            _copy_filtered_tree(cur, dst, staged)
        elif cur.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cur, dst)
            staged.files.append(cur)

    _stage_openapi_schemas(app_dir, temp_dir, staged, yaml12=yaml12)
    if env_file is not None:
        shutil.copy2(env_file, temp_dir / "environment.json")
        staged.files.append(env_file)
    return staged


def _validate_output_zip_within_app_dir(
    output_zip: Path, app_dir: Path, schemas: list[Path]
) -> None:
    if not output_zip.is_relative_to(app_dir):
        return
    rel = output_zip.relative_to(app_dir)
    if not rel.parts:
        raise ValueError(f"output_zip '{output_zip}' aliases app_dir.")
    rel_l = rel.as_posix().lower()
    protected = set(_ROOTS_LOWER) | {
        s.resolve().relative_to(app_dir).as_posix().lower()
        for s in schemas
        if s.resolve().is_relative_to(app_dir)
    }
    if rel.parts[0].lower() in _ROOTS_LOWER or any(
        rel_l == r or rel_l.startswith(f"{r}/") or r.startswith(f"{rel_l}/")
        for r in protected
    ):
        raise ValueError(
            f"output_zip '{output_zip}' cannot be placed inside an "
            f"archived input path ('{rel.as_posix()}')."
        )


def _validate_output_zip_target(
    output_zip: Path, app_dir: Path, staged: _StagedInputs
) -> None:
    _validate_output_zip_within_app_dir(output_zip, app_dir, staged.schemas)
    if output_zip.parent.exists() and any(
        _is_same_path(output_zip.parent, d) for d in staged.dirs
    ):
        raise ValueError(
            f"output_zip '{output_zip}' cannot be placed inside an archived "
            "directory."
        )
    if output_zip.exists():
        for src in (app_dir, *staged.files, *staged.dirs, *staged.schemas):
            if _is_same_path(output_zip, src):
                raise ValueError(
                    f"output_zip '{output_zip}' aliases input path '{src}'."
                )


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
    *,
    yaml12: bool = True,
) -> None:
    resolved = resolve_app_env_variables_in_dir(temp_dir, yaml12=yaml12)
    if resolved_env_vars is not None:
        resolved_env_vars.extend(resolved)
    resolve_env_booleans_in_dir(temp_dir, yaml12=yaml12)
    if has_bool_env_var_placeholders(temp_dir, yaml12=yaml12):
        raise ValueError(
            "Unresolved boolean '$env_var' placeholder(s) remain in app "
            "config after applying environment.json."
        )
    resolved_tools = resolve_tool_and_toolset_env_vars_in_dir(
        temp_dir, yaml12=yaml12
    )
    if resolved_tool_env_vars is not None:
        resolved_tool_env_vars.extend(resolved_tools)


def _write_deterministic_zip(
    output_zip: Path, temp_dir: Path, prefix: PurePosixPath | None
) -> None:
    entries = sorted(
        (
            (prefix / rel if prefix else rel).as_posix(),
            p,
        )
        for p in temp_dir.rglob("*")
        if p.is_file()
        for rel in (PurePosixPath(p.relative_to(temp_dir).as_posix()),)
    )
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
    yaml12: bool = True,
    resolved_env_vars: list[str] | None = None,
    resolved_tool_env_vars: list[str] | None = None,
) -> Path:
    """Create a deterministic ZIP archive from ``app_dir``."""
    _reject_symlink(Path(app_dir), "app_dir")
    _reject_symlink(Path(output_zip), "output_zip")
    resolved_app_dir = Path(app_dir).resolve()
    output_zip = Path(output_zip).resolve()
    if not resolved_app_dir.is_dir():
        raise FileNotFoundError(f"App directory not found: {resolved_app_dir}")

    resolved_env_file: Path | None = None
    if env_file is not None:
        _reject_symlink(Path(env_file), "env_file")
        resolved_env_file = Path(env_file).resolve()
        if not resolved_env_file.is_file():
            raise FileNotFoundError(
                f"Environment file not found: {resolved_env_file}"
            )

    prefix = (
        _validate_wrapper_dir(wrapper_dir) if wrapper_dir is not None else None
    )

    with tempfile.TemporaryDirectory() as tmp:
        temp_dir = Path(tmp)
        staged = _stage_archive_dir(
            resolved_app_dir, temp_dir, resolved_env_file, yaml12=yaml12
        )
        _validate_output_zip_target(output_zip, resolved_app_dir, staged)
        _validate_staged_env_file(temp_dir)
        if resolve_env:
            _resolve_staged_env(
                temp_dir,
                resolved_env_vars,
                resolved_tool_env_vars,
                yaml12=yaml12,
            )
        _write_deterministic_zip(output_zip, temp_dir, prefix)
    return output_zip
