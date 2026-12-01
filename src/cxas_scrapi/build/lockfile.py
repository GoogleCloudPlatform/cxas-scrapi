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


"""``cxas lock`` lockfiles: canonical per-resource SHA-256 of a built app.

A lockfile (``<app>.lock.json``) records, for every logical CES resource in
an app directory, its volatile-stripped canonical JSON and SHA-256, plus a
``bundle_sha256`` over all resource hashes. Shared ``python_lib`` bundles in
callback/tool entrypoints are stripped and recorded by digest so bundled and
``--native-python-env`` builds lock identically.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.bundle_io import (
    BuildGateError,
    Lockfile,
    NormalizedResource,
    assert_safe_subpath,
    load_json_dict_strict,
    load_mapping_strict,
    read_utf8_strict,
    write_canonical_json,
)
from cxas_scrapi.build.resource_normalize import (
    CATEGORY_OPENAPI_SPEC,
    RESOURCE_DESCRIPTORS,
    canonical_openapi_schema_lines,
    extract_env_category_urls,
    inject_openapi_env_url,
    normalize_app_obj,
    normalize_json_obj,
    normalize_python_tool_description,
)
from cxas_scrapi.core.python_bundler import (
    PythonBundlerError,
    inspect_entrypoint_bundle,
)
from cxas_scrapi.utils.yaml_utils import CONFIG_EXTENSIONS

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    "LOCKFILE_SCHEMA_VERSION",
    "compute_bundle_sha256",
    "extract_normalized_resources",
    "read_lockfile",
    "write_lockfile",
]

LOCKFILE_SCHEMA_VERSION = "1.0"
_KEY_APP_ID = "app_id"
_KEY_BUNDLE_SHA256 = "bundle_sha256"
_KEY_RESOURCES = "resources"
_KEY_SCHEMA_VERSION = "schema_version"
_KEY_SHA256 = "sha256"
_KEY_NORMALIZED = "normalized"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_OPENAPI_SCHEMA_FILENAMES_ORDERED = (
    "open_api_schema.yaml",
    "open_api_schema.yml",
)
_OPENAPI_SCHEMA_FILENAMES = frozenset(_OPENAPI_SCHEMA_FILENAMES_ORDERED)
_RESOURCE_CATEGORIES = ("agents", "tools", "guardrails", "toolsets")
_ENVIRONMENT_FILENAME = "environment.json"
_GLOBAL_INSTRUCTION_FILENAME = "global_instruction.txt"
_INSTRUCTION_FILENAME = "instruction.txt"


def _reject_symlink(path: Path, *, label: str) -> None:
    if path.is_symlink():
        raise BuildGateError(f"Symlinks are not permitted in {label}: {path}")


def _find_config_file(
    directory: Path,
    stem: str,
    root: Path,
    *,
    fallback_any: bool = False,
    exclude_names: frozenset[str] = frozenset(),
    label: str = "app bundle",
) -> Path | None:
    """Locate ``<stem>.{json,yaml,yml}`` (or fallback config) safely."""
    for ext in CONFIG_EXTENSIONS:
        cand = directory / f"{stem}{ext}"
        _reject_symlink(cand, label=label)
        if cand.is_file():
            assert_safe_subpath(cand, root, label=label)
            return cand
    if not fallback_any:
        return None
    return _find_fallback_config_file(
        directory, root, exclude_names=exclude_names, label=label
    )


def _find_fallback_config_file(
    directory: Path,
    root: Path,
    *,
    exclude_names: frozenset[str],
    label: str,
) -> Path | None:
    for ext in CONFIG_EXTENSIONS:
        for cand in sorted(directory.glob(f"*{ext}")):
            if cand.name in exclude_names:
                continue
            _reject_symlink(cand, label=label)
            if cand.is_file():
                assert_safe_subpath(cand, root, label=label)
                return cand
    return None


def _validate_safe_identifier(value: str, *, label: str) -> str:
    """Validate an app_id or resource_id against traversal/flag injection."""
    if not isinstance(value, str) or not value.strip():
        raise BuildGateError(f"Invalid empty {label}.")
    posix = PurePosixPath(value)
    if (
        "\\" in value
        or value.startswith(("/", "-"))
        or "\x00" in value
        or posix.is_absolute()
        or ".." in posix.parts
    ):
        raise BuildGateError(
            f"Unsafe {label} {value!r}: path traversal or leading '-' is "
            "not permitted."
        )
    if any(
        part in {"", ".", ".."} or (len(part) >= 2 and part[1] == ":")
        for part in posix.parts
    ):
        raise BuildGateError(
            f"Unsafe {label} {value!r}: must be a clean relative identifier."
        )
    return value


def _walk_safe_py_files(entry: Path, root: Path) -> list[Path]:
    """Return sorted `.py` files under ``entry``, rejecting any symlinks."""
    py_files: list[Path] = []
    for cur_root, dirs, files in os.walk(entry, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs if d != "__pycache__" and not d.startswith(".")
        )
        for d in dirs:
            assert_safe_subpath(Path(cur_root) / d, root, label="app bundle")
        for fname in sorted(files):
            if fname.startswith("."):
                continue
            fpath = Path(cur_root) / fname
            assert_safe_subpath(fpath, root, label="app bundle")
            if fname.endswith(".py"):
                py_files.append(fpath)
    return sorted(py_files)


def _load_environment_openapi_urls(root: Path) -> dict[str, dict[str, str]]:
    """Reads OpenAPI tool & toolset URLs from environment.json."""
    env_path = root / _ENVIRONMENT_FILENAME
    _reject_symlink(env_path, label=_ENVIRONMENT_FILENAME)
    if not env_path.is_file():
        return {"tools": {}, "toolsets": {}}
    assert_safe_subpath(env_path, root, label="app bundle")
    env = load_json_dict_strict(env_path, context=_ENVIRONMENT_FILENAME)
    return {
        cat: extract_env_category_urls(env.get(cat), oa_keys)
        for cat, (oa_keys, _) in CATEGORY_OPENAPI_SPEC.items()
    }


def _make_normalized_resource(
    resource_id: str, canonical_obj: dict[str, Any]
) -> NormalizedResource:
    try:
        normalized = (
            json.dumps(
                canonical_obj, indent=2, sort_keys=True, ensure_ascii=False
            )
            + "\n"
        )
    except TypeError as exc:
        raise BuildGateError(
            f"Failed to serialize normalized resource {resource_id!r}: {exc}"
        ) from exc
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return NormalizedResource(
        resource_id=resource_id,
        sha256=digest,
        normalized=normalized,
    )


def _extract_app_resource(root: Path) -> NormalizedResource | None:
    app_cfg_path = _find_config_file(root, "app", root, label="app bundle")
    global_instr_path = root / _GLOBAL_INSTRUCTION_FILENAME
    _reject_symlink(global_instr_path, label="app bundle")
    if app_cfg_path is None and not global_instr_path.is_file():
        return None
    raw_app = (
        load_mapping_strict(app_cfg_path, context=app_cfg_path.name)
        if app_cfg_path is not None
        else {}
    )
    norm_app = normalize_app_obj(raw_app)
    if global_instr_path.is_file():
        assert_safe_subpath(global_instr_path, root, label="app bundle")
        norm_app["_globalInstructionLines"] = (
            read_utf8_strict(
                global_instr_path, context=_GLOBAL_INSTRUCTION_FILENAME
            )
            .replace("\r\n", "\n")
            .splitlines()
        )
    return _make_normalized_resource("app", norm_app)


def _extract_agent_instruction(
    entry: Path, root: Path, res_id: str, norm_obj: dict[str, Any]
) -> None:
    instr_file = entry / _INSTRUCTION_FILENAME
    if instr_file.is_symlink() or instr_file.is_file():
        assert_safe_subpath(instr_file, root, label=res_id)
    if instr_file.is_file():
        norm_obj["_instructionLines"] = (
            read_utf8_strict(
                instr_file, context=f"{res_id} {_INSTRUCTION_FILENAME}"
            )
            .replace("\r\n", "\n")
            .splitlines()
        )


def _find_openapi_schema_file(
    oa_dir: Path, root: Path, res_id: str
) -> Path | None:
    _reject_symlink(oa_dir, label=res_id)
    if not oa_dir.is_dir():
        return None
    assert_safe_subpath(oa_dir, root, label=res_id)
    for fname in _OPENAPI_SCHEMA_FILENAMES_ORDERED:
        cand = oa_dir / fname
        _reject_symlink(cand, label=res_id)
        if cand.is_file():
            assert_safe_subpath(cand, root, label=res_id)
            return cand
    return None


def _extract_tool_openapi_extras(
    category: str,
    entry: Path,
    root: Path,
    res_id: str,
    norm_obj: dict[str, Any],
    env_urls: Mapping[str, Mapping[str, str]],
) -> None:
    oa_cfg = inject_openapi_env_url(norm_obj, category, entry.name, env_urls)
    _, subdir_name = CATEGORY_OPENAPI_SPEC[category]
    oa_file = _find_openapi_schema_file(entry / subdir_name, root, res_id)
    if oa_file is None:
        return
    oa_raw = read_utf8_strict(oa_file, context=f"{res_id} OpenAPI schema")
    if isinstance(oa_cfg, dict) and "url" in oa_cfg:
        norm_obj["_openApiSchemaLines"] = canonical_openapi_schema_lines(oa_raw)
    else:
        norm_obj["_openApiSchemaLines"] = oa_raw.replace(
            "\r\n", "\n"
        ).splitlines()


def _extract_python_extras(
    entry: Path, root: Path, res_id: str, norm_obj: dict[str, Any]
) -> dict[str, str]:
    py_files = _walk_safe_py_files(entry, root)
    if not py_files:
        return {}
    extra_files: dict[str, list[str]] = {}
    bundle_digests: dict[str, str] = {}
    py_sources: dict[str, str] = {}
    for p in py_files:
        rel_posix = p.relative_to(entry).as_posix()
        raw_py = read_utf8_strict(p, context=f"{res_id} Python file")
        try:
            inspection = inspect_entrypoint_bundle(raw_py, p, app_dir=root)
        except PythonBundlerError as exc:
            raise BuildGateError(str(exc)) from exc
        clean_py = inspection.clean_source
        py_sources[rel_posix] = clean_py
        extra_files[rel_posix] = clean_py.replace("\r\n", "\n").splitlines()
        if inspection.digest is not None:
            bundle_digests[rel_posix] = inspection.digest
    norm_obj["_extraFiles"] = extra_files
    if bundle_digests:
        norm_obj["_sharedBundleDigests"] = bundle_digests
    return py_sources


def _extract_directory_resource(
    category: str,
    entry: Path,
    root: Path,
    env_urls: Mapping[str, Mapping[str, str]],
) -> tuple[str, NormalizedResource]:
    dir_name = entry.name
    res_id = f"{category}/{dir_name}"
    primary_cfg = _find_config_file(
        entry,
        dir_name,
        root,
        fallback_any=True,
        exclude_names=_OPENAPI_SCHEMA_FILENAMES,
        label=res_id,
    )
    raw_obj = (
        load_mapping_strict(primary_cfg, context=f"{res_id} config")
        if primary_cfg is not None
        else {}
    )
    norm_obj = normalize_json_obj(
        raw_obj, is_root=True, _descriptor=RESOURCE_DESCRIPTORS.get(category)
    )
    if category == "agents":
        _extract_agent_instruction(entry, root, res_id, norm_obj)
    if category in CATEGORY_OPENAPI_SPEC:
        _extract_tool_openapi_extras(
            category, entry, root, res_id, norm_obj, env_urls
        )
    py_sources = _extract_python_extras(entry, root, res_id, norm_obj)
    if category in CATEGORY_OPENAPI_SPEC:
        normalize_python_tool_description(norm_obj, py_sources)
    return res_id, _make_normalized_resource(res_id, norm_obj)


def _extract_flat_category_resources(
    category: str,
    entries: Sequence[Path],
    env_urls: Mapping[str, Mapping[str, str]],
    out: dict[str, NormalizedResource],
) -> None:
    desc = RESOURCE_DESCRIPTORS.get(category)
    for ext in CONFIG_EXTENSIONS:
        for entry in entries:
            if not entry.is_file() or entry.suffix.lower() != ext:
                continue
            res_id = f"{category}/{entry.stem}"
            if res_id in out:
                continue
            raw_obj = load_mapping_strict(entry, context=f"{res_id} config")
            norm_obj = normalize_json_obj(
                raw_obj, is_root=True, _descriptor=desc
            )
            if category in CATEGORY_OPENAPI_SPEC:
                inject_openapi_env_url(norm_obj, category, entry.stem, env_urls)
            out[res_id] = _make_normalized_resource(res_id, norm_obj)


def _extract_category_resources(
    category: str,
    root: Path,
    env_urls: Mapping[str, Mapping[str, str]],
    out: dict[str, NormalizedResource],
) -> None:
    cat_dir = root / category
    _reject_symlink(cat_dir, label="app bundle")
    if not cat_dir.is_dir():
        return
    assert_safe_subpath(cat_dir, root, label="app bundle")
    entries = sorted(cat_dir.iterdir())
    for entry in entries:
        assert_safe_subpath(entry, root, label="app bundle")
    for entry in entries:
        if entry.is_dir():
            res_id, norm_res = _extract_directory_resource(
                category, entry, root, env_urls
            )
            out[res_id] = norm_res
    _extract_flat_category_resources(category, entries, env_urls, out)


def extract_normalized_resources(
    app_dir: Path | str,
) -> dict[str, NormalizedResource]:
    """Extracts volatile-stripped canonical resources from an app export dir."""
    raw_root = Path(app_dir)
    if raw_root.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as app export directory: {raw_root}"
        )
    root = raw_root.resolve()
    if not root.is_dir():
        raise BuildGateError(f"App export directory does not exist: {root}")

    resources: dict[str, NormalizedResource] = {}
    app_res = _extract_app_resource(root)
    if app_res is not None:
        resources["app"] = app_res

    env_urls = _load_environment_openapi_urls(root)
    for category in _RESOURCE_CATEGORIES:
        _extract_category_resources(category, root, env_urls, resources)

    return dict(sorted(resources.items()))


def compute_bundle_sha256(resource_hashes: Mapping[str, str]) -> str:
    """Return SHA-256 over sorted ``<resource_id>:<sha256>\\n`` lines."""
    canonical_lines = "".join(
        f"{res_id}:{sha}\n" for res_id, sha in sorted(resource_hashes.items())
    )
    return hashlib.sha256(canonical_lines.encode("utf-8")).hexdigest()


def _build_lockfile_payload(
    app_id: str, resources: Mapping[str, NormalizedResource]
) -> dict[str, Any]:
    resource_hashes = {res_id: res.sha256 for res_id, res in resources.items()}
    serialized_resources = {
        res_id: {_KEY_NORMALIZED: res.normalized, _KEY_SHA256: res.sha256}
        for res_id, res in sorted(resources.items())
    }
    return {
        _KEY_APP_ID: app_id,
        _KEY_BUNDLE_SHA256: compute_bundle_sha256(resource_hashes),
        _KEY_RESOURCES: serialized_resources,
        _KEY_SCHEMA_VERSION: LOCKFILE_SCHEMA_VERSION,
    }


def _resolve_target_lockfile_path(
    bundle_dir: Path, lockfile_path: Path | str | None
) -> Path:
    if lockfile_path is not None:
        if isinstance(lockfile_path, str) and not lockfile_path.strip():
            raise BuildGateError("--lockfile must not be empty.")
        raw_lock = Path(lockfile_path)
        if raw_lock.is_symlink():
            raise BuildGateError(
                f"Symlinks are not permitted as lockfile path: {raw_lock}"
            )
        target_lock = raw_lock.resolve()
    else:
        target_lock = bundle_dir.parent / f"{bundle_dir.name}.lock.json"
        if target_lock.is_symlink():
            raise BuildGateError(
                f"Symlinks are not permitted as lockfile path: {target_lock}"
            )
    if target_lock.is_dir():
        raise BuildGateError(
            f"Lockfile path is a directory, expected a file path: {target_lock}"
        )
    return target_lock


def write_lockfile(
    app_dir: Path | str,
    lockfile_path: Path | str | None = None,
    *,
    app_id: str | None = None,
) -> Path:
    """Writes canonical normalized SHA-256 lockfile (`<app>.lock.json`)."""
    raw_dir = Path(app_dir)
    if raw_dir.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as bundle directory: {raw_dir}"
        )
    bundle_dir = raw_dir.resolve()
    target_lock = _resolve_target_lockfile_path(bundle_dir, lockfile_path)
    eff_app_id = app_id if app_id is not None else bundle_dir.name
    _validate_safe_identifier(eff_app_id, label="app_id")

    resources = extract_normalized_resources(bundle_dir)
    payload = _build_lockfile_payload(eff_app_id, resources)
    write_canonical_json(target_lock, payload)
    return target_lock


def _parse_lockfile_entry(
    res_id: str, entry: Any, lockfile_path: Path
) -> NormalizedResource:
    _validate_safe_identifier(str(res_id), label="lockfile resource_id")
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get(_KEY_SHA256), str)
        or not _SHA256_HEX_RE.fullmatch(entry[_KEY_SHA256])
    ):
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: resource {res_id!r} "
            "must be an object containing a 64-character lowercase hex "
            "'sha256'."
        )
    raw_norm = entry.get(_KEY_NORMALIZED, "")
    if not isinstance(raw_norm, str):
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: resource {res_id!r} "
            "'normalized' field must be a string."
        )
    return NormalizedResource(
        resource_id=res_id, sha256=entry[_KEY_SHA256], normalized=raw_norm
    )


def _validate_lockfile_bundle_sha(
    data: Mapping[str, Any],
    expected_sha: str,
    lockfile_path: Path,
) -> str:
    if _KEY_BUNDLE_SHA256 not in data:
        return expected_sha
    raw_bundle_sha = data[_KEY_BUNDLE_SHA256]
    if not isinstance(raw_bundle_sha, str) or not _SHA256_HEX_RE.fullmatch(
        raw_bundle_sha
    ):
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: '{_KEY_BUNDLE_SHA256}' must "
            "be a 64-character lowercase hex SHA-256."
        )
    if raw_bundle_sha != expected_sha:
        raise BuildGateError(
            f"Invalid lockfile {lockfile_path}: '{_KEY_BUNDLE_SHA256}' "
            f"mismatch (declared {raw_bundle_sha!r}, expected "
            f"{expected_sha!r})."
        )
    return raw_bundle_sha


def read_lockfile(lockfile_path: Path | str) -> Lockfile:
    """Reads and validates a canonical ``<app>.lock.json`` lockfile.

    Backward-compatible with lockfiles created before ``bundle_sha256`` was
    introduced: computes ``bundle_sha256`` on load when absent, and validates
    both format and consistency when present.
    """
    raw_lock = Path(lockfile_path)
    if raw_lock.is_symlink():
        raise BuildGateError(
            f"Symlinks are not permitted as lockfile: {raw_lock}"
        )
    resolved = raw_lock.resolve()
    if not resolved.is_file():
        raise BuildGateError(f"Lockfile does not exist: {resolved}")
    data = load_json_dict_strict(resolved, context="lockfile")
    if data.get(_KEY_SCHEMA_VERSION) != LOCKFILE_SCHEMA_VERSION:
        raise BuildGateError(
            f"Unsupported or missing schema_version in lockfile {resolved}: "
            f"expected '{LOCKFILE_SCHEMA_VERSION}', got "
            f"{data.get(_KEY_SCHEMA_VERSION)!r}."
        )
    raw_res = data.get(_KEY_RESOURCES)
    if not isinstance(raw_res, dict):
        raise BuildGateError(
            f"Invalid lockfile {resolved}: 'resources' must be present and "
            "be a JSON object."
        )
    raw_app_id = data.get(_KEY_APP_ID, "")
    if not isinstance(raw_app_id, str):
        raise BuildGateError(
            f"Invalid lockfile {resolved}: 'app_id' must be a string."
        )
    loaded = {
        res_id: _parse_lockfile_entry(res_id, entry, resolved)
        for res_id, entry in raw_res.items()
    }
    expected_sha = compute_bundle_sha256(
        {res_id: res.sha256 for res_id, res in loaded.items()}
    )
    bundle_sha = _validate_lockfile_bundle_sha(data, expected_sha, resolved)
    return Lockfile(
        schema_version=LOCKFILE_SCHEMA_VERSION,
        app_id=raw_app_id,
        bundle_sha256=bundle_sha,
        resources=loaded,
    )
