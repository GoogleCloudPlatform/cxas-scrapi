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


"""Tests for the main CLI entry point."""

import argparse
import json
import subprocess
import sys
import typing
from unittest import mock

import pytest
from google.cloud.ces_v1beta import types

from cxas_scrapi.cli import main as main_cli
from cxas_scrapi.cli.main import get_parser, run_session


def test_get_parser() -> None:
    """Test that the parser can be initialized and parses help correctly."""
    parser = get_parser()
    assert parser is not None

    # Test parsing a simple command to verify the parser structure
    args = parser.parse_args(
        ["apps", "list", "--project-id", "test-project", "--location", "us"]
    )
    assert args.command == "apps"
    assert args.project_id == "test-project"
    assert args.location == "us"


def test_get_parser_llm_lint() -> None:
    """Test that the parser can parse the llm-lint command."""
    parser = get_parser()
    args = parser.parse_args(
        [
            "llm-lint",
            "--agent-dir",
            "/path/to/agent",
            "--project-id",
            "test-project",
            "--location",
            "us-central1",
            "--model",
            "gemini-2.5-flash",
            "--output",
            "/path/to/output.md",
        ]
    )
    assert args.command == "llm-lint"
    assert args.agent_dir == "/path/to/agent"
    assert args.project_id == "test-project"
    assert args.location == "us-central1"
    assert args.model == "gemini-2.5-flash"
    assert args.output == "/path/to/output.md"


def test_get_parser_evals_report() -> None:
    """Test that the parser can parse the evals report command with new model
    flags.
    """
    parser = get_parser()
    args = parser.parse_args(
        [
            "evals",
            "report",
            "--output-dir",
            "/path/to/output",
            "--sim-user-model",
            "gemini-3.1-pro-preview",
            "--eval-model",
            "gemini-3.1-flash-lite",
            "--run",
        ]
    )
    assert args.command == "evals"
    assert args.evals_command == "report"
    assert args.output_dir == "/path/to/output"
    assert args.sim_user_model == "gemini-3.1-pro-preview"
    assert args.eval_model == "gemini-3.1-flash-lite"
    assert args.run is True
    assert args.timestamped is False
    # Absent flag must stay None (not False) so it defers to the YAML.
    assert args.naturalness is None


@pytest.mark.parametrize(
    ("flag", "expected"),
    [("--naturalness", True), ("--no-naturalness", False)],
)
def test_get_parser_evals_report_naturalness(flag: str, expected: bool) -> None:
    """The naturalness flag is tri-state: on, off, or defer to the YAML."""
    parser = get_parser()
    args = parser.parse_args(
        ["evals", "report", "--output-dir", "/path/to/output", flag]
    )

    assert args.naturalness is expected


def test_get_parser_evals_report_timestamped() -> None:
    """Test parser parses evals report command with --timestamped."""
    parser = get_parser()
    args = parser.parse_args(
        [
            "evals",
            "report",
            "--output-dir",
            "/path/to/output",
            "--timestamped",
        ]
    )
    assert args.command == "evals"
    assert args.evals_command == "report"
    assert args.output_dir == "/path/to/output"
    assert args.timestamped is True


def test_get_parser_evals_report_audio_analysis_options() -> None:
    parser = get_parser()
    args = parser.parse_args(
        [
            "evals",
            "report",
            "--output-dir",
            "/path/to/output",
            "--audio-analysis",
            "--trace-config",
            "/path/to/trace.yaml",
            "--audio-analysis-questions",
            "/path/to/questions.json",
            "--audio-analysis-metrics",
            "agent_cutoff,cymbal_tone",
        ]
    )
    assert args.audio_analysis is True
    assert args.trace_config == "/path/to/trace.yaml"
    assert args.audio_analysis_questions == "/path/to/questions.json"
    assert args.audio_analysis_metrics == "agent_cutoff,cymbal_tone"


