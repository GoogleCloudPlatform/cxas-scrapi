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

import json
import typing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, mock_open, patch

import pytest
import yaml
from google.api_core import exceptions as api_exceptions
from google.cloud.ces_v1beta import types

from cxas_scrapi.cli.main import export_eval
from cxas_scrapi.core.evaluations import Evaluations, ExportFormat


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_evaluations_list(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.list_evaluations."""
    mock_client = mock_client_cls.return_value
    mock_eval = MagicMock()
    mock_eval.name = "projects/p/locations/l/apps/a/evaluations/e1"
    mock_eval.display_name = "Eval 1"
    mock_client.list_evaluations.return_value = [mock_eval]

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    res = evals_client.list_evaluations()

    assert len(res) == 1
    assert res[0].display_name == "Eval 1"
    mock_client.list_evaluations.assert_called_once()


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_evaluations_get_map(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.get_evaluations_map."""
    mock_client = mock_client_cls.return_value

    mock_eval1 = MagicMock()
    mock_eval1.name = "projects/p/locations/l/apps/a/evaluations/e1"
    mock_eval1.display_name = "Eval 1"
    mock_eval1.golden = True
    mock_eval1.scenario = None

    mock_eval2 = MagicMock()
    mock_eval2.name = "projects/p/locations/l/apps/a/evaluations/e2"
    mock_eval2.display_name = "Eval 2"
    mock_eval2.golden = None
    mock_eval2.scenario = True

    mock_client.list_evaluations.return_value = [mock_eval1, mock_eval2]

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")

    res_normal = evals_client.get_evaluations_map()
    assert (
        res_normal["goldens"]["projects/p/locations/l/apps/a/evaluations/e1"]
        == "Eval 1"
    )
    assert (
        res_normal["scenarios"]["projects/p/locations/l/apps/a/evaluations/e2"]
        == "Eval 2"
    )

    res_reverse = evals_client.get_evaluations_map(reverse=True)
    assert (
        res_reverse["goldens"]["Eval 1"]
        == "projects/p/locations/l/apps/a/evaluations/e1"
    )
    assert (
        res_reverse["scenarios"]["Eval 2"]
        == "projects/p/locations/l/apps/a/evaluations/e2"
    )


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_evaluations_get(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.get_evaluation."""
    mock_client = mock_client_cls.return_value
    mock_eval = MagicMock()
    mock_eval.name = "projects/p/locations/l/apps/a/evaluations/e1"
    mock_client.get_evaluation.return_value = mock_eval

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    res = evals_client.get_evaluation(
        "projects/p/locations/l/apps/a/evaluations/e1"
    )

    assert res.name == "projects/p/locations/l/apps/a/evaluations/e1"
    mock_client.get_evaluation.assert_called_once()


def test_eval_dict_to_yaml() -> None:
    """Test static method eval_dict_to_yaml for the new dataset format."""
    eval_dict = {
        "display_name": "Test Eval",
        "golden": {
            "turns": [
                {
                    "steps": [
                        {
                            "user_input": {
                                "text": "hi",
                                "variables": {"locale": "en-US"},
                            }
                        },
                        {
                            "expectation": {
                                "agent_response": {
                                    "chunks": [{"text": "hello"}]
                                }
                            }
                        },
                        {
                            "expectation": {
                                "agent_transfer": {
                                    "target_agent": "projects/123/agents/456"
                                }
                            }
                        },
                        {
                            "user_input": {
                                "text": "next turn",
                                "variables": {"user": "test"},
                            }
                        },
                        {
                            "expectation": {
                                "tool_call": {
                                    "tool": "my_tool",
                                    "args": {"param": "val"},
                                }
                            }
                        },
                    ]
                }
            ],
            "evaluation_expectations": ["projects/123/expectations/abc"],
        },
    }

    res = Evaluations.eval_dict_to_yaml(eval_dict)

    # Check dataset format structure
    assert "conversations" in res
    assert len(res["conversations"]) == 1

    conv = res["conversations"][0]
    assert conv["conversation"] == "Test Eval"

    # Check session parameters extracted from userInput
    assert conv.get("session_parameters") == {"locale": "en-US", "user": "test"}

    # Check expectations logic
    assert conv["expectations"] == ["projects/123/expectations/abc"]

    # Check turn splitting
    # Turn 1: user "hi", agent "hello", tool_call transfer_to_agent
    # Turn 2: user "next turn", tool_call my_tool
    turns = conv["turns"]
    assert len(turns) == 2

    assert turns[0]["user"] == "hi"
    assert turns[0]["agent"] == "hello"
    assert len(turns[0]["tool_calls"]) == 1
    assert turns[0]["tool_calls"][0]["action"] == "transfer_to_agent"
    assert turns[0]["tool_calls"][0]["agent"] == "projects/123/agents/456"

    assert turns[1]["user"] == "next turn"
    assert len(turns[1]["tool_calls"]) == 1
    assert turns[1]["tool_calls"][0]["action"] == "my_tool"
    assert turns[1]["tool_calls"][0]["args"] == {"param": "val"}


def test_eval_dict_to_yaml_multi_agent() -> None:
    """Test eval_dict_to_yaml with multiple agent responses in a single turn."""
    eval_dict = {
        "display_name": "Test Multi Agent Eval",
        "golden": {
            "turns": [
                {
                    "steps": [
                        {
                            "user_input": {
                                "text": "hi",
                            }
                        },
                        {
                            "expectation": {
                                "agent_response": {
                                    "chunks": [{"text": "hello response 1"}]
                                }
                            }
                        },
                        {
                            "expectation": {
                                "agent_response": {
                                    "chunks": [{"text": "hello response 2"}]
                                }
                            }
                        },
                    ]
                }
            ],
        },
    }

    res = Evaluations.eval_dict_to_yaml(eval_dict)

    assert "conversations" in res
    assert len(res["conversations"]) == 1

    conv = res["conversations"][0]
    assert conv["conversation"] == "Test Multi Agent Eval"

    turns = conv["turns"]
    assert len(turns) == 1

    assert turns[0]["user"] == "hi"
    assert turns[0]["agent"] == ["hello response 1", "hello response 2"]


@patch("cxas_scrapi.core.evaluations.Evaluations.get_evaluation")
def test_export_evaluation(mock_get_eval: typing.Any) -> None:
    """Test Evaluations.export_evaluation."""
    mock_obj = MagicMock()
    mock_obj.display_name = "Exported Eval"

    # Mock the to_dict method
    with patch("cxas_scrapi.core.evaluations.type") as mock_type:
        mock_to_dict = MagicMock(
            return_value={
                "display_name": "Exported Eval",
                "golden": {"turns": []},
            }
        )
        mock_type.return_value.to_dict = mock_to_dict

        evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
        # We also need to mock credentials properly if it tries to init client
        with patch("cxas_scrapi.core.evaluations.EvaluationServiceClient"):
            yaml_str = evals_client.export_evaluation(
                "projects/p/locations/l/apps/a/evaluations/e1"
            )
            assert "conversation: Exported Eval" in yaml_str

            json_str = evals_client.export_evaluation(
                "projects/p/locations/l/apps/a/evaluations/e1",
                output_format=ExportFormat.JSON,
            )
            assert '"conversation": "Exported Eval"' in json_str


@patch("cxas_scrapi.core.evaluations.Evaluations.get_evaluation_expectation")
@patch("cxas_scrapi.core.evaluations.Evaluations.get_evaluation")
def test_export_evaluation_sideload_keeps_display_name(
    mock_get_eval: typing.Any,
    mock_get_exp: typing.Any,
    tmp_path: typing.Any,
) -> None:
    """Sideloaded expectations keep the platform display name."""
    exp_ref = "projects/p/locations/l/apps/a/evaluationExpectations/exp-1"
    prompt = "Is the agent reply grounded in the tool response?"

    mock_exp = MagicMock()
    mock_exp.display_name = "grounding-check"
    mock_exp.llm_criteria.prompt = prompt
    mock_get_exp.return_value = mock_exp

    with patch("cxas_scrapi.core.evaluations.type") as mock_type:
        mock_type.return_value.to_dict = MagicMock(
            return_value={
                "display_name": "Exported Eval",
                "golden": {
                    "turns": [],
                    "evaluation_expectations": [exp_ref],
                },
            }
        )

        evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
        with patch("cxas_scrapi.core.evaluations.EvaluationServiceClient"):
            evals_client.export_evaluation(
                "projects/p/locations/l/apps/a/evaluations/e1",
                output_path=str(tmp_path / "golden.yaml"),
            )

    sideloaded = list((tmp_path / "evaluationExpectations").glob("*.json"))
    assert len(sideloaded) == 1

    content = json.loads(sideloaded[0].read_text(encoding="utf-8"))
    assert content["displayName"] == "grounding-check"
    assert content["llmCriteria"]["prompt"] == prompt


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_import_evaluations(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.import_evaluations."""
    mock_client = mock_client_cls.return_value
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")

    # Test GCS URI
    evals_client.import_evaluations(
        gcs_uri="gs://bucket/file.csv", conflict_strategy=1
    )
    mock_client.import_evaluations.assert_called_once()

    mock_client.import_evaluations.reset_mock()

    # Test CSV Content
    evals_client.import_evaluations(csv_content=b"foo,bar")
    mock_client.import_evaluations.assert_called_once()

    mock_client.import_evaluations.reset_mock()

    # Test Conversations
    evals_client.import_evaluations(
        conversations=["projects/p/locations/l/apps/a/conversations/c1"]
    )
    mock_client.import_evaluations.assert_called_once()


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_list_evaluation_expectations(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.list_evaluation_expectations."""
    mock_client = mock_client_cls.return_value
    mock_client.list_evaluation_expectations.return_value = ["exp1", "exp2"]

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    res = evals_client.list_evaluation_expectations()

    assert len(res) == 2
    mock_client.list_evaluation_expectations.assert_called_once()


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_get_evaluation_expectation(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.get_evaluation_expectation."""
    mock_client = mock_client_cls.return_value
    mock_exp = MagicMock()
    mock_exp.name = "projects/p/locations/l/apps/a/evaluationExpectations/e1"
    mock_client.get_evaluation_expectation.return_value = mock_exp

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    res = evals_client.get_evaluation_expectation(
        "projects/p/locations/l/apps/a/evaluationExpectations/e1"
    )

    assert res.name == "projects/p/locations/l/apps/a/evaluationExpectations/e1"
    mock_client.get_evaluation_expectation.assert_called_once()


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_create_evaluation_expectation(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.create_evaluation_expectation."""
    mock_client = mock_client_cls.return_value
    mock_client.create_evaluation_expectation.return_value = MagicMock(
        name="created_exp"
    )

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")

    # Test with dict
    evals_client.create_evaluation_expectation({"display_name": "New Exp"})

    mock_client.create_evaluation_expectation.assert_called_once()


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_update_evaluation_expectation(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.update_evaluation_expectation."""
    mock_client = mock_client_cls.return_value

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    mock_exp = types.EvaluationExpectation(display_name="Exp 1")
    evals_client.update_evaluation_expectation(mock_exp)

    mock_client.update_evaluation_expectation.assert_called_once()


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_delete_evaluation_expectation(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.delete_evaluation_expectation."""
    mock_client = mock_client_cls.return_value

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    evals_client.delete_evaluation_expectation(
        "projects/p/locations/l/apps/a/evaluationExpectations/e1"
    )

    mock_client.delete_evaluation_expectation.assert_called_once()


@patch("cxas_scrapi.core.evaluations.AgentServiceClient")
def test_get_evaluation_thresholds(mock_agent_client_cls: typing.Any) -> None:
    """Test Evaluations.get_evaluation_thresholds."""
    mock_agent_client = mock_agent_client_cls.return_value

    # Create a mock App with thresholds
    app_obj = types.App()

    # Safely assign values simulating what the API would return
    metrics_thresholds = app_obj.evaluation_metrics_thresholds
    thresholds = metrics_thresholds.golden_evaluation_metrics_thresholds
    turn_thresholds = thresholds.turn_level_metrics_thresholds
    turn_thresholds.semantic_similarity_success_threshold = 3
    turn_thresholds.overall_tool_invocation_correctness_threshold = 1.0

    mock_agent_client.get_app.return_value = app_obj

    with patch(
        "cxas_scrapi.core.evaluations.json_format.MessageToDict"
    ) as mock_message_to_dict:
        mock_message_to_dict.return_value = {
            "evaluation_metrics_thresholds": {
                "golden_evaluation_metrics_thresholds": {
                    "turn_level_metrics_thresholds": {
                        "semantic_similarity_success_threshold": 3
                    }
                }
            }
        }
        evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
        res = evals_client.get_evaluation_thresholds()

    mock_agent_client.get_app.assert_called_once()

    assert "golden_evaluation_metrics_thresholds" in res
    assert (
        res["golden_evaluation_metrics_thresholds"][
            "turn_level_metrics_thresholds"
        ]["semantic_similarity_success_threshold"]
        == 3
    )


@patch("cxas_scrapi.core.evaluations.types")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_run_evaluation(
    mock_client_cls: typing.Any, mock_types: typing.Any
) -> None:
    """Test Evaluations.run_evaluation."""

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")

    mock_map = {
        "goldens": {
            "First Golden": "projects/p/locations/l/apps/a/evaluations/g1",
            "Second Golden": "projects/p/locations/l/apps/a/evaluations/g2",
        },
        "scenarios": {
            "First Scenario": "projects/p/locations/l/apps/a/evaluations/s1"
        },
    }

    with patch.object(
        evals_client, "_get_or_load_evals_map", return_value=mock_map
    ):
        # Test running by display name list
        mock_types.RunEvaluationRequest.reset_mock()
        evals_client.run_evaluation(
            evaluations=["First Golden", "First Scenario"]
        )
        request_kwargs = mock_types.RunEvaluationRequest.call_args[1]
        assert set(request_kwargs["evaluations"]) == {
            "projects/p/locations/l/apps/a/evaluations/g1",
            "projects/p/locations/l/apps/a/evaluations/s1",
        }

        # Test single evaluation display name
        mock_types.RunEvaluationRequest.reset_mock()
        evals_client.run_evaluation(evaluations="Second Golden")
        request_kwargs = mock_types.RunEvaluationRequest.call_args[1]
        assert list(request_kwargs["evaluations"]) == [
            "projects/p/locations/l/apps/a/evaluations/g2"
        ]

        # Test run by eval_type "goldens"
        mock_types.RunEvaluationRequest.reset_mock()
        evals_client.run_evaluation(eval_type="goldens")
        request_kwargs = mock_types.RunEvaluationRequest.call_args[1]
        assert set(request_kwargs["evaluations"]) == {
            "projects/p/locations/l/apps/a/evaluations/g1",
            "projects/p/locations/l/apps/a/evaluations/g2",
        }

        # Test run by eval_type "all"
        mock_types.RunEvaluationRequest.reset_mock()
        evals_client.run_evaluation(eval_type="all")
        request_kwargs = mock_types.RunEvaluationRequest.call_args[1]
        assert len(request_kwargs["evaluations"]) == 3

        # Test error cases
        with pytest.raises(ValueError):  # noqa: PT011
            evals_client.run_evaluation()

        with pytest.raises(ValueError):  # noqa: PT011
            evals_client.run_evaluation(evaluations=["Not Found"])


@patch("cxas_scrapi.core.evaluations.types")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_get_evaluation_run(
    mock_client_cls: typing.Any, mock_types: typing.Any
) -> None:
    """Test Evaluations.get_evaluation_run."""
    mock_client = mock_client_cls.return_value
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")

    mock_types.GetEvaluationRunRequest.reset_mock()
    evals_client.get_evaluation_run(
        evaluation_run_id="projects/p/locations/l/apps/a/evaluationRuns/r1"
    )

    mock_client.get_evaluation_run.assert_called_once()
    request_kwargs = mock_types.GetEvaluationRunRequest.call_args[1]
    assert (
        request_kwargs["name"]
        == "projects/p/locations/l/apps/a/evaluationRuns/r1"
    )


@patch("cxas_scrapi.core.evaluations.types")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_list_evaluation_results_by_run(
    mock_client_cls: typing.Any, mock_types: typing.Any
) -> None:
    """Test Evaluations.list_evaluation_results_by_run."""
    mock_client = mock_client_cls.return_value
    mock_run = MagicMock()
    mock_run.evaluation_results = ["res1", "res2"]
    mock_client.get_evaluation_run.return_value = mock_run

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")

    res = evals_client.list_evaluation_results_by_run(
        evaluation_run_id="projects/p/locations/l/apps/other/evaluationRuns/r1"
    )

    mock_client.get_evaluation_run.assert_called_once_with(
        name="projects/p/locations/l/apps/other/evaluationRuns/r1"
    )
    assert mock_client.get_evaluation_result.call_count == 2
    assert len(res) == 2

    # Test error condition
    with pytest.raises(ValueError):  # noqa: PT011
        evals_client.list_evaluation_results_by_run(
            evaluation_run_id="invalid_format"
        )


class MockEval:
    """Mock Evaluation proto object for testing."""

    def __init__(self, display_name: typing.Any, data_dict: typing.Any) -> None:
        self.display_name = display_name
        self.data_dict = data_dict

    @classmethod
    def to_dict(cls, obj: typing.Any) -> typing.Any:
        return obj.data_dict


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_build_search_index(mock_client_cls: typing.Any) -> None:
    """Test Evaluations.build_search_index."""
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    evals_client.list_evaluations = MagicMock(
        return_value=[
            MockEval(
                "My Eval 1", {"foo": "bar", "tools": "projects/p/tools/t1"}
            ),
            MockEval("My Eval 2", {"foo": "baz", "variables": "var_1"}),
        ]
    )

    evals_client.build_search_index()

    assert len(evals_client._eval_search_index) == 2
    assert "projects/p/tools/t1" in evals_client._eval_search_index["My Eval 1"]
    assert "var_1" in evals_client._eval_search_index["My Eval 2"]

    # Test that calling it again without force=True doesn't rebuild
    evals_client.list_evaluations = MagicMock()
    evals_client.build_search_index()
    evals_client.list_evaluations.assert_not_called()

    # Test force=True
    evals_client.build_search_index(force=True)
    evals_client.list_evaluations.assert_called_once()


@patch("cxas_scrapi.core.evaluations.Agents")
@patch("cxas_scrapi.core.evaluations.Tools")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_search_evaluations(
    mock_client_cls: typing.Any,
    mock_tools_cls: typing.Any,
    mock_agents_cls: typing.Any,
) -> None:
    """Test Evaluations.search_evaluations."""
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    evals_client.list_evaluations = MagicMock(
        return_value=[
            MockEval(
                "Eval Tool 1",
                {"tools": "projects/p/tools/t1", "variables": "var1"},
            ),
            MockEval("Eval Agent 1", {"agents": "projects/p/agents/a1"}),
            MockEval(
                "Eval Both",
                {
                    "tools": "projects/p/tools/t2",
                    "agents": "projects/p/agents/a1",
                },
            ),
        ]
    )

    mock_tools_instance = mock_tools_cls.return_value
    mock_tools_instance.get_tools_map.return_value = {
        "My Tool 1": "projects/p/tools/t1",
        "My Tool 2": "projects/p/tools/t2",
    }

    mock_agents_instance = mock_agents_cls.return_value
    mock_agents_instance.get_agents_map.return_value = {
        "My Agent 1": "projects/p/agents/a1",
    }

    # Search for tool 1
    res = evals_client.search_evaluations(
        app_name="projects/p/locations/l/apps/a", tools=["My Tool 1"]
    )
    assert res == ["Eval Tool 1"]

    # Search for agent 1
    res = evals_client.search_evaluations(
        app_name="projects/p/locations/l/apps/a", agents=["My Agent 1"]
    )
    assert set(res) == {"Eval Agent 1", "Eval Both"}

    # Search by variable
    res = evals_client.search_evaluations(
        app_name="projects/p/locations/l/apps/a", variables=["var1"]
    )
    assert res == ["Eval Tool 1"]

    # Search by multiple
    res = evals_client.search_evaluations(
        app_name="projects/p/locations/l/apps/a",
        tools=["My Tool 2"],
        agents=["My Agent 1"],
    )
    assert res == ["Eval Both"]

    # Test error cases
    with pytest.raises(ValueError):  # noqa: PT011
        evals_client.search_evaluations(
            app_name="projects/p/locations/l/apps/a", tools=["Invalid Tool"]
        )

    with pytest.raises(ValueError):  # noqa: PT011
        evals_client.search_evaluations(
            app_name="projects/p/locations/l/apps/a", agents=["Invalid Agent"]
        )

    with pytest.raises(
        ValueError, match="Must provide at least one search term"
    ):
        evals_client.search_evaluations(
            app_name="projects/p/locations/l/apps/a"
        )


@patch("cxas_scrapi.core.evaluations.json_format")
@patch("cxas_scrapi.core.evaluations.types")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_evaluations_create_evaluation(
    mock_client_cls: typing.Any,
    mock_types: typing.Any,
    mock_json_format: typing.Any,
) -> None:
    """Test Evaluations.create_evaluation."""
    mock_client = mock_client_cls.return_value
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")

    # Test with dict
    evaluation_dict = {"display_name": "New Eval"}
    mock_eval_msg = MagicMock()
    mock_types.Evaluation.return_value = mock_eval_msg

    evals_client.create_evaluation(evaluation=evaluation_dict)

    mock_json_format.ParseDict.assert_called_once_with(
        evaluation_dict, mock_eval_msg._pb, ignore_unknown_fields=True
    )
    mock_types.CreateEvaluationRequest.assert_called_once_with(
        parent="projects/p/locations/l/apps/a", evaluation=mock_eval_msg
    )
    mock_client.create_evaluation.assert_called_once()

    # Test with object
    mock_client.create_evaluation.reset_mock()
    mock_types.CreateEvaluationRequest.reset_mock()
    evaluation_obj = MagicMock()

    evals_client.create_evaluation(evaluation=evaluation_obj)

    mock_types.CreateEvaluationRequest.assert_called_once_with(
        parent="projects/p/locations/l/apps/a", evaluation=evaluation_obj
    )
    mock_client.create_evaluation.assert_called_once()

    # Test missing app_name
    evals_client.app_name = None
    with pytest.raises(ValueError, match="app_name is required"):
        evals_client.create_evaluation(evaluation=evaluation_dict)


@patch("os.makedirs")
@patch.object(Evaluations, "export_evaluation")
@patch.object(Evaluations, "get_evaluations_map")
def test_bulk_export_evals(
    mock_get_map: typing.Any, mock_export: typing.Any, mock_makedirs: typing.Any
) -> None:
    """Test Evaluations.bulk_export_evals."""
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")

    # Mock get_evaluations_map
    mock_get_map.return_value = {
        "goldens": {
            "Golden 1": "projects/p/locations/l/apps/a/evaluations/g1",
            "Golden-2!": "projects/p/locations/l/apps/a/evaluations/g2",
        },
        "scenarios": {
            "Scenario 1": "projects/p/locations/l/apps/a/evaluations/s1"
        },
    }

    # Mock export_evaluation
    mock_export.return_value = "yaml_content"

    # Test 1: Exporting goldens
    evals_client.bulk_export_evals("goldens", "/valid/dir")

    # 2 exports should happen
    assert mock_export.call_count == 2
    mock_export.assert_any_call(
        "projects/p/locations/l/apps/a/evaluations/g1",
        output_format=ExportFormat.YAML,
        output_path="/valid/dir/evals/Golden_1.yaml",
    )
    mock_export.assert_any_call(
        "projects/p/locations/l/apps/a/evaluations/g2",
        output_format=ExportFormat.YAML,
        output_path="/valid/dir/evals/Golden-2_.yaml",
    )

    # Check that dir was made
    mock_makedirs.assert_called_with("/valid/dir/evals", exist_ok=True)

    # Reset mocks
    mock_export.reset_mock()
    mock_makedirs.reset_mock()

    # Test 2: Exporting scenarios
    evals_client.bulk_export_evals("scenarios", "/valid/dir")

    assert mock_export.call_count == 1
    mock_export.assert_called_once_with(
        "projects/p/locations/l/apps/a/evaluations/s1",
        output_format=ExportFormat.YAML,
        output_path="/valid/dir/evals/Scenario_1.yaml",
    )

    # Test 3: Bad type
    with pytest.raises(
        ValueError, match="eval_type must be either 'goldens' or 'scenarios'"
    ):
        evals_client.bulk_export_evals("typo", "/valid/dir")

    # Test 4: File write exception inside the loop (invalid file path logic,
    # caught by try/except)
    mock_export.reset_mock()
    mock_export.side_effect = Exception("Export failed")

    # This shouldn't crash, it should catch Exception and print failure
    m_open = mock_open()
    with patch("builtins.open", m_open):
        evals_client.bulk_export_evals("scenarios", "/valid/dir")
    assert mock_export.call_count == 1

    # Test 5: Invalid directory (os.makedirs fails)
    mock_makedirs.side_effect = PermissionError("Permission denied")
    with pytest.raises(PermissionError):
        evals_client.bulk_export_evals("scenarios", "/invalid/dir")


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_list_evaluation_results_by_run_parallel(
    mock_client_cls: typing.Any,
) -> None:
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    evals_client.client.get_evaluation_run.return_value = SimpleNamespace(
        evaluation_results=[
            "projects/p/locations/l/apps/a/evaluations/e1/results/r1",
            "projects/p/locations/l/apps/a/evaluations/e2/results/r2",
            "projects/p/locations/l/apps/a/evaluations/e3/results/r3",
        ]
    )
    evals_client.client.get_evaluation_result.side_effect = lambda name: (
        SimpleNamespace(name=name)
    )

    res = evals_client.list_evaluation_results_by_run(
        "projects/p/locations/l/apps/a/evaluationRuns/run-1"
    )
    assert [r.name for r in res] == [
        "projects/p/locations/l/apps/a/evaluations/e1/results/r1",
        "projects/p/locations/l/apps/a/evaluations/e2/results/r2",
        "projects/p/locations/l/apps/a/evaluations/e3/results/r3",
    ]


@patch("cxas_scrapi.core.evaluations.Tools")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_update_evaluation_falls_back_to_replace_on_501(
    mock_client_cls: typing.Any,
    mock_tools_cls: typing.Any,
) -> None:
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    mock_tools_cls.return_value.get_tools_map.return_value = {
        "lookup_account": "projects/p/locations/l/apps/a/tools/tool-123"
    }
    evals_client.list_evaluations = MagicMock(
        return_value=[
            SimpleNamespace(
                name="projects/p/locations/l/apps/a/evaluations/ev-old",
                display_name="golden_case_1",
            )
        ]
    )
    evals_client.client.update_evaluation.side_effect = RuntimeError(
        "501 Not Implemented: UpdateEvaluation is not implemented"
    )
    evals_client.delete_evaluation = MagicMock()
    evals_client.create_evaluation = MagicMock(
        return_value=SimpleNamespace(
            name="projects/p/locations/l/apps/a/evaluations/ev-new",
            display_name="golden_case_1",
        )
    )

    payload = {
        "displayName": "golden_case_1",
        "golden": {
            "turns": [
                {
                    "steps": [
                        {
                            "expectation": {
                                "toolCall": {"displayName": "lookup_account"}
                            }
                        }
                    ]
                }
            ]
        },
    }
    res = evals_client.update_evaluation(
        evaluation=payload,
        app_name="projects/p/locations/l/apps/a",
    )

    evals_client.delete_evaluation.assert_called_once_with(
        name="projects/p/locations/l/apps/a/evaluations/ev-old",
        force=True,
    )
    evals_client.create_evaluation.assert_called_once()
    assert (
        payload["golden"]["turns"][0]["steps"][0]["expectation"]["toolCall"][
            "tool"
        ]
        == "projects/p/locations/l/apps/a/tools/tool-123"
    )
    assert res.name == "projects/p/locations/l/apps/a/evaluations/ev-new"


@patch("cxas_scrapi.core.evaluations.Tools")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_sync_evaluations_upserts_and_prunes_by_tag(
    mock_client_cls: typing.Any,
    mock_tools_cls: typing.Any,
) -> None:
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    mock_tools_cls.return_value.get_tools_map.return_value = {}
    evals_client.list_evaluations = MagicMock(
        return_value=[
            SimpleNamespace(
                name="projects/p/locations/l/apps/a/evaluations/ev-keep",
                display_name="case_keep",
                tags=["tool-eval"],
            ),
            SimpleNamespace(
                name="projects/p/locations/l/apps/a/evaluations/ev-stale",
                display_name="case_stale",
                tags=["tool-eval"],
            ),
            SimpleNamespace(
                name="projects/p/locations/l/apps/a/evaluations/ev-other",
                display_name="case_other",
                tags=["other-suite"],
            ),
        ]
    )
    evals_client.delete_evaluation = MagicMock()
    evals_client.create_evaluation = MagicMock(
        return_value=SimpleNamespace(
            name="projects/p/locations/l/apps/a/evaluations/ev-keep-new",
            display_name="case_keep",
        )
    )

    summary = evals_client.sync_evaluations(
        evaluations=[{"displayName": "case_keep", "tags": ["tool-eval"]}],
        app_name="projects/p/locations/l/apps/a",
        prune=True,
        prune_tag="tool-eval",
    )

    assert summary["pushed"] == ["case_keep"]
    assert summary["pruned"] == ["case_stale"]
    assert evals_client.delete_evaluation.call_count == 2


@patch("cxas_scrapi.core.evaluations.types")
def test_run_evaluation_normalizes_project_number_to_app_project_id(
    mock_types: typing.Any,
) -> None:
    app_id_path = "projects/cymbal-cx-dev/locations/us/apps/app-123"
    with patch("cxas_scrapi.core.evaluations.EvaluationServiceClient"):
        evals_client = Evaluations(app_name=app_id_path)

    numeric_map = {
        "goldens": {
            "Golden One": (
                "projects/987654321012/locations/us/apps/app-123/evaluations/g1"
            ),
        },
        "scenarios": {
            "Scenario One": (
                "projects/987654321012/locations/us/apps/app-123/evaluations/s1"
            ),
        },
    }

    with patch.object(
        evals_client, "_get_or_load_evals_map", return_value=numeric_map
    ) as mock_load_map:
        evals_client.run_evaluation(
            app_name=f"{app_id_path}/",
            evaluations=[f"{app_id_path}/evaluations/g1"],
            eval_type="all",
        )
        mock_load_map.assert_called_once_with(app_id_path)

    cross_app = (
        "projects/987654321012/locations/us/apps/other-app/evaluations/x1"
    )
    cross_loc = "projects/987654321012/locations/eu/apps/app-123/evaluations/x2"
    with patch.object(evals_client, "_get_or_load_evals_map") as mock_skip_map:
        evals_client.run_evaluation(
            evaluations=[
                (
                    "  projects/987654321012/locations/us/apps/app-123/"
                    "evaluations/g9/  "
                ),
                f"{cross_app}/",
                cross_app,
                cross_loc,
            ]
        )
        mock_skip_map.assert_not_called()

    assert evals_client.client.run_evaluation.call_count == 2
    calls = mock_types.RunEvaluationRequest.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["app"] == app_id_path
    assert calls[0].kwargs["evaluations"] == [
        f"{app_id_path}/evaluations/g1",
        f"{app_id_path}/evaluations/s1",
    ]
    assert calls[1].kwargs["evaluations"] == [
        f"{app_id_path}/evaluations/g9",
        cross_app,
        cross_loc,
    ]


def test_run_evaluation_rest_normalizes_and_deduplicates_evaluations() -> None:
    app_id_path = "projects/cymbal-cx-dev/locations/us/apps/app-123"
    cross_app = (
        "projects/987654321012/locations/us/apps/other-app/evaluations/x1"
    )
    with patch("cxas_scrapi.core.evaluations.EvaluationServiceClient"):
        evals_client = Evaluations(app_name=app_id_path)

    mock_session = MagicMock()
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"name": "operations/op-1"}
    mock_session.post.return_value = mock_resp
    with patch.object(
        evals_client, "_get_rest_session", return_value=mock_session
    ):
        evals_client.run_evaluation_rest(
            app_name=f"{app_id_path}/",
            evaluations=[
                (
                    "  projects/987654321012/locations/us/apps/app-123/"
                    "evaluations/s1/  "
                ),
                f"{app_id_path}/evaluations/s1",
                f"{cross_app}/",
                cross_app,
            ],
        )

    posted_url = mock_session.post.call_args[0][0]
    assert posted_url.endswith(f"/v1beta/{app_id_path}:runEvaluation")
    posted_body = mock_session.post.call_args[1]["json"]
    assert posted_body["evaluations"] == [
        f"{app_id_path}/evaluations/s1",
        cross_app,
    ]


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_export_evaluation_dual_failure_raises_and_preserves_file(
    mock_client_cls: typing.Any,
    tmp_path: Path,
) -> None:
    """Dual gRPC and REST failure raises chained error without overwriting."""
    existing_file = tmp_path / "account_inquiry.yaml"
    original_bytes = b"conversations:\n  - conversation: Existing_Eval\n"
    existing_file.write_bytes(original_bytes)

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    grpc_err = api_exceptions.ServiceUnavailable("gRPC 503 unavailable")
    rest_err = ConnectionError("REST 503 unavailable")
    evals_client.get_evaluation = MagicMock(side_effect=grpc_err)
    evals_client.get_evaluation_rest = MagicMock(side_effect=rest_err)

    with pytest.raises(
        ConnectionError, match="REST 503 unavailable"
    ) as exc_info:
        evals_client.export_evaluation(
            "projects/p/locations/l/apps/a/evaluations/e1",
            output_path=str(existing_file),
        )

    assert exc_info.value is rest_err
    assert exc_info.value.__cause__ is grpc_err
    assert existing_file.read_bytes() == original_bytes


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_export_evaluation_dual_failure_same_exception_no_cause_cycle(
    mock_client_cls: typing.Any,
    tmp_path: Path,
) -> None:
    """Shared exception instance across gRPC and REST avoids cause cycle."""
    existing_file = tmp_path / "account_inquiry.yaml"
    original_bytes = b"original: true\n"
    existing_file.write_bytes(original_bytes)

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    shared_err = RuntimeError("shared transport error")
    evals_client.get_evaluation = MagicMock(side_effect=shared_err)
    evals_client.get_evaluation_rest = MagicMock(side_effect=shared_err)

    with pytest.raises(
        RuntimeError, match="shared transport error"
    ) as exc_info:
        evals_client.export_evaluation(
            "projects/p/locations/l/apps/a/evaluations/e1",
            output_path=str(existing_file),
        )

    assert exc_info.value is shared_err
    assert exc_info.value.__cause__ is None
    assert existing_file.read_bytes() == original_bytes


@pytest.mark.parametrize("rest_payload", [{}, None, [], ["unexpected"]])
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_export_evaluation_grpc_error_empty_rest_raises_grpc_error(
    mock_client_cls: typing.Any,
    tmp_path: Path,
    rest_payload: typing.Any,
) -> None:
    """gRPC failure with empty or non-dict REST payload raises gRPC error."""
    existing_file = tmp_path / "order_lookup.yaml"
    original_bytes = b"conversations:\n  - conversation: Keep_Me\n"
    existing_file.write_bytes(original_bytes)

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    grpc_err = api_exceptions.PermissionDenied("gRPC 403 permission denied")
    evals_client.get_evaluation = MagicMock(side_effect=grpc_err)
    evals_client.get_evaluation_rest = MagicMock(return_value=rest_payload)

    with pytest.raises(
        api_exceptions.PermissionDenied, match="gRPC 403 permission denied"
    ) as exc_info:
        evals_client.export_evaluation(
            "projects/p/locations/l/apps/a/evaluations/e1",
            output_path=str(existing_file),
        )

    assert exc_info.value is grpc_err
    assert existing_file.read_bytes() == original_bytes


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_bulk_export_evals_dual_failure_skips_stub_and_reports_zero(
    mock_client_cls: typing.Any,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """bulk_export_evals writes no stub and reports 0/1 on dual failure."""
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    evals_client.get_evaluations_map = MagicMock(
        return_value={
            "goldens": {
                "account_inquiry": "projects/p/locations/l/apps/a/evaluations/g1"
            },
            "scenarios": {},
        }
    )
    evals_client.get_evaluation = MagicMock(
        side_effect=RuntimeError("gRPC failed")
    )
    evals_client.get_evaluation_rest = MagicMock(
        side_effect=RuntimeError("REST failed")
    )

    evals_client.bulk_export_evals("goldens", str(tmp_path))

    out = capsys.readouterr().out
    assert "Failed to export 'account_inquiry'" in out
    assert "0/1 goldens" in out
    assert not (tmp_path / "evals" / "account_inquiry.yaml").exists()


@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_cli_export_eval_dual_failure_exits_one_and_preserves_file(
    mock_client_cls: typing.Any,
    tmp_path: Path,
) -> None:
    """CLI export_eval exits 1 and leaves pre-existing file untouched."""
    existing_file = tmp_path / "billing_agent.yaml"
    original_bytes = b"conversations:\n  - conversation: Saved_Eval\n"
    existing_file.write_bytes(original_bytes)

    args = SimpleNamespace(
        app_name="projects/p/locations/l/apps/a",
        evaluation_id="projects/p/locations/l/apps/a/evaluations/e1",
        format="yaml",
        output=str(existing_file),
    )

    with (
        patch.object(
            Evaluations,
            "get_evaluation",
            side_effect=RuntimeError("gRPC failed"),
        ),
        patch.object(
            Evaluations,
            "get_evaluation_rest",
            side_effect=ConnectionError("REST failed"),
        ),
        pytest.raises(SystemExit) as exc_info,
    ):
        export_eval(args)

    assert exc_info.value.code == 1
    assert existing_file.read_bytes() == original_bytes


@patch("cxas_scrapi.core.evaluations.Tools")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_export_evaluation_legacy_grpc_suppresses_rest_error(
    mock_client_cls: typing.Any,
    mock_tools_cls: typing.Any,
    tmp_path: Path,
) -> None:
    """Valid gRPC dict without turns/milestones survives REST probe error."""
    mock_tools_cls.return_value.get_tools_map.return_value = {}
    out_file = tmp_path / "legacy_scenario.yaml"

    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    evals_client.get_evaluation = MagicMock(
        return_value={
            "display_name": "Legacy Scenario",
            "scenario": {"task": "Answer account inquiry"},
            "tags": ["legacy"],
        }
    )
    evals_client.get_evaluation_rest = MagicMock(
        side_effect=ConnectionError("REST probe failed")
    )

    content = evals_client.export_evaluation(
        "projects/p/locations/l/apps/a/evaluations/legacy-1",
        output_path=str(out_file),
    )

    parsed = yaml.safe_load(content)
    assert parsed["conversations"][0]["conversation"] == "Legacy Scenario"
    assert parsed["conversations"][0]["tags"] == ["legacy"]
    assert out_file.read_text(encoding="utf-8") == content


@patch("cxas_scrapi.core.evaluations.Tools")
@patch("cxas_scrapi.core.evaluations.EvaluationServiceClient")
def test_export_evaluation_rest_fallback_camelcase_golden_preserves_fields(
    mock_client_cls: typing.Any,
    mock_tools_cls: typing.Any,
    tmp_path: Path,
) -> None:
    """REST fallback parses camelCase golden fields and preserves user keys."""
    mock_tools_cls.return_value.get_tools_map.return_value = {
        "projects/p/locations/l/apps/a/tools/t-mapped": "mapped_tool"
    }
    out_file = tmp_path / "order_lookup_golden.yaml"
    evals_client = Evaluations(app_name="projects/p/locations/l/apps/a")
    evals_client.get_evaluation = MagicMock(
        side_effect=RuntimeError("gRPC proto error")
    )
    evals_client.get_evaluation_rest = MagicMock(
        return_value={
            "displayName": "Order Lookup Golden",
            "tags": ["smoke"],
            "sessionParameters": {
                "customerTier": "standard",
                "nestedMeta": {"regionCode": "us-east"},
            },
            "golden": {
                "turns": [
                    {
                        "steps": [
                            {
                                "userInput": {
                                    "event": {"event": "SESSION_START"},
                                    "variables": {
                                        "sessionLocale": "en-US",
                                        "callerInfo": {"preferredLang": "en"},
                                    },
                                }
                            },
                            {
                                "expectation": {
                                    "agentResponse": {
                                        "chunks": [
                                            {"text": "Hello."},
                                            {"text": "How can I help?"},
                                        ]
                                    }
                                }
                            },
                            {
                                "userInput": {
                                    "text": "Check order 42",
                                    "variables": {"accountId": "acct-42"},
                                }
                            },
                            {
                                "expectation": {
                                    "toolCall": {
                                        "id": 0,
                                        "displayName": "order_lookup",
                                        "args": {
                                            "orderId": "42",
                                            "includeHistory": True,
                                            "filterOpts": {"maxItems": 5},
                                        },
                                    }
                                }
                            },
                            {
                                "expectation": {
                                    "toolResponse": {
                                        "id": 0,
                                        "response": {
                                            "orderStatus": "shipped",
                                            "trackingInfo": {
                                                "trackingCode": "TRK-99"
                                            },
                                        },
                                    }
                                }
                            },
                            {
                                "expectation": {
                                    "toolCall": {
                                        "id": "call-2",
                                        "tool": (
                                            "projects/p/locations/l/apps/a"
                                            "/tools/t-mapped"
                                        ),
                                        "args": {},
                                    }
                                }
                            },
                            {
                                "expectation": {
                                    "toolResponse": {
                                        "id": "unmatched-id",
                                        "tool": "raw_fallback_tool",
                                        "response": {"isOk": True},
                                    }
                                }
                            },
                            {
                                "expectation": {
                                    "agentTransfer": {
                                        "targetAgent": (
                                            "projects/p/locations/l/apps/a"
                                            "/agents/billing_agent"
                                        )
                                    }
                                }
                            },
                        ]
                    }
                ],
                "evaluationExpectations": ["Answer clearly with order status."],
            },
        }
    )

    content = evals_client.export_evaluation(
        "projects/p/locations/l/apps/a/evaluations/g-camel",
        output_path=str(out_file),
    )
    assert out_file.read_text(encoding="utf-8") == content
    parsed = yaml.safe_load(content)

    assert parsed["common_session_parameters"] == {
        "customerTier": "standard",
        "nestedMeta": {"regionCode": "us-east"},
    }
    conv = parsed["conversations"][0]
    assert conv["conversation"] == "Order Lookup Golden"
    assert conv["tags"] == ["smoke"]
    assert conv["session_parameters"] == {
        "sessionLocale": "en-US",
        "callerInfo": {"preferredLang": "en"},
        "accountId": "acct-42",
    }
    assert conv["expectations"] == ["Answer clearly with order status."]
    assert conv["mocks"] == [
        {
            "tool": "order_lookup",
            "response": {
                "orderStatus": "shipped",
                "trackingInfo": {"trackingCode": "TRK-99"},
            },
        },
        {
            "tool": "raw_fallback_tool",
            "response": {"isOk": True},
        },
    ]
    assert len(conv["turns"]) == 2
    assert conv["turns"][0] == {
        "user_event": "SESSION_START",
        "agent": "Hello. How can I help?",
    }
    assert conv["turns"][1] == {
        "user": "Check order 42",
        "tool_calls": [
            {
                "action": "order_lookup",
                "args": {
                    "orderId": "42",
                    "includeHistory": True,
                    "filterOpts": {"maxItems": 5},
                },
            },
            {
                "action": "mapped_tool",
                "args": {},
            },
            {
                "action": "transfer_to_agent",
                "agent": "projects/p/locations/l/apps/a/agents/billing_agent",
            },
        ],
    }


def test_eval_dict_to_yaml_golden_null_and_falsy_values() -> None:
    """Golden conversion guards explicit None and preserves falsy values."""
    null_golden = Evaluations.eval_dict_to_yaml(
        {"displayName": "Null Golden", "golden": None}
    )
    assert null_golden["conversations"][0] == {
        "conversation": "Null Golden",
        "turns": [],
        "expectations": [],
        "mocks": [],
    }

    empty_name = Evaluations.eval_dict_to_yaml({"displayName": ""})
    assert empty_name["conversations"][0]["conversation"] == ""

    none_name = Evaluations.eval_dict_to_yaml({"displayName": None})
    assert none_name["conversations"][0]["conversation"] == "Converted_Eval"

    absent_name = Evaluations.eval_dict_to_yaml({})
    assert absent_name["conversations"][0]["conversation"] == "Converted_Eval"

    falsy_payload = {
        "displayName": "Falsy Fields",
        "sessionParameters": {},
        "golden": {
            "sessionParameters": {"nestedFlag": False},
            "evaluationExpectations": None,
            "turns": [
                {
                    "steps": [
                        {"userInput": None, "expectation": None},
                        {"userInput": {"text": "", "variables": None}},
                        {
                            "expectation": {
                                "agentResponse": {
                                    "chunks": [{"text": None}, {"text": ""}]
                                },
                                "toolCall": {
                                    "id": "call-empty",
                                    "displayName": "account_inquiry",
                                    "args": {},
                                },
                                "toolResponse": {
                                    "id": "call-empty",
                                    "response": {},
                                },
                                "agentTransfer": {},
                            }
                        },
                    ]
                }
            ],
        },
    }
    parsed = Evaluations.eval_dict_to_yaml(falsy_payload)
    assert parsed["common_session_parameters"] == {"nestedFlag": False}
    conv = parsed["conversations"][0]
    assert conv["expectations"] == []
    assert conv["mocks"] == [{"tool": "account_inquiry", "response": {}}]
    assert conv["turns"] == [
        {
            "user": "",
            "agent": "",
            "tool_calls": [
                {"action": "transfer_to_agent", "agent": ""},
                {"action": "account_inquiry", "args": {}},
            ],
        }
    ]
