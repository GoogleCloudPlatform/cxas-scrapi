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

"""Tests for the llm-lint CLI command."""

import argparse
import json
import typing
from pathlib import Path
from unittest import mock

from cxas_scrapi.cli.llm_lint import (
    build_agent_config_context,
    llm_lint,
    resolve_gcp_credentials,
)
from cxas_scrapi.prompts import LLM_LINT_SYSTEM_PROMPT, LLM_LINT_USER_PROMPT


def test_resolve_gcp_credentials_from_cli() -> None:
    """Test resolving credentials directly from CLI arguments."""
    agent_dir = Path("/dummy/agent")
    proj, loc = resolve_gcp_credentials(
        agent_dir,
        cli_project_id="cli-proj",
        cli_location="cli-loc",
    )
    assert proj == "cli-proj"
    assert loc == "cli-loc"


def test_resolve_gcp_credentials_from_env(monkeypatch: typing.Any) -> None:
    """Test resolving credentials from environment variables."""
    monkeypatch.setenv("PROJECT_ID", "env-proj")
    monkeypatch.setenv("LOCATION", "env-loc")
    agent_dir = Path("/dummy/agent")
    proj, loc = resolve_gcp_credentials(agent_dir)
    assert proj == "env-proj"
    assert loc == "env-loc"


