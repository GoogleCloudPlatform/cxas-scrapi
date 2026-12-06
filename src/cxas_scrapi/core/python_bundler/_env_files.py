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

"""``pythonEnvFiles/`` and ``pythonEnvFiles.yaml`` synthesis."""

from __future__ import annotations

import hashlib
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, TypedDict

import yaml

from cxas_scrapi.core.python_bundler._paths import (
    ENV_CONTENT_DIR,
    ENV_ENTRY_NAME_KEY,
    ENV_ENTRY_PATH_KEY,
    ENV_FILES_DIR,
    ENV_MANIFEST_FILE,
    ENV_MANIFEST_KEY,
    PYTHON_LIB_DIR,
    PythonBundlerError,
    assert_confined_path,
    scan_python_lib_tree,
    stat_mode,
    validate_python_syntax,
)
from cxas_scrapi.utils.yaml_utils import load_yaml_12

if TYPE_CHECKING:
    from pathlib import Path

_SHARED_LABEL = "Shared module"
_MANAGED_PREFIX = f"{ENV_CONTENT_DIR}/{PYTHON_LIB_DIR}/"
_MANAGED_ROOT = _MANAGED_PREFIX.rstrip("/")


class _EnvFileEntry(TypedDict, total=False):
    name: str
    filePath: str


@dataclass(frozen=True)
class _ExistingEnvManifest:
    parsed: dict[str, list[_EnvFileEntry]] | None
    preserved: list[_EnvFileEntry]
    has_file: bool


def _make_env_file_id(
    rel_content: str, rel_env: str, used_ids: set[str]
) -> str:
    raw_id = (
        rel_content.replace("/", "-")
        .replace(".py", "")
        .replace("__init__", "init")
        .replace("_", "-")
    )
    clean_id = re.sub(r"[^a-zA-Z0-9-_]", "-", raw_id).strip("-_")
    if len(clean_id) < 5:
        clean_id = f"pyenv-{clean_id}"
    clean_id = clean_id[:36].rstrip("-_")
    if clean_id in used_ids:
        base_id = clean_id[:29].rstrip("-_")
        suffix = hashlib.sha256(rel_env.encode("utf-8")).hexdigest()[:6]
        clean_id = f"{base_id}-{suffix}"
        nonce = 1
        while clean_id in used_ids:
            token = f"{rel_env}:{nonce}".encode()
            suffix = hashlib.sha256(token).hexdigest()[:6]
            clean_id = f"{base_id}-{suffix}"
            nonce += 1
    used_ids.add(clean_id)
    return clean_id


def _is_managed_env_entry(entry: _EnvFileEntry) -> bool:
    fp = entry.get(ENV_ENTRY_PATH_KEY)
    if isinstance(fp, str):
        norm_fp = PurePosixPath(fp).as_posix()
        return norm_fp.startswith(_MANAGED_PREFIX) or norm_fp == _MANAGED_ROOT
    return False


def _entry_sort_key(entry: _EnvFileEntry) -> str:
    return str(entry.get(ENV_ENTRY_PATH_KEY, ""))


def _extract_preserved_entries(
    raw_entries: Any, yaml_path: Path
) -> list[_EnvFileEntry]:
    if not isinstance(raw_entries, list):
        raise PythonBundlerError(
            f"Existing {ENV_MANIFEST_FILE} ({yaml_path}) must map "
            f"'{ENV_MANIFEST_KEY}' to a list."
        )
    preserved: list[_EnvFileEntry] = []
    for idx, entry in enumerate(raw_entries, 1):
        if not isinstance(entry, dict):
            raise PythonBundlerError(
                f"Existing {ENV_MANIFEST_FILE} ({yaml_path}) entry #{idx} "
                "must be a mapping."
            )
        if not _is_managed_env_entry(entry):
            preserved.append(dict(entry))
    return preserved


def _load_existing_env_manifest(
    python_env_dir: Path, app_dir: Path
) -> _ExistingEnvManifest:
    yaml_path = python_env_dir / ENV_MANIFEST_FILE
    assert_confined_path(yaml_path, app_dir, label=ENV_FILES_DIR)
    mode = stat_mode(yaml_path)
    if mode is None:
        return _ExistingEnvManifest(parsed=None, preserved=[], has_file=False)
    if not stat.S_ISREG(mode):
        raise PythonBundlerError(
            f"Existing {ENV_MANIFEST_FILE} ({yaml_path}) is not a file."
        )
    try:
        parsed = load_yaml_12(
            yaml_path.read_text(encoding="utf-8"), unique_keys=True
        )
    except OSError as exc:
        raise PythonBundlerError(
            f"Cannot read {ENV_MANIFEST_FILE} ({yaml_path}): {exc}"
        ) from exc
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PythonBundlerError(
            f"Existing {ENV_MANIFEST_FILE} ({yaml_path}) is not valid "
            f"UTF-8 YAML: {exc}"
        ) from exc
    if parsed is None:
        return _ExistingEnvManifest(parsed=None, preserved=[], has_file=True)
    if not isinstance(parsed, dict):
        raise PythonBundlerError(
            f"Existing {ENV_MANIFEST_FILE} ({yaml_path}) must be a YAML "
            "mapping."
        )
    extra_keys = sorted(parsed.keys() - {ENV_MANIFEST_KEY}, key=str)
    if extra_keys:
        raise PythonBundlerError(
            f"Existing {ENV_MANIFEST_FILE} ({yaml_path}) contains unexpected "
            f"top-level keys: {extra_keys}."
        )
    preserved = (
        _extract_preserved_entries(parsed[ENV_MANIFEST_KEY], yaml_path)
        if ENV_MANIFEST_KEY in parsed
        else []
    )
    return _ExistingEnvManifest(
        parsed=parsed,
        preserved=preserved,
        has_file=True,
    )


