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


"""Tests for evaluation utility functions."""

import enum
import sys
import tempfile
import typing
from unittest.mock import MagicMock, mock_open, patch

import pytest

# Mock dependencies before importing EvalUtils
sys.modules["google.cloud.texttospeech"] = MagicMock()
sys.modules["websocket"] = MagicMock()
sys.modules["google.cloud.ces"] = MagicMock()
sys.modules["google.cloud.secretmanager"] = MagicMock()
sys.modules["google.cloud.bigquery"] = MagicMock()
sys.modules["pandas_gbq"] = MagicMock()

from cxas_scrapi.utils.eval_utils import (  # noqa: E402
    EvalUtils,
    ExpectationOutput,
    ExpectationResult,
    ExpectationStatus,
    Turn,
    evaluate_expectations,
)


def test_evals_to_dataframe_empty() -> None:
    """Test evals_to_dataframe with empty list."""
    utils = EvalUtils(
        app_name="projects/mock-project/locations/mock-location/apps/mock-app"
    )
    df = utils.evals_to_dataframe([])
    assert df is not None


def test_evals_to_dataframe_with_data() -> None:
    """Test evals_to_dataframe with valid metrics."""
    utils = EvalUtils(
        app_name="projects/mock-project/locations/mock-location/apps/mock-app"
    )

    class MockEvalResult:
        @classmethod
        def to_dict(cls, obj: typing.Any) -> typing.Any:
            return obj.res_dict

    res = MockEvalResult()
    res.res_dict = {
        "name": "eval/123",
        "evaluation_status": "PASS",
        "evaluation_run": "eval_run/123",
        "golden_result": {
            "semantic_similarity_result": {"score": 5},
            "overall_tool_invocation_result": {"tool_invocation_score": 1.0},
            "expectation_results": [
                {
                    "expectation": "Agent should pass",
                    "met_count": 0,
                    "not_met_count": 1,
                    "met_percentage": 0.0,
                    "not_met_percentage": 100.0,
                }
            ],
        },
    }

    df_dict = utils.evals_to_dataframe([res])

    assert len(df_dict["summary"]) == 1
    assert "semantic_score" in df_dict["summary"].columns
    assert "tool_invocation_score" in df_dict["summary"].columns

    assert len(df_dict["failures"]) == 1
    assert df_dict["failures"].iloc[0]["expected"] == "Agent should pass"

    assert len(df_dict["metadata"]) == 1
    assert df_dict["metadata"].iloc[0]["evaluation_run"] == "eval_run/123"
    assert df_dict["metadata"].iloc[0]["expected"] == "Agent should pass"
    assert df_dict["metadata"].iloc[0]["outcome"] == "FAIL"
    assert df_dict["metadata"].iloc[0]["score"] == "0 / 1"


def test_to_bigquery() -> None:
    """Test to_bigquery export without requiring pandas."""
    utils = EvalUtils(app_name="projects/test_project/locations/l/apps/a")

    # Mock the dataframe and its to_gbq method
    mock_df = MagicMock()

    # Mock out the google.cloud.bigquery and pandas_gbq imports
    sys.modules["google"] = MagicMock()
    sys.modules["google.cloud"] = MagicMock()
    sys.modules["google.cloud.bigquery"] = MagicMock()
    sys.modules["pandas_gbq"] = MagicMock()

    utils.to_bigquery(mock_df, "my_dataset.my_table")

    mock_df.to_gbq.assert_called_once_with(
        destination_table="my_dataset.my_table",
        project_id="test_project",
        if_exists="append",
        credentials=utils.creds,
    )

    # Cleanup mocks
    del sys.modules["google.cloud.bigquery"]
    del sys.modules["pandas_gbq"]


