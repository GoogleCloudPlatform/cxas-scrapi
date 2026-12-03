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

import ast
import concurrent.futures
import contextlib
import multiprocessing
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cxas_scrapi.core import artifact_lock as artifact_lock_mod
from cxas_scrapi.core.artifact_lock import artifact_lock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@pytest.fixture(autouse=True)
def _isolate_lock_tmp(tmp_path: Path) -> Iterator[None]:
    lock_tmp = tmp_path / "_locks"
    lock_tmp.mkdir()
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TMPDIR", str(lock_tmp))
        mp.setattr(tempfile, "tempdir", str(lock_tmp))
        yield


def _hold_lock(
    zip_path: Path, log_path: Path, locked: Any, release: Any
) -> None:
    with artifact_lock(zip_path):
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("CHILD_ENTER\n")
        locked.set()
        assert release.wait(timeout=10.0)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("CHILD_EXIT\n")


@contextlib.contextmanager
def _spawned_lock_holder(
    zip_path: Path, log_path: Path
) -> Iterator[Callable[[], None]]:
    ctx = multiprocessing.get_context("spawn")
    locked, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(
        target=_hold_lock, args=(zip_path, log_path, locked, release)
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


def _imported_internal_modules(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.append(f"{'.' * node.level}{node.module or ''}")
    return [
        n
        for n in names
        if n.startswith((".", "cxas_scrapi.")) or n == "cxas_scrapi"
    ]


def test_artifact_lock_module_imports_nothing_from_cxas_scrapi() -> None:
    assert artifact_lock_mod.__file__ is not None
    tree = ast.parse(
        Path(artifact_lock_mod.__file__).read_text(encoding="utf-8")
    )
    assert _imported_internal_modules(tree) == []


def test_artifact_lock_serializes_across_processes_via_symlink_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    log_path = tmp_path / "lock_events.log"
    acquiring_os, entered = threading.Event(), threading.Event()
    orig_acquire = artifact_lock_mod._acquire_os_lock
    monkeypatch.setattr(
        artifact_lock_mod,
        "_acquire_os_lock",
        lambda fd: (acquiring_os.set(), orig_acquire(fd)),
    )

    def _parent_worker() -> None:
        with artifact_lock(link_dir / "app.zip"):
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write("PARENT_ENTER\n")
            entered.set()

    with (
        _spawned_lock_holder(real_dir / "app.zip", log_path) as release_child,
        concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool,
    ):
        fut = pool.submit(_parent_worker)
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
    assert list(real_dir.iterdir()) == []
    assert any((tmp_path / "_locks").iterdir())


def test_artifact_lock_releases_on_exception(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    zip_path = artifact_dir / "app.zip"

    def _boom() -> None:
        with artifact_lock(zip_path):
            raise RuntimeError("boom inside lock")

    with pytest.raises(RuntimeError, match="boom inside lock"):
        _boom()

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
    with (
        pytest.raises(OSError, match="No supported OS file-locking backend"),
        artifact_lock(tmp_path / "app.zip"),
    ):
        pass