def _manifest_unchanged(
    existing: _ExistingEnvManifest, entries: list[_EnvFileEntry]
) -> bool:
    if existing.parsed is None:
        return existing.has_file and not entries
    old = existing.parsed.get(ENV_MANIFEST_KEY)
    return old is not None and sorted(old, key=_entry_sort_key) == entries


def _mirror_python_files(
    python_lib: Path, dest_lib: Path, src_files: list[Path]
) -> list[Path]:
    lmode = stat_mode(dest_lib, follow_symlinks=False)
    if lmode is not None and not stat.S_ISDIR(lmode):
        raise PythonBundlerError(
            f"{ENV_FILES_DIR} destination {dest_lib} exists and is not "
            "a directory."
        )
    copied: list[Path] = []
    try:
        if lmode is not None:
            shutil.rmtree(dest_lib)
        dest_lib.mkdir(parents=True, exist_ok=True)
        for src in src_files:
            dst = dest_lib / src.relative_to(python_lib)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied.append(dst)
    except OSError as exc:
        raise PythonBundlerError(
            f"Could not write {ENV_FILES_DIR} copy at {dest_lib}: {exc}"
        ) from exc
    return copied


def _copy_python_lib_tree(
    python_lib: Path, dest_lib: Path, app_dir: Path
) -> list[Path]:
    resolved_dest = assert_confined_path(dest_lib, app_dir, label=ENV_FILES_DIR)
    resolved_src = assert_confined_path(
        python_lib, app_dir, label=PYTHON_LIB_DIR
    )
    same_tree = resolved_dest == resolved_src
    src_files, _ = scan_python_lib_tree(dest_lib if same_tree else python_lib)
    for src in src_files:
        validate_python_syntax(src, label=_SHARED_LABEL)
    if same_tree:
        return src_files
    return _mirror_python_files(python_lib, dest_lib, src_files)


def synthesize_python_env_files(app_dir: Path, python_lib: Path) -> Path:
    """Synthesize ``pythonEnvFiles/content/`` and ``pythonEnvFiles.yaml``."""
    python_env_dir = app_dir / ENV_FILES_DIR
    content_dir = python_env_dir / ENV_CONTENT_DIR
    dest_lib = content_dir / PYTHON_LIB_DIR
    existing = _load_existing_env_manifest(python_env_dir, app_dir)
    py_files = sorted(
        _copy_python_lib_tree(python_lib, dest_lib, app_dir),
        key=lambda p: p.relative_to(python_env_dir).as_posix(),
    )

    manifest_entries: list[_EnvFileEntry] = list(existing.preserved)
    used_ids: set[str] = {
        name
        for entry in existing.preserved
        if isinstance((name := entry.get(ENV_ENTRY_NAME_KEY)), str) and name
    }
    for path in py_files:
        rel_content = path.relative_to(content_dir).as_posix()
        rel_env = path.relative_to(python_env_dir).as_posix()
        manifest_entries.append(
            {
                ENV_ENTRY_NAME_KEY: _make_env_file_id(
                    rel_content, rel_env, used_ids
                ),
                ENV_ENTRY_PATH_KEY: rel_env,
            }
        )

    manifest_entries.sort(key=_entry_sort_key)
    if _manifest_unchanged(existing, manifest_entries):
        return python_env_dir
    yaml_path = python_env_dir / ENV_MANIFEST_FILE
    new_payload = {ENV_MANIFEST_KEY: manifest_entries}
    try:
        python_env_dir.mkdir(parents=True, exist_ok=True)
        with yaml_path.open("w", encoding="utf-8") as fh:
            yaml.safe_dump(
                new_payload,
                fh,
                default_flow_style=False,
                sort_keys=False,
                allow_unicode=True,
            )
    except OSError as exc:
        raise PythonBundlerError(
            f"Could not write {ENV_MANIFEST_FILE} ({yaml_path}): {exc}"
        ) from exc
    return python_env_dir
