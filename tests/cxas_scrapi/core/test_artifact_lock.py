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
import multiprocessing
import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core import artifact_lock as artifact_lock_mod
from cxas_scrapi.core.artifact_lock import artifact_lock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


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


def test_artifact_lock_serializes_across_processes_via_symlink_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    worker_a, worker_b = tmp_path / "worker_a", tmp_path / "worker_b"
    worker_a.mkdir()
    worker_b.mkdir()
    parent_tmp = worker_b if os.name == "posix" else worker_a
    log_path = tmp_path / "lock_events.log"
    acquiring_os, entered = threading.Event(), threading.Event()
    orig_acquire = artifact_lock_mod._acquire_os_lock
    monkeypatch.setattr(
        artifact_lock_mod,
        "_acquire_os_lock",
        lambda fd: (acquiring_os.set(), orig_acquire(fd)),
    )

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
    assert list(artifact_dir.iterdir()) == []


def test_artifact_lock_fails_closed_without_os_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(artifact_lock_mod, "_fcntl", None)
    monkeypatch.setattr(artifact_lock_mod, "_msvcrt", None)
    missing_dir = tmp_path / "uncreated"
    with (
        pytest.raises(OSError, match="No supported OS file-locking backend"),
        artifact_lock(missing_dir / "app.zip"),
    ):
        pass
    assert not missing_dir.exists()
