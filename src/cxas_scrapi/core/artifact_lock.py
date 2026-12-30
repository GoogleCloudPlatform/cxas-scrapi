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

"""Per-artifact thread and POSIX OS file locking for archive read/write pairs.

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
    from collections.abc import Iterator

__all__ = ["artifact_lock", "sibling_lock_path"]

_NO_LOCK_BACKEND_MSG = (
    "OS file locking requires POSIX fcntl or Windows msvcrt, which are "
    "unavailable on this platform."
)
_DIR_LOCK_FALLBACK_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("EBADF", "EOPNOTSUPP", "ENOTSUP", "EINVAL", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
)
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, tuple[threading.Lock, int]] = {}
_THREAD_HELD = threading.local()


def _flock_ex(fd: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        return
    # Windows msvcrt.LK_LOCK retries for up to ~10s under contention.
    os.lseek(fd, 0, os.SEEK_SET)
    _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)


def _flock_un(fd: int) -> None:
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        return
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
def _os_fd_lock(path: Path, flags: int, mode: int = 0o777) -> Iterator[int]:
    fd = os.open(path, flags, mode)
    locked = False
    try:
        _flock_ex(fd)
        locked = True
        yield fd
    finally:
        try:
            if locked:
                with contextlib.suppress(OSError):
                    _flock_un(fd)
        finally:
            os.close(fd)


def sibling_lock_path(target: Path) -> Path:
    """Return the sibling ``.<name>.lock`` path used in fallback lock mode."""
    if not target.name or target == target.parent:
        raise ValueError(f"artifact_lock cannot lock filesystem root: {target}")
    return target.with_name(f".{target.name}.lock")


def _is_current_inode(
    fd: int, path: Path, *, follow_symlinks: bool = False
) -> bool:
    """Return False if ``path`` was removed or replaced after ``fd`` opened."""
    try:
        current = os.stat(path, follow_symlinks=follow_symlinks)
    except FileNotFoundError:
        return False
    return os.path.samestat(os.fstat(fd), current)


@contextlib.contextmanager
def _sibling_lock(target: Path) -> Iterator[None]:
    lock = sibling_lock_path(target)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    while True:
        with contextlib.ExitStack() as stack:
            try:
                fd = stack.enter_context(_os_fd_lock(lock, flags, mode=0o600))
            except FileNotFoundError:
                # The parent was pruned while this caller was waiting.
                lock.parent.mkdir(parents=True, exist_ok=True)
                continue
            # A previous holder may have unlinked the lock file while this
            # caller waited; a lock on the orphaned inode excludes nobody.
            # Windows cannot unlink a lock file that is still open.
            if _fcntl is None or _is_current_inode(fd, lock):
                yield
                return


@contextlib.contextmanager
def _parent_dir_lock(
    parent: Path, fallback_paths: list[Path]
) -> Iterator[bool]:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    with _thread_key_lock(str(parent)):
        while True:
            if not parent.is_dir():
                parent.mkdir(parents=True, exist_ok=True)
            with contextlib.ExitStack() as stack:
                # Windows cannot lock directories; use sibling lock files.
                fd: int | None = None
                if _fcntl is not None:
                    try:
                        fd = stack.enter_context(_os_fd_lock(parent, dir_flags))
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        if exc.errno not in _DIR_LOCK_FALLBACK_ERRNOS:
                            raise
                if fd is None:
                    for path in fallback_paths:
                        stack.enter_context(_sibling_lock(path))
                    yield False
                    return
                # A previous holder may have removed or replaced the directory
                # while this caller waited; retry on the current one.
                if _is_current_inode(fd, parent, follow_symlinks=True):
                    yield True
                    return


def _thread_held_sets() -> tuple[set[str], set[str]]:
    parents: set[str] | None = getattr(_THREAD_HELD, "parents", None)
    siblings: set[str] | None = getattr(_THREAD_HELD, "siblings", None)
    if parents is None or siblings is None:
        parents, siblings = set(), set()
        _THREAD_HELD.parents = parents
        _THREAD_HELD.siblings = siblings
    return parents, siblings


def _is_subset_covered(
    groups: dict[Path, list[Path]],
    held_parents: set[str],
    held_siblings: set[str],
) -> bool:
    return all(
        str(parent) in held_parents
        or all(str(target) in held_siblings for target in targets)
        for parent, targets in groups.items()
    )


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
        if not target.name or target == target.parent:
            raise ValueError(
                f"artifact_lock cannot lock filesystem root: {target}"
            )
        groups.setdefault(target.parent, []).append(target)
    return groups


@contextlib.contextmanager
def _lock_artifacts(paths: tuple[Path, ...]) -> Iterator[None]:
    groups = _lock_targets(paths)
    held_parents, held_siblings = _thread_held_sets()
    if held_parents or held_siblings:
        if not _is_subset_covered(groups, held_parents, held_siblings):
            raise RuntimeError(
                "Nested artifact_lock cannot acquire additional paths not "
                "held by the outer lock."
            )
        yield
        return
    try:
        with contextlib.ExitStack() as stack:
            for parent in sorted(groups, key=str):
                targets = groups[parent]
                if stack.enter_context(_parent_dir_lock(parent, targets)):
                    held_parents.add(str(parent))
                else:
                    held_siblings.update(str(t) for t in targets)
            yield
    finally:
        held_parents.clear()
        held_siblings.clear()


def artifact_lock(
    *paths: Path | str,
) -> contextlib.AbstractContextManager[None]:
    """Serialize access to one or more artifact paths (files or directories).

    Each path is locked by name in its resolved parent directory, so locking a
    directory serializes against callers that replace it wholesale (such as
    build publish). Acquires ``fcntl.flock`` on each parent directory
    (``O_RDONLY | O_DIRECTORY``) without creating lock files or depending on
    ``TMPDIR``; if directory locking fails with ``EBADF``, ``EOPNOTSUPP``,
    ``ENOTSUP``, ``EINVAL``, or ``ENOSYS`` (for example on NFS/SMB), falls
    back to locking sibling ``.<name>.lock`` files opened with ``O_NOFOLLOW``
    and mode ``0o600``. Without ``fcntl`` (Windows), those sibling lock files
    are locked with ``msvcrt.locking`` instead.

    Symlink targets are resolved before lock acquisition, and locks are
    acquired in sorted canonical order. Subset-reentrant on the same thread:
    nested calls whose targets are already covered by the outer lock are
    no-ops, while nested calls requesting any additional unheld path raise
    ``RuntimeError`` to prevent lock-order deadlocks.
    """
    if not paths:
        raise ValueError("artifact_lock requires at least one path.")
    if _fcntl is None and _msvcrt is None:
        raise RuntimeError(_NO_LOCK_BACKEND_MSG)
    return _lock_artifacts(tuple(Path(p) for p in paths))
