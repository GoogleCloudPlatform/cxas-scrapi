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

"""Path confinement, canonical entrypoint discovery, and syntax checks."""

from __future__ import annotations

import os
import stat
import warnings
from pathlib import Path

from cxas_scrapi.core.app_tree import (
    extract_manifest_file_refs,
    iter_category_manifests,
    load_manifest_mapping,
    resolve_visible_manifest_ref,
)
from cxas_scrapi.utils.yaml_utils import resolve_confined_path

MAX_BUNDLE_BYTES_PER_FILE = 64 * 1024
BUNDLE_SENTINEL_NAME = "_CXAS_SHARED_BUNDLE"
BUNDLE_DIGEST_HEX_LEN = 64

PYTHON_LIB_DIR = "python_lib"
PYTHON_LIB_PREFIX = f"{PYTHON_LIB_DIR}."
ENV_FILES_DIR = "pythonEnvFiles"
ENV_CONTENT_DIR = "content"
ENV_MANIFEST_FILE = "pythonEnvFiles.yaml"
ENV_MANIFEST_KEY = ENV_FILES_DIR
ENV_ENTRY_NAME_KEY = "name"
ENV_ENTRY_PATH_KEY = "filePath"

_AGENTS_DIR = "agents"
_TOOLS_DIR = "tools"
_CALLBACKS_DIR = "callbacks"
_CALLBACKS_TOKEN = "_callbacks"
_PYTHON_FUNCTION_DIR = "python_function"
_PYTHON_CODE_FILE = "python_code.py"
_MANIFEST_PY_CATEGORIES = (_AGENTS_DIR, "guardrails", _TOOLS_DIR)


class PythonBundlerError(Exception):
    """Base error raised by shared Python bundling and manifest synthesis."""


class BundleSizeError(PythonBundlerError):
    """Raised when an inline shared-Python bundle exceeds its byte budget."""


class BundleDigestMismatchError(PythonBundlerError):
    """Raised when an embedded ``_CXAS_SHARED_BUNDLE`` block is tampered."""


def is_python_lib_module(name: str) -> bool:
    """Return True if ``name`` is a valid dotted ``python_lib`` module name."""
    return (
        name == PYTHON_LIB_DIR or name.startswith(PYTHON_LIB_PREFIX)
    ) and all(part.isidentifier() for part in name.split("."))


def stat_mode(path: Path, *, follow_symlinks: bool = True) -> int | None:
    """Return ``st_mode`` for ``path``, or ``None`` if absent."""
    try:
        st = path.stat() if follow_symlinks else path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise PythonBundlerError(
            f"Cannot inspect path '{path}': {exc}"
        ) from exc
    return st.st_mode


def _is_directory(path: Path) -> bool:
    mode = stat_mode(path)
    return mode is not None and stat.S_ISDIR(mode)


def _reject_symlink_path(path: Path, label: str) -> None:
    mode = stat_mode(path, follow_symlinks=False)
    if mode is not None and stat.S_ISLNK(mode):
        raise PythonBundlerError(
            f"Symlinks are not permitted in {label}: {path}"
        )


def assert_confined_path(path: Path, root: Path, *, label: str) -> Path:
    """Verify ``path`` lies under ``root`` with no symlinked segments."""
    _reject_symlink_path(root, label)
    if path == root:
        try:
            return root.resolve()
        except (OSError, RuntimeError) as exc:
            raise PythonBundlerError(str(exc)) from exc
    try:
        rel_path = path.relative_to(root)
    except ValueError as exc:
        raise PythonBundlerError(
            f"Path escapes {label} root ({root}): {path}"
        ) from exc
    cur = root
    for part in rel_path.parts:
        cur = cur / part
        _reject_symlink_path(cur, label)
    try:
        return resolve_confined_path(root, rel_path.as_posix(), label=label)
    except ValueError as exc:
        raise PythonBundlerError(str(exc)) from exc


def locate_python_lib(app_dir: Path) -> Path | None:
    """Return confined ``python_lib/`` directory (direct or under env dir)."""
    direct = app_dir / PYTHON_LIB_DIR
    assert_confined_path(direct, app_dir, label=PYTHON_LIB_DIR)
    if _is_directory(direct):
        return direct

    nested = app_dir / ENV_FILES_DIR / ENV_CONTENT_DIR / PYTHON_LIB_DIR
    assert_confined_path(nested, app_dir, label=PYTHON_LIB_DIR)
    return nested if _is_directory(nested) else None


def _collect_dir_py_files(
    root_path: Path, files: list[str], root_dir: Path
) -> list[Path]:
    found: list[Path] = []
    for fname in sorted(files):
        if fname.endswith(".py") and not fname.startswith("."):
            fpath = root_path / fname
            assert_confined_path(fpath, root_dir, label=PYTHON_LIB_DIR)
            found.append(fpath)
    return found


def _prune_walk_dirs(root_path: Path, dirs: list[str], root_dir: Path) -> None:
    pruned: list[str] = []
    for name in sorted(dirs):
        if name == "__pycache__" or name.startswith("."):
            continue
        assert_confined_path(root_path / name, root_dir, label=PYTHON_LIB_DIR)
        pruned.append(name)
    dirs[:] = pruned