def test_cli_installed_help() -> None:
    """Test that the 'cxas' command is installed and executable (verifies
    setup.py)."""
    # This tests the installation of the wheel we just built and installed.
    # When running tests via 'conda run -n cxas-scrapi pytest', 'cxas'
    # should be in the PATH.
    try:
        py_code = (
            "import sys; "
            "sys.argv[0]='cxas'; "
            "from cxas_scrapi.cli.main import main; "
            "main()"
        )
        result = subprocess.run(
            [sys.executable, "-c", py_code, "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.returncode == 0
        assert "usage: cxas" in result.stdout
    except FileNotFoundError:
        pytest.fail(
            "The 'cxas' command was not found in the environment. "
            "Is it installed?"
        )
    except subprocess.CalledProcessError as e:
        pytest.fail(
            f"'cxas --help' failed with return code {e.returncode}. "
            f"Output: {e.output}"
        )


@mock.patch("cxas_scrapi.core.apps.Apps", autospec=True)
@mock.patch(
    "cxas_scrapi.core.conversation_history.ConversationHistory", autospec=True
)
def test_conversations_list(
    mock_ch_cls: typing.Any, mock_apps_cls: typing.Any
) -> None:
    args = argparse.Namespace(
        app_name="projects/test-project/locations/global/apps/test-app"
    )
    mock_apps_inst = mock_apps_cls.return_value
    mock_apps_inst.creds = mock.MagicMock()

    mock_ch_inst = mock_ch_cls.return_value
    mock_ch_inst.list_conversations.return_value = []

    main_cli.conversations_list(args)

    mock_apps_cls.assert_called_once_with(
        project_id="test-project", location="global"
    )
    mock_ch_cls.assert_called_once_with(
        app_name="projects/test-project/locations/global/apps/test-app",
        creds=mock_apps_inst.creds,
    )
    mock_ch_inst.list_conversations.assert_called_once_with()


def test_conversations_list_invalid_app_name(capsys: typing.Any) -> None:
    args = argparse.Namespace(app_name="malformed-app-name")
    with pytest.raises(SystemExit) as excinfo:
        main_cli.conversations_list(args)
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "Error: Invalid App Name format" in captured.out


@mock.patch("cxas_scrapi.core.apps.Apps", autospec=True)
@mock.patch(
    "cxas_scrapi.core.conversation_history.ConversationHistory", autospec=True
)
def test_conversations_get(
    mock_ch_cls: typing.Any, mock_apps_cls: typing.Any
) -> None:
    args = argparse.Namespace(
        conversation_resource_name="projects/test-project/locations/global/apps/test-app/conversations/test-conv"
    )
    mock_apps_inst = mock_apps_cls.return_value
    mock_apps_inst.creds = mock.MagicMock()

    mock_ch_inst = mock_ch_cls.return_value
    mock_ch_inst.get_conversation.return_value = mock.MagicMock()

    main_cli.conversations_get(args)

    mock_apps_cls.assert_called_once_with(
        project_id="test-project", location="global"
    )
    mock_ch_cls.assert_called_once_with(
        app_name="projects/test-project/locations/global/apps/test-app",
        creds=mock_apps_inst.creds,
    )
    mock_ch_inst.get_conversation.assert_called_once_with(
        conversation_id=(
            "projects/test-project/locations/global/apps/test-app/"
            "conversations/test-conv"
        )
    )


def test_conversations_get_invalid_conversation_name(
    capsys: typing.Any,
) -> None:
    args = argparse.Namespace(conversation_resource_name="malformed-conv-name")
    with pytest.raises(SystemExit) as excinfo:
        main_cli.conversations_get(args)
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "Error: Invalid Conversation Resource Name format" in captured.out


def test_get_parser_conversations_list_filters() -> None:
    """conversations list parses filter, source, limit, and page-size flags."""
    parser = get_parser()
    app = "projects/test-project/locations/global/apps/test-app"

    args = parser.parse_args(
        [
            "conversations",
            "list",
            "--app-name",
            app,
            "--time-filter",
            "24H",
            "--sources",
            "live",
            "--sources",
            "simulator",
            "agent_tool",
            "--extra-filter",
            '  ces_transcript.search("hello")  ',
            "--limit",
            "25",
            "--page-size",
            "10",
        ]
    )
    assert args.command == "conversations"
    assert args.conversations_command == "list"
    assert args.time_filter == "24h"
    assert args.source is None
    assert args.sources == ["LIVE", "SIMULATOR", "AGENT_TOOL"]
    assert args.extra_filter == 'ces_transcript.search("hello")'
    assert args.limit == 25
    assert args.page_size == 10

    single_source_args = parser.parse_args(
        [
            "conversations",
            "list",
            "--app-name",
            app,
            "--source",
            "eval",
        ]
    )
    assert single_source_args.source == "EVAL"
    assert single_source_args.sources is None


def test_get_parser_conversations_list_limit_zero() -> None:
    """conversations list accepts --limit 0 as a valid non-negative int."""
    parser = get_parser()
    args = parser.parse_args(
        [
            "conversations",
            "list",
            "--app-name",
            "projects/test-project/locations/global/apps/test-app",
            "--limit",
            "0",
        ]
    )
    assert args.limit == 0


@pytest.mark.parametrize(
    ("bad_flag_args", "expected_err"),
    [
        (["--limit", "-1"], "is not 0 or more"),
        (["--limit", "abc"], "is not 0 or more"),
        (["--page-size", "0"], "is not 1 or more"),
        (["--page-size", "-2"], "is not 1 or more"),
        (["--page-size", "abc"], "is not 1 or more"),
        (["--time-filter", ""], "positive duration"),
        (["--time-filter", "0d"], "positive duration"),
        (["--time-filter=-7d"], "positive duration"),
        (["--time-filter", "1.5h"], "positive duration"),
        (["--time-filter", "2w"], "positive duration"),
        (["--time-filter", "9999999999d"], "out of range"),
        (["--extra-filter", ""], "must not be empty"),
        (["--extra-filter", "   "], "must not be empty"),
        (["--source", "invalid"], "invalid choice"),
        (["--sources", "live", "invalid"], "invalid choice"),
        (["--sources"], "expected at least one argument"),
        (["--source", "eval", "--sources", "live"], "not allowed with"),
    ],
)
def test_get_parser_conversations_list_invalid_args(
    bad_flag_args: list[str], expected_err: str, capsys: typing.Any
) -> None:
    """Invalid limit, page-size, filter, or source flags exit with code 2."""
    parser = get_parser()
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(
            [
                "conversations",
                "list",
                "--app-name",
                "projects/test-project/locations/global/apps/test-app",
                *bad_flag_args,
            ]
        )
    assert excinfo.value.code == 2
    assert expected_err in capsys.readouterr().err


def test_get_parser_conversations_get_source(capsys: typing.Any) -> None:
    """conversations get parses optional --source case-insensitively."""
    parser = get_parser()
    args = parser.parse_args(
        [
            "conversations",
            "get",
            "projects/test-project/locations/global/apps/test-app/conversations/c1",
            "--source",
            "eval",
        ]
    )
    assert args.command == "conversations"
    assert args.conversations_command == "get"
    assert args.source == "EVAL"

    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(
            [
                "conversations",
                "get",
                "projects/test-project/locations/global/apps/test-app/conversations/c1",
                "--source",
                "bogus",
            ]
        )
    assert excinfo.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


@mock.patch("cxas_scrapi.core.apps.Apps", autospec=True)
@mock.patch(
    "cxas_scrapi.core.conversation_history.ConversationHistory", autospec=True
)
def test_conversations_list_forwards_filters(
    mock_ch_cls: typing.Any, mock_apps_cls: typing.Any
) -> None:
    """conversations_list forwards --sources and --source filters cleanly."""
    parser = get_parser()
    app = "projects/test-project/locations/global/apps/test-app"
    mock_apps_cls.return_value.creds = mock.MagicMock()
    mock_ch_inst = mock_ch_cls.return_value
    mock_ch_inst.list_conversations.return_value = []

    args_multi = parser.parse_args(
        [
            "conversations",
            "list",
            "--app-name",
            app,
            "--time-filter",
            "24H",
            "--sources",
            "live",
            "--sources",
            "agent_tool",
            "--extra-filter",
            'ces_transcript.search("refund")',
            "--limit",
            "0",
            "--page-size",
            "20",
        ]
    )
    main_cli.conversations_list(args_multi)

    mock_ch_inst.list_conversations.assert_called_once_with(
        time_filter="24h",
        sources=["LIVE", "AGENT_TOOL"],
        extra_filter='ces_transcript.search("refund")',
        max_items=0,
        page_size=20,
    )

    mock_ch_inst.list_conversations.reset_mock()
    args_single = parser.parse_args(
        [
            "conversations",
            "list",
            "--app-name",
            app,
            "--source",
            "eval",
        ]
    )
    main_cli.conversations_list(args_single)
    mock_ch_inst.list_conversations.assert_called_once_with(
        source_filter="EVAL"
    )


@mock.patch("cxas_scrapi.core.apps.Apps", autospec=True)
@mock.patch(
    "cxas_scrapi.core.conversation_history.ConversationHistory", autospec=True
)
def test_conversations_list_omits_unset_filters(
    mock_ch_cls: typing.Any, mock_apps_cls: typing.Any
) -> None:
    """conversations_list passes no kwargs when optional flags are unset."""
    parser = get_parser()
    args = parser.parse_args(
        [
            "conversations",
            "list",
            "--app-name",
            "projects/test-project/locations/global/apps/test-app",
        ]
    )
    mock_apps_cls.return_value.creds = mock.MagicMock()
    mock_ch_inst = mock_ch_cls.return_value
    mock_ch_inst.list_conversations.return_value = []

    main_cli.conversations_list(args)

    mock_ch_inst.list_conversations.assert_called_once_with()


@mock.patch("cxas_scrapi.core.apps.Apps", autospec=True)
@mock.patch(
    "cxas_scrapi.core.conversation_history.ConversationHistory", autospec=True
)
def test_conversations_get_forwards_source(
    mock_ch_cls: typing.Any, mock_apps_cls: typing.Any
) -> None:
    """conversations_get forwards --source when provided and omits otherwise."""
    parser = get_parser()
    conv_name = (
        "projects/test-project/locations/global/apps/test-app/"
        "conversations/test-conv"
    )
    mock_apps_cls.return_value.creds = mock.MagicMock()
    mock_ch_inst = mock_ch_cls.return_value
    mock_ch_inst.get_conversation.return_value = mock.MagicMock()

    args_with_source = parser.parse_args(
        ["conversations", "get", conv_name, "--source", "eval"]
    )
    main_cli.conversations_get(args_with_source)
    mock_ch_inst.get_conversation.assert_called_once_with(
        conversation_id=conv_name, source="EVAL"
    )

    mock_ch_inst.get_conversation.reset_mock()
    args_without_source = parser.parse_args(["conversations", "get", conv_name])
    main_cli.conversations_get(args_without_source)
    mock_ch_inst.get_conversation.assert_called_once_with(
        conversation_id=conv_name
    )


@mock.patch("cxas_scrapi.core.apps.Apps", autospec=True)
@mock.patch(
    "cxas_scrapi.core.conversation_history.ConversationHistory", autospec=True
)
def test_conversations_handlers_exit_cleanly_on_sdk_error(
    mock_ch_cls: typing.Any, mock_apps_cls: typing.Any, capsys: typing.Any
) -> None:
    """conversations list/get report SDK errors to stderr and exit 1."""
    parser = get_parser()
    app = "projects/test-project/locations/global/apps/test-app"
    conv_name = f"{app}/conversations/c1"
    mock_apps_cls.return_value.creds = mock.MagicMock()
    mock_ch_inst = mock_ch_cls.return_value

    mock_ch_inst.list_conversations.side_effect = RuntimeError(
        "invalid AIP-160 filter"
    )
    with pytest.raises(SystemExit) as list_exc:
        main_cli.conversations_list(
            parser.parse_args(["conversations", "list", "--app-name", app])
        )
    assert list_exc.value.code == 1
    assert "Error listing conversations: invalid AIP-160 filter" in (
        capsys.readouterr().err
    )

    mock_ch_inst.get_conversation.side_effect = RuntimeError(
        "conversation not found"
    )
    with pytest.raises(SystemExit) as get_exc:
        main_cli.conversations_get(
            parser.parse_args(["conversations", "get", conv_name])
        )
    assert get_exc.value.code == 1
    assert "Error getting conversation: conversation not found" in (
        capsys.readouterr().err
    )


@mock.patch("cxas_scrapi.core.apps.Apps", autospec=True)
@mock.patch(
    "cxas_scrapi.core.conversation_history.ConversationHistory.get_grpc_transport",
    return_value=mock.MagicMock(),
)
@mock.patch("cxas_scrapi.core.conversation_history.AgentServiceClient")
def test_conversations_cli_to_sdk_request_integration(
    mock_agent_client_cls: typing.Any,
    mock_transport: typing.Any,
    mock_apps_cls: typing.Any,
    capsys: typing.Any,
) -> None:
    """CLI parsing flows through real ConversationHistory to CES requests."""
    parser = get_parser()
    app = "projects/test-project/locations/us/apps/test-app"
    conv1 = types.Conversation(name=f"{app}/conversations/c1")
    conv2 = types.Conversation(name=f"{app}/conversations/c2")

    mock_apps_cls.return_value.creds = mock.MagicMock()
    mock_client = mock_agent_client_cls.return_value
    mock_client.list_conversations.return_value = iter([conv1, conv2])
    mock_client.get_conversation.return_value = conv1

    list_args = parser.parse_args(
        [
            "conversations",
            "list",
            "--app-name",
            app,
            "--time-filter",
            "7D",
            "--sources",
            "live",
            "--sources",
            "agent_tool",
            "--extra-filter",
            'ces_transcript.search("refund")',
            "--limit",
            "1",
            "--page-size",
            "5",
        ]
    )
    main_cli.conversations_list(list_args)

    list_req = mock_client.list_conversations.call_args.kwargs["request"]
    assert list_req.parent == app
    assert list_req.filter.startswith('start_time > "')
    assert list_req.filter.endswith('AND ces_transcript.search("refund")')
    assert list(list_req.sources) == [
        types.Conversation.Source.LIVE,
        types.Conversation.Source.AGENT_TOOL,
    ]
    assert list_req.page_size == 5
    list_stdout = capsys.readouterr().out
    list_payload = json.loads(list_stdout[list_stdout.index("[") :])
    assert [item["name"] for item in list_payload] == [conv1.name]

    get_args = parser.parse_args(
        ["conversations", "get", conv1.name, "--source", "eval"]
    )
    main_cli.conversations_get(get_args)

    get_req = mock_client.get_conversation.call_args.kwargs["request"]
    assert get_req.name == conv1.name
    assert get_req.source == types.Conversation.Source.EVAL
    get_stdout = capsys.readouterr().out
    get_payload = json.loads(get_stdout[get_stdout.index("{") :])
    assert get_payload["name"] == conv1.name
    assert mock_transport.call_count == 2


@mock.patch("cxas_scrapi.core.deployments.Deployments", autospec=True)
def test_deployments_list(mock_deps_cls: typing.Any) -> None:
    args = argparse.Namespace(
        app_name="projects/test-project/locations/global/apps/test-app"
    )
    mock_deps_inst = mock_deps_cls.return_value
    mock_deps_inst.list_deployments.return_value = []

    main_cli.deployments_list(args)

    mock_deps_cls.assert_called_once_with(
        app_name="projects/test-project/locations/global/apps/test-app"
    )
    mock_deps_inst.list_deployments.assert_called_once()


@mock.patch("cxas_scrapi.core.deployments.Deployments", autospec=True)
def test_deployments_create(mock_deps_cls: typing.Any) -> None:
    args = argparse.Namespace(
        app_name="projects/test-project/locations/global/apps/test-app",
        deployment_id="test-dep",
        version_id="projects/test-project/locations/global/apps/test-app/versions/v1",
    )
    mock_deps_inst = mock_deps_cls.return_value

    main_cli.deployments_create(args)

    mock_deps_cls.assert_called_once_with(
        app_name="projects/test-project/locations/global/apps/test-app"
    )
    mock_deps_inst.create_deployment.assert_called_once_with(
        deployment_id="test-dep",
        display_name="test-dep",
        app_version="projects/test-project/locations/global/apps/test-app/versions/v1",
        channel_type="API",
        traffic_split=None,
        persona_property=None,
        noise_suppression_level=None,
    )


@mock.patch("cxas_scrapi.core.deployments.Deployments", autospec=True)
@mock.patch("cxas_scrapi.cli.app.app_push", autospec=True)
def test_deployments_promote(
    mock_app_push: typing.Any, mock_deps_cls: typing.Any
) -> None:
    args = argparse.Namespace(
        app_resource_name="projects/test-project/locations/global/apps/test-app",
        app_dir="/dummy/path",
        live_deployment_resource_name="projects/test-project/locations/global/apps/test-app/deployments/live-dep",
    )

    def push_side_effect(push_args: typing.Any) -> str:
        push_args.created_version_name = (
            "projects/test-project/locations/global/apps/test-app/versions/v1"
        )
        return "projects/test-project/locations/global/apps/test-app"

    mock_app_push.side_effect = push_side_effect

    mock_deps_inst = mock_deps_cls.return_value
    mock_deps_inst.get_deployment.return_value = mock.MagicMock()

    with mock.patch("cxas_scrapi.core.versions.Versions") as mock_versions_cls:
        mock_versions_cls.return_value.resolve_version_name.return_value = "v2"
        main_cli.deployments_promote(args)

    mock_app_push.assert_called_once()
    called_args = mock_app_push.call_args[0][0]
    expected_app = "projects/test-project/locations/global/apps/test-app"
    assert called_args.to == expected_app
    assert called_args.app_dir == "/dummy/path"
    assert called_args.create_version is True

    mock_deps_cls.assert_called_once_with(
        app_name="projects/test-project/locations/global/apps/test-app"
    )
    mock_deps_inst.get_deployment.assert_called_once_with(
        deployment_id="live-dep"
    )
    mock_deps_inst.update_deployment.assert_called_once_with(
        deployment_id="live-dep",
        app_version=(
            "projects/test-project/locations/global/apps/test-app/versions/v1"
        ),
    )


def test_get_parser_run_session_use_tool_fakes() -> None:
    """Test that the parser parses run-session with --use-tool-fakes."""
    parser = get_parser()
    args = parser.parse_args(
        [
            "run-session",
            "text",
            "projects/test-project/locations/global/apps/test-app",
            "--use-tool-fakes",
        ]
    )
    assert args.command == "run-session"
    assert args.modality == "text"
    expected_app = "projects/test-project/locations/global/apps/test-app"
    assert args.app_name == expected_app
    assert args.use_tool_fakes is True


@mock.patch("cxas_scrapi.core.deployments.Deployments", autospec=True)
def test_deployments_create_with_split(mock_deps_cls: typing.Any) -> None:
    args = argparse.Namespace(
        app_name="projects/test-project/locations/global/apps/test-app",
        deployment_id="test-dep",
        version="v1",
        version_id=None,
        traffic_split="v1:90,v2:10",
    )
    mock_deps_inst = mock_deps_cls.return_value

    main_cli.deployments_create(args)

    mock_deps_cls.assert_called_once_with(
        app_name="projects/test-project/locations/global/apps/test-app"
    )
    mock_deps_inst.create_deployment.assert_called_once_with(
        deployment_id="test-dep",
        display_name="test-dep",
        app_version="v1",
        channel_type="API",
        traffic_split={"v1": 90, "v2": 10},
        persona_property=None,
        noise_suppression_level=None,
    )


@mock.patch("cxas_scrapi.core.deployments.Deployments", autospec=True)
def test_deployments_promote_with_split(mock_deps_cls: typing.Any) -> None:
    args = argparse.Namespace(
        app_resource_name=None,
        app_dir=None,
        live_deployment_resource_name=None,
        app_name="projects/test-project/locations/global/apps/test-app",
        deployment_id="live-dep",
        version="v2",
        traffic_split="v1:50,v2:50",
    )

    mock_deps_inst = mock_deps_cls.return_value
    mock_deps_inst.get_deployment.return_value = mock.MagicMock()

    with mock.patch("cxas_scrapi.core.versions.Versions") as mock_versions_cls:
        mock_versions_cls.return_value.resolve_version_name.return_value = "v2"
        main_cli.deployments_promote(args)

    mock_deps_cls.assert_called_once_with(
        app_name="projects/test-project/locations/global/apps/test-app"
    )
    mock_deps_inst.update_deployment.assert_called_once_with(
        deployment_id="live-dep",
        app_version="v2",
        traffic_split={"v1": 50, "v2": 50},
    )


@mock.patch("cxas_scrapi.core.evaluations.Evaluations", autospec=True)
@mock.patch("cxas_scrapi.utils.eval_utils.EvalUtils", autospec=True)
def test_run_eval_modality(
    mock_eval_utils_cls: typing.Any, mock_eval_cls: typing.Any
) -> None:
    """Test that run_eval forwards the modality argument to run_evaluation."""
    args = argparse.Namespace(
        app_name="projects/test-project/locations/global/apps/test-app",
        evaluation_id="eval-123",
        display_name_prefix=None,
        tags=None,
        modality="audio",
        wait=False,
        golden_run_method="STABLE",
    )
    mock_eval_inst = mock_eval_cls.return_value
    mock_eval_utils_inst = mock_eval_utils_cls.return_value
    mock_eval_utils_inst.evals_to_dataframe.return_value = {}

    main_cli.run_eval(args)

    mock_eval_cls.assert_called_once_with(app_name=args.app_name)
    mock_eval_inst.run_evaluation.assert_called_once_with(
        evaluations=["eval-123"],
        app_name=args.app_name,
        modality="audio",
        golden_run_method="STABLE",
    )


def test_run_session_headless_failure(
    monkeypatch: typing.Any, capsys: typing.Any
) -> None:
    # Mock isatty to return False (headless environment)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    args = argparse.Namespace(app_name="dummy_app", modality="TEXT")

    with pytest.raises(SystemExit) as excinfo:
        run_session(args)

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    expected_msg = "ERROR: 'run-session' requires an interactive terminal."
    assert expected_msg in captured.err


def test_parser_push_version_name() -> None:
    """Test that the push parser correctly handles --version-name."""
    test_args = [
        "cxas",
        "push",
        "--to",
        "my-app",
        "--create-version",
        "--version-name",
        "v1.2.0",
        "--version-description",
        "Release 1.2.0",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        mock.patch("cxas_scrapi.cli.main.app_push") as mock_app_push,
    ):
        main_cli.main()
        mock_app_push.assert_called_once()
        parsed_args = mock_app_push.call_args[0][0]
        assert parsed_args.to == "my-app"
        assert parsed_args.create_version is True
        assert parsed_args.version_name == "v1.2.0"
        assert parsed_args.version_description == "Release 1.2.0"


def test_parser_pull_version_id() -> None:
    """Test that the pull parser correctly handles --version-id."""
    test_args = [
        "cxas",
        "pull",
        "my-app",
        "--target-dir",
        "/tmp/target",
        "--version-id",
        "0.0.3",
        "--overwrite",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        mock.patch("cxas_scrapi.cli.main.app_pull") as mock_app_pull,
    ):
        main_cli.main()
        mock_app_pull.assert_called_once()
        parsed_args = mock_app_pull.call_args[0][0]
        assert parsed_args.app == "my-app"
        assert parsed_args.target_dir == "/tmp/target"
        assert parsed_args.version_id == "0.0.3"
        assert parsed_args.overwrite is True
        assert parsed_args.app_dir_name is None


def test_parser_pull_app_dir_name() -> None:
    """Test that the pull parser correctly handles --app-dir-name."""
    test_args = [
        "cxas",
        "pull",
        "dev-app-1",
        "--target-dir",
        "cxas_app",
        "--app-dir-name",
        "shared_agent",
        "--overwrite",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        mock.patch("cxas_scrapi.cli.main.app_pull") as mock_app_pull,
    ):
        main_cli.main()
        mock_app_pull.assert_called_once()
        parsed_args = mock_app_pull.call_args[0][0]
        assert parsed_args.app == "dev-app-1"
        assert parsed_args.target_dir == "cxas_app"
        assert parsed_args.app_dir_name == "shared_agent"
        assert parsed_args.overwrite is True


def test_parser_versions_create() -> None:
    """Test that the versions create parser parses all arguments correctly."""
    test_args = [
        "cxas",
        "versions",
        "create",
        "--app-name",
        "projects/p/locations/l/apps/a",
        "--display-name",
        "v1.0.0",
        "--description",
        "Test snapshot",
        "--json",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        mock.patch("cxas_scrapi.cli.main.app_versions_create") as mock_create,
    ):
        main_cli.main()
        mock_create.assert_called_once()
        parsed_args = mock_create.call_args[0][0]
        assert parsed_args.app_name == "projects/p/locations/l/apps/a"
        assert parsed_args.display_name == "v1.0.0"
        assert parsed_args.description == "Test snapshot"
        assert parsed_args.json is True


def test_parser_deployments_create_with_channel_settings() -> None:
    """Test parser handling for channel settings options."""
    test_args = [
        "cxas",
        "deployments",
        "create",
        "--app-name",
        "projects/p/locations/l/apps/a",
        "--deployment-id",
        "dep_1",
        "--version-id",
        "v1",
        "--persona-property",
        "CONCISE",
        "--noise-suppression-level",
        "low",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        mock.patch("cxas_scrapi.cli.main.deployments_create") as mock_create,
    ):
        main_cli.main()
        mock_create.assert_called_once()
        parsed_args = mock_create.call_args[0][0]
        assert parsed_args.app_name == "projects/p/locations/l/apps/a"
        assert parsed_args.deployment_id == "dep_1"
        assert parsed_args.version_id == "v1"
        assert parsed_args.persona_property == "CONCISE"
        assert parsed_args.noise_suppression_level == "low"


@mock.patch("cxas_scrapi.core.deployments.Deployments")
def test_deployments_create_func_with_channel_settings(
    mock_deps_cls: typing.Any,
) -> None:
    """Test that deployments_create forwards channel settings to the client."""
    mock_instance = mock_deps_cls.return_value
    mock_instance.create_deployment.return_value = mock.MagicMock(
        name="dep_res"
    )

    args = argparse.Namespace(
        app_name="projects/p/locations/l/apps/a",
        deployment_id="dep_1",
        version="v1",
        version_id=None,
        display_name="My Dep",
        channel_type="API",
        traffic_split=None,
        persona_property="CONCISE",
        noise_suppression_level="low",
    )
    main_cli.deployments_create(args)

    mock_instance.create_deployment.assert_called_once_with(
        deployment_id="dep_1",
        display_name="My Dep",
        app_version="v1",
        channel_type="API",
        persona_property="CONCISE",
        noise_suppression_level="low",
        traffic_split=None,
    )


def test_parser_deployments_create_case_normalization() -> None:
    """Test parser normalizes case for persona and noise suppression level."""
    test_args = [
        "cxas",
        "deployments",
        "create",
        "--app-name",
        "projects/p/locations/l/apps/a",
        "--deployment-id",
        "dep_1",
        "--version-id",
        "v1",
        "--persona-property",
        "chatty",
        "--noise-suppression-level",
        "HIGH",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        mock.patch("cxas_scrapi.cli.main.deployments_create") as mock_create,
    ):
        main_cli.main()
        mock_create.assert_called_once()
        parsed_args = mock_create.call_args[0][0]
        assert parsed_args.persona_property == "CHATTY"
        assert parsed_args.noise_suppression_level == "high"


def test_parser_deployments_create_invalid_choices() -> None:
    """Test parser rejects invalid choices for channel settings."""
    test_args = [
        "cxas",
        "deployments",
        "create",
        "--app-name",
        "projects/p/locations/l/apps/a",
        "--deployment-id",
        "dep_1",
        "--version-id",
        "v1",
        "--persona-property",
        "INVALID_PERSONA",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        pytest.raises(SystemExit),
    ):
        main_cli.main()


def test_parser_deployments_create_with_telephony_options() -> None:
    """Test parser handling for GTP telephony provisioning flags."""
    test_args = [
        "cxas",
        "deployments",
        "create",
        "--app-name",
        "projects/p/locations/us-central1/apps/a",
        "--deployment-id",
        "dep_gtp",
        "--version-id",
        "v1",
        "--channel-type",
        "GOOGLE_TELEPHONY_PLATFORM",
        "--phone-number-type",
        "pstn",
        "--country-code",
        "1",
        "--telephony-region",
        "us-central1",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        mock.patch("cxas_scrapi.cli.main.deployments_create") as mock_create,
    ):
        main_cli.main()
        mock_create.assert_called_once()
        parsed_args = mock_create.call_args[0][0]
        assert parsed_args.channel_type == "GOOGLE_TELEPHONY_PLATFORM"
        assert parsed_args.phone_number_type == "PSTN"
        assert parsed_args.country_code == 1
        assert parsed_args.telephony_region == "us-central1"


def test_parser_deployments_create_invalid_phone_number_type() -> None:
    """Test parser rejects invalid --phone-number-type values."""
    test_args = [
        "cxas",
        "deployments",
        "create",
        "--app-name",
        "projects/p/locations/l/apps/a",
        "--deployment-id",
        "dep_gtp",
        "--version-id",
        "v1",
        "--phone-number-type",
        "INVALID",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        pytest.raises(SystemExit),
    ):
        main_cli.main()


@mock.patch("cxas_scrapi.core.deployments.Deployments")
def test_deployments_create_forwards_telephony_and_prints_phone_number(
    mock_deps_cls: typing.Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test deployments_create forwards telephony options and prints number."""
    mock_instance = mock_deps_cls.return_value
    mock_dep = mock.MagicMock(
        name="projects/p/locations/us-central1/apps/a/deployments/dep_gtp"
    )
    mock_dep.name = (
        "projects/p/locations/us-central1/apps/a/deployments/dep_gtp"
    )
    mock_instance.create_deployment.return_value = mock_dep
    mock_deps_cls.extract_phone_number.return_value = {
        "name": "projects/p/locations/us-central1/phoneNumbers/pn1",
        "phone_number": "+15551234567",
        "conversation_profile": (
            "projects/p/locations/us-central1/conversationProfiles/cp1"
        ),
    }

    args = argparse.Namespace(
        app_name="projects/p/locations/us-central1/apps/a",
        deployment_id="dep_gtp",
        version="v1",
        version_id=None,
        display_name="GTP Dep",
        channel_type="GOOGLE_TELEPHONY_PLATFORM",
        traffic_split=None,
        persona_property=None,
        noise_suppression_level=None,
        phone_number_type="PSTN",
        country_code=1,
        telephony_region="us-central1",
    )
    main_cli.deployments_create(args)

    mock_instance.create_deployment.assert_called_once_with(
        deployment_id="dep_gtp",
        display_name="GTP Dep",
        app_version="v1",
        channel_type="GOOGLE_TELEPHONY_PLATFORM",
        traffic_split=None,
        persona_property=None,
        noise_suppression_level=None,
        phone_number_type="PSTN",
        country_code=1,
        telephony_region="us-central1",
    )
    out = capsys.readouterr().out
    assert "Provisioned phone number: +15551234567" in out
    assert (
        "Phone number resource: "
        "projects/p/locations/us-central1/phoneNumbers/pn1"
    ) in out
    assert (
        "Conversation profile: "
        "projects/p/locations/us-central1/conversationProfiles/cp1"
    ) in out


def test_parser_deployments_update_with_channel_settings() -> None:
    """Test parser handling for deployments update options."""
    test_args = [
        "cxas",
        "deployments",
        "update",
        "--app-name",
        "projects/p/locations/l/apps/a",
        "--deployment-id",
        "dep_1",
        "--persona-property",
        "chatty",
        "--noise-suppression-level",
        "MODERATE",
    ]
    with (
        mock.patch.object(sys, "argv", test_args),
        mock.patch("cxas_scrapi.cli.main.deployments_update") as mock_update,
    ):
        main_cli.main()
        mock_update.assert_called_once()
        parsed_args = mock_update.call_args[0][0]
        assert parsed_args.app_name == "projects/p/locations/l/apps/a"
        assert parsed_args.deployment_id == "dep_1"
        assert parsed_args.persona_property == "CHATTY"
        assert parsed_args.noise_suppression_level == "moderate"


@mock.patch("cxas_scrapi.core.deployments.Deployments")
def test_deployments_update_func(mock_deps_cls: typing.Any) -> None:
    """Test that deployments_update forwards options to the client."""
    mock_instance = mock_deps_cls.return_value
    mock_instance.update_deployment.return_value = mock.MagicMock(
        name="dep_res"
    )

    args = argparse.Namespace(
        app_name="projects/p/locations/l/apps/a",
        deployment_id="dep_1",
        version="v2",
        version_id=None,
        display_name="Updated Dep",
        channel_type="API",
        persona_property="CHATTY",
        noise_suppression_level="moderate",
    )
    main_cli.deployments_update(args)

    mock_instance.update_deployment.assert_called_once_with(
        deployment_id="dep_1",
        display_name="Updated Dep",
        app_version="v2",
        channel_type="API",
        persona_property="CHATTY",
        noise_suppression_level="moderate",
    )


def test_parser_lint_and_branch_and_promote_env_file() -> None:
    """Test --env-file flag parsing across lint, branch, and deployments promote."""
    parser = get_parser()

    lint_args = parser.parse_args(
        ["lint", "--app-dir", "./my-agent", "--env-file", "./env.prod.json"]
    )
    assert lint_args.command == "lint"
    assert lint_args.app_dir == "./my-agent"
    assert lint_args.env_file == "./env.prod.json"

    branch_args = parser.parse_args(
        [
            "branch",
            "Source App",
            "--new-name",
            "UAT App",
            "--env-file",
            "./env.uat.json",
            "--project-id",
            "p",
            "--location",
            "us",
        ]
    )
    assert branch_args.command == "branch"
    assert branch_args.env_file == "./env.uat.json"

    promote_args = parser.parse_args(
        [
            "deployments",
            "promote",
            "--app-resource-name",
            "projects/p/locations/us/apps/a",
            "--app-dir",
            "./my-agent",
            "--env-file",
            "./env.prod.json",
            "--live-deployment-resource-name",
            "projects/p/locations/us/apps/a/deployments/d",
        ]
    )
    assert promote_args.deployments_command == "promote"
    assert promote_args.env_file == "./env.prod.json"


def test_parser_env_defaults_do_not_clobber_env_values() -> None:
    """Verify argparse defaults stay None so env values are not clobbered."""
    parser = get_parser()

    pull_args = parser.parse_args(["pull", "--env", "dev"])
    assert pull_args.app is None
    assert pull_args.env == "dev"
    assert pull_args.accept_env_overrides is False

    push_args = parser.parse_args(
        ["push", "--env", "prod", "--allow-protected", "--dry-run"]
    )
    assert push_args.app_dir is None
    assert push_args.env == "prod"
    assert push_args.allow_protected is True
    assert push_args.dry_run is True

    ci_args = parser.parse_args(["ci-test", "--env", "dev"])
    assert ci_args.app_dir is None
    assert ci_args.project_id is None
    assert ci_args.location is None
    assert ci_args.env == "dev"

    run_args = parser.parse_args(["run", "--env", "dev", "--tags", "smoke"])
    assert run_args.app_name is None
    assert run_args.modality is None
    assert run_args.env == "dev"

    llm_args = parser.parse_args(["llm-lint", "--env", "dev"])
    assert llm_args.agent_dir is None
    assert llm_args.location is None
    assert llm_args.env == "dev"

    report_args = parser.parse_args(
        ["evals", "report", "--output-dir", "out", "--env", "dev"]
    )
    assert report_args.modality is None
    assert report_args.env == "dev"

    promote_args = parser.parse_args(
        ["deployments", "promote", "--env", "prod", "--allow-protected"]
    )
    assert promote_args.env == "prod"
    assert promote_args.allow_protected is True


def test_env_cli_list_show_validate(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: typing.Any,
) -> None:
    """Test `cxas env list | show | validate` subcommands."""
    import json as json_mod  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "dev-proj",
                    "location": "us",
                },
                "app_id": "dev-app",
                "locked": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)

    with mock.patch.object(sys, "argv", ["cxas", "env", "list", "--json"]):
        main_cli.main()
    listed = json_mod.loads(capsys.readouterr().out)
    assert len(listed) == 1
    assert listed[0]["name"] == "dev"
    assert listed[0]["locked"] is True

    with mock.patch.object(
        sys, "argv", ["cxas", "env", "show", "dev", "--json"]
    ):
        main_cli.main()
    shown = json_mod.loads(capsys.readouterr().out)
    assert shown["gcp"]["project_id"] == "dev-proj"
    assert shown["app_id"] == "dev-app"
    assert shown["locked"] is True

    with mock.patch.object(
        sys, "argv", ["cxas", "env", "validate", "--all", "--json"]
    ):
        main_cli.main()
    validated = json_mod.loads(capsys.readouterr().out)
    assert validated["valid"] is True
    assert validated["envs"][0]["env"] == "dev"


def test_llm_lint_does_not_map_ces_us_eu_into_vertex_location(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure CES multi-region 'us'/'eu' never leaks into Vertex AI location."""
    import yaml  # noqa: PLC0415

    from cxas_scrapi.cli.llm_lint import llm_lint  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    agent_dir = tmp_path / "src" / "agent" / "agents" / "root"
    agent_dir.mkdir(parents=True)
    (agent_dir / "instruction.txt").write_text(
        "Be helpful and concise.", encoding="utf-8"
    )
    eu_dir = tmp_path / "envs" / "eu-dev"
    eu_dir.mkdir(parents=True)
    (eu_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {
                    "project_id": "eu-proj",
                    "location": "eu",
                },
                "app_id": "eu-app",
                "app_dir": "src/agent",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PROJECT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("LOCATION", raising=False)
    monkeypatch.delenv("REGION", raising=False)

    with mock.patch("cxas_scrapi.cli.llm_lint.GeminiGenerate") as mock_gemini:
        mock_gemini.return_value.generate.return_value = "## OK"
        args = argparse.Namespace(
            agent_dir=None,
            project_id=None,
            location=None,
            model="gemini-2.5-flash",
            output=None,
            env="eu-dev",
        )
        llm_lint(args)

    mock_gemini.assert_called_once_with(
        project_id="eu-proj",
        location="us-central1",
        model_name="gemini-2.5-flash",
    )


def test_deployments_promote_legacy_works_with_cxas_env(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Legacy deployments promote under CXAS_ENV must not hit --to conflict."""
    import json as json_mod  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json_mod.dumps({"displayName": "Base", "rootAgent": "root"}),
        encoding="utf-8",
    )
    qa_dir = tmp_path / "envs" / "qa"
    qa_dir.mkdir(parents=True)
    (qa_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "protected": True,
                "gcp": {
                    "project_id": "qa-proj",
                    "location": "us",
                },
                "app_id": "qa-app",
                "deployment_id": "live",
                "app_dir": "agent",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_ENV", "qa")
    monkeypatch.setenv("CXAS_ALLOW_PROTECTED", "1")

    mock_lro = mock.MagicMock()
    mock_lro.result.return_value = mock.MagicMock(
        name="projects/qa-proj/locations/us/apps/qa-app",
        warnings=[],
    )
    mock_version = mock.MagicMock(
        name="projects/qa-proj/locations/us/apps/qa-app/versions/v1"
    )
    mock_version.name = "projects/qa-proj/locations/us/apps/qa-app/versions/v1"

    with (
        mock.patch("cxas_scrapi.cli.app.Apps") as mock_apps_cls,
        mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls,
        mock.patch("cxas_scrapi.core.deployments.Deployments") as mock_deps_cls,
    ):
        mock_apps_cls.return_value.import_app.return_value = mock_lro
        mock_versions_cls.return_value.create_version.return_value = (
            mock_version
        )
        args = argparse.Namespace(
            app_resource_name=None,
            app_dir=None,
            env_file=None,
            live_deployment_resource_name=None,
            app_name=None,
            deployment_id=None,
            version=None,
            traffic_split=None,
            project_id=None,
            location=None,
            env=None,
            allow_protected=False,
        )
        main_cli.deployments_promote(args)

    mock_apps_cls.return_value.import_app.assert_called_once()
    mock_deps_cls.return_value.update_deployment.assert_called_once_with(
        deployment_id="live",
        app_version="projects/qa-proj/locations/us/apps/qa-app/versions/v1",
    )
    # Banner must only be printed once (not duplicated by delegated app_push).
    out = capsys.readouterr().out
    assert out.count("Env: qa -> qa-proj/us/qa-app") == 1


def test_deployments_promote_derives_live_deployment_from_env_and_blocks_env_conflict(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Legacy promote derives live_deployment_resource_name and guards CXAS_ENV conflicts."""
    import json as json_mod  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json_mod.dumps({"displayName": "Base", "rootAgent": "root"}),
        encoding="utf-8",
    )
    (tmp_path / "gecx-config.json").write_text(
        json_mod.dumps({"gcp_project_id": "cfg-proj", "location": "us"}),
        encoding="utf-8",
    )
    prod_dir = tmp_path / "envs" / "prod"
    prod_dir.mkdir(parents=True)
    (prod_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "protected": True,
                "app_id": "prod-app",
                "deployment_id": "live-dep",
                "app_dir": "agent",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)

    # 1. Explicit --app-resource-name / --project-id / --deployment-id with CXAS_ENV fail fast
    monkeypatch.setenv("CXAS_ENV", "prod")
    for flag, val in (
        ("--app-resource-name", "projects/other/locations/us/apps/other"),
        ("--project-id", "other-proj"),
        ("--deployment-id", "other-dep"),
        (
            "--live-deployment-resource-name",
            "projects/other/locations/us/apps/other/deployments/other-dep",
        ),
    ):
        conflict_args = main_cli.get_parser().parse_args(
            ["deployments", "promote", flag, val, "--allow-protected"]
        )
        with pytest.raises(SystemExit) as excinfo:
            main_cli.deployments_promote(conflict_args)
        assert excinfo.value.code == 1
        assert flag in capsys.readouterr().err

    # 2. --env prod derives live_deployment_resource_name from partial env + gecx-config
    monkeypatch.delenv("CXAS_ENV", raising=False)
    expected_app = "projects/cfg-proj/locations/us/apps/prod-app"
    mock_lro = mock.MagicMock()
    mock_lro.result.return_value = mock.MagicMock(
        name=expected_app, warnings=[]
    )
    mock_version = mock.MagicMock()
    mock_version.name = f"{expected_app}/versions/v2"

    with (
        mock.patch("cxas_scrapi.cli.app.Apps") as mock_apps_cls,
        mock.patch("cxas_scrapi.cli.app.Versions") as mock_versions_cls,
        mock.patch("cxas_scrapi.core.deployments.Deployments") as mock_deps_cls,
    ):
        mock_apps_cls.return_value.import_app.return_value = mock_lro
        mock_versions_cls.return_value.create_version.return_value = (
            mock_version
        )
        args = main_cli.get_parser().parse_args(
            ["deployments", "promote", "--env", "prod", "--allow-protected"]
        )
        main_cli.deployments_promote(args)

    mock_apps_cls.return_value.import_app.assert_called_once()
    mock_deps_cls.return_value.update_deployment.assert_called_once_with(
        deployment_id="live-dep",
        app_version=f"{expected_app}/versions/v2",
    )
    out = capsys.readouterr().out
    assert out.count("Env: prod ->") == 1


def test_deployments_promote_version_normalizes_full_resource_deployment_id(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`deployments promote --env --version` strips full deployment resource prefix."""
    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    prod_dir = tmp_path / "envs" / "prod"
    prod_dir.mkdir(parents=True)
    (prod_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "protected": True,
                "gcp": {"project_id": "p", "location": "us"},
                "app_id": "a",
                "deployment_id": "projects/p/locations/us/apps/a/deployments/primary",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)

    version_res = "projects/p/locations/us/apps/a/versions/v2"
    with (
        mock.patch("cxas_scrapi.core.deployments.Deployments") as mock_deps,
        mock.patch("cxas_scrapi.core.versions.Versions") as mock_versions,
    ):
        mock_versions.return_value.resolve_version_name.return_value = (
            version_res
        )
        args = main_cli.get_parser().parse_args(
            [
                "deployments",
                "promote",
                "--env",
                "prod",
                "--version",
                version_res,
                "--allow-protected",
            ]
        )
        main_cli.deployments_promote(args)

    mock_deps.assert_called_once_with(app_name="projects/p/locations/us/apps/a")
    mock_deps.return_value.update_deployment.assert_called_once_with(
        deployment_id="primary",
        app_version=version_res,
    )


def test_unset_env_ignores_invalid_gecx_project_env(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_eval, combined_evals_report_cmd, and ci_test skip env loading when unset."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ENV", raising=False)
    monkeypatch.setenv("GECX_PROJECT", "nonexistent-project-dir")

    # 1. run_eval
    with (
        mock.patch("cxas_scrapi.core.evaluations.Evaluations") as mock_evals,
        mock.patch("cxas_scrapi.utils.eval_utils.EvalUtils"),
    ):
        mock_evals.return_value.list_evaluations.return_value = []
        args = main_cli.get_parser().parse_args(
            [
                "run",
                "--app-name",
                "projects/p/locations/us/apps/a",
                "--display-name-prefix",
                "smoke",
            ]
        )
        with pytest.raises(SystemExit) as excinfo:
            main_cli.run_eval(args)
        # Reached normal "No matching evaluations found" exit (not EnvError)
        assert excinfo.value.code == 0

    # 2. combined_evals_report_cmd
    with mock.patch(
        "cxas_scrapi.utils.reporting.generate_combined_report_from_dir"
    ) as mock_gen:
        args = main_cli.get_parser().parse_args(
            [
                "evals",
                "report",
                "--output-dir",
                str(tmp_path),
                "--app-name",
                "projects/p/locations/us/apps/a",
            ]
        )
        main_cli.combined_evals_report_cmd(args)
        mock_gen.assert_called_once()

    # 3. ci_test
    with (
        mock.patch("cxas_scrapi.core.apps.Apps") as mock_apps_cls,
        mock.patch(
            "cxas_scrapi.cli.app.app_push",
            return_value="projects/p/locations/us/apps/tmp-1",
        ),
        mock.patch("cxas_scrapi.core.evaluations.Evaluations") as mock_evals,
    ):
        mock_apps_cls.return_value.get_app_by_display_name.return_value = None
        mock_evals.return_value.get_evaluations_map.return_value = {}
        args = main_cli.get_parser().parse_args(
            [
                "ci-test",
                "--project-id",
                "p",
                "--location",
                "us",
                "--app-dir",
                str(tmp_path),
            ]
        )
        main_cli.ci_test(args)
        mock_apps_cls.return_value.get_app_by_display_name.assert_called_once()


def test_ci_test_protected_guard_before_api_and_preserves_display_name_and_scrubs_env(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """ci_test guards protected env before API calls, pins displayName, scrubs CXAS_ENV, passes --modality."""
    import io  # noqa: PLC0415
    import json as json_mod  # noqa: PLC0415
    import zipfile  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    app_dir = tmp_path / "agent"
    app_dir.mkdir()
    (app_dir / "app.json").write_text(
        json_mod.dumps({"displayName": "Base Agent", "rootAgent": "root"}),
        encoding="utf-8",
    )
    prod_dir = tmp_path / "envs" / "prod"
    prod_dir.mkdir(parents=True)
    (prod_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "protected": True,
                "gcp": {"project_id": "prod-proj", "location": "us"},
                "app_dir": "agent",
                "overrides": {
                    "app.json": {"displayName": "Prod Override Name"},
                    "gecx-config.json": {"modality": "audio"},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CXAS_ALLOW_PROTECTED", raising=False)
    monkeypatch.setenv("CXAS_ENV", "prod")

    # 1. Protected env blocks BEFORE get_app_by_display_name is called
    args = main_cli.get_parser().parse_args(
        ["ci-test", "--env", "prod", "--display-name", "[CI] PR-42"]
    )
    with (
        mock.patch("cxas_scrapi.core.apps.Apps") as mock_apps_cls,
        pytest.raises(SystemExit) as excinfo,
    ):
        main_cli.ci_test(args)
    assert excinfo.value.code == 1
    assert "protected env" in capsys.readouterr().err
    mock_apps_cls.assert_not_called()

    # 2. With --env prod --allow-protected (while CXAS_ENV=prod is also set):
    #    preserves [CI] PR-42 displayName on re-run, scrubs CXAS_ENV from
    #    subprocess env, and passes --modality audio.
    existing_app = mock.MagicMock()
    existing_app.name = "projects/prod-proj/locations/us/apps/ci-42"
    imported_app = mock.MagicMock(warnings=[])
    imported_app.name = existing_app.name
    mock_lro = mock.MagicMock()
    mock_lro.result.return_value = imported_app
    subproc_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def _fake_run(
        cmd: list[str],
        *,
        check: bool = False,
        env: dict[str, str] | None = None,
    ) -> mock.MagicMock:
        subproc_calls.append((cmd, env))
        res = mock.MagicMock()
        res.returncode = 0
        return res

    monkeypatch.setenv("CXAS_USER", "ci@example.com")
    with (
        mock.patch("cxas_scrapi.core.apps.Apps") as mock_apps_cls,
        mock.patch("cxas_scrapi.cli.app.Apps") as mock_push_apps_cls,
        mock.patch("cxas_scrapi.cli.app.record_last_push"),
        mock.patch("cxas_scrapi.core.evaluations.Evaluations") as mock_evals,
        mock.patch(
            "cxas_scrapi.cli.main.subprocess.run", side_effect=_fake_run
        ),
    ):
        mock_apps_cls.return_value.get_app_by_display_name.return_value = (
            existing_app
        )
        mock_push_apps_cls.return_value.import_app.return_value = mock_lro
        mock_evals.return_value.get_evaluations_map.return_value = {
            "goldens": {"g1": "eval-1"},
            "scenarios": {},
        }
        args = main_cli.get_parser().parse_args(
            [
                "ci-test",
                "--env",
                "prod",
                "--display-name",
                "[CI] PR-42",
                "--allow-protected",
            ]
        )
        main_cli.ci_test(args)

    # Staged app.json kept [CI] PR-42 instead of "Prod Override Name"
    zip_bytes = mock_push_apps_cls.return_value.import_app.call_args[1][
        "app_content"
    ]
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        staged_app = json_mod.loads(zf.read("agent/app.json").decode("utf-8"))
    assert staged_app["displayName"] == "[CI] PR-42"

    # Subprocess had CXAS_ENV scrubbed and received --modality audio
    assert len(subproc_calls) == 1
    cmd, env = subproc_calls[0]
    assert "--modality" in cmd
    assert cmd[cmd.index("--modality") + 1] == "audio"
    assert env is not None
    assert "CXAS_ENV" not in env


def test_cxas_env_conflict_blocks_ci_test_run_report_and_llm_lint(
    tmp_path: typing.Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CXAS_ENV conflicts with explicit selectors on ci-test, run, evals report, llm-lint."""
    import yaml  # noqa: PLC0415

    from cxas_scrapi.cli.llm_lint import llm_lint  # noqa: PLC0415

    (tmp_path / ".git").mkdir()
    dev_dir = tmp_path / "envs" / "dev"
    dev_dir.mkdir(parents=True)
    (dev_dir / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "gcp": {"project_id": "dev-proj", "location": "us"},
                "app_id": "dev-app",
                "deployment_id": "dev-dep",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CXAS_ENV", "dev")

    # 1. ci-test with --project-id, --location, or --display-name
    for flag, val in (
        ("--project-id", "other-proj"),
        ("--location", "europe-west2"),
        ("--display-name", "[CI] PR-99"),
    ):
        args = main_cli.get_parser().parse_args(["ci-test", flag, val])
        with (
            mock.patch("cxas_scrapi.core.apps.Apps") as mock_apps,
            pytest.raises(SystemExit) as excinfo,
        ):
            main_cli.ci_test(args)
        assert excinfo.value.code == 1
        err = capsys.readouterr().err
        assert "CXAS_ENV" in err
        assert flag in err
        mock_apps.assert_not_called()

    # 2. run with --app-name
    run_args = main_cli.get_parser().parse_args(
        ["run", "--app-name", "projects/other/locations/us/apps/other"]
    )
    with pytest.raises(SystemExit) as excinfo:
        main_cli.run_eval(run_args)
    assert excinfo.value.code == 1
    err = capsys.readouterr().err
    assert "CXAS_ENV" in err
    assert "--app-name" in err

    # 3. evals report with --app-name or --deployment-id
    for flag, val in (
        ("--app-name", "projects/other/locations/us/apps/other"),
        ("--deployment-id", "other-dep"),
    ):
        rep_args = main_cli.get_parser().parse_args(
            ["evals", "report", "--output-dir", str(tmp_path), flag, val]
        )
        with pytest.raises(SystemExit) as excinfo:
            main_cli.combined_evals_report_cmd(rep_args)
        assert excinfo.value.code == 1
        err = capsys.readouterr().err
        assert "CXAS_ENV" in err
        assert flag in err

    # 4. llm-lint with --project-id or --location
    for flag, val in (
        ("--project-id", "other-proj"),
        ("--location", "us-central1"),
    ):
        lint_args = main_cli.get_parser().parse_args(["llm-lint", flag, val])
        with pytest.raises(SystemExit) as excinfo:
            llm_lint(lint_args)
        assert excinfo.value.code == 1
        err = capsys.readouterr().err
        assert "CXAS_ENV" in err
        assert flag in err