def test_load_golden_eval_from_compressed_yaml() -> None:
    """Test load_golden_eval_from_yaml with compressed format."""
    # We want to test that EvalUtils.load_golden_eval_from_yaml parses this
    # correctly from the local example file.

    test_file_path = "tests/testdata/compressed_example.yaml"
    with (
        patch("cxas_scrapi.utils.eval_utils.uuid.uuid4") as mock_uuid,
        patch("cxas_scrapi.utils.eval_utils.Evaluations") as mock_eval_cls,
    ):
        mock_uuid.return_value = "mock_uuid"
        mock_eval_instance = mock_eval_cls.return_value
        foc_mock = mock_eval_instance.find_or_create_evaluation_expectation
        foc_mock.return_value = (
            "projects/p/locations/l/apps/a/evaluationExpectations/exp1"
        )

        utils = EvalUtils(app_name="projects/p/locations/l/apps/a")
        result = utils.load_golden_eval_from_yaml(test_file_path)

        # Verify "Unlock_Intent1" (the first conversation) was picked up
        assert result["displayName"] == "Unlock_Intent1"
        assert result["tags"] == ["direct", "p0", "compressed_example"]

        # Verify turns
        turns = result["golden"]["turns"]
        assert len(turns) == 2  # 2 turns in Unlock_Intent1

        # Turn 1: Implicit greeting -> Agent response
        # user: None -> event: welcome
        # agent: In a sentence or two...
        turn0_steps = turns[0]["steps"]
        assert turn0_steps[0]["userInput"]["event"]["event"] == "welcome"
        assert (
            turn0_steps[1]["expectation"]["agentResponse"]["chunks"][0]["text"]
            == "In a sentence or two, what are you calling about today?"
        )

        # Turn 2: User input -> Tool calls
        # user: "unlock a phone"
        # agent: # silent transfer (so no agentResponse expectation)
        # tool_calls: retrieve_intent_matches, transfer_to_cx
        turn1_steps = turns[1]["steps"]
        assert turn1_steps[0]["userInput"]["text"] == "unlock a phone"

        # Check tool calls
        # We expect toolCall expectations for each tool in the list
        # The order depends on implementation, but likely sequential

        # First tool: retrieve_intent_matches
        tool1 = turn1_steps[1]["expectation"]["toolCall"]
        assert (
            tool1["tool"]
            == "projects/p/locations/l/apps/a/tools/retrieve_intent_matches"
        )
        assert tool1["id"] == "adk-mock_uuid"

        # Second tool: transfer_to_cx
        tool2 = turn1_steps[2]["expectation"]["toolCall"]
        assert (
            tool2["tool"]
            == "projects/p/locations/l/apps/a/tools/transfer_to_cx"
        )
        assert tool2["id"] == "adk-mock_uuid"
        assert tool2["args"] == {"intent": "Unlock"}

        # Verify evaluation expectations
        eval_exps = result["golden"]["evaluationExpectations"]
        assert len(eval_exps) == 1
        assert (
            eval_exps[0]
            == "projects/p/locations/l/apps/a/evaluationExpectations/exp1"
        )
        mock_eval_instance.find_or_create_evaluation_expectation.assert_any_call(
            llm_prompt=(
                "There must be a transfer_to_cx tool call with the intent "
                "parameter set to Unlock"
            )
        )


def test_load_golden_evals_from_compressed_yaml() -> None:
    """Test load_golden_evals_from_yaml returns all conversations."""
    test_file_path = "tests/testdata/compressed_example.yaml"
    with (
        patch("cxas_scrapi.utils.eval_utils.uuid.uuid4") as mock_uuid,
        patch("cxas_scrapi.utils.eval_utils.Evaluations") as mock_eval_cls,
    ):
        mock_uuid.return_value = "mock_uuid"
        mock_eval_instance = mock_eval_cls.return_value
        mock_eval_instance.find_or_create_evaluation_expectation.side_effect = (
            lambda llm_prompt, **kwargs: f"resolved/{llm_prompt[:10]}"
        )

        utils = EvalUtils(app_name="projects/p/locations/l/apps/a")
        results = utils.load_golden_evals_from_yaml(test_file_path)

        assert isinstance(results, list)
        assert len(results) == 3

        # Verify names
        assert results[0]["displayName"] == "Unlock_Intent1"
        assert results[1]["displayName"] == "Unlock.Intent2"
        assert results[2]["displayName"] == "Datastore_Intent1"

        # Verify expectations were resolved
        assert results[0]["golden"]["evaluationExpectations"][0].startswith(
            "resolved/"
        )
        assert results[2]["golden"]["evaluationExpectations"][0].startswith(
            "resolved/"
        )