def _raise_walk_error(exc: OSError) -> None:
    target = exc.filename or "<unknown>"
    raise PythonBundlerError(
        f"Cannot read directory '{target}': {exc}"
    ) from exc


def _sorted_dir_entries(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except OSError as exc:
        raise PythonBundlerError(
            f"Cannot read directory '{directory}': {exc}"
        ) from exc


def scan_python_lib_tree(
    root_dir: Path,
    search_root: Path | None = None,
) -> tuple[list[Path], set[str]]:
    """Single-pass walk returning ``(sorted_py_files, namespace_dirs)``."""
    assert_confined_path(root_dir, root_dir, label=PYTHON_LIB_DIR)

    py_files: list[Path] = []
    ns_dirs: set[str] = set()
    for root, dirs, files in os.walk(
        root_dir, followlinks=False, onerror=_raise_walk_error
    ):
        root_path = Path(root)
        if search_root is not None:
            parts = root_path.relative_to(search_root).parts
            if all(part.isidentifier() for part in parts):
                mod = ".".join(parts)
                if is_python_lib_module(mod):
                    ns_dirs.add(mod)
        _prune_walk_dirs(root_path, dirs, root_dir)
        py_files.extend(_collect_dir_py_files(root_path, files, root_dir))
    py_files.sort()
    return py_files, ns_dirs


def _walk_callback_entrypoints(cb_root: Path) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(
        cb_root, followlinks=False, onerror=_raise_walk_error
    ):
        dirs[:] = sorted(
            d for d in dirs if d != "__pycache__" and not d.startswith(".")
        )
        if _PYTHON_CODE_FILE in files:
            found.append(Path(root) / _PYTHON_CODE_FILE)
    return found


def _iter_agent_callback_roots(agent: Path) -> list[Path]:
    return [
        entry
        for entry in _sorted_dir_entries(agent)
        if not entry.name.startswith(".")
        and _is_directory(entry)
        and (entry.name == _CALLBACKS_DIR or _CALLBACKS_TOKEN in entry.name)
    ]


def _iter_agent_callbacks(agents_dir: Path) -> list[Path]:
    if not _is_directory(agents_dir):
        return []
    found: list[Path] = []
    for agent in _sorted_dir_entries(agents_dir):
        if agent.name.startswith(".") or not _is_directory(agent):
            continue
        for cb_root in _iter_agent_callback_roots(agent):
            found.extend(_walk_callback_entrypoints(cb_root))
    return found


def _iter_tool_entrypoints(tools_dir: Path) -> list[Path]:
    if not _is_directory(tools_dir):
        return []
    found: list[Path] = []
    for tool in _sorted_dir_entries(tools_dir):
        if tool.name.startswith(".") or not _is_directory(tool):
            continue
        py_file = tool / _PYTHON_FUNCTION_DIR / _PYTHON_CODE_FILE
        mode = stat_mode(py_file)
        if mode is not None and stat.S_ISREG(mode):
            found.append(py_file)
    return found


def _iter_manifest_python_refs(app_dir: Path) -> list[Path]:
    """Return ``.py`` files referenced by agent/guardrail/tool manifests."""
    root_res = app_dir.resolve()
    found: list[Path] = []
    for category in _MANIFEST_PY_CATEGORIES:
        for _, manifest in iter_category_manifests(app_dir, category):
            data = load_manifest_mapping(manifest)
            if data is None:
                continue
            manifest_rel = manifest.relative_to(app_dir)
            for ref, kind, _ in extract_manifest_file_refs(category, data):
                if not ref.lower().endswith(".py"):
                    continue
                try:
                    resolved = resolve_visible_manifest_ref(
                        app_dir, manifest_rel, ref, kind, required=False
                    )
                except ValueError as exc:
                    raise PythonBundlerError(str(exc)) from exc
                if resolved is not None:
                    rel = resolved.resolve().relative_to(root_res)
                    found.append(app_dir / rel)
    return found


def discover_entrypoints(app_dir: Path) -> list[Path]:
    """Return callback, guardrail, and Python tool entrypoint paths."""
    candidates = (
        _iter_agent_callbacks(app_dir / _AGENTS_DIR)
        + _iter_tool_entrypoints(app_dir / _TOOLS_DIR)
        + _iter_manifest_python_refs(app_dir)
    )
    return list(dict.fromkeys(candidates))


def compile_python_source(src: str, filename: str) -> None:
    """Validate compile-time Python syntax (catches top-level ``return``)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        compile(src, filename, "exec", dont_inherit=True)


def validate_python_syntax(path: Path, *, label: str) -> str:
    """Read ``path`` as UTF-8, compile-check it, and return source text."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PythonBundlerError(
            f"Cannot read {label} ({path}): {exc}"
        ) from exc
    except UnicodeDecodeError as exc:
        raise PythonBundlerError(
            f"{label} ({path}) is not valid UTF-8: {exc}"
        ) from exc
    src = raw.removeprefix("\ufeff")
    try:
        compile_python_source(src, str(path))
    except (SyntaxError, ValueError) as exc:
        raise PythonBundlerError(
            f"{label} ({path}) is not valid Python: {exc}"
        ) from exc
    return src
