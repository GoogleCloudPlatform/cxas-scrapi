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
import os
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

_NO_LOCK_BACKEND_MSG = (
    "No supported OS file-locking backend (fcntl or msvcrt) is available."
)
_DIR_LOCK_FALLBACK_ERRNOS = (errno.EBADF, errno.EOPNOTSUPP)
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, tuple[threading.Lock, int]] = {}


def _flock_ex(fd: int) -> None:
    _fcntl.flock(fd, _fcntl.LOCK_EX)


def _flock_un(fd: int) -> None:
    _fcntl.flock(fd, _fcntl.LOCK_UN)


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


def _sibling_lock(
    target: Path,
    acquire: Callable[[int], None],
    release: Callable[[int], None],
) -> contextlib.AbstractContextManager[None]:
    lock = target.with_name(f".{target.name}.lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    return _os_fd_lock(lock, flags, acquire, release, mode=0o600)


@contextlib.contextmanager
def _posix_dir_lock(parent: Path, fallback_paths: list[Path]) -> Iterator[None]:
    with _thread_key_lock(str(parent)):
        if not parent.is_dir():
            parent.mkdir(parents=True, exist_ok=True)
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(
                    _os_fd_lock(
                        parent,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                        _flock_ex,
                        _flock_un,
                    )
                )
            except OSError as exc:
                if exc.errno not in _DIR_LOCK_FALLBACK_ERRNOS:
                    raise
                for path in fallback_paths:
                    stack.enter_context(
                        _sibling_lock(path, _flock_ex, _flock_un)
                    )
            yield


def _lock_targets(paths: tuple[Path, ...]) -> dict[Path, list[Path]]:
    targets: set[Path] = set()
    for path in paths:
        parent = path.parent.resolve()
        link_target = parent / path.name
        resolved = link_target
        with contextlib.suppress(OSError, RuntimeError):
            resolved = path.resolve()
        targets.add(resolved)
        if resolved.parent != parent:
            targets.add(link_target)
    groups: dict[Path, list[Path]] = {}
    for target in sorted(targets, key=str):
        groups.setdefault(target.parent, []).append(target)
    return groups


@contextlib.contextmanager
def _windows_dir_lock(parent: Path, targets: list[Path]) -> Iterator[None]:
    if not parent.is_dir():
        parent.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        for target in targets:
            stack.enter_context(_thread_key_lock(os.path.normcase(str(target))))
            stack.enter_context(
                _sibling_lock(target, _msvcrt_lock, _msvcrt_unlock)
            )
        yield


@contextlib.contextmanager
def _lock_artifacts(
    paths: tuple[Path, ...], *, use_posix: bool
) -> Iterator[None]:
    groups = _lock_targets(paths)
    dir_lock = _posix_dir_lock if use_posix else _windows_dir_lock
    with contextlib.ExitStack() as stack:
        for parent in sorted(groups, key=str):
            stack.enter_context(dir_lock(parent, groups[parent]))
        yield


def artifact_lock(
    zip_path: Path | str,
    *related: Path | str,
) -> contextlib.AbstractContextManager[None]:
    """Serialize access to an artifact ZIP and its sibling descriptor.

    On POSIX, acquires a non-reentrant ``flock`` on the destination directory
    (``O_RDONLY | O_DIRECTORY``), serializing all artifacts in that directory
    without creating lock files or depending on ``TMPDIR``. If directory
    locking fails with ``EBADF`` or ``EOPNOTSUPP`` (for example on network
    filesystems such as NFS/SMB), falls back to locking sibling
    ``.<name>.lock`` files opened with ``O_NOFOLLOW`` and mode ``0o600``.
    Symlink targets for ``zip_path`` and any ``related`` paths are resolved
    before acquiring locks so their target parent directories are also locked
    in sorted canonical order. Must not be nested. On Windows (non-POSIX),
    locks sibling ``.<name>.lock`` files via ``msvcrt.locking``. Both
    file-based backends lock all resolved targets so callers sharing either an
    archive or its descriptor serialize.
    """
    use_posix = os.name == "posix" and _fcntl is not None
    if not use_posix and _msvcrt is None:
        raise OSError(_NO_LOCK_BACKEND_MSG)
    paths = (Path(zip_path), *(Path(p) for p in related))
    return _lock_artifacts(paths, use_posix=use_posix)