def test_load_golden_eval_from_exported_yaml() -> None:
    test_file_path = "tests/testdata/exported_eval_example.yaml"
    with (
        patch("cxas_scrapi.utils.eval_utils.uuid.uuid4") as mock_uuid,
        patch("cxas_scrapi.utils.eval_utils.Evaluations") as mock_eval_cls,
    ):
        mock_uuid.return_value = "mock_uuid"

        # Make the mock stringify the display_name so it passes assertion
        mock_eval_instance = mock_eval_cls.return_value
        mock_eval_instance.find_or_create_evaluation_expectation.side_effect = (
            lambda **kwargs: kwargs.get(
                "display_name", "Simple tool expectation 1"
            )
        )

        utils = EvalUtils(app_name="projects/p/locations/l/apps/a")
        result = utils.load_golden_eval_from_yaml(test_file_path)

        # Verify it returns the parsed data correctly
        assert result["displayName"] == "Basic Product Search Simplified"
        assert len(result["golden"]["turns"]) == 4
        assert (
            result["golden"]["turns"][0]["steps"][0]["userInput"]["event"][
                "event"
            ]
            == "WelcomeEvent"
        )
        assert (
            result["golden"]["evaluationExpectations"][0]
            == "Simple tool expectation 1"
        )


def test_process_dataset_turn_with_tool_mapping() -> None:
    """Test _process_dataset_turn correctly resolves tool names."""
    utils = EvalUtils(app_name="projects/p/locations/l/apps/a")
    utils.tool_map = {
        "my_tool": "projects/p/locations/l/apps/a/tools/resolved_tool"
    }

    turn = {
        "user": "run my tool",
        "tool_calls": [
            {
                "action": "my_tool",
                "args": {"arg1": "val1"},
                "output": "res1",
            }
        ],
    }

    result = utils._process_dataset_turn(Turn.model_validate(turn), {}, False)

    steps = result["steps"]

    # User input step
    assert steps[0]["userInput"]["text"] == "run my tool"

    # Tool call expectation
    tool_call = steps[1]["expectation"]["toolCall"]
    assert (
        tool_call["tool"] == "projects/p/locations/l/apps/a/tools/resolved_tool"
    )
    assert tool_call["args"] == {"arg1": "val1"}

    # Tool response expectation
    tool_res = steps[2]["expectation"]["toolResponse"]
    assert (
        tool_res["tool"] == "projects/p/locations/l/apps/a/tools/resolved_tool"
    )
    assert tool_res["response"] == "res1"


def test_process_dataset_turn_with_multi_agent_responses() -> None:
    """Test _process_dataset_turn with multiple agent responses."""
    utils = EvalUtils(app_name="projects/p/locations/l/apps/a")

    # Case 1: List of responses
    turn_list = {
        "user": "hello",
        "agent": ["response 1", "response 2"],
    }
    result_list = utils._process_dataset_turn(
        Turn.model_validate(turn_list), {}, False
    )
    steps_list = result_list["steps"]
    assert steps_list[0]["userInput"]["text"] == "hello"
    assert (
        steps_list[1]["expectation"]["agentResponse"]["chunks"][0]["text"]
        == "response 1"
    )
    assert (
        steps_list[2]["expectation"]["agentResponse"]["chunks"][0]["text"]
        == "response 2"
    )

    # Case 2: Single string response (backward compatibility)
    turn_str = {
        "user": "hi",
        "agent": "single response",
    }
    result_str = utils._process_dataset_turn(
        Turn.model_validate(turn_str), {}, False
    )
    steps_str = result_str["steps"]
    assert steps_str[0]["userInput"]["text"] == "hi"
    assert (
        steps_str[1]["expectation"]["agentResponse"]["chunks"][0]["text"]
        == "single response"
    )


