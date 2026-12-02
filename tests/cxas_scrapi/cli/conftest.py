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

"""Shared pytest fixtures for CLI parity tests against ``5278cea8``."""

from __future__ import annotations

import io
import subprocess
import tarfile
from typing import TYPE_CHECKING

import pytest

from tests.cxas_scrapi.cli.cli_helpers import BASE_COMMIT, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path


def _has_base_commit(git_prefix: tuple[str, ...]) -> bool:
    proc = subprocess.run(
        ["git", *git_prefix, "cat-file", "-e", f"{BASE_COMMIT}^{{commit}}"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    return proc.returncode == 0


def _resolve_oracle_git_prefix(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, ...]:
    """Return git repo flags holding ``BASE_COMMIT`` without mutating ``REPO_ROOT``."""
    repo_prefix = ("-C", str(REPO_ROOT))
    if _has_base_commit(repo_prefix):
        return repo_prefix

    origin = subprocess.run(
        ["git", *repo_prefix, "remote", "get-url", "origin"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    origin_url = origin.stdout.strip()
    if origin.returncode != 0 or not origin_url:
        pytest.fail(
            f"Base commit {BASE_COMMIT} is missing from {REPO_ROOT} and "
            "git remote 'origin' could not be resolved."
        )

    bare_dir = tmp_path_factory.mktemp("oracle_git")
    subprocess.run(
        ["git", "init", "--bare", "--quiet", str(bare_dir)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=True,
    )
    # Use ``--git-dir`` explicitly so bare repos work under
    # ``safe.bareRepository=explicit``.
    bare_prefix = ("--git-dir", str(bare_dir))
    fetch = subprocess.run(
        [
            "git",
            *bare_prefix,
            "fetch",
            "--depth=1",
            origin_url,
            BASE_COMMIT,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if fetch.returncode != 0 or not _has_base_commit(bare_prefix):
        pytest.fail(
            f"Base commit {BASE_COMMIT} is not available in git and could "
            f"not be fetched from {origin_url}: {fetch.stderr.strip()}"
        )
    return bare_prefix


@pytest.fixture(scope="session")
def oracle_src_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Export ``5278cea8``'s ``src/`` tree once per test session."""
    git_prefix = _resolve_oracle_git_prefix(tmp_path_factory)
    proc = subprocess.run(
        ["git", *git_prefix, "archive", BASE_COMMIT, "src"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=True,
    )
    dest = tmp_path_factory.mktemp("oracle_5278cea8")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, filter="data")
        else:
            tf.extractall(dest)
    src_dir = dest / "src"
    assert (src_dir / "cxas_scrapi" / "cli" / "main.py").is_file()
    return src_dir
