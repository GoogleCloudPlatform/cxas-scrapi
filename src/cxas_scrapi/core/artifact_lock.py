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

"""Per-artifact thread and OS file locking for archive read/write pairs.

This leaf module intentionally imports nothing from ``cxas_scrapi.*``.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import stat
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

# Shared temp lock-dir prefix for non-POSIX (Windows) fallback locking.
_LOCK_DIR_PREFIX = "cxas-scrapi-package-locks"
_NO_LOCK_BACKEND_MSG = (
    "No supported OS file-locking backend (fcntl or msvcrt) is available."
)
_DIR_LOCK_FALLBACK_ERRNOS = (errno.EBADF, errno.ENOLCK, errno.EOPNOTSUPP)
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, tuple[threading.Lock, int]] = {}


def _artifact_lock_dir() -> Path:
    lock_dir = Path(tempfile.gettempdir()) / _LOCK_DIR_PREFIX
    with contextlib.suppress(FileExistsError):
        os.mkdir(lock_dir, 0o700)
    st = os.lstat(lock_dir)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(
            f"Artifact lock path is not a regular directory: {lock_dir}"
        )
    return lock_dir


def _msvcrt_lock(fd: int) -> None:
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)
            return
        except OSError as exc:
            if exc.errno != errno.EDEADLOCK:
                raise


def _msvcrt_unlock(fd: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def _thread_key_lock(key: str) -> Iterator[None]:
    with _THREAD_LOCKS_GUARD:
        lock, refs = _THREAD_LOCKS.get(key) or (threading.Lock(), 0)
        _THREAD_LOCKS[key] = (lock, refs + 1)
    try:
        with lock:
            yield
    finally:
        with _THREAD_LOCKS_GUARD:
            cur_lock, refs = _THREAD_LOCKS[key]
            if refs <= 1:
                _THREAD_LOCKS.pop(key, None)
            else:
                _THREAD_LOCKS[key] = (cur_lock, refs - 1)


@contextlib.contextmanager
def _os_fd_lock(
    path: Path,
    flags: int,
    acquire: Callable[[int], None],
    release: Callable[[int], None],
    mode: int = 0o777,
) -> Iterator[None]:
    fd = os.open(path, flags, mode)
    locked = False
    try:
        acquire(fd)
        locked = True
        yield
    finally:
        try:
            if locked:
                with contextlib.suppress(OSError):
                    release(fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def _posix_dir_lock(parent: Path, fallback_path: Path) -> Iterator[None]:
    with _thread_key_lock(str(parent)):
        if not parent.is_dir():
            parent.mkdir(parents=True, exist_ok=True)
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(
                    _os_fd_lock(
                        parent,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                        lambda fd: _fcntl.flock(fd, _fcntl.LOCK_EX),
                        lambda fd: _fcntl.flock(fd, _fcntl.LOCK_UN),
                    )
                )
            except OSError as exc:
                if exc.errno not in _DIR_LOCK_FALLBACK_ERRNOS:
                    raise
                flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                stack.enter_context(
                    _os_fd_lock(
                        fallback_path,
                        flags,
                        lambda fd: _fcntl.flock(fd, _fcntl.LOCK_EX),
                        lambda fd: _fcntl.flock(fd, _fcntl.LOCK_UN),
                        mode=0o600,
                    )
                )
            yield


def _posix_lock_targets(paths: tuple[Path, ...]) -> list[tuple[Path, Path]]:
    primary_parent = paths[0].parent.resolve()
    targets: dict[Path, Path] = {
        primary_parent: primary_parent / f".{paths[0].name}.lock"
    }
    for idx, candidate in enumerate(paths):
        if candidate.is_symlink():
            with contextlib.suppress(OSError, RuntimeError):
                resolved = candidate.resolve(strict=True)
                fallback = resolved.parent / f".{resolved.name}.lock"
                if idx == 0:
                    targets[resolved.parent] = fallback
                else:
                    targets.setdefault(resolved.parent, fallback)
    return sorted(targets.items(), key=lambda item: str(item[0]))


@contextlib.contextmanager
def _posix_dirs_lock(targets: list[tuple[Path, Path]]) -> Iterator[None]:
    with contextlib.ExitStack() as stack:
        for parent, fallback_path in targets:
            stack.enter_context(_posix_dir_lock(parent, fallback_path))
        yield


@contextlib.contextmanager
def _windows_file_lock(zip_path: Path) -> Iterator[None]:
    canonical = os.path.realpath(zip_path)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    with _thread_key_lock(os.path.normcase(canonical)):
        lock_path = _artifact_lock_dir() / f"{digest}.lock"
        with _os_fd_lock(
            lock_path, flags, _msvcrt_lock, _msvcrt_unlock, mode=0o600
        ):
            yield


def artifact_lock(
    zip_path: Path | str,
    *related: Path | str,
) -> contextlib.AbstractContextManager[None]:
    """Serialize access to an artifact ZIP and its sibling descriptor.

    On POSIX, acquires a non-reentrant ``flock`` on the destination directory
    (``O_RDONLY | O_DIRECTORY``), serializing all artifacts in that directory
    without creating lock files or depending on ``TMPDIR``. If directory
    locking fails with ``EBADF``, ``ENOLCK``, or ``EOPNOTSUPP`` (for example on
    network filesystems such as NFS/SMB), falls back to locking a sibling
    ``.<name>.lock`` file opened with ``O_NOFOLLOW`` and mode ``0o600``.
    Symlink targets for ``zip_path`` and any ``related`` paths are resolved
    before acquiring locks so their target parent directories are also locked
    in sorted canonical order. Must not be nested. On Windows (non-POSIX),
    falls back to a per-user temp lock file via ``msvcrt.locking`` keyed on
    ``realpath(zip_path)`` only.
    """
    if os.name == "posix" and _fcntl is not None:
        paths = (Path(zip_path), *(Path(p) for p in related))
        return _posix_dirs_lock(_posix_lock_targets(paths))
    if _msvcrt is not None:
        return _windows_file_lock(Path(zip_path))
    raise OSError(_NO_LOCK_BACKEND_MSG)
