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

"""Offline unit tests for hybrid workflow skill scripts and hooks."""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import types
from typing import Any
from unittest import mock

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
_FOUNDRY_SCRIPTS = (
    _REPO_ROOT / ".agents" / "skills" / "cxas-agent-foundry" / "scripts"
)
_GATE_CHECK = _FOUNDRY_SCRIPTS / "gate-check.py"
_SELF_STEERING_DIR = (
    _REPO_ROOT / ".agents" / "skills" / "cxas-self-steering-agent"
)
_SAMPLE_APP = _SELF_STEERING_DIR / "resources" / "sample-agent"
_CHECK_TOOL_VISIBILITY = (
    _SELF_STEERING_DIR / "scripts" / "check_tool_visibility.py"
)
_COMPILE_DELIVERABLES = (
    _REPO_ROOT
    / ".agents"
    / "skills"
    / "cxas-cuj-report-generator"
    / "compile_deliverables.py"
)

_PLUMBING_TOOLS = frozenset(
    {
        "end_session",
        "execute_live_agent_handover",
        "graceful_end_session",
        "load_task",
        "open_playbook",
        "set_next_agent_actions",
    }
)

_CLEAN_VOICE_YAML = """subintent_id: check_balance
subintent_name: Check Account Balance
parent_cuj: Billing
description: User asks for current account balance.
turns:
  - speaker: Agent
    text: "Hello, thanks for calling Cymbal. How can I help you today?"
  - speaker: User
    text: "Can you check my balance?"
  - speaker: Agent
    text: "Of course, may I have your last name?"
  - speaker: User
    text: "Smith."
  - speaker: Agent
    text: "Thanks, let me check that for you."
    tool_call:
      name: get_balance
      payload:
        last_name: Smith
      response:
        result: success
        balance: forty two dollars
  - speaker: Agent
    text: "Thank you for waiting. Your current balance is forty two dollars. Can I help with anything else?"
  - speaker: User
    text: "Thanks, that is all."
  - speaker: Agent
    text: "You are welcome. Thank you for calling and have a great day."
    tool_call:
      name: end_session
      payload:
        session_escalated: false
      response:
        result: success
"""

_CHAT_DIGITS_YAML = """subintent_id: check_order
subintent_name: Check Order Status
parent_cuj: Orders
description: User asks about order 12345.
turns:
  - speaker: Agent
    text: "Hi! Welcome to Cymbal chat support. How can I help?"
  - speaker: User
    text: "Where is order 12345?"
  - speaker: Agent
    text: "Let me look that up for you. May I confirm your last name?"
  - speaker: User
    text: "Lee"
  - speaker: Agent
    text: "Order #12345 ships on 2026-12-22 for $42.50."
    tool_call:
      name: lookup_order
      payload:
        order_id: "12345"
      response:
        status: SHIPPED
  - speaker: User
    text: "Got it, thanks!"
  - speaker: Agent
    text: "Happy to help! Have a great day."
    tool_call:
      name: end_session
      payload:
        session_escalated: false
      response:
        result: success
"""

_NEEDS_HOOK_TOOLS = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="bash and jq are required for hook script tests",
)
_NEEDS_ZIP = pytest.mark.skipif(
    shutil.which("zip") is None,
    reason="zip is required for compile_deliverables tests",
)


def _load_gate_check() -> Any:
    scripts_str = str(_FOUNDRY_SCRIPTS)
    if scripts_str not in sys.path:
        sys.path.insert(0, scripts_str)
    spec = importlib.util.spec_from_file_location("gate_check", _GATE_CHECK)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _flag_value(cmd: list[str], flag: str) -> str | None:
    if flag in cmd:
        return cmd[cmd.index(flag) + 1]
    return None


def _run_ctv(
    app_dir: pathlib.Path,
    extra_args: tuple[str, ...] = (),
    cwd: pathlib.Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(_CHECK_TOOL_VISIBILITY),
            str(app_dir),
            *extra_args,
        ],
        capture_output=True,
        text=True,
        cwd=str(cwd or app_dir.parent),
        check=False,
    )


