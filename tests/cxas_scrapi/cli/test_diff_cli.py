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

"""Offline CLI tests for `cxas diff` (`cxas_scrapi.cli.diff_cli`)."""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import types
import zipfile
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from cxas_scrapi.cli import main as main_cli
from cxas_scrapi.cli.main import get_parser
from cxas_scrapi.cli.utils import LazyCallable

if TYPE_CHECKING:
    from pathlib import Path

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _j(obj: Any) -> str:
    return json.dumps(obj, indent=2) + "\n"


def _write_files(root: Path, files: dict[str, str | bytes]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    return root


def _zip_dir(
    root: Path,
    *,
    prefix: str = "SupportBot",
    overrides: dict[str, str | bytes] | None = None,
) -> bytes:
    entries: dict[str, str | bytes] = {
        f"{prefix}/{p.relative_to(root).as_posix()}": p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }
    for rel, content in (overrides or {}).items():
        entries[f"{prefix}/{rel}"] = content
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _mock_apps_with_zip(
    zip_bytes: bytes,
    *,
    resolved_app: types.SimpleNamespace | None = None,
) -> MagicMock:
    mock_apps = MagicMock()
    mock_apps.creds = None
    mock_op = MagicMock()
    mock_op.result.return_value = types.SimpleNamespace(app_content=zip_bytes)
    mock_apps.export_app.return_value = mock_op
    if resolved_app is not None:
        mock_apps.get_app_by_display_name.return_value = resolved_app
    return mock_apps


def _make_app_pair(
    tmp_path: Path, *, with_drift: bool = True
) -> tuple[Path, Path]:
    py_rel = "tools/lookup/python_function/python_code.py"
    base_files: dict[str, str | bytes] = {
        "app.json": _j(
            {
                "displayName": "SupportBot",
                "rootAgent": "root_agent",
                "variableDeclarations": [
                    {
                        "name": "tier",
                        "schema": {"type": "STRING", "default": "standard"},
                    }
                ],
            }
        ),
        "global_instruction.txt": "Be helpful and concise.\n",
        "agents/root_agent/root_agent.json": _j(
            {
                "displayName": "root_agent",
                "instruction": "agents/root_agent/instruction.txt",
            }
        ),
        "agents/root_agent/instruction.txt": "Greet the user.\n",
        "tools/lookup/lookup.json": _j(
            {
                "displayName": "lookup",
                "pythonFunction": {"name": "lookup", "pythonCode": py_rel},
            }
        ),
        py_rel: (
            "TIMEOUT = 10\n\n"
            "def lookup(order_id: str) -> dict:\n"
            "    return {'id': order_id, 'status': 'open'}\n"
        ),
    }

    remote_files, local_files = dict(base_files), dict(base_files)
    if with_drift:
        remote_files["guardrails/legacy/legacy.json"] = (
            '{"displayName": "legacy"}\n'
        )
        local_files["tools/extra/extra.json"] = '{"displayName": "extra"}\n'
        local_files[py_rel] = (
            "TIMEOUT = 25\n\n"
            "def lookup(order_id: str) -> dict:\n"
            "    return {'id': order_id, 'status': 'closed'}\n\n"
            "def format_reply(status: str) -> str:\n"
            "    return f'Status: {status}'\n"
        )

    return (
        _write_files(tmp_path / "local" / "SupportBot", local_files),
        _write_files(tmp_path / "remote" / "SupportBot", remote_files),
    )


def _run_diff_cli(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    args = get_parser().parse_args(["diff", *argv])
    exit_code = 0
    try:
        args.func(args)
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def test_parser_registers_all_diff_flags_and_defaults() -> None:
    """get_parser() registers `diff` with all 13 options and defaults."""
    parser = get_parser()
    defaults = parser.parse_args(["diff"])
    expected_defaults = {
        "command": "diff",
        "app_dir": ".",
        "to": None,
        "project_id": None,
        "location": None,
        "version_id": None,
        "env_file": None,
        "remote_dir": None,
        "verbose": False,
        "format": "text",
        "output": None,
        "evals": "auto",
        "exclude": [],
        "no_fail": False,
    }
    for attr, val in expected_defaults.items():
        assert getattr(defaults, attr) == val

    parsed = parser.parse_args(
        [
            "diff",
            "--app-dir",
            "my_app",
            "--to",
            "SupportBot",
            "--project-id",
            "proj-1",
            "--location",
            "us",
            "--version-id",
            "v1",
            "--env-file",
            "env.json",
            "--remote-dir",
            "/tmp/remote",
            "-v",
            "--format",
            "json",
            "--output",
            "report.json",
            "--evals",
            "include",
            "--exclude",
            "*.md",
            "--exclude",
            "examples/",
            "--no-fail",
        ]
    )
    expected_parsed = {
        "app_dir": "my_app",
        "to": "SupportBot",
        "project_id": "proj-1",
        "location": "us",
        "version_id": "v1",
        "env_file": "env.json",
        "remote_dir": "/tmp/remote",
        "verbose": True,
        "format": "json",
        "output": "report.json",
        "evals": "include",
        "exclude": ["*.md", "examples/"],
        "no_fail": True,
    }
    for attr, val in expected_parsed.items():
        assert getattr(parsed, attr) == val


def test_diff_help_documents_exit_codes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`cxas diff --help` exits 0 and documents exit codes 0, 1, and 2."""
    with pytest.raises(SystemExit) as exc_info:
        get_parser().parse_args(["diff", "--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    for token in ("--remote-dir", "--no-fail", "0", "1", "2"):
        assert token in help_text


def test_lazy_loading_in_main_and_diff_cli() -> None:
    """diff_cli registration avoids importing heavy diff/CES/rich modules."""
    assert isinstance(main_cli.app_diff, LazyCallable)
    probe = (
        "import argparse, sys\n"
        "from cxas_scrapi.cli.diff_cli import register\n"
        "p = argparse.ArgumentParser()\n"
        "register(p.add_subparsers(), handler=lambda a: None)\n"
        "heavy = [m for m in ('rich', 'google.cloud.ces_v1beta', "
        "'cxas_scrapi.core.diff') if m in sys.modules]\n"
        "assert not heavy, f'Eagerly imported heavy modules: {heavy}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_text_concise_verbose_and_no_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Text mode renders concise summary, -v unified diff, and honors --no-fail."""
    local_dir, remote_dir = _make_app_pair(tmp_path, with_drift=True)
    base_args = ["--app-dir", str(local_dir), "--remote-dir", str(remote_dir)]

    code, out, _ = _run_diff_cli(base_args, capsys)
    assert code == 1
    assert not ANSI_RE.search(out)
    assert "@@" not in out
    for expected in (
        "app.json",
        "tools/lookup/python_function/python_code.py",
        "lookup()",
        "format_reply()",
        "TIMEOUT",
        "tools/extra/extra.json",
        "guardrails/legacy/legacy.json",
    ):
        assert expected in out
    assert "-v" in out or "--verbose" in out

    code_v, out_v, _ = _run_diff_cli([*base_args, "-v", "--no-fail"], capsys)
    assert code_v == 0
    assert "--- remote/tools/lookup/python_function/python_code.py" in out_v
    assert "+++ local/tools/lookup/python_function/python_code.py" in out_v


def test_json_formatter_and_output_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """JSON formatter produces clean, parseable output and --output works."""
    local_dir, remote_dir = _make_app_pair(tmp_path, with_drift=True)
    base = [
        "--app-dir",
        str(local_dir),
        "--remote-dir",
        str(remote_dir),
        "--format",
        "json",
    ]

    code, out, _ = _run_diff_cli(base, capsys)
    assert code == 1
    payload = json.loads(out)
    assert payload["has_drift"] is True
    assert payload["summary"] == {
        "modified": 1,
        "only_in_local": 1,
        "only_in_remote": 1,
        "skipped_eval_files": 0,
    }
    assert "diff" not in payload["modified"][0]

    code_v, out_v, _ = _run_diff_cli([*base, "-v"], capsys)
    assert code_v == 1
    assert "diff" in json.loads(out_v)["modified"][0]

    out_file = tmp_path / "reports" / "diff.json"
    code_o, stdout_o, stderr_o = _run_diff_cli(
        [*base, "--output", str(out_file)], capsys
    )
    assert code_o == 1
    assert out_file.is_file()
    assert json.loads(out_file.read_text(encoding="utf-8"))["has_drift"] is True
    assert str(out_file) in stderr_o
    assert stdout_o == ""
    assert "{" not in stderr_o


def test_rich_markup_safety_with_brackets_in_diffs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bracketed syntax like [0], ['foo'], [/], [bold red] never raises MarkupError."""
    local_dir, remote_dir = _make_app_pair(tmp_path, with_drift=False)
    (local_dir / "tools/lookup/python_function/python_code.py").write_text(
        'ITEMS = ["foo", "[0]", "[/]", "[bold red]unclosed"]\n'
        "def lookup(order_id: str) -> str:\n"
        '    return ITEMS[0] + "[/bold]"\n',
        encoding="utf-8",
    )

    code, out, err = _run_diff_cli(
        ["--app-dir", str(local_dir), "--remote-dir", str(remote_dir), "-v"],
        capsys,
    )
    assert code == 1
    assert "[bold red]unclosed" in out
    assert "MarkupError" not in err


def test_to_full_resource_name_and_version_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Resolves full resource name and --version-id via mocked clients."""
    local_dir, _ = _make_app_pair(tmp_path, with_drift=False)
    remote_zip = _zip_dir(
        local_dir,
        overrides={"global_instruction.txt": "Different remote prompt.\n"},
    )
    app_full = "projects/demo-proj/locations/us/apps/app-123"
    ver_full = f"{app_full}/versions/v1"

    mock_apps = _mock_apps_with_zip(remote_zip)
    mock_versions = MagicMock()
    mock_versions.resolve_version_name.return_value = ver_full

    with (
        patch("cxas_scrapi.core.apps.Apps", return_value=mock_apps) as m_cls,
        patch("cxas_scrapi.core.versions.Versions", return_value=mock_versions),
    ):
        code, out, _ = _run_diff_cli(
            [
                "--app-dir",
                str(local_dir),
                "--to",
                app_full,
                "--version-id",
                "v1",
                "--format",
                "json",
            ],
            capsys,
        )

    assert code == 1
    assert json.loads(out)["has_drift"] is True
    m_cls.assert_called_once_with(project_id="demo-proj", location="us")
    mock_apps.get_app_by_display_name.assert_not_called()
    mock_versions.resolve_version_name.assert_called_once_with("v1")
    assert mock_apps.export_app.call_args.kwargs["app_version"] == ver_full


def test_to_display_name_and_env_var_fallbacks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Display name resolution and CXAS_APP_ID / GCP_PROJECT_ID / CXAS_LOCATION fallbacks."""
    local_dir, _ = _make_app_pair(tmp_path, with_drift=False)
    monkeypatch.setenv("CXAS_APP_ID", "SupportBot")
    monkeypatch.setenv("GCP_PROJECT_ID", "env-proj")
    monkeypatch.setenv("CXAS_LOCATION", "us")

    mock_apps = _mock_apps_with_zip(
        _zip_dir(local_dir),
        resolved_app=types.SimpleNamespace(
            name="projects/env-proj/locations/us/apps/resolved-id",
            display_name="SupportBot",
        ),
    )
    with patch("cxas_scrapi.core.apps.Apps", return_value=mock_apps) as m_cls:
        code, out, _ = _run_diff_cli(["--app-dir", str(local_dir)], capsys)

    assert code == 0
    assert "NO DRIFT" in out
    m_cls.assert_called_once_with(project_id="env-proj", location="us")
    mock_apps.get_app_by_display_name.assert_called_once_with("SupportBot")

    # --remote-dir still works offline even when CXAS_APP_ID is exported
    clean_local, clean_remote = _make_app_pair(
        tmp_path / "offline_with_env", with_drift=False
    )
    code_off, out_off, _ = _run_diff_cli(
        ["--app-dir", str(clean_local), "--remote-dir", str(clean_remote)],
        capsys,
    )
    assert code_off == 0
    assert "NO DRIFT" in out_off


def test_error_conditions_return_exit_code_2_to_stderr(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All invalid arguments, mutual exclusions, and runtime errors exit 2."""
    for var in (
        "CXAS_APP_ID",
        "GCP_PROJECT_ID",
        "GOOGLE_CLOUD_PROJECT",
        "CXAS_LOCATION",
    ):
        monkeypatch.delenv(var, raising=False)

    local_dir, remote_dir = _make_app_pair(tmp_path, with_drift=False)
    bad_invocations = [
        ["--app-dir", str(local_dir)],
        [
            "--app-dir",
            str(local_dir),
            "--remote-dir",
            str(remote_dir),
            "--to",
            "SupportBot",
        ],
        [
            "--app-dir",
            str(local_dir),
            "--remote-dir",
            str(remote_dir),
            "--version-id",
            "v1",
        ],
        [
            "--app-dir",
            str(local_dir),
            "--remote-dir",
            str(remote_dir),
            "--env-file",
            str(tmp_path / "missing.json"),
        ],
        ["--app-dir", str(local_dir), "--to", "projects/p/locations/us"],
    ]
    for argv in bad_invocations:
        code, _, err = _run_diff_cli(argv, capsys)
        assert code == 2, f"Expected exit 2 for {argv}"
        assert err.strip()

    mock_apps = MagicMock()
    mock_apps.get_app_by_display_name.return_value = None
    with patch("cxas_scrapi.core.apps.Apps", return_value=mock_apps):
        code, _, err = _run_diff_cli(
            [
                "--app-dir",
                str(local_dir),
                "--to",
                "MissingBot",
                "--project-id",
                "demo-proj",
                "--location",
                "us",
            ],
            capsys,
        )
    assert code == 2
    assert "MissingBot" in err


def test_empty_remote_dir_does_not_fall_through_to_live_gcp(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit --remote-dir '' exits 2 and never touches live GCP even with CXAS_APP_ID."""
    local_dir, _ = _make_app_pair(tmp_path, with_drift=False)
    monkeypatch.setenv("CXAS_APP_ID", "projects/p/locations/us/apps/fake")

    with patch("cxas_scrapi.core.apps.Apps") as mock_apps_cls:
        for empty_val in ("", "   "):
            code, _, err = _run_diff_cli(
                ["--app-dir", str(local_dir), "--remote-dir", empty_val],
                capsys,
            )
            assert code == 2
            assert "remote-dir" in err.lower()
        mock_apps_cls.assert_not_called()


def test_tilde_expansion_in_app_dir(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Literal '~/...' expands cleanly via --app-dir."""
    monkeypatch.setenv("HOME", str(tmp_path))
    _, remote_dir = _make_app_pair(tmp_path, with_drift=False)

    code, out, _ = _run_diff_cli(
        ["--app-dir", "~/local/SupportBot", "--remote-dir", str(remote_dir)],
        capsys,
    )
    assert code == 0
    assert "NO DRIFT" in out
