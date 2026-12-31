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

"""Direct flag-off CLI invariant tests.

Verifies that with ``CXAS_EXPERIMENTAL_PROFILES`` unset:
  1. Root and subcommand ``--help`` (``push``, ``pull``, ``init``, ``lint``)
     exit 0, omit all experimental commands/flags/env-var tokens, and import
     zero ``cxas_scrapi.build`` modules.
  2. ``cxas lint --json --app-dir <dir>`` produces valid JSON across all
     bundled ``skill_eval/scenarios/**`` apps and imports zero
     ``cxas_scrapi.build`` modules.
  3. ``cxas build`` and ``cxas package`` exit 2 with the exact opt-in hint on
     stderr and import zero ``cxas_scrapi.build`` modules.
  4. ``cxas push --archive``, ``--deployment``, ``--app-version``, and
     ``--governed-lock`` are rejected by the parser (exit 2) and import zero
     ``cxas_scrapi.build`` modules.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cxas_scrapi.cli import main as cli_main
from cxas_scrapi.utils.feature_flags import ENV_EXPERIMENTAL_PROFILES
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES
from tests.cxas_scrapi.cli.cli_helpers import (
    REPO_ROOT,
    clear_build_modules,
    loaded_build_modules,
)

if TYPE_CHECKING:
    from pathlib import Path

_SCENARIOS_ROOT = REPO_ROOT / "skill_eval" / "scenarios"
_MIN_SCENARIO_APPS = 11
_EXPERIMENTAL_TOKENS: tuple[str, ...] = (
    "--archive",
    "--deployment",
    "--app-version",
    "--governed-lock",
    "--sync-deployments",
    "--template",
    ENV_EXPERIMENTAL_PROFILES,
)
# Root parser already exposes global `--no-input`; subcommands only expose it
# under `CXAS_EXPERIMENTAL_PROFILES`.
_EXPERIMENTAL_SUBCOMMAND_TOKENS: tuple[str, ...] = (
    *_EXPERIMENTAL_TOKENS,
    "--no-input",
)
_EXPERIMENTAL_COMMANDS: tuple[str, ...] = ("build", "package")

_SCENARIO_APP_DIRS: tuple[Path, ...] = tuple(
    sorted(
        p.parent
        for p in _SCENARIOS_ROOT.glob("**/app.*")
        if p.name in APP_CONFIG_FILENAMES
    )
)


def _capture_flag_off_help(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    help_args: list[str],
) -> str:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    clear_build_modules(monkeypatch)
    parser = cli_main.get_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(help_args)
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert loaded_build_modules() == []
    return captured.out


def test_flag_off_root_help_omits_experimental_surface_and_build_imports(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    help_text = _capture_flag_off_help(monkeypatch, capsys, ["--help"])
    for token in _EXPERIMENTAL_TOKENS:
        assert token not in help_text
    lines = [line.lstrip() for line in help_text.splitlines()]
    for cmd in _EXPERIMENTAL_COMMANDS:
        assert f",{cmd}," not in help_text
        assert not any(line.startswith(f"{cmd} ") for line in lines)


@pytest.mark.parametrize(
    "subcommand",
    ["push", "pull", "init", "lint"],
)
def test_flag_off_subcommand_help_omits_experimental_surface_and_build_imports(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    subcommand: str,
) -> None:
    help_text = _capture_flag_off_help(
        monkeypatch, capsys, [subcommand, "--help"]
    )
    for token in (*_EXPERIMENTAL_SUBCOMMAND_TOKENS, *_EXPERIMENTAL_COMMANDS):
        assert token not in help_text


@pytest.mark.parametrize(
    "app_dir",
    _SCENARIO_APP_DIRS,
    ids=[p.relative_to(_SCENARIOS_ROOT).as_posix() for p in _SCENARIO_APP_DIRS],
)
def test_flag_off_lint_json_succeeds_across_bundled_scenarios(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    app_dir: Path,
) -> None:
    assert len(_SCENARIO_APP_DIRS) >= _MIN_SCENARIO_APPS
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    clear_build_modules(monkeypatch)

    parser = cli_main.get_parser()
    args = parser.parse_args(["lint", "--json", "--app-dir", str(app_dir)])
    with pytest.raises(SystemExit) as exc_info:
        args.func(args)

    assert exc_info.value.code in (0, 1)
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, list)
    for finding in payload:
        assert isinstance(finding, dict)
        assert finding.get("rule_id") != "SETUP"
        assert "rule_id" in finding
        assert "severity" in finding
    assert loaded_build_modules() == []


@pytest.mark.parametrize("command", _EXPERIMENTAL_COMMANDS)
def test_flag_off_experimental_commands_emit_opt_in_hint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    clear_build_modules(monkeypatch)

    parser = cli_main.get_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args([command])

    assert exc_info.value.code == 2
    assert capsys.readouterr().err == (
        f"cxas: '{command}' is an experimental command. "
        f"Set {ENV_EXPERIMENTAL_PROFILES}=1 to enable it.\n"
    )
    assert loaded_build_modules() == []


@pytest.mark.parametrize(
    "cli_args",
    [
        pytest.param(["push", "--archive", "bundle.zip"], id="push_archive"),
        pytest.param(
            ["push", "--deployment", "prod-web"], id="push_deployment"
        ),
        pytest.param(
            [
                "push",
                "--app-version",
                "projects/p/locations/us/apps/a/versions/v1",
            ],
            id="push_app_version",
        ),
        pytest.param(["push", "--governed-lock"], id="push_governed_lock"),
        pytest.param(
            ["push", "--sync-deployments"], id="push_sync_deployments"
        ),
        pytest.param(
            ["pull", "my-app", "--sync-deployments"],
            id="pull_sync_deployments",
        ),
        pytest.param(["init", "--template", "multibrand"], id="init_template"),
        pytest.param(["init", "--no-input"], id="init_no_input"),
    ],
)
def test_flag_off_rejects_experimental_flags(
    monkeypatch: pytest.MonkeyPatch,
    cli_args: list[str],
) -> None:
    monkeypatch.delenv(ENV_EXPERIMENTAL_PROFILES, raising=False)
    clear_build_modules(monkeypatch)

    parser = cli_main.get_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(cli_args)

    assert exc_info.value.code == 2
    assert loaded_build_modules() == []
