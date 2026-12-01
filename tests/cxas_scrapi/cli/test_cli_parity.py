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
  2. ``cxas --help``, ``cxas lint --json`` across all bundled scenario apps,
     ``cxas pull`` (mocked ``Apps`` client), and ``cxas init`` produce
     byte-identical outputs to ``5278cea8`` and never import
     ``cxas_scrapi.build``.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

_BASE_COMMIT = "5278cea8"
_PROFILES_FLAG = "CXAS_EXPERIMENTAL_PROFILES"
_REPO_ROOT = Path(__file__).resolve().parents[3]
_HEAD_SRC = _REPO_ROOT / "src"
_SCENARIOS_ROOT = _REPO_ROOT / "skill_eval" / "scenarios"
_PULL_APP_NAME = "projects/parity-proj/locations/us/apps/parity-app"

_SCENARIO_APP_DIRS: tuple[Path, ...] = tuple(
    sorted(
        p.parent
        for p in _SCENARIOS_ROOT.glob("**/app.*")
        if p.name in ("app.json", "app.yaml", "app.yml")
    )
)


def _has_base_commit() -> bool:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(_REPO_ROOT),
            "cat-file",
            "-e",
            f"{_BASE_COMMIT}^{{commit}}",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    return proc.returncode == 0


def _collect_tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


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
    env = {k: v for k, v in os.environ.items() if k != _PROFILES_FLAG}
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else str(src_dir)
    )
    env["PYTHONWARNINGS"] = "ignore::FutureWarning"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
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
def oracle_src_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Export ``5278cea8``'s ``src/`` tree once per test module."""
    if not _has_base_commit():
        pytest.skip(f"Base commit {_BASE_COMMIT} is not available in git.")
    proc = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "archive", _BASE_COMMIT, "src"],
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