def test_create_and_run_evaluation_from_yaml() -> None:
    """Test create_and_run_evaluation_from_yaml orchestration."""
    utils = EvalUtils(app_name="projects/p/locations/l/apps/a")

    with (
        patch.object(utils, "load_golden_eval_from_yaml") as mock_load,
        patch.object(utils, "create_evaluation") as mock_create,
        patch.object(utils, "run_evaluation") as mock_run,
    ):
        mock_load.return_value = {"displayName": "Test Eval", "golden": {}}
        mock_created_eval = MagicMock()
        mock_created_eval.display_name = "Test Eval"
        mock_created_eval.name = "projects/p/locations/l/apps/a/evaluations/e1"
        mock_create.return_value = mock_created_eval

        mock_run_res = MagicMock()
        mock_run.return_value = mock_run_res

        res = utils.create_and_run_evaluation_from_yaml("test.yaml")

        mock_load.assert_called_once_with("test.yaml")
        mock_create.assert_called_once_with(
            evaluation={"displayName": "Test Eval", "golden": {}},
            app_name="projects/p/locations/l/apps/a",
        )
        mock_run.assert_called_once_with(
            evaluations=["projects/p/locations/l/apps/a/evaluations/e1"],
            app_name="projects/p/locations/l/apps/a",
            modality="text",
            run_count=None,
        )

        assert res["evaluation"] == mock_created_eval
        assert res["run"] == mock_run_res


def test_load_golden_eval_from_direct_export_yaml() -> None:
    """Test Case 1b: load_golden_eval_from_yaml with direct export format."""
    dummy_yaml = {
        "name": "Direct_Export_Eval",
        "turns": [{"user": "hello", "agent": "hi there"}],
        "expectations": ["Must say hi"],
    }

    with (
        patch("builtins.open", mock_open(read_data="")),
        patch("yaml.safe_load", return_value=dummy_yaml),
        patch("cxas_scrapi.utils.eval_utils.Evaluations") as mock_eval_cls,
    ):
        mock_eval_instance = mock_eval_cls.return_value
        foc_mock = mock_eval_instance.find_or_create_evaluation_expectation
        foc_mock.return_value = "exp/1"

        utils = EvalUtils(
            app_name="projects/mock-project/locations/mock-location/apps/mock-app"
        )
        result = utils.load_golden_eval_from_yaml("dummy.yaml")

        assert result["displayName"] == "Direct_Export_Eval"
        assert len(result["golden"]["turns"]) == 1
        assert result["golden"]["evaluationExpectations"] == ["exp/1"]
        mock_eval_instance.find_or_create_evaluation_expectation.assert_called_once_with(
            llm_prompt="Must say hi"
        )


def test_process_conversation_expectations() -> None:
    """Test _process_conversation_expectations with various formats."""
    utils = EvalUtils(
        app_name="projects/mock-project/locations/mock-location/apps/mock-app"
    )

    with patch.object(
        utils.eval_client, "find_or_create_evaluation_expectation"
    ) as mock_find:
        mock_find.side_effect = ["exp/string", "exp/dict"]

        exps = [
            "Just a string prompt",
            {"prompt": "Dict prompt", "displayName": "My Name"},
            {"other": "format"},
            123,
        ]

        result = utils._process_conversation_expectations(exps)

        assert result == [
            "exp/string",
            "exp/dict",
            "{'other': 'format'}",
            "123",
        ]

        # Check first call
        mock_find.assert_any_call(llm_prompt="Just a string prompt")

        # Check second call
        mock_find.assert_any_call(
            llm_prompt="Dict prompt", display_name="My Name"
        )


