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
    extract_openapi_schema_file_ref,
    iter_category_manifests,
    resolve_confined_manifest_ref,
)
from cxas_scrapi.core.contracts import (
    ARTIFACT_DESCRIPTOR_SUFFIX,
    BUILD_MANIFEST_FILENAME,
    ArtifactDescriptor,
    MemberSpec,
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


_CALLBACK_LIST_KEYS: tuple[str, ...] = (
    "beforeAgentCallbacks",
    "before_agent_callbacks",
    "afterAgentCallbacks",
    "after_agent_callbacks",
    "beforeModelCallbacks",
    "before_model_callbacks",
    "afterModelCallbacks",
    "after_model_callbacks",
    "beforeToolCallbacks",
    "before_tool_callbacks",
    "afterToolCallbacks",
    "after_tool_callbacks",
)
_FILE_REF_EXTENSIONS: tuple[str, ...] = (
    ".py",
    ".txt",
    ".md",
    ".yaml",
    ".yml",
    ".json",
)


def _load_manifest_dict(path: Path, *, yaml12: bool) -> dict[str, Any] | None:
    if path.suffix.lower() not in CONFIG_EXTENSIONS:
        return None
    try:
        data = load_config_text(
            path, path.read_text(encoding="utf-8"), yaml12=yaml12
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _is_file_path_ref(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and "://" not in value
        and "\n" not in value
        and not any(ch.isspace() for ch in value)
        and value.lower().endswith(_FILE_REF_EXTENSIONS)
    )


def _has_dot_segment(ref: str) -> bool:
    parts = PurePosixPath(ref.replace("\\", "/")).parts
    return any(p.startswith(".") and p not in (".", "..") for p in parts)


def _copy_staged_ref(
    app_dir: Path, temp_dir: Path, resolved: Path, staged: _StagedInputs
) -> bool:
    if resolved not in staged.schemas:
        staged.schemas.append(resolved)
    dst = temp_dir / resolved.relative_to(app_dir)
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(resolved, dst)
        staged.files.append(resolved)
        return True
    return False


def _extract_agent_file_refs(
    data: dict[str, Any],
) -> list[tuple[str, str, bool]]:
    refs: list[tuple[str, str, bool]] = []
    inst = data.get("instruction")
    if _is_file_path_ref(inst):
        refs.append((inst, "file", _has_dot_segment(inst)))
    for cb_key in _CALLBACK_LIST_KEYS:
        cb_list = data.get(cb_key)
        if not isinstance(cb_list, list):
            continue
        for cb in cb_list:
            code = (
                (cb.get("pythonCode") or cb.get("python_code"))
                if isinstance(cb, dict)
                else None
            )
            if _is_file_path_ref(code):
                refs.append((code, "pythonCode file", True))
    return refs


_GUARDRAIL_CALLBACK_KEYS: tuple[str, ...] = (
    "beforeAgentCallback",
    "before_agent_callback",
    "afterAgentCallback",
    "after_agent_callback",
    "beforeModelCallback",
    "before_model_callback",
    "afterModelCallback",
    "after_model_callback",
    "beforeToolCallback",
    "before_tool_callback",
    "afterToolCallback",
    "after_tool_callback",
)


def _extract_guardrail_file_refs(
    data: dict[str, Any],
) -> list[tuple[str, str, bool]]:
    cb_container = data.get("codeCallback") or data.get("code_callback")
    if not isinstance(cb_container, dict):
        return []
    refs: list[tuple[str, str, bool]] = []
    for cb_key in _GUARDRAIL_CALLBACK_KEYS:
        cb = cb_container.get(cb_key)
        code = (
            (cb.get("pythonCode") or cb.get("python_code"))
            if isinstance(cb, dict)
            else None
        )
        if _is_file_path_ref(code):
            refs.append((code, "pythonCode file", True))
    return refs


def _extract_non_openapi_refs(
    category: str, data: dict[str, Any]
) -> list[tuple[str, str, bool]]:
    if category == "app":
        val = data.get("globalInstruction") or data.get("global_instruction")
        if _is_file_path_ref(val):
            return [(val, "file", _has_dot_segment(val))]
        return []
    if category == "agents":
        return _extract_agent_file_refs(data)
    if category == "guardrails":
        return _extract_guardrail_file_refs(data)
    if category == "tools":
        py_fn = data.get("pythonFunction") or data.get("python_function")
        if isinstance(py_fn, dict):
            code = py_fn.get("pythonCode") or py_fn.get("python_code")
            if _is_file_path_ref(code):
                return [(code, "pythonCode file", True)]
    return []


def _stage_single_manifest_refs(
    app_dir: Path,
    temp_dir: Path,
    category: str,
    fpath: Path,
    staged: _StagedInputs,
    *,
    yaml12: bool,
) -> bool:
    data = _load_manifest_dict(fpath, yaml12=yaml12)
    if data is None:
        return False
    manifest_rel = fpath.relative_to(temp_dir)
    src_manifest_dir = app_dir / manifest_rel.parent
    rel_label = manifest_rel.as_posix()
    added = False
    if category in ("tools", "toolsets"):
        openapi_ref = extract_openapi_schema_file_ref(data)
        if openapi_ref is not None:
            resolved = resolve_confined_manifest_ref(
                app_dir,
                openapi_ref,
                src_manifest_dir,
                label=rel_label,
                kind="OpenAPI schema",
                required=True,
                reject_escape=True,
            )
            if resolved is not None and _copy_staged_ref(
                app_dir, temp_dir, resolved, staged
            ):
                added = True
    for ref, kind, required in _extract_non_openapi_refs(category, data):
        resolved = resolve_confined_manifest_ref(
            app_dir,
            ref,
            src_manifest_dir,
            label=rel_label,
            kind=kind,
            required=required,
            reject_escape=True,
        )
        if resolved is not None and _copy_staged_ref(
            app_dir, temp_dir, resolved, staged
        ):
            added = True
    return added


def _stage_manifest_references(
    app_dir: Path, temp_dir: Path, staged: _StagedInputs, *, yaml12: bool
) -> bool:
    added = False
    for app_name in APP_CONFIG_FILENAMES:
        app_cfg = temp_dir / app_name
        if app_cfg.is_file() and _stage_single_manifest_refs(
            app_dir, temp_dir, "app", app_cfg, staged, yaml12=yaml12
        ):
            added = True
    for cat in ("agents", "tools", "toolsets", "guardrails"):
        for _, fpath in iter_category_manifests(temp_dir, cat):
            if _stage_single_manifest_refs(
                app_dir, temp_dir, cat, fpath, staged, yaml12=yaml12
            ):
                added = True
    return added


def _stage_archive_dir(
    app_dir: Path, temp_dir: Path, env_file: Path | None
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

    manifest_src = app_dir / BUILD_MANIFEST_FILENAME
    _reject_symlink(manifest_src, "archive source")
    if manifest_src.is_file():
        shutil.copy2(manifest_src, temp_dir / BUILD_MANIFEST_FILENAME)
        staged.files.append(manifest_src)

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


def _extract_build_manifest_metadata(app_dir: Path) -> tuple[MemberSpec, str]:
    default_member = MemberSpec(
        profile_id=app_dir.name or "default",
        channel="default",
        environment="default",
    )
    manifest_path = app_dir / BUILD_MANIFEST_FILENAME
    if not manifest_path.is_file():
        return default_member, ""
    raw_bytes = manifest_path.read_bytes()
    manifest_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return default_member, manifest_sha256
    if not isinstance(payload, dict) or not isinstance(
        payload.get("member"), dict
    ):
        return default_member, manifest_sha256
    try:
        member = MemberSpec.from_dict(payload["member"])
    except ValueError:
        return default_member, manifest_sha256
    return member, manifest_sha256


def _write_artifact_descriptor(output_zip: Path, app_dir: Path) -> Path:
    zip_sha256 = hashlib.sha256(output_zip.read_bytes()).hexdigest()
    member, build_manifest_sha256 = _extract_build_manifest_metadata(app_dir)
    descriptor = ArtifactDescriptor(
        member=member,
        zip_sha256=zip_sha256,
        build_manifest_sha256=build_manifest_sha256,
    )
    desc_path = output_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX)
    desc_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{desc_path.name}.",
        suffix=".tmp",
        dir=desc_path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(descriptor.to_json())
        os.replace(tmp_path, desc_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return desc_path


def _stage_and_resolve(
    resolved_app_dir: Path,
    output_zip: Path,
    temp_dir: Path,
    resolved_env_file: Path | None,
    *,
    resolve_env: bool,
    yaml12: bool,
    resolved_env_vars: list[str] | None,
    resolved_tool_env_vars: list[str] | None,
) -> _StagedInputs:
    staged = _stage_archive_dir(resolved_app_dir, temp_dir, resolved_env_file)
    _stage_manifest_references(
        resolved_app_dir, temp_dir, staged, yaml12=yaml12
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
        if _stage_manifest_references(
            resolved_app_dir, temp_dir, staged, yaml12=yaml12
        ):
            _validate_output_zip_target(output_zip, resolved_app_dir, staged)
            extra = resolve_tool_and_toolset_env_vars_in_dir(temp_dir)
            if resolved_tool_env_vars is not None:
                seen = set(resolved_tool_env_vars)
                resolved_tool_env_vars.extend(
                    label for label in extra if label not in seen
                )
    return staged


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
    """Create a deterministic ZIP archive and sibling ``.artifact.json``."""
    _reject_symlink(Path(app_dir), "app_dir")
    _reject_symlink(Path(output_zip), "output_zip")
    resolved_app_dir = Path(app_dir).resolve()
    output_zip = Path(output_zip).resolve()
    _reject_symlink(
        output_zip.with_suffix(ARTIFACT_DESCRIPTOR_SUFFIX),
        "artifact descriptor",
    )
    if not resolved_app_dir.is_dir():
        raise FileNotFoundError(f"App directory not found: {resolved_app_dir}")
    for name in APP_CONFIG_FILENAMES:
        _reject_symlink(resolved_app_dir / name, "archive source")
    if not any(
        (resolved_app_dir / name).is_file() for name in APP_CONFIG_FILENAMES
    ):
        names = ", ".join(APP_CONFIG_FILENAMES)
        raise ValueError(
            f"No recognized app manifest ({names}) found in {resolved_app_dir}."
        )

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
        _stage_and_resolve(
            resolved_app_dir,
            output_zip,
            temp_dir,
            resolved_env_file,
            resolve_env=resolve_env,
            yaml12=yaml12,
            resolved_env_vars=resolved_env_vars,
            resolved_tool_env_vars=resolved_tool_env_vars,
        )
        _write_deterministic_zip(output_zip, temp_dir, prefix)
    _write_artifact_descriptor(output_zip, resolved_app_dir)
    return output_zip