def test_resolve_gcp_credentials_ignores_ces_only_env_location(
    monkeypatch: typing.Any, tmp_path: typing.Any
) -> None:
    """A CES multi-region in LOCATION/REGION must not reach Vertex AI."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROJECT_ID", "env-proj")
    for env_value in ("us", "EU"):
        monkeypatch.setenv("LOCATION", env_value)
        _, loc = resolve_gcp_credentials(tmp_path / "agent")
        assert loc == "us-central1"
    monkeypatch.delenv("LOCATION")
    monkeypatch.setenv("REGION", "us")
    _, loc = resolve_gcp_credentials(tmp_path / "agent")
    assert loc == "us-central1"


def test_resolve_gcp_credentials_from_config(tmp_path: typing.Any) -> None:
    """Test resolving credentials from walking up to gecx-config.json."""
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)

    config_path = tmp_path / "gecx-config.json"
    config_data = {
        "gcp_project_id": "config-proj",
        "location": "config-loc",
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    proj, loc = resolve_gcp_credentials(agent_dir)
    assert proj == "config-proj"
    assert loc == "config-loc"


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_success(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Test execution of llm_lint when no global instruction exists.

    Uses mocking for the Gemini API call.
    """
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)
    instruction_file = agent_dir / "instruction.txt"
    instruction_file.write_text(
        "Don't use generic responses.", encoding="utf-8"
    )

    # Create active project gecx-config.json
    config_path = tmp_path / "gecx-config.json"
    config_data = {
        "gcp_project_id": "test-project",
        "location": "us-central1",
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    # Stub GeminiGenerate instance
    mock_gemini_inst = mock_gemini_cls.return_value
    mock_gemini_inst.generate.return_value = "## SUMMARY\nAll good."

    args = argparse.Namespace(
        agent_dir=str(agent_dir),
        project_id=None,
        location=None,
        model="gemini-2.5-flash",
        output=None,
    )

    # Change directory to tmp_path so CWD resolution works
    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        llm_lint(args)

    # Assertions
    mock_gemini_cls.assert_called_once_with(
        project_id="test-project",
        location="us-central1",
        model_name="gemini-2.5-flash",
    )

    expected_user_prompt = LLM_LINT_USER_PROMPT.format(
        global_instruction_content="",
        instruction_content="Don't use generic responses.",
        dynamic_instruction_content="",
    )
    mock_gemini_inst.generate.assert_called_once_with(
        prompt=expected_user_prompt,
        system_prompt=LLM_LINT_SYSTEM_PROMPT,
    )

    # Check if the report is written to file
    report_file = agent_dir / "llm_lint_report.md"
    assert report_file.exists()
    assert report_file.read_text(encoding="utf-8") == "## SUMMARY\nAll good."


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_with_global_instruction(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Test execution of llm_lint when global instruction exists.

    Uses mocking for the Gemini API call.
    """
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)
    instruction_file = agent_dir / "instruction.txt"
    instruction_file.write_text(
        "Don't use generic responses.", encoding="utf-8"
    )

    # Create global instruction file at root (tmp_path)
    global_instruction_file = tmp_path / "global_instruction.txt"
    global_instruction_file.write_text("Always be polite.", encoding="utf-8")

    # Create active project gecx-config.json
    config_path = tmp_path / "gecx-config.json"
    config_data = {
        "gcp_project_id": "test-project",
        "location": "us-central1",
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    # Stub GeminiGenerate instance
    mock_gemini_inst = mock_gemini_cls.return_value
    mock_gemini_inst.generate.return_value = (
        "## SUMMARY\nAll good with global rules."
    )

    args = argparse.Namespace(
        agent_dir=str(agent_dir),
        project_id=None,
        location=None,
        model="gemini-2.5-flash",
        output=None,
    )

    # Change directory to tmp_path so CWD resolution works
    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        llm_lint(args)

    # Assertions
    mock_gemini_cls.assert_called_once_with(
        project_id="test-project",
        location="us-central1",
        model_name="gemini-2.5-flash",
    )

    expected_user_prompt = LLM_LINT_USER_PROMPT.format(
        global_instruction_content="Always be polite.",
        instruction_content="Don't use generic responses.",
        dynamic_instruction_content="",
    )
    mock_gemini_inst.generate.assert_called_once_with(
        prompt=expected_user_prompt,
        system_prompt=LLM_LINT_SYSTEM_PROMPT,
    )

    # Check if the report is written to file
    report_file = agent_dir / "llm_lint_report.md"
    assert report_file.exists()
    assert (
        report_file.read_text(encoding="utf-8")
        == "## SUMMARY\nAll good with global rules."
    )


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_with_dynamic_callbacks(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Test execution of llm_lint when callbacks contain no DIs.

    Verifies only the base report is generated.
    """
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)
    instruction_file = agent_dir / "instruction.txt"
    instruction_file.write_text(
        "Don't use generic responses.", encoding="utf-8"
    )

    # Create a dummy before_model_callback file
    # (no dict variables containing "instruction" inside)
    cb_dir = agent_dir / "before_model_callbacks" / "my_callback"
    cb_dir.mkdir(parents=True)
    cb_code_file = cb_dir / "python_code.py"
    cb_code_file.write_text(
        "def before_model_callback(): pass", encoding="utf-8"
    )

    # Create active project gecx-config.json
    config_path = tmp_path / "gecx-config.json"
    config_data = {
        "gcp_project_id": "test-project",
        "location": "us-central1",
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    # Stub GeminiGenerate instance
    mock_gemini_inst = mock_gemini_cls.return_value
    mock_gemini_inst.generate.side_effect = [
        "## SUMMARY\nBase instructions are great."
    ]

    args = argparse.Namespace(
        agent_dir=str(agent_dir),
        project_id=None,
        location=None,
        model="gemini-2.5-flash",
        output=None,
    )

    # Change directory to tmp_path so CWD resolution works
    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        llm_lint(args)

    # Verify call count (only 1 for base because callback has no DI dict)
    assert mock_gemini_inst.generate.call_count == 1

    # Check if base report is written to file and callback is skipped
    base_report = agent_dir / "llm_lint_report.md"
    cb_report = (
        agent_dir / "llm_lint_report_before_model_callbacks_my_callback.md"
    )

    assert base_report.exists()
    assert (
        base_report.read_text(encoding="utf-8")
        == "## SUMMARY\nBase instructions are great."
    )
    assert not cb_report.exists()


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_with_dict_dynamic_instructions(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Test execution of llm_lint when callbacks contain dynamic DIs.

    Verifies reports are mapped correctly by state.
    """
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)
    instruction_file = agent_dir / "instruction.txt"
    instruction_file.write_text(
        "Don't use generic responses.", encoding="utf-8"
    )

    # Create a callback defining dynamic instructions dictionary mapped by state
    cb_dir = agent_dir / "before_agent_callbacks" / "my_callback"
    cb_dir.mkdir(parents=True)
    cb_code_file = cb_dir / "python_code.py"
    cb_code_file.write_text(
        "state_instructions = {\n"
        "  'payment_failed': 'Explain the payment failure reason.',\n"
        "  'payment_success': 'Confirm payment details.'\n"
        "}",
        encoding="utf-8",
    )

    # Create active project gecx-config.json
    config_path = tmp_path / "gecx-config.json"
    config_data = {
        "gcp_project_id": "test-project",
        "location": "us-central1",
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    # Stub GeminiGenerate instance (1 base run + 2 state runs)
    mock_gemini_inst = mock_gemini_cls.return_value
    mock_gemini_inst.generate.side_effect = [
        "## SUMMARY\nBase report.",
        "## SUMMARY\nPayment failed lint report.",
        "## SUMMARY\nPayment success lint report.",
    ]

    args = argparse.Namespace(
        agent_dir=str(agent_dir),
        project_id=None,
        location=None,
        model="gemini-2.5-flash",
        output=None,
    )

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        llm_lint(args)

    # Verify call count (1 base + 2 states)
    assert mock_gemini_inst.generate.call_count == 3

    # Check report outputs
    base_report = agent_dir / "llm_lint_report.md"
    failed_report_name = (
        "llm_lint_report_before_agent_callbacks_my_callback_payment_failed.md"
    )
    failed_state_report = agent_dir / failed_report_name
    success_report_name = (
        "llm_lint_report_before_agent_callbacks_my_callback_payment_success.md"
    )
    success_state_report = agent_dir / success_report_name

    assert base_report.exists()
    assert base_report.read_text(encoding="utf-8") == "## SUMMARY\nBase report."

    assert failed_state_report.exists()
    assert (
        failed_state_report.read_text(encoding="utf-8")
        == "## SUMMARY\nPayment failed lint report."
    )

    assert success_state_report.exists()
    assert (
        success_state_report.read_text(encoding="utf-8")
        == "## SUMMARY\nPayment success lint report."
    )


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_warning_on_non_recommended_callbacks(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Test dynamic DIs outside before_agent_callbacks warn."""
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)
    instruction_file = agent_dir / "instruction.txt"
    instruction_file.write_text(
        "Don't use generic responses.", encoding="utf-8"
    )

    # Create callback under a non-recommended callback type
    cb_dir = agent_dir / "before_model_callbacks" / "my_callback"
    cb_dir.mkdir(parents=True)
    cb_code_file = cb_dir / "python_code.py"
    cb_code_file.write_text(
        "state_instructions = {'state_a': 'Dynamic prompt content.'}",
        encoding="utf-8",
    )

    # Create active project gecx-config.json
    config_path = tmp_path / "gecx-config.json"
    config_data = {
        "gcp_project_id": "test-project",
        "location": "us-central1",
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    # Stub GeminiGenerate instance
    mock_gemini_inst = mock_gemini_cls.return_value
    mock_gemini_inst.generate.side_effect = [
        "## SUMMARY\nBase report.",
        "## SUMMARY\nState A report.",
    ]

    args = argparse.Namespace(
        agent_dir=str(agent_dir),
        project_id=None,
        location=None,
        model="gemini-2.5-flash",
        output=None,
    )

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        llm_lint(args)

    # Check that the warning was prepended to the report file
    failed_report_name = (
        "llm_lint_report_before_model_callbacks_my_callback_state_a.md"
    )
    state_report = agent_dir / failed_report_name
    assert state_report.exists()
    content = state_report.read_text(encoding="utf-8")
    assert "> [!WARNING]" in content
    assert "**LINTER WARNING**" in content
    assert "before_model_callbacks/my_callback" in content


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_flags_variable_update_instructions(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Validate variable update instructions are sent to Gemini for check."""
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)
    instruction_file = agent_dir / "instruction.txt"
    instruction_file.write_text(
        "Update variable {user_name} to the provided name.", encoding="utf-8"
    )

    config_path = tmp_path / "gecx-config.json"
    config_data = {
        "gcp_project_id": "test-project",
        "location": "us-central1",
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    mock_gemini_inst = mock_gemini_cls.return_value
    mock_gemini_inst.generate.return_value = (
        "## SUMMARY\n"
        "> [!WARNING]\n"
        "> **LINTER WARNING**: Instruction attempts to update variable "
        "values.\n"
        "> Flagging because the agent itself cannot update the value of a "
        "variable (see "
        "https://docs.cloud.google.com/customer-engagement-ai/"
        "conversational-agents/ps/variable#updating_variable_values)."
    )

    args = argparse.Namespace(
        agent_dir=str(agent_dir),
        project_id=None,
        location=None,
        model="gemini-2.5-flash",
        output=None,
    )

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        llm_lint(args)

    expected_user_prompt = LLM_LINT_USER_PROMPT.format(
        global_instruction_content="",
        instruction_content="Update variable {user_name} to the provided name.",
        dynamic_instruction_content="",
    )
    mock_gemini_inst.generate.assert_called_once_with(
        prompt=expected_user_prompt,
        system_prompt=LLM_LINT_SYSTEM_PROMPT,
    )
    assert "Variable Mutation & Updates" in LLM_LINT_SYSTEM_PROMPT

    report_file = agent_dir / "llm_lint_report.md"
    assert report_file.exists()
    content = report_file.read_text(encoding="utf-8")
    assert "> [!WARNING]" in content
    assert "the agent itself cannot update the value of a variable" in content


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_does_not_falsely_trigger_on_unrelated_instructions(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Validate unrelated instructions do not trigger update warning."""
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)
    instruction_file = agent_dir / "instruction.txt"
    instruction_file.write_text(
        "Greet the user warmly using {user_name}. "
        "If {is_verified} is true, display {account_balance}.",
        encoding="utf-8",
    )

    config_path = tmp_path / "gecx-config.json"
    config_data = {
        "gcp_project_id": "test-project",
        "location": "us-central1",
    }
    config_path.write_text(json.dumps(config_data), encoding="utf-8")

    mock_gemini_inst = mock_gemini_cls.return_value
    mock_gemini_inst.generate.return_value = "## SUMMARY\nNo issues found."

    args = argparse.Namespace(
        agent_dir=str(agent_dir),
        project_id=None,
        location=None,
        model="gemini-2.5-flash",
        output=None,
    )

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        llm_lint(args)

    report_file = agent_dir / "llm_lint_report.md"
    assert report_file.exists()
    content = report_file.read_text(encoding="utf-8")
    expected_str = "the agent itself cannot update the value of a variable"
    assert expected_str not in content


def test_llm_lint_system_prompt_uses_ces_directive_syntax() -> None:
    """System prompt should specify uppercase {@TOOL: ...} and {@AGENT: ...}."""
    assert "{@TOOL:" in LLM_LINT_SYSTEM_PROMPT
    assert "{@AGENT:" in LLM_LINT_SYSTEM_PROMPT
    assert "Quotes vs. Backticks" not in LLM_LINT_SYSTEM_PROMPT


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_includes_agent_and_app_config_context(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """When agent.json and app.json exist, their tools/agents/vars are passed."""
    agent_dir = tmp_path / "agents" / "my-agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "instruction.txt").write_text(
        "Use {@TOOL: get_balance} for {customer.account_id}.", encoding="utf-8"
    )
    (agent_dir / "my-agent.json").write_text(
        json.dumps(
            {
                "displayName": "my-agent",
                "tools": ["get_balance", "end_session"],
                "childAgents": ["billing_agent"],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "app.json").write_text(
        json.dumps(
            {
                "name": "test-app",
                "variableDeclarations": [
                    {
                        "name": "customer",
                        "schema": {
                            "type": "OBJECT",
                            "properties": {
                                "account_id": {"type": "STRING"},
                            },
                        },
                    },
                    {"name": "session_locale", "schema": {"type": "STRING"}},
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "gecx-config.json").write_text(
        json.dumps(
            {"gcp_project_id": "test-project", "location": "us-central1"}
        ),
        encoding="utf-8",
    )

    mock_gemini_inst = mock_gemini_cls.return_value
    mock_gemini_inst.generate.return_value = "## SUMMARY\nAll good."

    args = argparse.Namespace(
        agent_dir=str(agent_dir),
        project_id=None,
        location=None,
        model="gemini-3-flash-preview",
        output=None,
    )

    with mock.patch("pathlib.Path.cwd", return_value=tmp_path):
        llm_lint(args)

    called_prompt = mock_gemini_inst.generate.call_args.kwargs["prompt"]
    assert "--- BEGIN AGENT CONFIG CONTEXT ---" in called_prompt
    assert "Declared Agent Tools: get_balance, end_session" in called_prompt
    assert "Declared Child Agents: billing_agent" in called_prompt
    assert (
        "Declared App Variables: customer, customer.account_id, session_locale"
        in called_prompt
    )


def test_build_agent_config_context_resolves_child_display_name_and_deep_yaml_vars(
    tmp_path: typing.Any,
) -> None:
    """Includes child displayName, deep nested properties, and app.yaml vars."""
    root_dir = tmp_path / "agents" / "root_agent"
    root_dir.mkdir(parents=True)
    (root_dir / "root_agent.json").write_text(
        json.dumps(
            {
                "displayName": "Root Agent",
                "childAgents": ["billing_specialist", "tech_support"],
            }
        ),
        encoding="utf-8",
    )

    child_dir = tmp_path / "agents" / "billing_specialist"
    child_dir.mkdir(parents=True)
    (child_dir / "billing_specialist.json").write_text(
        json.dumps({"displayName": "Billing Specialist"}),
        encoding="utf-8",
    )

    tech_dir = tmp_path / "agents" / "tech_support"
    tech_dir.mkdir(parents=True)
    (tech_dir / "tech_support.json").write_text(
        json.dumps({"displayName": "tech_support"}),
        encoding="utf-8",
    )

    (tmp_path / "app.yaml").write_text(
        "name: test-app\n"
        "variable_declarations:\n"
        "  - name: customer\n"
        "    schema:\n"
        "      type: OBJECT\n"
        "      properties:\n"
        "        billing:\n"
        "          type: OBJECT\n"
        "          properties:\n"
        "            address:\n"
        "              type: STRING\n",
        encoding="utf-8",
    )

    ctx = build_agent_config_context(root_dir)
    assert (
        'Declared Child Agents: billing_specialist (displayName: "Billing Specialist"), tech_support'
        in ctx
    )
    assert (
        "Declared App Variables: customer, customer.billing, customer.billing.address"
        in ctx
    )


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_app_dir_iterates_all_sub_agents(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Verify `cxas llm-lint --app-dir` lints every sub-agent under agents/."""
    for name in ("agent_a", "agent_b"):
        sub = tmp_path / "agents" / name
        sub.mkdir(parents=True)
        (sub / "instruction.txt").write_text(
            f"Instructions for {name}.", encoding="utf-8"
        )
    mock_gemini_cls.return_value.generate.return_value = "## OK"

    args = argparse.Namespace(
        agent_dir=None,
        app_dir=str(tmp_path),
        project_id="test-proj",
        location="us-central1",
        model="gemini-2.5-flash",
        output=None,
        target=None,
    )
    llm_lint(args)

    assert mock_gemini_cls.return_value.generate.call_count == 2
    assert (tmp_path / "agents" / "agent_a" / "llm_lint_report.md").is_file()
    assert (tmp_path / "agents" / "agent_b" / "llm_lint_report.md").is_file()


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_app_dir_honors_output_dir(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """`--app-dir` with `--output` writes reports under the output directory."""
    app_dir = tmp_path / "app"
    for name in ("agent_a", "agent_b"):
        sub = app_dir / "agents" / name
        sub.mkdir(parents=True)
        (sub / "instruction.txt").write_text(
            f"Instructions for {name}.", encoding="utf-8"
        )
    mock_gemini_cls.return_value.generate.return_value = "## OK"
    out_dir = tmp_path / "reports"

    args = argparse.Namespace(
        agent_dir=None,
        app_dir=str(app_dir),
        project_id="test-proj",
        location="us-central1",
        model="gemini-2.5-flash",
        output=str(out_dir),
        target=None,
    )
    llm_lint(args)

    assert (out_dir / "agent_a" / "llm_lint_report.md").is_file()
    assert (out_dir / "agent_b" / "llm_lint_report.md").is_file()
    assert not list(app_dir.rglob("llm_lint_report*.md"))


def test_llm_lint_inferred_agent_dir_prints_resolved_path_not_none(
    tmp_path: typing.Any,
    monkeypatch: typing.Any,
    capsys: typing.Any,
) -> None:
    """When agent_dir is inferred from --target, messages print resolved path."""
    import pytest  # noqa: PLC0415
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    agent_dir = tmp_path / "src" / "agents" / "root_agent"
    agent_dir.mkdir(parents=True)
    # Empty instruction.txt triggers the warning path that previously printed 'None'.
    (agent_dir / "instruction.txt").write_text("   \n", encoding="utf-8")

    targets_dir = tmp_path / ".cxas" / "targets"
    targets_dir.mkdir(parents=True)
    (targets_dir / "dev.yml").write_text(
        yaml.safe_dump(
            {
                "target": {"project_id": "dev-proj", "location": "us"},
                "app_dir": "src",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_TARGET", raising=False)

    args = argparse.Namespace(
        agent_dir=None,
        project_id=None,
        location=None,
        model="gemini-2.5-flash",
        output=None,
        target="dev",
    )

    with pytest.raises(SystemExit) as excinfo:
        llm_lint(args)

    assert excinfo.value.code == 0
    err = capsys.readouterr().err
    assert str(agent_dir) in err
    assert "'None'" not in err


@mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate", autospec=True)
def test_llm_lint_app_dir_continues_past_empty_instruction_and_handles_single_output_dir(
    mock_gemini_cls: typing.Any, tmp_path: typing.Any
) -> None:
    """Empty instruction.txt in one sub-agent does not abort sweep; single sub-agent honors --output dir."""
    app_dir = tmp_path / "app"
    sub_a = app_dir / "agents" / "agent_a"
    sub_b = app_dir / "agents" / "agent_b"
    sub_a.mkdir(parents=True)
    sub_b.mkdir(parents=True)
    (sub_a / "instruction.txt").write_text("   \n", encoding="utf-8")
    (sub_b / "instruction.txt").write_text(
        "Real instructions for B.", encoding="utf-8"
    )
    mock_gemini_cls.return_value.generate.return_value = "## OK"

    llm_lint(
        argparse.Namespace(
            agent_dir=None,
            app_dir=str(app_dir),
            project_id="test-proj",
            location="us-central1",
            model="gemini-2.5-flash",
            output=None,
            target=None,
        )
    )
    assert mock_gemini_cls.return_value.generate.call_count == 1
    assert (sub_b / "llm_lint_report.md").is_file()

    # Single sub-agent with --app-dir and --output directory must not raise IsADirectoryError
    single_app = tmp_path / "single_app"
    only_sub = single_app / "agents" / "solo"
    only_sub.mkdir(parents=True)
    (only_sub / "instruction.txt").write_text("Solo agent.", encoding="utf-8")
    out_dir = tmp_path / "reports"
    out_dir.mkdir()

    llm_lint(
        argparse.Namespace(
            agent_dir=None,
            app_dir=str(single_app),
            project_id="test-proj",
            location="us-central1",
            model="gemini-2.5-flash",
            output=str(out_dir),
            target=None,
        )
    )
    assert (out_dir / "solo" / "llm_lint_report.md").is_file()