@pytest.fixture(scope="module")
def scenario_lint_results(
    oracle_src_dir: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Run ``cxas lint --json`` across all 11 scenarios once per codebase."""
    app_args = [str(p) for p in _SCENARIO_APP_DIRS]
    base = _run_cli_isolated(oracle_src_dir, app_args, batch_lint=True)
    head = _run_cli_isolated(_HEAD_SRC, app_args, batch_lint=True)
    assert base.returncode == 0, base.stderr.decode("utf-8", errors="replace")
    assert head.returncode == 0, head.stderr.decode("utf-8", errors="replace")
    return (
        json.loads(base.stdout.decode("utf-8")),
        json.loads(head.stdout.decode("utf-8")),
    )


@pytest.mark.parametrize("cmd", ["build", "package"])
def test_flag_off_experimental_commands_emit_one_line_hint(cmd: str) -> None:
    res = _run_cli_isolated(_HEAD_SRC, [cmd])
    assert res.returncode == 2
    assert res.stdout == b""
    stderr_text = res.stderr.decode("utf-8")
    lines = stderr_text.strip().splitlines()
    assert len(lines) == 1
    assert f"Set {_PROFILES_FLAG}=1 to enable it." in lines[0]
    assert f"'{cmd}'" in lines[0]
    assert "Traceback" not in stderr_text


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


def test_help_byte_identical_to_base(oracle_src_dir: Path) -> None:
    base = _run_cli_isolated(oracle_src_dir, ["--help"])
    head = _run_cli_isolated(_HEAD_SRC, ["--help"])
    assert head.returncode == base.returncode == 0
    assert head.stdout == base.stdout
    assert head.stderr == base.stderr


@pytest.mark.parametrize(
    "app_dir",
    _SCENARIO_APP_DIRS,
    ids=[p.relative_to(_SCENARIOS_ROOT).as_posix() for p in _SCENARIO_APP_DIRS],
)
def test_lint_json_byte_identical_to_base_across_scenarios(
    scenario_lint_results: tuple[
        dict[str, dict[str, Any]], dict[str, dict[str, Any]]
    ],
    app_dir: Path,
) -> None:
    assert len(_SCENARIO_APP_DIRS) == 11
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
    assert _collect_tree_bytes(head_dir) == _collect_tree_bytes(base_dir)
    assert len(_collect_tree_bytes(head_dir)) == 4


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
    assert _collect_tree_bytes(head_dir) == _collect_tree_bytes(base_dir)
    assert len(_collect_tree_bytes(head_dir)) > 0


# ---------------------------------------------------------------------------
# Isolated subprocess harness (invoked via ``python test_cli_parity.py``).
# ---------------------------------------------------------------------------


class _FakeExportResponse:
    def __init__(self, app_content: bytes) -> None:
        self.app_content = app_content


class _FakeLro:
    def __init__(self, app_content: bytes) -> None:
        self._content = app_content

    def result(self) -> _FakeExportResponse:
        return _FakeExportResponse(self._content)


def _install_stub_apps(zip_bytes: bytes) -> None:
    app_mod = importlib.import_module("cxas_scrapi.cli.app")

    class _StubApps:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.creds = None

        def export_app(
            self,
            *,
            app_name: str,
            app_version: str | None = None,
        ) -> _FakeLro:
            del app_name, app_version
            return _FakeLro(zip_bytes)

    app_mod.Apps = _StubApps


def _parse_harness_args(
    argv: list[str],
) -> tuple[Path, Path | None, bool, list[str]]:
    sep = argv.index("--")
    opts, cli_args = argv[:sep], argv[sep + 1 :]
    expect_src: Path | None = None
    pull_zip: Path | None = None
    batch_lint = False
    idx = 0
    while idx < len(opts):
        if opts[idx] == "--expect-src":
            expect_src = Path(opts[idx + 1]).resolve()
            idx += 2
        elif opts[idx] == "--pull-zip":
            pull_zip = Path(opts[idx + 1]).resolve()
            idx += 2
        elif opts[idx] == "--batch-lint":
            batch_lint = True
            idx += 1
        else:
            raise ValueError(f"Unknown harness option: {opts[idx]}")
    if expect_src is None:
        raise ValueError("--expect-src is required")
    return expect_src, pull_zip, batch_lint, cli_args


def _invoke_main_once(main_mod: Any, cli_args: list[str]) -> int:
    sys.argv = ["cxas", *cli_args]
    try:
        main_mod.main()
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (1 if code else 0)
    return 0


def _run_batch_lint(main_mod: Any, app_dirs: list[str]) -> int:
    results: dict[str, dict[str, Any]] = {}
    for app_dir in app_dirs:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            rc = _invoke_main_once(main_mod, ["lint", "--json", app_dir])
        results[app_dir] = {
            "returncode": rc,
            "stdout": out_buf.getvalue(),
            "stderr": err_buf.getvalue(),
        }
    sys.stdout.write(json.dumps(results))
    return 0


def _run_harness(argv: list[str]) -> int:
    expect_src, pull_zip, batch_lint, cli_args = _parse_harness_args(argv)
    main_mod = importlib.import_module("cxas_scrapi.cli.main")
    loaded_from = Path(main_mod.__file__).resolve()
    if not loaded_from.is_relative_to(expect_src):
        sys.stderr.write(
            f"Harness loaded {loaded_from} instead of {expect_src}\n"
        )
        return 98

    if pull_zip is not None:
        _install_stub_apps(pull_zip.read_bytes())

    exit_code = (
        _run_batch_lint(main_mod, cli_args)
        if batch_lint
        else _invoke_main_once(main_mod, cli_args)
    )

    if any(
        name == "cxas_scrapi.build" or name.startswith("cxas_scrapi.build.")
        for name in sys.modules
    ):
        sys.stderr.write("ERROR: cxas_scrapi.build was imported!\n")
        return 99
    return exit_code


if __name__ == "__main__":
    raise SystemExit(_run_harness(sys.argv[1:]))
