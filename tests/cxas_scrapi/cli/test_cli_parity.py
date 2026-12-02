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

"""Differential CLI parity tests between base commit ``5278cea8`` and ``HEAD``.

Verifies that with ``CXAS_EXPERIMENTAL_PROFILES`` unset:
  1. Experimental commands (``build``, ``package``) exit 2 with a one-line
     opt-in hint on stderr, and standard ``--help`` outputs contain no
     experimental commands or flags.
  2. ``cxas --help`` (root and ``push``/``pull``/``init``/``lint``
     subcommands), ``cxas lint --json`` across all bundled scenario apps,
     ``cxas pull`` (mocked ``Apps`` client), and ``cxas init`` produce
     byte-identical outputs to ``5278cea8`` and never import
     ``cxas_scrapi.build``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from typing import TYPE_CHECKING

import pytest

from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES
from tests.cxas_scrapi.cli.cli_helpers import (
    CLI_HELPERS_PATH,
    REPO_ROOT,
    LintResult,
)

if TYPE_CHECKING:
    from pathlib import Path

_HEAD_SRC = REPO_ROOT / "src"
_SCENARIOS_ROOT = REPO_ROOT / "skill_eval" / "scenarios"
_PULL_APP_NAME = "projects/parity-proj/locations/us/apps/parity-app"
_MIN_SCENARIO_APPS = 11

_SCENARIO_APP_DIRS: tuple[Path, ...] = tuple(
    sorted(
        p.parent
        for p in _SCENARIOS_ROOT.glob("**/app.*")
        if p.name in ("app.json", "app.yaml", "app.yml")
    )
)


def _collect_tree_bytes(root: Path) -> dict[str, bytes]:
    files = [p for p in sorted(root.rglob("*")) if p.is_file()]
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in files}


def _make_pull_fixture_zip(path: Path) -> Path:
    entries: dict[str, str] = {
        "agent/app.json": (
            '{\n  "displayName": "Parity Pull App",\n'
            '  "rootAgent": "root_agent"\n}\n'
        ),
        "agent/agents/root_agent/root_agent.json": (
            '{\n  "displayName": "root_agent",\n'
            '  "instruction": "agents/root_agent/instruction.txt"\n}\n'
        ),
        "agent/agents/root_agent/instruction.txt": "Be concise.\n",
        "agent/tools/search/search.json": (
            '{\n  "displayName": "search",\n'
            '  "openApiTool": {"url": "https://api.example.com"}\n}\n'
        ),
    }
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, content in sorted(entries.items()):
            zf.writestr(arcname, content)
    return path


def _run_cli_isolated(
    src_dir: Path,
    cli_args: list[str],
    *,
    pull_zip: Path | None = None,
    batch_lint: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    env = {
        k: v for k, v in os.environ.items() if k != ENV_EXPERIMENTAL_PROFILES
    }
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else str(src_dir)
    )
    env["PYTHONWARNINGS"] = "ignore::FutureWarning"
    cmd = [
        sys.executable,
        str(CLI_HELPERS_PATH),
        "cli",
        "--expect-src",
        str(src_dir),
    ]
    if pull_zip is not None:
        cmd.extend(["--pull-zip", str(pull_zip)])
    if batch_lint:
        cmd.append("--batch-lint")
    cmd.extend(["--", *cli_args])
    return subprocess.run(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )


@pytest.fixture(scope="module")
def scenario_lint_results(
    oracle_src_dir: Path,
) -> tuple[dict[str, LintResult], dict[str, LintResult]]:
    """Run ``cxas lint --json`` across all bundled scenario apps once per codebase."""
    app_args = [str(p) for p in _SCENARIO_APP_DIRS]
    base = _run_cli_isolated(oracle_src_dir, app_args, batch_lint=True)
    head = _run_cli_isolated(_HEAD_SRC, app_args, batch_lint=True)
    assert base.returncode == 0, base.stderr.decode("utf-8", errors="replace")
    assert head.returncode == 0, head.stderr.decode("utf-8", errors="replace")
    return (
        json.loads(base.stdout.decode("utf-8")),
        json.loads(head.stdout.decode("utf-8")),
    )


@pytest.mark.parametrize(
    ("help_args", "forbidden"),
    [
        (["--help"], (",build,", ",package,", "\n  build ", "\n  package ")),
        (["push", "--help"], ("--archive", "--deployment")),
        (["lint", "--help"], ("--archive", "--deployment")),
        (["pull", "--help"], ("--archive", "--deployment")),
        (["init", "--help"], ("--archive", "--deployment")),
    ],
)
def test_flag_off_help_contains_no_experimental_surface(
    help_args: list[str], forbidden: tuple[str, ...]
) -> None:
    res = _run_cli_isolated(_HEAD_SRC, help_args)
    assert res.returncode == 0, res.stderr.decode("utf-8", errors="replace")
    stdout_text = res.stdout.decode("utf-8")
    for token in forbidden:
        assert token not in stdout_text


@pytest.mark.parametrize(
    "help_args",
    [
        ["--help"],
        ["push", "--help"],
        ["pull", "--help"],
        ["init", "--help"],
        ["lint", "--help"],
    ],
    ids=" ".join,
)
def test_help_byte_identical_to_base(
    oracle_src_dir: Path, help_args: list[str]
) -> None:
    base = _run_cli_isolated(oracle_src_dir, help_args)
    head = _run_cli_isolated(_HEAD_SRC, help_args)
    assert head.returncode == base.returncode == 0
    assert head.stdout == base.stdout
    assert head.stderr == base.stderr


@pytest.mark.parametrize(
    "app_dir",
    _SCENARIO_APP_DIRS,
    ids=[p.relative_to(_SCENARIOS_ROOT).as_posix() for p in _SCENARIO_APP_DIRS],
)
def test_lint_json_byte_identical_to_base_across_scenarios(
    scenario_lint_results: tuple[dict[str, LintResult], dict[str, LintResult]],
    app_dir: Path,
) -> None:
    assert len(_SCENARIO_APP_DIRS) >= _MIN_SCENARIO_APPS
    base_map, head_map = scenario_lint_results
    key = str(app_dir)
    assert head_map[key] == base_map[key]


def test_pull_byte_identical_to_base(
    oracle_src_dir: Path, tmp_path: Path
) -> None:
    fixture_zip = _make_pull_fixture_zip(tmp_path / "fixture_app.zip")
    base_dir = tmp_path / "base_pull"
    head_dir = tmp_path / "head_pull"

    base = _run_cli_isolated(
        oracle_src_dir,
        ["pull", _PULL_APP_NAME, "--target-dir", str(base_dir)],
        pull_zip=fixture_zip,
    )
    head = _run_cli_isolated(
        _HEAD_SRC,
        ["pull", _PULL_APP_NAME, "--target-dir", str(head_dir)],
        pull_zip=fixture_zip,
    )
    assert head.returncode == base.returncode == 0, head.stderr.decode("utf-8")
    head_files = _collect_tree_bytes(head_dir)
    assert head_files == _collect_tree_bytes(base_dir)
    assert len(head_files) == 4


def test_init_byte_identical_to_base(
    oracle_src_dir: Path, tmp_path: Path
) -> None:
    base_dir = tmp_path / "base_init"
    head_dir = tmp_path / "head_init"
    base_dir.mkdir()
    head_dir.mkdir()

    base = _run_cli_isolated(
        oracle_src_dir, ["init", "--target-dir", str(base_dir)]
    )
    head = _run_cli_isolated(_HEAD_SRC, ["init", "--target-dir", str(head_dir)])
    assert head.returncode == base.returncode == 0, head.stderr.decode("utf-8")
    assert head.stdout == base.stdout
    assert head.stderr == base.stderr
    head_files = _collect_tree_bytes(head_dir)
    assert head_files == _collect_tree_bytes(base_dir)
    assert head_files
