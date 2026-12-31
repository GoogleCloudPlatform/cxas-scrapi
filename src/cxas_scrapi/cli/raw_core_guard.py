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

"""Fail-closed guard preventing mutating CLI commands on raw profile source."""

from __future__ import annotations

import itertools
import os
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from cxas_scrapi.core.contracts import (
    BUILD_MARKER_FILE,
    BUILD_TAG_RE,
    BUILD_TOKEN_RE,
    is_build_output,
)
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "MANIFESTS_DIRNAME",
    "PROFILES_DIRNAME",
    "RawCoreDirError",
    "detect_raw_core_source",
    "enforce_pull_target_raw_core_guard",
    "enforce_raw_core_guard",
    "guard_raw_core_dir",
]

MANIFESTS_DIRNAME = "manifests"
PROFILES_DIRNAME = "profiles"
_TEXT_EXTS = frozenset({".json", ".yaml", ".yml", ".txt", ".md", ".py"})
_SKIP_DIRS = frozenset(
    {".git", "__pycache__", "node_modules", ".venv", ".pytest_cache"}
)
_NON_APP_TOP = frozenset(
    {"docs", "tests", "src", "dist", "build", "scripts", "skill_eval"}
)
_MAX_BYTES = 1_048_576
_MAX_SAMPLES = 3


class RawCoreDirError(ValueError):
    """Raised when a mutating command targets raw profile source."""


def _iter_text_files(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        skip = _SKIP_DIRS | _NON_APP_TOP if cur == root else _SKIP_DIRS
        dirnames[:] = sorted(
            n
            for n in dirnames
            if n not in skip
            and not n.startswith(".")
            and not (cur / n).is_symlink()
        )
        for fname in sorted(filenames):
            fpath = cur / fname
            if fpath.suffix.lower() in _TEXT_EXTS:
                yield fpath


def _read_scannable_text(path: Path) -> str | None:
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_BYTES:
            return None
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    return text if ("@@" in text or "{@" in text) else None


def _extract_markers(text: str, limit: int) -> list[str]:
    found: list[str] = []
    it = itertools.chain(
        BUILD_TOKEN_RE.finditer(text), BUILD_TAG_RE.finditer(text)
    )
    for m in it:
        tok = m.group(0)
        if tok not in found:
            found.append(tok)
            if len(found) >= limit:
                break
    return found


def _collect_unresolved_markers(root: Path) -> list[str]:
    samples: list[str] = []
    for fpath in _iter_text_files(root):
        if not (text := _read_scannable_text(fpath)):
            continue
        rel = fpath.relative_to(root).as_posix()
        tokens = _extract_markers(text, _MAX_SAMPLES - len(samples))
        samples.extend(f"{rel} ({t})" for t in tokens)
        if len(samples) >= _MAX_SAMPLES:
            break
    return samples


def detect_raw_core_source(target_dir: Path | str) -> list[str]:
    """Return reasons ``target_dir`` appears to be raw profile source."""
    dir_path = Path(target_dir).expanduser()
    if not dir_path.is_dir() or is_build_output(dir_path):
        return []
    resolved, reasons = dir_path.resolve(), []
    sib = resolved.parent / MANIFESTS_DIRNAME / PROFILES_DIRNAME
    if sib.is_dir():
        msg = f"sibling '{MANIFESTS_DIRNAME}/{PROFILES_DIRNAME}/' exists at '{sib}'"
        reasons.append(msg)
    if samples := _collect_unresolved_markers(resolved):
        reasons.append(
            f"unresolved build template tokens/tags: {', '.join(samples)}"
        )
    return reasons


def guard_raw_core_dir(
    target_dir: Path | str, *, command: str, force: bool = False
) -> None:
    """Raise :class:`RawCoreDirError` if ``target_dir`` is raw source."""
    if force or not (reasons := detect_raw_core_source(target_dir)):
        return
    raise RawCoreDirError(
        f"'{command}' refused to operate on raw profile source directory "
        f"'{target_dir}' (no '{BUILD_MARKER_FILE}' marker found): "
        f"{'; '.join(reasons)}. Run 'cxas build' first and target the built "
        "output directory, or pass --force to override."
    )


def enforce_raw_core_guard(
    target_dir: Path | str, *, command: str, force: bool = False
) -> None:
    """Run :func:`guard_raw_core_dir` and exit non-zero on stderr."""
    try:
        guard_raw_core_dir(target_dir, command=command, force=force)
    except RawCoreDirError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def enforce_pull_target_raw_core_guard(
    dest_dir: Path | str, app_dir_name: str | None, *, force: bool = False
) -> None:
    """Guard ``cxas pull --overwrite`` targets before CES API calls."""
    cmd = "cxas pull --overwrite"
    if app_dir_name and app_dir_name.strip():
        target = Path(dest_dir) / app_dir_name.strip()
        enforce_raw_core_guard(target, command=cmd, force=force)
        return
    target = Path(dest_dir).expanduser()
    if app_dir_name is not None or not target.is_dir():
        return
    sib = target.resolve().parent / MANIFESTS_DIRNAME / PROFILES_DIRNAME
    has_cfg = any((target / n).is_file() for n in APP_CONFIG_FILENAMES)
    if sib.is_dir() or has_cfg:
        enforce_raw_core_guard(target, command=cmd, force=force)
