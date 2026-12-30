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

"""Per-artifact thread and OS file locking tests."""

from __future__ import annotations

import concurrent.futures
import contextlib
import errno
import multiprocessing
import os
import re
import stat
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core import artifact_lock as artifact_lock_mod
from cxas_scrapi.core.artifact_lock import artifact_lock, sibling_lock_path

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_FALLBACK_ERRNO_PARAMS = [
    pytest.param(code, id=name.lower())
    for name in ("EBADF", "EOPNOTSUPP", "ENOTSUP", "EINVAL", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
]


def _hold_lock(
    zip_path: Path, log_path: Path, tmpdir: Path, locked: Any, release: Any
) -> None:
    os.environ["TMPDIR"] = str(tmpdir)
    tempfile.tempdir = None
    assert Path(tempfile.gettempdir()).resolve() == tmpdir.resolve()
    with artifact_lock(zip_path):
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("CHILD_ENTER\n")
        locked.set()
        assert release.wait(timeout=10.0)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("CHILD_EXIT\n")


@contextlib.contextmanager
def _spawned_lock_holder(
    zip_path: Path, log_path: Path, tmpdir: Path
) -> Iterator[Callable[[], None]]:
    ctx = multiprocessing.get_context("spawn")
    locked, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(
        target=_hold_lock, args=(zip_path, log_path, tmpdir, locked, release)
    )
    proc.start()
    try:
        assert locked.wait(timeout=10.0), f"child exitcode={proc.exitcode}"

        def _release() -> None:
            release.set()
            proc.join(timeout=10.0)
            assert proc.exitcode == 0

        yield _release
    finally:
        if proc.is_alive():
            release.set()
            proc.join(timeout=2.0)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5.0)


def _parent_acquire(
    zip_path: Path,
    log_path: Path,
    expected_tmp: Path,
    entered: threading.Event,
) -> None:
    assert Path(tempfile.gettempdir()).resolve() == expected_tmp.resolve()
    with artifact_lock(zip_path):
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("PARENT_ENTER\n")
        entered.set()


def test_artifact_lock_serializes_across_processes_distinct_tmpdirs_and_symlink_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    worker_a, worker_b = tmp_path / "worker_a", tmp_path / "worker_b"
    worker_a.mkdir()
    worker_b.mkdir()
    parent_tmp = worker_b
    log_path = tmp_path / "lock_events.log"
    acquiring_os, entered = threading.Event(), threading.Event()
    orig_flock_ex = artifact_lock_mod._flock_ex

    def _hook(fd: int) -> None:
        acquiring_os.set()
        orig_flock_ex(fd)

    monkeypatch.setattr(artifact_lock_mod, "_flock_ex", _hook)

    with (
        _spawned_lock_holder(
            real_dir / "app.zip", log_path, worker_a
        ) as release_child,
        concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool,
    ):
        monkeypatch.setenv("TMPDIR", str(parent_tmp))
        monkeypatch.setattr(tempfile, "tempdir", None)
        fut = pool.submit(
            _parent_acquire, link_dir / "app.zip", log_path, parent_tmp, entered
        )
        assert acquiring_os.wait(timeout=5.0)
        assert not entered.wait(timeout=0.05)
        release_child()
        fut.result(timeout=10.0)

    assert entered.is_set()
    assert log_path.read_text(encoding="utf-8").splitlines() == [
        "CHILD_ENTER",
        "CHILD_EXIT",
        "PARENT_ENTER",
    ]
    if os.name == "posix":
        assert list(real_dir.iterdir()) == []
        assert list(worker_a.iterdir()) == []
        assert list(worker_b.iterdir()) == []


@pytest.mark.skipif(
    os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root read-only directory test",
)
def test_artifact_lock_succeeds_on_read_only_directory(tmp_path: Path) -> None:
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    ro_dir.chmod(0o555)
    try:
        with artifact_lock(ro_dir / "app.zip"):
            assert list(ro_dir.iterdir()) == []
    finally:
        ro_dir.chmod(0o755)


