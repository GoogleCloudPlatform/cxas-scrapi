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
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cxas_scrapi.core.hooks import PackageHookError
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


class PythonBundlerError(PackageHookError):
    """Base error raised by shared Python bundling and manifest synthesis."""


class BundleSizeError(PythonBundlerError):
    """Raised when an inline shared-Python bundle exceeds its byte budget."""


class BundleDigestMismatchError(PythonBundlerError):
    """Raised when an embedded ``_CXAS_SHARED_BUNDLE`` block is tampered."""


@dataclass(frozen=True)
class SharedPythonIssue:
    """A single shared-Python syntax, manifest, or bundling integrity issue."""

    file_path: Path
    message: str
    severity: Literal["error", "warning"] = "error"
    line: int | None = None
    suggestion: str | None = None


def is_python_lib_module(name: str) -> bool:
    """Return True if ``name`` is a valid dotted ``python_lib`` module name."""
    return (
        name == PYTHON_LIB_DIR or name.startswith(PYTHON_LIB_PREFIX)
    ) and all(part.isidentifier() for part in name.split("."))


def assert_confined_path(path: Path, root: Path, *, label: str) -> Path:
    """Verify ``path`` lies under ``root`` with no symlinked segments."""
    if path == root:
        if path.is_symlink():
            raise PythonBundlerError(
                f"Symlinks are not permitted in {label}: {path}"
            )
        return path.resolve()
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError as exc:
        raise PythonBundlerError(
            f"Path escapes {label} root ({root.resolve()}): {path}"
        ) from exc
    try:
        return resolve_confined_path(root, rel, label=label)
    except ValueError as exc:
        raise PythonBundlerError(str(exc)) from exc


def locate_python_lib(app_dir: Path) -> Path | None:
    """Return confined ``python_lib/`` directory (direct or under env dir)."""
    direct = app_dir / PYTHON_LIB_DIR
    assert_confined_path(direct, app_dir, label=PYTHON_LIB_DIR)
    if direct.is_dir():
        return direct

    nested = app_dir / ENV_FILES_DIR / ENV_CONTENT_DIR / PYTHON_LIB_DIR
    assert_confined_path(nested, app_dir, label=PYTHON_LIB_DIR)
    return nested if nested.is_dir() else None


def _keep_walk_entry(
    candidate: Path, root_dir: Path, *, skip_symlinks: bool
) -> bool:
    if skip_symlinks:
        return not candidate.is_symlink()
    assert_confined_path(candidate, root_dir, label=PYTHON_LIB_DIR)
    return True


def _collect_dir_py_files(
    root_path: Path,
    files: list[str],
    root_dir: Path,
    *,
    skip_symlinks: bool,
) -> list[Path]:
    found: list[Path] = []
    for fname in sorted(files):
        if fname.endswith(".py") and not fname.startswith("."):
            fpath = root_path / fname
            if _keep_walk_entry(fpath, root_dir, skip_symlinks=skip_symlinks):
                found.append(fpath)
    return found


def scan_python_lib_tree(
    root_dir: Path,
    search_root: Path | None = None,
    *,
    skip_symlinks: bool = False,
) -> tuple[list[Path], set[str]]:
    """Single-pass walk returning ``(sorted_py_files, namespace_dirs)``."""
    if skip_symlinks:
        if root_dir.is_symlink() or not root_dir.is_dir():
            return [], set()
    else:
        assert_confined_path(root_dir, root_dir, label=PYTHON_LIB_DIR)

    py_files: list[Path] = []
    ns_dirs: set[str] = set()
    for root, dirs, files in os.walk(root_dir, followlinks=False):
        root_path = Path(root)
        if search_root is not None:
            mod = (
                root_path.relative_to(search_root).as_posix().replace("/", ".")
            )
            if is_python_lib_module(mod):
                ns_dirs.add(mod)
        dirs[:] = [
            name
            for name in sorted(dirs)
            if name != "__pycache__"
            and not name.startswith(".")
            and _keep_walk_entry(
                root_path / name, root_dir, skip_symlinks=skip_symlinks
            )
        ]
        py_files.extend(
            _collect_dir_py_files(
                root_path, files, root_dir, skip_symlinks=skip_symlinks
            )
        )
    py_files.sort()
    return py_files, ns_dirs


def _is_usable_dir(path: Path, *, skip_symlinks: bool) -> bool:
    return path.is_dir() and not (skip_symlinks and path.is_symlink())


def _walk_callback_entrypoints(
    cb_root: Path, *, skip_symlinks: bool
) -> list[Path]:
    found: list[Path] = []
    for root, dirs, files in os.walk(cb_root, followlinks=False):
        root_path = Path(root)
        dirs[:] = sorted(
            d
            for d in dirs
            if d != "__pycache__"
            and not d.startswith(".")
            and not (skip_symlinks and (root_path / d).is_symlink())
        )
        if _PYTHON_CODE_FILE in files:
            candidate = root_path / _PYTHON_CODE_FILE
            if not (skip_symlinks and candidate.is_symlink()):
                found.append(candidate)
    return found


def _iter_agent_callback_roots(
    agent: Path, *, skip_symlinks: bool
) -> list[Path]:
    return [
        entry
        for entry in sorted(agent.iterdir())
        if _is_usable_dir(entry, skip_symlinks=skip_symlinks)
        and (entry.name == _CALLBACKS_DIR or _CALLBACKS_TOKEN in entry.name)
    ]


def _iter_agent_callbacks(
    agents_dir: Path, *, skip_symlinks: bool
) -> list[Path]:
    if not _is_usable_dir(agents_dir, skip_symlinks=skip_symlinks):
        return []
    found: list[Path] = []
    for agent in sorted(agents_dir.iterdir()):
        if agent.name.startswith(".") or not _is_usable_dir(
            agent, skip_symlinks=skip_symlinks
        ):
            continue
        for cb_root in _iter_agent_callback_roots(
            agent, skip_symlinks=skip_symlinks
        ):
            found.extend(
                _walk_callback_entrypoints(cb_root, skip_symlinks=skip_symlinks)
            )
    return found


def _iter_tool_entrypoints(
    tools_dir: Path, *, skip_symlinks: bool
) -> list[Path]:
    if not _is_usable_dir(tools_dir, skip_symlinks=skip_symlinks):
        return []
    found: list[Path] = []
    for tool in sorted(tools_dir.iterdir()):
        fn_dir = tool / _PYTHON_FUNCTION_DIR
        if not (
            _is_usable_dir(tool, skip_symlinks=skip_symlinks)
            and _is_usable_dir(fn_dir, skip_symlinks=skip_symlinks)
        ):
            continue
        py_file = fn_dir / _PYTHON_CODE_FILE
        if py_file.is_file() and not (skip_symlinks and py_file.is_symlink()):
            found.append(py_file)
    return found


def discover_entrypoints(
    app_dir: Path, *, skip_symlinks: bool = False
) -> list[Path]:
    """Return canonical callback and Python tool entrypoint paths."""
    candidates = _iter_agent_callbacks(
        app_dir / _AGENTS_DIR, skip_symlinks=skip_symlinks
    ) + _iter_tool_entrypoints(
        app_dir / _TOOLS_DIR, skip_symlinks=skip_symlinks
    )
    return list(dict.fromkeys(candidates))


def compile_python_source(src: str, filename: str) -> None:
    """Validate compile-time Python syntax (catches top-level ``return``)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        compile(src, filename, "exec")


def validate_python_syntax(path: Path, *, label: str) -> str:
    """Read ``path`` as UTF-8, compile-check it, and return source text."""
    try:
        raw = path.read_text(encoding="utf-8")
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
