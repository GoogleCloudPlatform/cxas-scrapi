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
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cxas_scrapi.build import builder, output_fs
from cxas_scrapi.core import artifact_lock as artifact_lock_mod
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


@pytest.mark.skipif(
    os.name != "posix" or artifact_lock_mod._fcntl is None,
    reason="POSIX sibling-lock fallback test",
)
def test_prune_stale_build_outputs_cleans_sibling_locks_and_preserves_user_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fallback sibling locks are cleaned on empty stale profiles; user files stay."""
    real_fcntl = artifact_lock_mod._fcntl
    assert real_fcntl is not None

    def _flock(fd: int, op: int) -> None:
        if op == real_fcntl.LOCK_EX and stat.S_ISDIR(os.fstat(fd).st_mode):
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
        member_dir.mkdir(parents=True)
        (member_dir / BUILD_MARKER_FILE).write_text(
            "cxas-build\n", encoding="utf-8"
        )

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
    assert user_note.read_text(encoding="utf-8") == "keep me\n"

    assert not stale_with_custom.exists()
    assert custom_subdir.is_dir()

    assert not stale_with_symlink.exists()
    assert user_link.is_symlink()
    assert outside_target.read_text(encoding="utf-8") == "precious\n"