def test_evaluate_expectations_with_audio_paths() -> None:
    """Test evaluate_expectations interleaves audio parts when requested."""
    mock_client = MagicMock()
    mock_client.generate.return_value = MagicMock(results=[])

    with tempfile.NamedTemporaryFile(suffix=".wav") as temp_audio:
        temp_audio.write(b"dummy audio data")
        temp_audio.flush()

        audio_paths = {0: temp_audio.name}
        trace = ["User: hello", "Agent: hi there"]
        expectations = [
            {
                "title": "Audio Audit",
                "expectation": "Spoken audio must match text",
                "requires_audio_paths": True,
            }
        ]

        evaluate_expectations(
            gemini_client=mock_client,
            model_name="gemini-2.5-flash",
            trace=trace,
            expectations=expectations,
            audio_paths=audio_paths,
        )

        assert mock_client.generate.called
        kwargs = mock_client.generate.call_args.kwargs
        prompt = kwargs["prompt"]

        prompt_text = prompt[0]
        assert "interleaved raw audio files below" in prompt_text
        assert "Audio Audit: Spoken audio must match text" in prompt_text


def test_eval_utils_credentials_propagation() -> None:
    """Test that custom credentials and kwargs propagate down to all
    sub-clients.
    """
    mock_creds = MagicMock()

    # We mock out internal calls and dependencies during initialization to
    # prevent actual side effects
    with (
        patch("cxas_scrapi.core.evaluations.EvaluationServiceClient"),
        patch("cxas_scrapi.core.tools.Tools.get_tools_map") as mock_tools_map,
        patch(
            "cxas_scrapi.core.agents.Agents.get_agents_map"
        ) as mock_agents_map,
    ):
        mock_tools_map.return_value = {}
        mock_agents_map.return_value = {}

        utils = EvalUtils(
            app_name="projects/p/locations/l/apps/a", creds=mock_creds
        )

        assert utils.creds == mock_creds
        assert utils.tools_client.creds == mock_creds
        assert utils.var_client.creds == mock_creds
        assert utils.agents_client.creds == mock_creds
        assert utils.ch_client.creds == mock_creds
        assert utils.eval_client.creds == mock_creds


# ---------------------------------------------------------------------------
# Turn-level variable injection (multi-turn STABLE replays)
# ---------------------------------------------------------------------------


def _injected_variables(steps: list[dict[str, typing.Any]]) -> list[dict]:
    """Return the variable payloads emitted as userInput steps."""
    return [
        step["userInput"]["variables"]
        for step in steps
        if "userInput" in step and "variables" in step["userInput"]
    ]


def test_process_dataset_turn_injects_turn_level_variables() -> None:
    """Turn-level variables must be emitted even after the first turn.

    STABLE replays each turn in an isolated session, so state has to be
    re-injected on every turn. ``params_injected=True`` means the
    conversation-level parameters were already emitted by an earlier turn; it
    must not suppress this turn's own variables.
    """
    utils = EvalUtils(app_name="projects/p/locations/l/apps/a")

    turn = Turn.model_validate(
        {"user": "1234", "variables": {"auth_status": "success"}}
    )
    result = utils._process_dataset_turn(
        turn, session_params={}, params_injected=True
    )

    assert _injected_variables(result["steps"]) == [{"auth_status": "success"}]
    # Variables must be staged before the user utterance they apply to.
    assert result["steps"][0]["userInput"] == {
        "variables": {"auth_status": "success"}
    }
    assert result["steps"][1]["userInput"]["text"] == "1234"


def test_turn_variables_accept_name_value_list() -> None:
    """The proto-style ``[{name, value}]`` list form is accepted."""
    turn = Turn.model_validate(
        {
            "user": "1234",
            "variables": [
                {"name": "auth_status", "value": "success"},
                {"name": "retry_count", "value": 2},
            ],
        }
    )

    assert turn.variables == {"auth_status": "success", "retry_count": 2}