def test_artifact_lock_releases_on_exception(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    zip_path = artifact_dir / "app.zip"
    with (
        pytest.raises(RuntimeError, match="boom inside lock"),
        artifact_lock(zip_path),
    ):
        raise RuntimeError("boom inside lock")

    def _reacquire() -> bool:
        with artifact_lock(zip_path):
            return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(_reacquire).result(timeout=5.0)
    if os.name == "posix":
        assert list(artifact_dir.iterdir()) == []


def test_artifact_lock_fails_closed_without_os_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(artifact_lock_mod, "_fcntl", None)
    missing_dir = tmp_path / "uncreated"
    with (
        pytest.raises(RuntimeError, match="fcntl"),
        artifact_lock(missing_dir / "app.zip"),
    ):
        pass
    assert not missing_dir.exists()


def _try_nonblocking_dir_flock(directory: Path) -> bool:
    fcntl_mod = artifact_lock_mod._fcntl
    assert fcntl_mod is not None
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
        fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX directory flock semantics test",
)
def test_artifact_lock_symlinked_archive_locks_both_parents(
    tmp_path: Path,
) -> None:
    link_dir, other_dir = tmp_path / "dir_a", tmp_path / "other_dir"
    link_dir.mkdir()
    other_dir.mkdir()
    target = other_dir / "release.zip"
    target.write_bytes(b"zip")
    symlink_zip = link_dir / "latest.zip"
    symlink_zip.symlink_to(target)
    started, acquired = threading.Event(), threading.Event()

    def _lock_sibling() -> None:
        started.set()
        with artifact_lock(link_dir / "other.zip"):
            acquired.set()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        with artifact_lock(symlink_zip):
            assert not _try_nonblocking_dir_flock(link_dir)
            assert not _try_nonblocking_dir_flock(other_dir)
            fut = pool.submit(_lock_sibling)
            assert started.wait(timeout=5.0)
            assert not acquired.wait(timeout=0.05)
        fut.result(timeout=5.0)
    assert acquired.is_set()
    assert _try_nonblocking_dir_flock(other_dir)


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX directory flock semantics test",
)
def test_artifact_lock_symlinked_related_descriptor_locks_both_parents(
    tmp_path: Path,
) -> None:
    link_dir, other_dir = tmp_path / "dir_a", tmp_path / "other_dir"
    link_dir.mkdir()
    other_dir.mkdir()
    zip_path = link_dir / "release.zip"
    zip_path.write_bytes(b"zip")
    target_desc = other_dir / "release.artifact.json"
    target_desc.write_text("{}", encoding="utf-8")
    symlink_desc = link_dir / "release.artifact.json"
    symlink_desc.symlink_to(target_desc)

    with artifact_lock(zip_path, symlink_desc):
        assert not _try_nonblocking_dir_flock(link_dir)
        assert not _try_nonblocking_dir_flock(other_dir)
    assert _try_nonblocking_dir_flock(link_dir)
    assert _try_nonblocking_dir_flock(other_dir)


