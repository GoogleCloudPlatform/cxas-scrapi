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

"""``pythonEnvFiles/`` synthesis and ``pythonEnvFiles.yaml`` manifest checks."""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path, PurePosixPath

import yaml

from cxas_scrapi.core.python_bundler._deps import parent_module_names
from cxas_scrapi.core.python_bundler._paths import (
    ENV_CONTENT_DIR,
    ENV_ENTRY_NAME_KEY,
    ENV_ENTRY_PATH_KEY,
    ENV_FILES_DIR,
    ENV_MANIFEST_FILE,
    ENV_MANIFEST_KEY,
    PYTHON_LIB_DIR,
    PythonBundlerError,
    SharedPythonIssue,
    assert_confined_path,
    locate_python_lib,
    scan_python_lib_tree,
    validate_python_syntax,
)
from cxas_scrapi.utils.yaml_utils import resolve_confined_path

_SHARED_LABEL = "Shared module"
_MANIFEST_REL = f"{ENV_FILES_DIR}/{ENV_MANIFEST_FILE}"
_MANAGED_PREFIX = f"{ENV_CONTENT_DIR}/{PYTHON_LIB_DIR}/"
_MANAGED_ROOT = _MANAGED_PREFIX.rstrip("/")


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


def _is_managed_env_entry(entry: dict[str, object]) -> bool:
    fp = entry.get(ENV_ENTRY_PATH_KEY)
    if not isinstance(fp, str):
        return False
    norm_fp = PurePosixPath(fp).as_posix()
    return norm_fp.startswith(_MANAGED_PREFIX) or norm_fp == _MANAGED_ROOT


def _load_preserved_env_entries(
    python_env_dir: Path, dest_dir: Path
) -> list[dict[str, object]]:
    yaml_path = python_env_dir / ENV_MANIFEST_FILE
    assert_confined_path(yaml_path, dest_dir, label=ENV_FILES_DIR)
    if not yaml_path.is_file():
        return []
    try:
        parsed = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PythonBundlerError(
            f"Existing {ENV_MANIFEST_FILE} ({yaml_path}) is not valid "
            f"UTF-8 YAML: {exc}"
        ) from exc
    if not isinstance(parsed, dict) or not isinstance(
        parsed.get(ENV_MANIFEST_KEY), list
    ):
        return []
    return [
        dict(entry)
        for entry in parsed[ENV_MANIFEST_KEY]
        if isinstance(entry, dict) and not _is_managed_env_entry(entry)
    ]


def _copy_python_lib_tree(
    python_lib: Path, dest_lib: Path, target_dir: Path
) -> list[Path]:
    if dest_lib.resolve() == python_lib.resolve():
        py_files, _ = scan_python_lib_tree(dest_lib)
        for path in py_files:
            validate_python_syntax(path, label=_SHARED_LABEL)
        return py_files
    assert_confined_path(dest_lib, target_dir, label=ENV_FILES_DIR)
    src_files, _ = scan_python_lib_tree(python_lib)
    for src in src_files:
        validate_python_syntax(src, label=_SHARED_LABEL)
    if dest_lib.exists():
        shutil.rmtree(dest_lib)
    dest_lib.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for src in src_files:
        dst = dest_lib / src.relative_to(python_lib)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(dst)
    return copied