def test_process_dataset_turn_merges_session_and_turn_variables() -> None:
    """Turn-level variables merge over conversation-level parameters."""
    utils = EvalUtils(app_name="projects/p/locations/l/apps/a")

    turn = Turn.model_validate(
        {"user": "hello", "variables": {"auth_status": "pending"}}
    )
    result = utils._process_dataset_turn(
        turn,
        session_params={"auth_status": "unset", "locale": "en-US"},
        params_injected=False,
    )

    assert _injected_variables(result["steps"]) == [
        {"auth_status": "pending", "locale": "en-US"}
    ]
    assert result["params_injected"] is True


def test_process_dataset_turn_without_variables_is_unchanged() -> None:
    """Turns with no variables must not emit an empty variables step."""
    utils = EvalUtils(app_name="projects/p/locations/l/apps/a")

    result = utils._process_dataset_turn(
        Turn.model_validate({"user": "hello"}),
        session_params={},
        params_injected=True,
    )

    assert _injected_variables(result["steps"]) == []
    assert result["steps"][0]["userInput"]["text"] == "hello"


def test_load_golden_evals_emits_variables_for_every_turn() -> None:
    """Dataset-format goldens keep per-turn variables on turns 2..N."""
    dataset = {
        "conversations": [
            {
                "conversation": "Auth_MultiTurn",
                "turns": [
                    {
                        "user": "I want to check my account",
                        "variables": {"auth_status": "pending"},
                        "agent": "Please provide your pin.",
                    },
                    {
                        "user": "1234",
                        "variables": {"auth_status": "success"},
                        "agent": "Authentication successful.",
                    },
                ],
            }
        ]
    }

    with (
        patch("builtins.open", mock_open(read_data="")),
        patch("yaml.safe_load", return_value=dataset),
        patch("cxas_scrapi.utils.eval_utils.Evaluations"),
    ):
        utils = EvalUtils(app_name="projects/p/locations/l/apps/a")
        result = utils.load_golden_eval_from_yaml("dummy.yaml")

    turns = result["golden"]["turns"]
    assert len(turns) == 2
    assert _injected_variables(turns[0]["steps"]) == [
        {"auth_status": "pending"}
    ]
    assert _injected_variables(turns[1]["steps"]) == [
        {"auth_status": "success"}
    ]


def test_load_golden_evals_direct_export_turn_variables() -> None:
    """Case 1b (direct export) also honours per-turn variables."""
    exported = {
        "displayName": "Mock_MultiTurn_Variable_Drop",
        "turns": [
            {
                "user": "I want to check my account",
                "variables": [{"name": "auth_status", "value": "pending"}],
            },
            {
                "user": "1234",
                "variables": [{"name": "auth_status", "value": "success"}],
            },
        ],
    }

    with (
        patch("builtins.open", mock_open(read_data="")),
        patch("yaml.safe_load", return_value=exported),
        patch("cxas_scrapi.utils.eval_utils.Evaluations"),
    ):
        utils = EvalUtils(app_name="projects/p/locations/l/apps/a")
        result = utils.load_golden_eval_from_yaml("dummy.yaml")

    turns = result["golden"]["turns"]
    assert _injected_variables(turns[0]["steps"]) == [
        {"auth_status": "pending"}
    ]
    assert _injected_variables(turns[1]["steps"]) == [
        {"auth_status": "success"}
    ]


def test_parse_variables_input_name_value_list() -> None:
    """``parse_variables_input`` understands the ``[{name, value}]`` form."""
    parsed = EvalUtils.parse_variables_input(
        [{"name": "a", "value": 1}, {"name": "b", "value": "two"}]
    )
    assert parsed == {"a": 1, "b": "two"}

    # A bare list of names still means "fetch the current value".
    assert EvalUtils.parse_variables_input(["a", "b"]) == {
        "a": None,
        "b": None,
    }