def _setup_hook_workspace(
    tmp_path: pathlib.Path,
    *,
    nested: bool = True,
    with_venv: bool = True,
    subdirs: tuple[str, ...] = ("cymbal",),
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    ws = tmp_path / "ws"
    proj = ws / "myproj"
    if nested:
        for sub in subdirs:
            inner = proj / "cxas_app" / sub
            inner.mkdir(parents=True)
            (inner / "app.json").write_text(
                '{"displayName": "cymbal"}\n', encoding="utf-8"
            )
    else:
        proj.mkdir(parents=True)
        (proj / "app.json").write_text(
            '{"displayName": "cymbal"}\n', encoding="utf-8"
        )

    (proj / "gecx-config.json").write_text(
        json.dumps(
            {
                "gcp_project_id": "test-proj",
                "location": "us",
                "deployed_app_id": "app-123",
                "app_dir": "cxas_app/",
            }
        ),
        encoding="utf-8",
    )
    (ws / ".active-project").write_text("myproj\n", encoding="utf-8")

    dst_scripts = ws / ".agents" / "skills" / "cxas-agent-foundry" / "scripts"
    shutil.copytree(_FOUNDRY_SCRIPTS, dst_scripts)

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir(exist_ok=True)
    log_file = tmp_path / "cxas_calls.log"
    template = f"""#!/bin/bash
echo "SOURCE=__SRC__ ARGS=$*" >> {str(log_file)!r}
if [ "$1" = "lint" ]; then
  if [ "$FAKE_LINT_MODE" = "fail" ]; then
    echo '[{{"severity":"error","file":"tools/x.py","line":1,"rule_id":"T011","message":"bad default"}}]'
    exit 1
  fi
  echo '[]'
  exit 0
elif [ "$1" = "pull" ]; then
  td=""
  prev=""
  for a in "$@"; do
    if [ "$prev" = "--target-dir" ]; then td="$a"; break; fi
    prev="$a"
  done
  mkdir -p "$td/cymbal"
  if [ "$FAKE_PULL_MODE" = "drift" ]; then
    echo '{{"displayName": "REMOTE_CHANGED"}}' > "$td/cymbal/app.json"
  else
    echo '{{"displayName": "cymbal"}}' > "$td/cymbal/app.json"
  fi
  exit 0
fi
exit 0
"""
    path_cxas = fake_bin / "cxas"
    path_cxas.write_text(template.replace("__SRC__", "PATH"), encoding="utf-8")
    path_cxas.chmod(0o755)

    if with_venv:
        venv_bin = ws / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        venv_cxas = venv_bin / "cxas"
        venv_cxas.write_text(
            template.replace("__SRC__", "VENV"), encoding="utf-8"
        )
        venv_cxas.chmod(0o755)

    return ws, fake_bin, log_file


def _run_hook(
    ws: pathlib.Path,
    fake_bin: pathlib.Path,
    hook_name: str,
    payload: dict[str, Any],
    *,
    lint_mode: str = "pass",
    pull_mode: str = "same",
) -> subprocess.CompletedProcess[str]:
    hook = (
        ws
        / ".agents"
        / "skills"
        / "cxas-agent-foundry"
        / "scripts"
        / "hooks"
        / hook_name
    )
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "FAKE_LINT_MODE": lint_mode,
        "FAKE_PULL_MODE": pull_mode,
    }
    return subprocess.run(
        ["bash", str(hook)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=str(ws),
        env=env,
        check=False,
    )


def _run_compile(
    transcripts_dir: pathlib.Path,
    scratch_dir: pathlib.Path,
    outputs_dir: pathlib.Path,
    *,
    extra_args: tuple[str, ...] = (),
    cwd: pathlib.Path,
    relative: bool = False,
) -> subprocess.CompletedProcess[str]:
    def _fmt(path: pathlib.Path) -> str:
        return os.path.relpath(path, cwd) if relative else str(path)

    return subprocess.run(
        [
            sys.executable,
            str(_COMPILE_DELIVERABLES),
            "--transcripts_dir",
            _fmt(transcripts_dir),
            "--scratch_dir",
            _fmt(scratch_dir),
            "--outputs_dir",
            _fmt(outputs_dir),
            *extra_args,
        ],
        capture_output=True,
        text=True,
        cwd=str(cwd),
        check=False,
    )


# --- check_tool_visibility.py ---


def test_check_tool_visibility_flags_agent_action_return_key(
    tmp_path: pathlib.Path,
) -> None:
    """Domain tools returning prose key 'agent_action' are rejected."""
    app_dir = tmp_path / "app"
    shutil.copytree(_SAMPLE_APP, app_dir)
    target = next(
        p
        for p in sorted(
            (app_dir / "tools").glob("*/python_function/python_code.py")
        )
        if p.parents[1].name not in _PLUMBING_TOOLS
    )
    code = target.read_text(encoding="utf-8")
    assert "return {" in code
    target.write_text(
        code.replace("return {", 'return {"agent_action": "say hi", ', 1),
        encoding="utf-8",
    )

    result = _run_ctv(app_dir, cwd=tmp_path)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "agent_action" in output


def test_check_tool_visibility_flags_tool_inside_delivery_style(
    tmp_path: pathlib.Path,
) -> None:
    """Naming a tool inside <delivery_style> is rejected by NO_TOOL_BLOCKS."""
    app_dir = tmp_path / "app"
    shutil.copytree(_SAMPLE_APP, app_dir)
    instr = next((app_dir / "agents").glob("*/instruction.txt"))
    text = instr.read_text(encoding="utf-8")
    bad_block = "\n<delivery_style>\nUse {@TOOL: open_playbook} warmly.\n</delivery_style>\n"
    instr.write_text(
        text.replace("</constraints>", "</constraints>" + bad_block, 1),
        encoding="utf-8",
    )

    result = _run_ctv(app_dir, cwd=tmp_path)
    assert result.returncode != 0
    assert "delivery_style" in (result.stdout + result.stderr)


@pytest.mark.parametrize(
    "extra_args",
    [
        (),
        ("--state", '{"_session":{"modality":"TEXT"}}'),
        ("--state", '{"_session":{"modality":"VOICE"}}'),
    ],
)
def test_check_tool_visibility_allows_clean_guarded_delivery_style(
    tmp_path: pathlib.Path,
    extra_args: tuple[str, ...],
) -> None:
    """Clean _session.modality-guarded <delivery_style> passes all states."""
    app_dir = tmp_path / "app"
    shutil.copytree(_SAMPLE_APP, app_dir)
    instr = next((app_dir / "agents").glob("*/instruction.txt"))
    text = instr.read_text(encoding="utf-8")
    block = (
        "\n<delivery_style>\n"
        '{{% if _session is defined and _session.modality == "VOICE" %}}\n'
        "Use warm, concise spoken turns.\n"
        "{{% else %}}\n"
        "No audio tags, no IPA, no fillers, no ALL-CAPS emphasis.\n"
        "{{% endif %}}\n"
        "</delivery_style>\n"
    )
    instr.write_text(
        text.replace("</constraints>", "</constraints>" + block, 1),
        encoding="utf-8",
    )

    result = _run_ctv(app_dir, extra_args=extra_args, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


# --- gate-check.py ---


def _invoke_gate1(
    proj_dir: pathlib.Path,
    *,
    app_dir_cfg: str | None = "cxas_app/",
    env_ref: str | None = None,
    allow_protected: bool = False,
) -> tuple[Any, list[list[str]]]:
    gate_check = _load_gate_check()
    cfg: dict[str, Any] = {
        "_project_dir": str(proj_dir),
        "gcp_project_id": "p",
        "location": "us",
    }
    if app_dir_cfg is not None:
        cfg["app_dir"] = app_dir_cfg

    resolved_env = (
        types.SimpleNamespace(
            app_dir=None,
            env_file=None,
            source_path=proj_dir / "dev.yaml",
        )
        if env_ref is not None
        else None
    )
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> mock.Mock:
        calls.append([str(c) for c in cmd])
        return mock.Mock(returncode=0, stdout="", stderr="")

    with mock.patch("subprocess.run", side_effect=_fake_run):
        res = gate_check.gate1_pull_lint_push(
            config=cfg,
            app_name="projects/p/locations/us/apps/a",
            skip_push=False,
            allow_protected=allow_protected,
            env_ref=env_ref,
            resolved_env=resolved_env,
        )
    return res, calls


def test_gate_check_preserves_flat_app_layout(tmp_path: pathlib.Path) -> None:
    """Flat cxas_app/app.json keeps passing cxas_app to every step."""
    (tmp_path / "cxas_app").mkdir()
    (tmp_path / "cxas_app" / "app.json").write_text("{}", encoding="utf-8")

    res, calls = _invoke_gate1(tmp_path)
    assert res.passed
    summary = [
        (
            c[1],
            pathlib.Path(
                _flag_value(c, "--app-dir")
                or _flag_value(c, "--target-dir")
                or ""
            ).name,
        )
        for c in calls
    ]
    assert summary == [
        ("pull", "cxas_app"),
        ("lint", "cxas_app"),
        ("push", "cxas_app"),
        ("pull", "cxas_app"),
        ("lint", "cxas_app"),
    ]


def test_gate_check_resolves_nested_inner_app_dir(
    tmp_path: pathlib.Path,
) -> None:
    """Nested layout sends inner app folder to lint/push and outer to pull."""
    for sub in ("zeta_app", "alpha_app"):
        (tmp_path / "cxas_app" / sub).mkdir(parents=True)
        (tmp_path / "cxas_app" / sub / "app.json").write_text(
            "{}", encoding="utf-8"
        )

    res, calls = _invoke_gate1(tmp_path)
    assert res.passed
    summary = [
        (
            c[1],
            pathlib.Path(
                _flag_value(c, "--app-dir")
                or _flag_value(c, "--target-dir")
                or ""
            ).name,
        )
        for c in calls
    ]
    assert summary == [
        ("pull", "cxas_app"),
        ("lint", "alpha_app"),
        ("push", "alpha_app"),
        ("pull", "cxas_app"),
        ("lint", "alpha_app"),
    ]


@pytest.mark.parametrize(
    ("app_dir_cfg", "expect_push_app_dir"),
    [(None, True), ("cxas_app/", False)],
)
def test_gate_check_nested_env_mode(
    tmp_path: pathlib.Path,
    app_dir_cfg: str | None,
    expect_push_app_dir: bool,
) -> None:
    """--env mode passes inner app_dir only when not configured in config/env."""
    inner = tmp_path / "cxas_app" / "my_app"
    inner.mkdir(parents=True)
    (inner / "app.json").write_text("{}", encoding="utf-8")

    res, calls = _invoke_gate1(
        tmp_path, app_dir_cfg=app_dir_cfg, env_ref="dev", allow_protected=True
    )
    assert res.passed
    lint_cmd = calls[1]
    push_cmd = calls[2]
    assert _flag_value(lint_cmd, "--app-dir") == str(inner)
    assert "--allow-protected" in push_cmd
    if expect_push_app_dir:
        assert _flag_value(push_cmd, "--app-dir") == str(inner)
    else:
        assert _flag_value(push_cmd, "--app-dir") is None


# --- pre-agent-push-lint.sh & pre-agent-push.sh ---


@_NEEDS_HOOK_TOOLS
def test_pre_agent_push_lint_blocks_failures_and_resolves_app_dir(
    tmp_path: pathlib.Path,
) -> None:
    """Lint hook blocks errors for Claude/Gemini and resolves nested app dirs."""
    ws, fake_bin, log_file = _setup_hook_workspace(
        tmp_path, subdirs=("zeta", "alpha")
    )
    alpha = ws / "myproj" / "cxas_app" / "alpha"
    outer = ws / "myproj" / "cxas_app"

    # Non-push pass-through
    r_np = _run_hook(
        ws,
        fake_bin,
        "pre-agent-push-lint.sh",
        {"tool_input": {"command": "ls"}},
    )
    assert r_np.returncode == 0
    assert r_np.stdout.strip() == "{}"
    assert not log_file.exists()

    # Lint failure blocks (Claude) and prefers .venv/bin/cxas
    r_fail = _run_hook(
        ws,
        fake_bin,
        "pre-agent-push-lint.sh",
        {"tool_input": {"command": f"cxas push --app-dir {alpha}"}},
        lint_mode="fail",
    )
    assert r_fail.returncode == 0
    assert '"deny"' in r_fail.stdout
    assert "SOURCE=VENV" in log_file.read_text(encoding="utf-8")

    # Lint failure blocks (Gemini)
    r_gem = _run_hook(
        ws,
        fake_bin,
        "pre-agent-push-lint.sh",
        {"arguments": {"command": f"cxas push --app-dir {alpha}"}},
        lint_mode="fail",
    )
    assert r_gem.returncode == 0
    assert '"block"' in r_gem.stdout

    # Omitted --app-dir deterministically picks first sorted nested app
    log_file.unlink()
    r_auto = _run_hook(
        ws,
        fake_bin,
        "pre-agent-push-lint.sh",
        {"tool_input": {"command": "cxas push --to app-123"}},
    )
    assert r_auto.stdout.strip() == "{}"
    assert f"--app-dir {alpha}" in log_file.read_text(encoding="utf-8")

    # Explicit outer --app-dir drills down to inner app directory
    log_file.unlink()
    r_outer = _run_hook(
        ws,
        fake_bin,
        "pre-agent-push-lint.sh",
        {"tool_input": {"command": f"cxas push --app-dir {outer}"}},
    )
    assert r_outer.stdout.strip() == "{}"
    assert f"--app-dir {alpha}" in log_file.read_text(encoding="utf-8")


@_NEEDS_HOOK_TOOLS
def test_pre_agent_push_lint_flat_fallback(tmp_path: pathlib.Path) -> None:
    """Projects without cxas_app/ fall back to project_dir and PATH cxas."""
    ws, fake_bin, log_file = _setup_hook_workspace(
        tmp_path, nested=False, with_venv=False
    )
    proj = ws / "myproj"

    res = _run_hook(
        ws,
        fake_bin,
        "pre-agent-push-lint.sh",
        {"tool_input": {"command": "cxas push --to app-123"}},
    )
    assert res.returncode == 0
    assert res.stdout.strip() == "{}"
    logged = log_file.read_text(encoding="utf-8")
    assert "SOURCE=PATH" in logged
    assert f"--app-dir {proj}" in logged


@_NEEDS_HOOK_TOOLS
def test_hooks_handle_missing_active_project(tmp_path: pathlib.Path) -> None:
    """Hooks exit 0 when no active project is configured instead of aborting."""
    ws, fake_bin, _ = _setup_hook_workspace(
        tmp_path, nested=False, with_venv=False
    )
    shutil.rmtree(ws / "myproj")
    (ws / ".active-project").unlink()

    for hook_name in ("pre-agent-push-lint.sh", "pre-agent-push.sh"):
        r_claude = _run_hook(
            ws,
            fake_bin,
            hook_name,
            {"tool_input": {"command": "cxas push --to app-123"}},
        )
        assert r_claude.returncode == 0, hook_name
        assert r_claude.stdout.strip() == "{}"
        r_gemini = _run_hook(
            ws,
            fake_bin,
            hook_name,
            {"arguments": {"command": "cxas push --to app-123"}},
        )
        assert r_gemini.returncode == 0, hook_name
        assert '"allow"' in r_gemini.stdout


@_NEEDS_HOOK_TOOLS
def test_pre_agent_push_drift_and_overwrite_flag(
    tmp_path: pathlib.Path,
) -> None:
    """Drift blocks by default and skips only on exact --overwrite flag."""
    ws, fake_bin, _ = _setup_hook_workspace(tmp_path)

    # Drift blocks (Claude & Gemini)
    assert (
        '"deny"'
        in _run_hook(
            ws,
            fake_bin,
            "pre-agent-push.sh",
            {"tool_input": {"command": "cxas push --to app-123"}},
            pull_mode="drift",
        ).stdout
    )
    assert (
        '"block"'
        in _run_hook(
            ws,
            fake_bin,
            "pre-agent-push.sh",
            {"arguments": {"command": "cxas push --to app-123"}},
            pull_mode="drift",
        ).stdout
    )

    # Prefix flag must NOT skip drift check
    assert (
        '"deny"'
        in _run_hook(
            ws,
            fake_bin,
            "pre-agent-push.sh",
            {
                "tool_input": {
                    "command": "cxas push --to app-123 --overwrite-other"
                }
            },
            pull_mode="drift",
        ).stdout
    )

    # Exact --overwrite skips drift check (Claude & Gemini)
    assert (
        _run_hook(
            ws,
            fake_bin,
            "pre-agent-push.sh",
            {"tool_input": {"command": "cxas push --to app-123 --overwrite"}},
            pull_mode="drift",
        ).stdout.strip()
        == "{}"
    )
    assert (
        '"allow"'
        in _run_hook(
            ws,
            fake_bin,
            "pre-agent-push.sh",
            {"arguments": {"command": "cxas push --to app-123 --overwrite"}},
            pull_mode="drift",
        ).stdout
    )

    # No drift allows
    assert (
        _run_hook(
            ws,
            fake_bin,
            "pre-agent-push.sh",
            {"tool_input": {"command": "cxas push --to app-123"}},
            pull_mode="same",
        ).stdout.strip()
        == "{}"
    )

    # Mismatched --to emits warning
    assert (
        "WARNING"
        in _run_hook(
            ws,
            fake_bin,
            "pre-agent-push.sh",
            {"tool_input": {"command": "cxas push --to wrong-app"}},
            pull_mode="drift",
        ).stdout
    )


# --- compile_deliverables.py ---


@_NEEDS_ZIP
def test_compile_deliverables_voice_default_preserves_strict_gate(
    tmp_path: pathlib.Path,
) -> None:
    """Default --channel voice aborts on digits and passes on clean .yml."""
    bad = tmp_path / "bad"
    (bad / "t").mkdir(parents=True)
    (bad / "t" / "order.yaml").write_text(_CHAT_DIGITS_YAML, encoding="utf-8")
    r_bad = _run_compile(bad / "t", bad / "s", bad / "o", cwd=bad)
    assert r_bad.returncode == 1

    good = tmp_path / "good"
    (good / "t").mkdir(parents=True)
    (good / "t" / "balance.yml").write_text(_CLEAN_VOICE_YAML, encoding="utf-8")
    r_good = _run_compile(good / "t", good / "s", good / "o", cwd=good)
    assert r_good.returncode == 0, r_good.stdout + r_good.stderr
    html = (good / "o" / "gecx_customer_report.html").read_text(
        encoding="utf-8"
    )
    assert "Dining Service" not in html
    assert (
        good
        / "s"
        / "customer_campaign_deliverables"
        / "transcripts"
        / "balance.yml"
    ).is_file()


@_NEEDS_ZIP
def test_compile_deliverables_text_channel_and_relative_paths(
    tmp_path: pathlib.Path,
) -> None:
    """Text mode compiles digits/relative paths/.yml with custom branding."""
    base = tmp_path / "text"
    (base / "t").mkdir(parents=True)
    (base / "t" / "order.yml").write_text(_CHAT_DIGITS_YAML, encoding="utf-8")

    res = _run_compile(
        base / "t",
        base / "s",
        base / "o",
        extra_args=(
            "--channel",
            "text",
            "--project_name",
            "Cymbal Chat",
            "--report_heading",
            "Cymbal Journeys",
            "--title",
            "Cymbal Report",
        ),
        cwd=base,
        relative=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    html = (base / "o" / "gecx_customer_report.html").read_text(
        encoding="utf-8"
    )
    assert "Cymbal Chat" in html
    assert "Dining Service" not in html
    assert (base / "o" / "customer_campaign_deliverables.zip").is_file()
    assert (
        base
        / "s"
        / "customer_campaign_deliverables"
        / "transcripts"
        / "order.yml"
    ).is_file()


@pytest.mark.parametrize(
    ("label", "yaml_text"),
    [
        (
            "json_leak",
            _CHAT_DIGITS_YAML.replace(
                "Order #12345 ships on 2026-12-22 for $42.50.",
                'Here is {"status": "shipped"}',
            ),
        ),
        (
            "html_leak",
            _CHAT_DIGITS_YAML.replace(
                "Order #12345 ships on 2026-12-22 for $42.50.",
                "<b>Order shipped</b>",
            ),
        ),
        (
            "robotic_header",
            _CHAT_DIGITS_YAML.replace(
                "subintent_name: Check Order Status",
                "subintent_name: tc01_check_order",
            ),
        ),
        (
            "no_turns",
            "subintent_id: empty\nsubintent_name: Empty Flow\nparent_cuj: Orders\nturns: []\n",
        ),
        (
            "invalid_tool_call_type",
            _CHAT_DIGITS_YAML.replace(
                "    tool_call:\n      name: end_session\n      payload:\n        session_escalated: false\n      response:\n        result: success",
                "    tool_call: end_session",
            ),
        ),
    ],
)
def test_compile_deliverables_text_channel_still_blocks_structural_errors(
    tmp_path: pathlib.Path,
    label: str,
    yaml_text: str,
) -> None:
    """Text mode still aborts on code leaks, robotic headers, and bad schema."""
    base = tmp_path / label
    (base / "t").mkdir(parents=True)
    (base / "t" / "case.yaml").write_text(yaml_text, encoding="utf-8")

    res = _run_compile(
        base / "t",
        base / "s",
        base / "o",
        extra_args=("--channel", "text"),
        cwd=base,
    )
    assert res.returncode == 1, (
        f"{label} unexpectedly passed:\n{res.stdout}\n{res.stderr}"
    )