def synthesize_python_env_files(
    app_dir: Path, dest_dir: Path | None = None
) -> Path | None:
    """Synthesize ``pythonEnvFiles/content/`` and ``pythonEnvFiles.yaml``."""
    target_dir = app_dir if dest_dir is None else dest_dir
    python_lib = locate_python_lib(app_dir)
    if python_lib is None:
        return None

    python_env_dir = target_dir / ENV_FILES_DIR
    content_dir = python_env_dir / ENV_CONTENT_DIR
    dest_lib = content_dir / PYTHON_LIB_DIR
    preserved = _load_preserved_env_entries(python_env_dir, target_dir)
    py_files = sorted(
        _copy_python_lib_tree(python_lib, dest_lib, target_dir),
        key=lambda p: p.relative_to(python_env_dir).as_posix(),
    )

    manifest_entries: list[dict[str, object]] = list(preserved)
    used_ids: set[str] = {
        name
        for entry in preserved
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

    manifest_entries.sort(
        key=lambda item: str(item.get(ENV_ENTRY_PATH_KEY, ""))
    )
    python_env_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = python_env_dir / ENV_MANIFEST_FILE
    with yaml_path.open("w", encoding="utf-8") as fh:
        yaml.dump(
            {ENV_MANIFEST_KEY: manifest_entries},
            fh,
            default_flow_style=False,
            sort_keys=False,
        )
    return python_env_dir


def _resolve_manifest_file_path(env_dir: Path, fp: str) -> Path | None:
    if not fp or "\\" in fp:
        return None
    posix = PurePosixPath(fp)
    if not posix.parts or any(part in ("", ".") for part in posix.parts):
        return None
    try:
        return resolve_confined_path(env_dir, fp, label=_MANIFEST_REL)
    except ValueError:
        return None


def _validate_manifest_entry_path(
    fp: object,
    idx: int,
    env_dir: Path,
    content_root: Path,
    content_safe: bool,
    env_yaml: Path,
) -> tuple[str | None, SharedPythonIssue | None]:
    if not isinstance(fp, str) or not fp.strip():
        return None, SharedPythonIssue(
            file_path=env_yaml,
            message=(
                f"Entry #{idx} in {_MANIFEST_REL} is missing a non-empty "
                f"'{ENV_ENTRY_PATH_KEY}'."
            ),
            suggestion=(
                "Provide a relative 'filePath' under content/ or re-generate "
                f"{ENV_MANIFEST_FILE}."
            ),
        )
    target = _resolve_manifest_file_path(env_dir, fp)
    if target is None:
        return None, SharedPythonIssue(
            file_path=env_yaml,
            message=f"Invalid or unsafe filePath '{fp}' in {_MANIFEST_REL}.",
            suggestion=(
                f"Use a safe relative path under {ENV_FILES_DIR}/"
                f"{ENV_CONTENT_DIR}/ with no symlinks or '..' segments."
            ),
        )
    if not target.is_file():
        return None, SharedPythonIssue(
            file_path=env_yaml,
            message=(
                f"Declared filePath '{fp}' in {_MANIFEST_REL} does not exist "
                "on disk."
            ),
            suggestion=(
                "Re-run cxas build --native-python-env to sync "
                f"{ENV_MANIFEST_FILE} with {ENV_CONTENT_DIR}/."
            ),
        )
    if not content_safe:
        return None, SharedPythonIssue(
            file_path=env_yaml,
            message=(
                f"Declared filePath '{fp}' requires a non-symlink "
                f"{ENV_FILES_DIR}/{ENV_CONTENT_DIR}/ directory."
            ),
            suggestion="Re-run cxas build --native-python-env.",
        )
    try:
        return target.relative_to(content_root.resolve()).as_posix(), None
    except ValueError:
        return None, SharedPythonIssue(
            file_path=env_yaml,
            message=(
                f"Declared filePath '{fp}' in {_MANIFEST_REL} must reside "
                f"under '{ENV_CONTENT_DIR}/'."
            ),
            suggestion=(
                f"Place shared modules under {ENV_FILES_DIR}/"
                f"{ENV_CONTENT_DIR}/ and re-generate {ENV_MANIFEST_FILE}."
            ),
        )


def _register_declared_module(
    rel_content: str,
    declared_modules: set[str],
    declared_ancestors: set[str],
) -> None:
    if not rel_content.endswith(".py"):
        return
    mod_name = rel_content.removesuffix(".py").replace("/", ".")
    if mod_name.endswith(".__init__"):
        mod_name = mod_name.removesuffix(".__init__")
    declared_modules.add(mod_name)
    declared_ancestors.update(parent_module_names(mod_name))


def _validate_manifest_entry(
    entry: object,
    idx: int,
    env_dir: Path,
    content_root: Path,
    content_safe: bool,
    env_yaml: Path,
    declared_modules: set[str],
    declared_ancestors: set[str],
) -> list[SharedPythonIssue]:
    if not isinstance(entry, dict):
        return [
            SharedPythonIssue(
                file_path=env_yaml,
                message=(
                    f"Entry #{idx} in {_MANIFEST_REL} must be a mapping with "
                    f"'{ENV_ENTRY_NAME_KEY}' and '{ENV_ENTRY_PATH_KEY}'."
                ),
                suggestion=(
                    f"Re-generate {_MANIFEST_REL} with cxas build "
                    "--native-python-env."
                ),
            )
        ]
    issues: list[SharedPythonIssue] = []
    entry_name = entry.get(ENV_ENTRY_NAME_KEY)
    if not isinstance(entry_name, str) or not entry_name.strip():
        issues.append(
            SharedPythonIssue(
                file_path=env_yaml,
                message=(
                    f"Entry #{idx} in {_MANIFEST_REL} is missing a non-empty "
                    f"'{ENV_ENTRY_NAME_KEY}'."
                ),
                suggestion=(
                    f"Provide a non-empty string '{ENV_ENTRY_NAME_KEY}' or "
                    f"re-generate {ENV_MANIFEST_FILE}."
                ),
            )
        )
    rel_content, path_issue = _validate_manifest_entry_path(
        entry.get(ENV_ENTRY_PATH_KEY),
        idx,
        env_dir,
        content_root,
        content_safe,
        env_yaml,
    )
    if path_issue is not None:
        issues.append(path_issue)
    elif rel_content is not None:
        _register_declared_module(
            rel_content, declared_modules, declared_ancestors
        )
    return issues


def validate_env_manifest(
    env_dir: Path,
) -> tuple[bool, set[str], set[str], list[SharedPythonIssue]]:
    """Validate ``pythonEnvFiles/pythonEnvFiles.yaml`` and return coverage."""
    declared_modules: set[str] = set()
    declared_ancestors: set[str] = set()
    env_yaml = env_dir / ENV_MANIFEST_FILE
    if env_dir.is_symlink() or not env_yaml.is_file() or env_yaml.is_symlink():
        return False, declared_modules, declared_ancestors, []

    try:
        parsed = yaml.safe_load(env_yaml.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return (
            False,
            declared_modules,
            declared_ancestors,
            [
                SharedPythonIssue(
                    file_path=env_yaml,
                    message=f"Failed to parse {_MANIFEST_REL}: {exc}",
                    suggestion=(
                        f"Fix or re-generate {_MANIFEST_REL} with cxas build "
                        "--native-python-env."
                    ),
                )
            ],
        )

    entries = parsed.get(ENV_MANIFEST_KEY) if isinstance(parsed, dict) else None
    if not isinstance(entries, list):
        return (
            False,
            declared_modules,
            declared_ancestors,
            [
                SharedPythonIssue(
                    file_path=env_yaml,
                    message=(
                        f"Invalid {_MANIFEST_REL}: expected a YAML mapping "
                        f"with a '{ENV_MANIFEST_KEY}' list."
                    ),
                    suggestion=(
                        f"Re-generate {_MANIFEST_REL} with cxas build "
                        "--native-python-env."
                    ),
                )
            ],
        )

    content_root = env_dir / ENV_CONTENT_DIR
    content_safe = not content_root.is_symlink() and content_root.is_dir()
    issues: list[SharedPythonIssue] = []
    for idx, entry in enumerate(entries, 1):
        issues.extend(
            _validate_manifest_entry(
                entry,
                idx,
                env_dir,
                content_root,
                content_safe,
                env_yaml,
                declared_modules,
                declared_ancestors,
            )
        )
    return True, declared_modules, declared_ancestors, issues
