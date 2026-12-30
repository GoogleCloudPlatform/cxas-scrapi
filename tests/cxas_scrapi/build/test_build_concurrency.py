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

"""Concurrency, locking, and rollback tests for ``cxas build``."""

from __future__ import annotations

import concurrent.futures
import contextlib
import errno
import hashlib
import multiprocessing
import os
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cxas_scrapi.build import builder, output_fs
from cxas_scrapi.core import artifact_lock as artifact_lock_mod
from cxas_scrapi.core.artifact_lock import sibling_lock_path
from cxas_scrapi.core.contracts import (
    BUILD_MARKER_FILE,
    ArtifactDescriptor,
    artifact_descriptor_path,
)
from tests.cxas_scrapi.build.dist_fixtures import make_distribution_workspace
from tests.cxas_scrapi.build_fixtures import make_build_workspace


def test_build_all_distributions_prune_preserves_concurrent_temp_and_backup_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pruning stale build dirs must never delete live staging or backup dirs."""
    ws = make_distribution_workspace(tmp_path)
    out_root = tmp_path / "dist"
    builder.build_all(
        ws.core, ws.manifests, out_root, "prod", package_zip=False
    )

    # 1. Live .tmp-* staging dirs survive a concurrent build's prune pass.
    staged_ready, allow_commit = threading.Event(), threading.Event()
    role = threading.local()
    orig_commit = builder._commit_staged_targets

    def _pause_commit(
        staged_items: Any,
        swapped: Any,
        dedupe_root: Path | None,
        staged_zips: Any,
    ) -> None:
        if getattr(role, "name", "") == "staged_builder":
            staged_ready.set()
            assert allow_commit.wait(timeout=5.0)
        orig_commit(staged_items, swapped, dedupe_root, staged_zips)

    monkeypatch.setattr(builder, "_commit_staged_targets", _pause_commit)

    def _run_staged_builder() -> list[Any]:
        role.name = "staged_builder"
        return builder.build_all(
            ws.core, ws.manifests, out_root, "prod", package_zip=False
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        worker_fut = pool.submit(_run_staged_builder)
        assert staged_ready.wait(timeout=5.0)
        role.name = "pruning_builder"
        builder.build_all(
            ws.core, ws.manifests, out_root, "prod", package_zip=False
        )
        allow_commit.set()
        assert len(worker_fut.result(timeout=5.0)) == 2

    # 2. Live .bak-* swap backup dirs survive prune during publish rollback.
    monkeypatch.undo()
    builder.build_all(ws.core, ws.manifests, out_root, "prod", package_zip=True)
    r1_web_text = (
        out_root / "profile_1" / "web" / "global_instruction.txt"
    ).read_text(encoding="utf-8")

    bak_live, allow_fail = threading.Event(), threading.Event()

    def _pause_then_fail_publish(
        _staged_items: Any,
        _staged_zips: Any,
        _dedupe_root: Path,
        _prior_artifacts: set[str],
    ) -> None:
        bak_live.set()
        assert allow_fail.wait(timeout=5.0)
        raise RuntimeError("simulated publish failure")

    monkeypatch.setattr(
        builder, "commit_distribution_zips", _pause_then_fail_publish
    )

    def _run_failing_publish() -> None:
        with contextlib.suppress(RuntimeError):
            builder.build_all(
                ws.core, ws.manifests, out_root, "prod", package_zip=True
            )

    pub_worker = threading.Thread(target=_run_failing_publish)
    pub_worker.start()
    assert bak_live.wait(timeout=5.0)
    output_fs.prune_stale_build_outputs(
        out_root,
        {
            (out_root / "profile_1" / "web").resolve(),
            (out_root / "profile_1" / "api").resolve(),
        },
    )
    allow_fail.set()
    pub_worker.join(timeout=5.0)
    assert not pub_worker.is_alive()
    assert (
        out_root / "profile_1" / "web" / "global_instruction.txt"
    ).read_text(encoding="utf-8") == r1_web_text
    assert (out_root / "profile_1" / "api" / "app.json").is_file()


def test_concurrent_build_all_on_fresh_out_root_handles_dir_creation_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent builds targeting an uncreated out_root must not fail with EEXIST."""
    ws = make_distribution_workspace(tmp_path)
    out_root = tmp_path / "fresh_dist"
    barrier = threading.Barrier(2)
    orig_mkdir = Path.mkdir

    def _synchronized_mkdir(
        self: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        if self == out_root and not exist_ok:
            barrier.wait(timeout=5.0)
        orig_mkdir(self, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", _synchronized_mkdir)

    def _run() -> list[Any]:
        return builder.build_all(
            ws.core, ws.manifests, out_root, "prod", package_zip=True
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1, f2 = pool.submit(_run), pool.submit(_run)
        r1, r2 = f1.result(timeout=15.0), f2.result(timeout=15.0)

    assert len(r1) == 2
    assert len(r2) == 2
    assert (out_root / "profile_1.zip").is_file()


def test_build_all_multi_brand_publish_failure_rolls_back_earlier_brand_zips(
    tmp_path: Path,
) -> None:
    """A failure publishing a later brand must roll back earlier brand ZIPs too."""
    ws = make_build_workspace(tmp_path)
    ws.w("global_instruction.txt", "Release 1 for @@profile.display_name@@\n")
    ws.env_prod(
        namespace="acme-prod",
        distributions={
            brand: {
                "app_id": f"${{namespace}}-{brand}",
                "manifests": [
                    f"manifests/profiles/{brand}/identity.yaml",
                    f"manifests/profiles/{brand}/channel_policy.yaml",
                ],
                "deployments": {
                    "app": {
                        "deployment_id": f"dep-{brand}-app",
                        "channel": "DIGITAL_APP",
                        "modality": "TEXT",
                    }
                },
            }
            for brand in ("profile_1", "profile_2")
        },
    )
    out_root = tmp_path / "dist"
    builder.build_all(ws.core, ws.manifests, out_root, "prod", package_zip=True)
    r1_zip = out_root / "profile_1.zip"
    r1_desc = artifact_descriptor_path(r1_zip)
    r1_sha = hashlib.sha256(r1_zip.read_bytes()).hexdigest()
    r1_text = (
        out_root / "profile_1" / "app" / "global_instruction.txt"
    ).read_text(encoding="utf-8")

    # Mutate core for R2 and make profile_2.zip fail during publish via symlink.
    ws.w("global_instruction.txt", "Release 2 for @@profile.display_name@@\n")
    p2_zip = out_root / "profile_2.zip"
    p2_zip.unlink()
    p2_zip.symlink_to(tmp_path / "blocked_target.zip")

    with pytest.raises(builder.BuildError):
        builder.build_all(
            ws.core, ws.manifests, out_root, "prod", package_zip=True
        )

    assert (
        out_root / "profile_1" / "app" / "global_instruction.txt"
    ).read_text(encoding="utf-8") == r1_text
    assert hashlib.sha256(r1_zip.read_bytes()).hexdigest() == r1_sha
    assert ArtifactDescriptor.load_json(r1_desc).zip_sha256 == r1_sha


def test_prune_stale_build_outputs_locks_each_removed_stale_member_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pruning locks each stale member dir individually, even for removed profiles."""
    out_root = tmp_path / "dist"
    active_dir = out_root / "profile_1" / "web"
    stale_dir = out_root / "removed_profile" / "web"
    for member_dir in (active_dir, stale_dir):
        member_dir.mkdir(parents=True)
        (member_dir / BUILD_MARKER_FILE).write_text(
            "cxas-build\n", encoding="utf-8"
        )

    locked: list[tuple[Path, ...]] = []
    real_lock = output_fs.artifact_lock

    @contextlib.contextmanager
    def _record_lock(*paths: Path | str) -> Any:
        locked.append(tuple(Path(p) for p in paths))
        with real_lock(*paths):
            yield

    monkeypatch.setattr(output_fs, "artifact_lock", _record_lock)
    output_fs.prune_stale_build_outputs(out_root, {active_dir.resolve()})

    assert locked == [(stale_dir,)]
    assert active_dir.is_dir()
    assert not stale_dir.exists()
    assert not (out_root / "removed_profile").exists()


def _force_sibling_lock_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> list[int]:
    """Force POSIX ``artifact_lock`` to use sibling ``.<name>.lock`` files."""
    real_fcntl = artifact_lock_mod._fcntl
    assert real_fcntl is not None
    fallbacks: list[int] = []

    def _flock(fd: int, op: int) -> None:
        if op == real_fcntl.LOCK_EX and stat.S_ISDIR(os.fstat(fd).st_mode):
            fallbacks.append(fd)
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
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
    return fallbacks


def _seed_build_member_dir(member_dir: Path) -> None:
    member_dir.mkdir(parents=True)
    (member_dir / BUILD_MARKER_FILE).write_text(
        "cxas-build\n", encoding="utf-8"
    )


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX sibling-lock fallback test",
)
def test_prune_stale_build_outputs_cleans_sibling_locks_and_preserves_user_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback sibling locks are cleaned on empty stale profiles; user files stay."""
    _force_sibling_lock_fallback(monkeypatch)

    out_root = tmp_path / "dist"
    active_dir = out_root / "active_profile" / "web"
    stale_only = out_root / "removed_profile" / "web"
    stale_with_file = out_root / "keep_file_profile" / "web"
    stale_with_custom = out_root / "keep_dir_profile" / "web"
    stale_with_symlink = out_root / "keep_link_profile" / "web"
    for member_dir in (
        active_dir,
        stale_only,
        stale_with_file,
        stale_with_custom,
        stale_with_symlink,
    ):
        _seed_build_member_dir(member_dir)

    user_note = stale_with_file.parent / "notes.txt"
    user_note.write_text("keep me\n", encoding="utf-8")
    custom_subdir = stale_with_custom.parent / "custom_dir"
    custom_subdir.mkdir()
    outside_target = tmp_path / "outside.txt"
    outside_target.write_text("precious\n", encoding="utf-8")
    user_link = stale_with_symlink.parent / "extra.link"
    user_link.symlink_to(outside_target)

    output_fs.prune_stale_build_outputs(out_root, {active_dir.resolve()})

    assert active_dir.is_dir()
    assert not stale_only.exists()
    assert not (out_root / "removed_profile").exists()

    assert not stale_with_file.exists()
    assert not sibling_lock_path(stale_with_file).exists()
    assert user_note.read_text(encoding="utf-8") == "keep me\n"

    assert not stale_with_custom.exists()
    assert not sibling_lock_path(stale_with_custom).exists()
    assert custom_subdir.is_dir()

    assert not stale_with_symlink.exists()
    assert not sibling_lock_path(stale_with_symlink).exists()
    assert user_link.is_symlink()
    assert outside_target.read_text(encoding="utf-8") == "precious\n"


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX sibling-lock fallback test",
)
def test_incremental_channel_pruning_cleans_sibling_locks_and_removes_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-build pruning unlinks dropped member locks immediately so profile rmdir succeeds."""
    fallbacks = _force_sibling_lock_fallback(monkeypatch)

    out_root = tmp_path / "dist"
    keep_web = out_root / "keep_profile" / "web"
    p1_web = out_root / "profile_1" / "web"
    p1_api = out_root / "profile_1" / "api"
    guarded_web = out_root / "guarded_profile" / "web"
    guarded_api = out_root / "guarded_profile" / "api"
    for member_dir in (keep_web, p1_web, p1_api, guarded_web, guarded_api):
        _seed_build_member_dir(member_dir)

    guarded_profile = out_root / "guarded_profile"
    user_note = guarded_profile / "notes.txt"
    user_note.write_text("keep me\n", encoding="utf-8")
    custom_dir = guarded_profile / "custom_dir"
    custom_dir.mkdir()
    outside_target = tmp_path / "outside.txt"
    outside_target.write_text("precious\n", encoding="utf-8")
    user_link = guarded_profile / "extra.link"
    user_link.symlink_to(outside_target)

    # Build 1: drop ``api`` while ``web`` remains active.
    output_fs.prune_stale_build_outputs(
        out_root,
        {keep_web.resolve(), p1_web.resolve(), guarded_web.resolve()},
    )
    assert len(fallbacks) >= 2
    assert not p1_api.exists()
    assert not sibling_lock_path(p1_api).exists()
    assert p1_web.is_dir()
    assert not guarded_api.exists()
    assert not sibling_lock_path(guarded_api).exists()
    assert guarded_web.is_dir()

    # Build 2: drop ``web`` too; ``profile_1`` becomes empty and is removed,
    # while ``guarded_profile`` preserves user files, custom dirs, and symlinks.
    before_build2 = len(fallbacks)
    output_fs.prune_stale_build_outputs(out_root, {keep_web.resolve()})
    assert len(fallbacks) >= before_build2 + 2
    assert keep_web.is_dir()
    assert not p1_web.exists()
    assert not sibling_lock_path(p1_web).exists()
    assert not (out_root / "profile_1").exists()

    assert not guarded_web.exists()
    assert not sibling_lock_path(guarded_web).exists()
    assert guarded_profile.is_dir()
    assert user_note.read_text(encoding="utf-8") == "keep me\n"
    assert custom_dir.is_dir()
    assert user_link.is_symlink()
    assert outside_target.read_text(encoding="utf-8") == "precious\n"


def _hold_member_lock_worker(
    member_dir: Path,
    use_sibling_fallback: bool,
    entering: Any,
    acquired: Any,
    release: Any,
) -> None:
    """Subprocess worker that holds ``artifact_lock(member_dir)`` until signaled."""
    if use_sibling_fallback:
        real_open_lock = artifact_lock_mod._os_fd_lock

        def _fallback_open_lock(
            path: Path, flags: int, mode: int = 0o777
        ) -> Any:
            if flags & getattr(os, "O_DIRECTORY", 0):
                raise OSError(errno.EBADF, "simulated NFS directory flock")
            return real_open_lock(path, flags, mode)

        artifact_lock_mod._os_fd_lock = _fallback_open_lock  # type: ignore[assignment]

    entering.set()
    with artifact_lock_mod.artifact_lock(member_dir):
        acquired.set()
        assert release.wait(timeout=15.0)


def _wait_until_pid_blocked_in_flock(pid: int | None, timeout: float) -> None:
    proc_locks = Path("/proc/locks")
    if pid is None or not proc_locks.is_file():
        time.sleep(0.05)
        return
    deadline = time.monotonic() + timeout
    token = f" {pid} "
    while time.monotonic() < deadline:
        if any(
            "->" in line and token in line
            for line in proc_locks.read_text(encoding="utf-8").splitlines()
        ):
            return
        time.sleep(0.01)
    raise AssertionError(f"Process {pid} did not block on flock in time")


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX cross-process flock semantics test",
)
@pytest.mark.parametrize(
    "use_sibling_fallback",
    [False, True],
    ids=["dir_lock", "sibling_fallback"],
)
def test_prune_profile_dir_preserves_mutual_exclusion_across_waiters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_sibling_fallback: bool,
) -> None:
    """Unlinking a sibling lock or rmdiring an empty profile dir must not allow
    a waiting locker and a new locker to hold ``artifact_lock`` simultaneously."""
    if use_sibling_fallback:
        _force_sibling_lock_fallback(monkeypatch)

    out_root = tmp_path / "dist"
    member_dir = out_root / "brand" / "web"
    _seed_build_member_dir(member_dir)

    ctx = multiprocessing.get_context("spawn")
    b_entering, b_acquired, b_release = ctx.Event(), ctx.Event(), ctx.Event()
    c_entering, c_acquired, c_release = ctx.Event(), ctx.Event(), ctx.Event()
    proc_b = ctx.Process(
        target=_hold_member_lock_worker,
        args=(
            member_dir,
            use_sibling_fallback,
            b_entering,
            b_acquired,
            b_release,
        ),
    )
    proc_c = ctx.Process(
        target=_hold_member_lock_worker,
        args=(
            member_dir,
            use_sibling_fallback,
            c_entering,
            c_acquired,
            c_release,
        ),
    )
    real_remove = output_fs._remove_stale_dir

    def _remove_with_waiting_process(path: Path, *, rmtree: bool) -> bool:
        if rmtree:
            proc_b.start()
            assert b_entering.wait(timeout=10.0)
            _wait_until_pid_blocked_in_flock(proc_b.pid, timeout=10.0)
            assert not b_acquired.is_set()
        return real_remove(path, rmtree=rmtree)

    monkeypatch.setattr(
        output_fs, "_remove_stale_dir", _remove_with_waiting_process
    )

    try:
        output_fs.prune_stale_build_outputs(out_root, set())
        assert b_acquired.wait(timeout=10.0), "Waiter B never acquired lock"

        proc_c.start()
        assert c_entering.wait(timeout=10.0)
        assert not c_acquired.wait(timeout=0.3), (
            "Concurrent locker C acquired lock while waiter B still held it"
        )
        assert proc_b.is_alive()

        b_release.set()
        proc_b.join(timeout=10.0)
        assert proc_b.exitcode == 0

        assert c_acquired.wait(timeout=10.0), (
            "Concurrent locker C never acquired lock after B released it"
        )
        c_release.set()
        proc_c.join(timeout=10.0)
        assert proc_c.exitcode == 0
    finally:
        b_release.set()
        c_release.set()
        for proc in (proc_b, proc_c):
            if proc.is_alive():
                proc.join(timeout=10.0)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=5.0)