def test_wait_for_run_and_get_results_raw_int_state() -> None:
    """A state the stubs don't define (raw int) ends the wait, not crashes."""
    with patch("cxas_scrapi.utils.eval_utils.Evaluations") as mock_evals:
        client = mock_evals.return_value
        client.get_evaluation_run.side_effect = [
            MagicMock(state=1),
            MagicMock(state=5),
        ]
        client.list_evaluation_results_by_run.return_value = ["result"]
        utils = EvalUtils(app_name="projects/p/locations/l/apps/a")

        with patch("cxas_scrapi.utils.eval_utils.time.sleep") as mock_sleep:
            results = utils.wait_for_run_and_get_results("run")

    assert results == ["result"]
    assert client.get_evaluation_run.call_count == 2
    assert mock_sleep.call_count == 1


def test_wait_for_run_and_get_results_enum_state() -> None:
    """Enum member states are handled as before."""

    class _State(enum.IntEnum):
        RUNNING = 1
        COMPLETED = 2
        ERROR = 3

    for final_state in (_State.COMPLETED, _State.ERROR):
        with patch("cxas_scrapi.utils.eval_utils.Evaluations") as mock_evals:
            client = mock_evals.return_value
            client.get_evaluation_run.side_effect = [
                MagicMock(state=_State.RUNNING),
                MagicMock(state=final_state),
            ]
            client.list_evaluation_results_by_run.return_value = ["result"]
            utils = EvalUtils(app_name="projects/p/locations/l/apps/a")

            with patch("cxas_scrapi.utils.eval_utils.time.sleep") as mock_sleep:
                results = utils.wait_for_run_and_get_results("run")

        assert results == ["result"]
        assert client.get_evaluation_run.call_count == 2
        assert mock_sleep.call_count == 1


def test_wait_for_run_and_get_results_times_out_while_running() -> None:
    """A run that stays pending still raises TimeoutError."""
    with patch("cxas_scrapi.utils.eval_utils.Evaluations") as mock_evals:
        client = mock_evals.return_value
        client.get_evaluation_run.return_value = MagicMock(state=1)
        utils = EvalUtils(app_name="projects/p/locations/l/apps/a")

        with (
            patch("cxas_scrapi.utils.eval_utils.time.sleep"),
            pytest.raises(TimeoutError),
        ):
            utils.wait_for_run_and_get_results("run", timeout_seconds=-1)


def test_evaluate_expectations_preserves_utf8_prompt_and_result() -> None:
    """Expectations stay raw UTF-8 in prompts and survive LLM corruption."""
    fr_exp = (
        "The assistant speaks: 'Votre remboursement de 18,40 $ "
        "apparaîtra sur votre prochaine facture.'"
    )
    mock_client = MagicMock()
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation=(
                    "The assistant speaks: 'Votre remboursement de 18,40 $ "
                    "appara\ttra sur votre prochaine facture.'"
                ),
                status=ExpectationStatus.NOT_MET,
                justification="Missing phrase.",
            )
        ]
    )

    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: Bonjour", "Agent: Voici votre remboursement."],
        expectations=[fr_exp],
    )

    prompt_sent = mock_client.generate.call_args.kwargs["prompt"]
    assert fr_exp in prompt_sent
    assert "\\u00ee" not in prompt_sent
    assert len(results) == 1
    assert results[0].expectation == fr_exp
    assert results[0].status == ExpectationStatus.NOT_MET
    assert results[0].justification == "Missing phrase."


def test_evaluate_expectations_preserves_utf8_partial_results() -> None:
    """Partial LLM outputs still recover matching UTF-8 expectation text."""
    exp_a = "Salutation complète en français."
    exp_b = (
        "Confirmation exacte: 'Votre remboursement apparaîtra "
        "d'ici 2 jours ouvrables.'"
    )
    mock_client = MagicMock()
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation=(
                    "Confirmation exacte: 'Votre remboursement appara\ttra "
                    "d'ici 2 jours ouvrables.'"
                ),
                status=ExpectationStatus.MET,
                justification="Exact match.",
            )
        ]
    )

    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: Bonjour", "Agent: Votre remboursement apparaîtra..."],
        expectations=[exp_a, exp_b],
    )

    assert len(results) == 1
    assert results[0].expectation == exp_b
    assert results[0].status == ExpectationStatus.MET
