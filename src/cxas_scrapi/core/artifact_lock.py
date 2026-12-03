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
    from collections.abc import Iterator

# Shared temp lock-dir prefix for non-POSIX (Windows) fallback locking.
_LOCK_DIR_PREFIX = "cxas-scrapi-package-locks"
_NO_LOCK_BACKEND_MSG = (
    "No supported OS file-locking backend (fcntl or msvcrt) is available."
)
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, tuple[threading.Lock, int]] = {}


def _artifact_lock_dir() -> Path:
    uid = os.getuid() if hasattr(os, "getuid") else None
    dirname = (
        f"{_LOCK_DIR_PREFIX}-{uid}" if uid is not None else _LOCK_DIR_PREFIX
    )
    lock_dir = Path(tempfile.gettempdir()) / dirname
    with contextlib.suppress(FileExistsError):
        os.mkdir(lock_dir, 0o700)
    st = os.lstat(lock_dir)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(
            f"Artifact lock directory path is not a regular directory: "
            f"{lock_dir}"
        )
    if uid is None:
        return lock_dir
    if st.st_uid != uid:
        raise PermissionError(
            f"Artifact lock directory is not owned by uid {uid}: {lock_dir}"
        )
    elif stat.S_IMODE(st.st_mode) & 0o077:
        os.chmod(lock_dir, 0o700)
    return lock_dir


def _acquire_os_lock(fd: int) -> None:
    if os.name == "posix" and _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        return
    if _msvcrt is None:
        raise OSError(_NO_LOCK_BACKEND_MSG)
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)
            return
        except OSError as exc:
            if exc.errno != errno.EDEADLOCK:
                raise


def _release_os_lock(fd: int) -> None:
    if os.name == "posix" and _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
    elif _msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def _thread_key_lock(key: str) -> Iterator[None]:
    with _THREAD_LOCKS_GUARD:
        entry = _THREAD_LOCKS.get(key)
        lock, refs = entry if entry is not None else (threading.Lock(), 0)
        _THREAD_LOCKS[key] = (lock, refs + 1)
    acquired = False
    try:
        lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            lock.release()
        with _THREAD_LOCKS_GUARD:
            cur_lock, refs = _THREAD_LOCKS[key]
            if refs <= 1:
                _THREAD_LOCKS.pop(key, None)
            else:
                _THREAD_LOCKS[key] = (cur_lock, refs - 1)


@contextlib.contextmanager
def _os_fd_lock(
    path: Path, flags: int, mode: int | None = None
) -> Iterator[None]:
    fd = (
        os.open(path, flags, mode) if mode is not None else os.open(path, flags)
    )
    locked = False
    try:
        _acquire_os_lock(fd)
        locked = True
        yield
    finally:
        try:
            if locked:
                _release_os_lock(fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def artifact_lock(zip_path: Path | str) -> Iterator[None]:
    """Serialize access to an artifact ZIP and its sibling descriptor.

    On POSIX, acquires ``flock`` on a read-only descriptor of the canonical
    destination directory (``O_RDONLY | O_DIRECTORY``), creating zero lock
    files, working on read-only directories, and staying independent of
    ``TMPDIR``. On Windows (non-POSIX), falls back to a non-unlinked ``0o600``
    lock file under the per-user temp lock directory via ``msvcrt.locking``.
    """
    use_posix = os.name == "posix" and _fcntl is not None
    if not use_posix and _msvcrt is None:
        raise OSError(_NO_LOCK_BACKEND_MSG)
    resolved = Path(zip_path).resolve()
    if use_posix:
        parent = resolved.parent
        key = os.path.normcase(str(parent))
        with _thread_key_lock(key):
            if not parent.is_dir():
                parent.mkdir(parents=True, exist_ok=True)
            with _os_fd_lock(parent, os.O_RDONLY | os.O_DIRECTORY):
                yield
        return
    key = os.path.normcase(str(resolved))
    lock_name = f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    with _thread_key_lock(key):
        lock_path = _artifact_lock_dir() / lock_name
        with _os_fd_lock(lock_path, flags, 0o600):
            yield