def test_artifact_lock_creates_missing_nested_parent(tmp_path: Path) -> None:
    nested_zip = tmp_path / "nested" / "missing" / "app.zip"
    assert not nested_zip.parent.exists()
    with artifact_lock(nested_zip):
        if os.name == "posix":
            assert nested_zip.parent.is_dir()
            assert list(nested_zip.parent.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX parent dir lock test")
def test_artifact_lock_raises_when_parent_is_regular_file(
    tmp_path: Path,
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(FileExistsError), artifact_lock(blocker / "app.zip"):
        pass


def _patch_dir_flock_error(monkeypatch: pytest.MonkeyPatch, err_no: int) -> Any:
    real_fcntl = artifact_lock_mod._fcntl
    assert real_fcntl is not None

    def _flock(fd: int, op: int) -> None:
        if op == real_fcntl.LOCK_EX and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(err_no, os.strerror(err_no))
        real_fcntl.flock(fd, op)

    monkeypatch.setattr(
        artifact_lock_mod,
        "_fcntl",
        SimpleNamespace(
            LOCK_EX=real_fcntl.LOCK_EX,
            LOCK_UN=real_fcntl.LOCK_UN,
            flock=_flock,
        ),
    )
    return real_fcntl


def _try_nonblocking_file_flock(lock_file: Path, real_fcntl: Any) -> bool:
    fd = os.open(lock_file, os.O_RDWR)
    try:
        real_fcntl.flock(fd, real_fcntl.LOCK_EX | real_fcntl.LOCK_NB)
        real_fcntl.flock(fd, real_fcntl.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX directory flock fallback test",
)
@pytest.mark.parametrize("fallback_errno", _FALLBACK_ERRNO_PARAMS)
def test_artifact_lock_posix_dir_flock_fallback_on_fallback_errnos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback_errno: int
) -> None:
    real_fcntl = _patch_dir_flock_error(monkeypatch, fallback_errno)
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    zip_path = artifact_dir / "app.zip"
    lock_file = artifact_dir / ".app.zip.lock"

    with artifact_lock(zip_path):
        assert lock_file.is_file()
        assert stat.S_IMODE(lock_file.stat().st_mode) & 0o077 == 0
        assert not _try_nonblocking_file_flock(lock_file, real_fcntl)
    assert _try_nonblocking_file_flock(lock_file, real_fcntl)


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX directory flock fallback test",
)
@pytest.mark.parametrize(
    "fatal_errno",
    [errno.ENOLCK, errno.EACCES],
    ids=["enolck", "eacces"],
)
def test_artifact_lock_posix_dir_flock_does_not_fallback_on_enolck_or_eacces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fatal_errno: int
) -> None:
    _patch_dir_flock_error(monkeypatch, fatal_errno)
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    with (
        pytest.raises(
            OSError, match=re.escape(os.strerror(fatal_errno))
        ) as exc_info,
        artifact_lock(artifact_dir / "app.zip"),
    ):
        pass
    assert exc_info.value.errno == fatal_errno
    assert list(artifact_dir.iterdir()) == []


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX directory flock fallback test",
)
def test_artifact_lock_posix_fallback_rejects_symlink_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_dir_flock_error(monkeypatch, errno.EBADF)
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    zip_path = artifact_dir / "app.zip"
    lock_file = artifact_dir / ".app.zip.lock"
    victim = tmp_path / "victim.txt"
    lock_file.symlink_to(victim)
    with (
        pytest.raises(OSError, match=r"(?i)symbolic link|symlink|loop"),
        artifact_lock(zip_path),
    ):
        pass
    assert not victim.exists()


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX directory flock fallback test",
)
def test_artifact_lock_body_ebadf_does_not_trigger_fallback(
    tmp_path: Path,
) -> None:
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    zip_path = artifact_dir / "app.zip"

    with (
        pytest.raises(OSError, match="body error") as exc_info,
        artifact_lock(zip_path),
    ):
        raise OSError(errno.EBADF, "body error")

    assert exc_info.value.errno == errno.EBADF
    assert list(artifact_dir.iterdir()) == []
    assert _try_nonblocking_dir_flock(artifact_dir)


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX directory flock fallback test",
)
@pytest.mark.parametrize(
    "same_dir", [False, True], ids=["cross_dir", "same_dir"]
)
def test_artifact_lock_posix_fallback_on_symlinked_archive_uses_target_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_dir: bool
) -> None:
    real_fcntl = _patch_dir_flock_error(monkeypatch, errno.EBADF)
    link_dir = tmp_path / "dir_a"
    link_dir.mkdir()
    target_dir = link_dir if same_dir else (tmp_path / "other_dir")
    target_dir.mkdir(exist_ok=True)
    target = target_dir / "release.zip"
    target.write_bytes(b"zip")
    symlink_zip = link_dir / "latest.zip"
    symlink_zip.symlink_to(target)

    target_lock = target_dir / ".release.zip.lock"
    link_lock = link_dir / ".latest.zip.lock"
    with artifact_lock(symlink_zip):
        assert target_lock.is_file()
        assert not _try_nonblocking_file_flock(target_lock, real_fcntl)
        if same_dir:
            assert not link_lock.exists()
        else:
            assert link_lock.is_file()
            assert not _try_nonblocking_file_flock(link_lock, real_fcntl)
            assert not (target_dir / ".latest.zip.lock").exists()

    assert _try_nonblocking_file_flock(target_lock, real_fcntl)
    if not same_dir:
        assert _try_nonblocking_file_flock(link_lock, real_fcntl)


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX flock fallback",
)
def test_fallback_locks_resolved_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _patch_dir_flock_error(monkeypatch, errno.EOPNOTSUPP)
    release = tmp_path / "release"
    release.mkdir()
    descriptor = release / "prod.artifact.json"
    descriptor.write_text("{}", encoding="utf-8")
    alias = tmp_path / "copy.artifact.json"
    alias.symlink_to(descriptor)
    shared = release / ".prod.artifact.json.lock"
    shared.touch()
    for archive, sidecar in (
        (release / "prod.zip", descriptor),
        (tmp_path / "copy.zip", alias),
    ):
        with artifact_lock(archive, sidecar):
            assert not _try_nonblocking_file_flock(shared, backend)


def test_artifact_lock_requires_at_least_one_path() -> None:
    with pytest.raises(ValueError, match="at least one path"):
        artifact_lock()


def test_artifact_lock_and_sibling_lock_path_reject_filesystem_root(
    tmp_path: Path,
) -> None:
    root = Path(tmp_path.anchor)
    assert sibling_lock_path(tmp_path / "app.zip") == tmp_path / ".app.zip.lock"
    with pytest.raises(ValueError, match="filesystem root"):
        sibling_lock_path(root)
    with (
        pytest.raises(ValueError, match="filesystem root"),
        artifact_lock(root),
    ):
        pass
    if os.name == "posix":
        root_link = tmp_path / "root_link"
        root_link.symlink_to(root)
        with (
            pytest.raises(ValueError, match="filesystem root"),
            artifact_lock(root_link),
        ):
            pass


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX flock semantics test",
)
@pytest.mark.parametrize(
    "use_sibling_fallback", [False, True], ids=["dir_lock", "sibling_fallback"]
)
def test_artifact_lock_subset_reentrancy_and_unheld_path_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_sibling_fallback: bool,
) -> None:
    real_fcntl = (
        _patch_dir_flock_error(monkeypatch, errno.EBADF)
        if use_sibling_fallback
        else artifact_lock_mod._fcntl
    )
    assert real_fcntl is not None
    dir_a, dir_b = tmp_path / "dir_a", tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    zip_a, desc_a = dir_a / "app.zip", dir_a / "app.artifact.json"
    unheld = (
        dir_a / "other.zip" if use_sibling_fallback else dir_b / "other.zip"
    )

    def _lock_is_free() -> bool:
        if use_sibling_fallback:
            return _try_nonblocking_file_flock(
                dir_a / ".app.zip.lock", real_fcntl
            )
        return _try_nonblocking_dir_flock(dir_a)

    with artifact_lock(zip_a, desc_a):
        # Covered subset re-entry is a no-op and keeps the outer lock held.
        with artifact_lock(zip_a):
            pass
        assert not _lock_is_free()

        # Requesting an unheld path (same dir under sibling lock, or new dir)
        # fails closed without releasing the outer lock.
        with (
            pytest.raises(RuntimeError, match="Nested artifact_lock"),
            artifact_lock(unheld),
        ):
            pass
        with (
            pytest.raises(RuntimeError, match="Nested artifact_lock"),
            artifact_lock(dir_b / "other.zip"),
        ):
            pass
        assert not _lock_is_free()

    assert _lock_is_free()


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX symlink and flock semantics test",
)
def test_parent_dir_lock_symlinked_parent_does_not_spin(
    tmp_path: Path,
) -> None:
    """Locking through a symlinked parent directory matches the real inode."""
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)

    with artifact_lock_mod._parent_dir_lock(link_dir, [link_dir / "app.zip"]):
        assert not _try_nonblocking_dir_flock(real_dir)

    assert _try_nonblocking_dir_flock(real_dir)

    # A FileNotFoundError raised by the locked body propagates once without
    # triggering the parent-recreation retry loop.
    body_runs = 0

    def _enter_and_raise() -> None:
        nonlocal body_runs
        with artifact_lock_mod._parent_dir_lock(
            link_dir, [link_dir / "app.zip"]
        ):
            body_runs += 1
            raise FileNotFoundError("body_missing")

    with pytest.raises(FileNotFoundError, match="body_missing"):
        _enter_and_raise()
    assert body_runs == 1
    assert _try_nonblocking_dir_flock(real_dir)
