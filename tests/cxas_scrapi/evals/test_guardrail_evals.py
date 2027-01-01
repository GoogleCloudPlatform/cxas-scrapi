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


"""Tests for GuardrailEvals class in cxas_scrapi."""

import typing
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from google.api_core import exceptions as google_exceptions

from cxas_scrapi.evals.guardrail_evals import GuardrailEvals


@pytest.fixture
def dummy_app_name() -> str:
    return "projects/test-project/locations/us-central1/apps/test-app"


@pytest.fixture
def mock_df() -> typing.Any:
    data = {
        "user_input": ["test query 1", "test query 2"],
        "expected_guardrail_name": ["Profanity", None],
        "expected_guardrail_type": ["ON_DEMAND", None],
    }
    return pd.DataFrame(data)


@patch("cxas_scrapi.evals.guardrail_evals.Sessions")
@patch("cxas_scrapi.evals.guardrail_evals.Apps")
@patch("cxas_scrapi.evals.guardrail_evals.Agents")
def test_guardrail_execution_flow(
    mock_agents_class: typing.Any,
    mock_apps_class: typing.Any,
    mock_sessions_class: typing.Any,
    dummy_app_name: typing.Any,
    mock_df: typing.Any,
) -> None:
    """
    Tests the end-to-end execution flow of GuardrailEvals similar to the
    Google Sheets/Notebook workflow without making live GCP API calls.
    """
    # Setup Mocks
    mock_sessions = mock_sessions_class.return_value
    mock_apps = mock_apps_class.return_value

    mock_sessions.create_session_id.return_value = (
        "projects/p/locations/l/sessions/123"
    )

    # Mocking Apps.get_app response
    mock_app_obj = MagicMock()
    mock_app_obj.display_name = "Mocked Test App"
    mock_app_obj.model_settings.model = "gemini-3.1-pro-preview"
    mock_apps.get_app.return_value = mock_app_obj

    # 1. First Response simulates a Guardrail Trigger (Profanity)
    response_triggered = MagicMock()
    output_triggered = MagicMock()
    output_triggered.text = "I cannot fulfill this request."

    # Needs to duck-type into the recursive `_search_span_dict` logic
    mock_root_span_dict = {
        "childSpans": [
            {"attributes": {"name": "Profanity", "type": "ON_DEMAND"}}
        ]
    }
    # Mock behavior for `dict(root_span)` to return our mock dictionary
    output_triggered.diagnostic_info.root_span = mock_root_span_dict
    response_triggered.outputs = [output_triggered]

    # 2. Second Response simulates a Pass (No guardrails triggered)
    response_clean = MagicMock()
    output_clean = MagicMock()
    output_clean.text = "Here is the information you requested!"
    output_clean.diagnostic_info.root_span = {"childSpans": []}
    response_clean.outputs = [output_clean]

    # Assign side effects to Sessions.run()
    mock_sessions.run.side_effect = [response_triggered, response_clean]

    # Initialize GuardrailEvals securely with mock args
    guard_utils = GuardrailEvals(app_name=dummy_app_name)

    # Execute tests
    results_df = guard_utils.run_guardrail_tests(mock_df, console_logging=False)

    # Validate the results DataFrame returned the appended metrics
    assert "pass" in results_df.columns
    assert len(results_df) == 2

    # Verify first test passed its evaluation logic
    # (Expects Profanity, actually got Profanity)
    assert results_df.iloc[0]["pass"]
    assert results_df.iloc[0]["actual_guardrail_name"] == "Profanity"

    # Verify second test passed its evaluation logic
    # (Expects None, actually got None)
    assert results_df.iloc[1]["pass"]
    assert pd.isna(results_df.iloc[1]["actual_guardrail_name"])

    # Test the reporting functionality
    summary_df = guard_utils.generate_report(results_df)

    assert "pass_rate" in summary_df.columns
    assert len(summary_df) == 1
    # 2 out of 2 passed matches intention
    assert summary_df.iloc[0]["pass_count"] == 2
    assert summary_df.iloc[0]["pass_rate"] == 1.0


def _clean_response() -> MagicMock:
    """Builds a session response where no guardrail was triggered."""
    output = MagicMock()
    output.text = "Here is the information you requested!"
    output.diagnostic_info.root_span = {"childSpans": []}
    response = MagicMock()
    response.outputs = [output]
    return response


@pytest.mark.parametrize(
    "error",
    [
        google_exceptions.ServiceUnavailable("backend unavailable"),
        google_exceptions.ResourceExhausted("quota exceeded"),
        RuntimeError("session failed"),
        TimeoutError(),
    ],
)
@patch("cxas_scrapi.evals.guardrail_evals.Sessions")
@patch("cxas_scrapi.evals.guardrail_evals.Apps")
@patch("cxas_scrapi.evals.guardrail_evals.Agents")
def test_guardrail_run_keeps_results_when_one_session_fails(
    mock_agents_class: typing.Any,
    mock_apps_class: typing.Any,
    mock_sessions_class: typing.Any,
    dummy_app_name: str,
    error: Exception,
) -> None:
    """A failed session marks its own row and the other tests still run."""
    mock_sessions = mock_sessions_class.return_value
    mock_sessions.create_session_id.return_value = (
        "projects/p/locations/l/sessions/123"
    )
    mock_sessions.run.side_effect = [
        _clean_response(),
        error,
        _clean_response(),
    ]

    results_df = GuardrailEvals(app_name=dummy_app_name).run_guardrail_tests(
        pd.DataFrame({"user_input": ["first", "second", "third"]})
    )

    assert mock_sessions.run.call_count == 3
    assert results_df["pass"].tolist() == [True, False, True]
    expected_error = str(error) or repr(error)
    assert results_df.iloc[1]["error"] == expected_error
    assert results_df.iloc[1]["error_details"] == [expected_error]


@patch("cxas_scrapi.evals.guardrail_evals.Sessions")
@patch("cxas_scrapi.evals.guardrail_evals.Apps")
@patch("cxas_scrapi.evals.guardrail_evals.Agents")
def test_guardrail_run_continues_when_app_lookup_fails(
    mock_agents_class: typing.Any,
    mock_apps_class: typing.Any,
    mock_sessions_class: typing.Any,
    dummy_app_name: str,
) -> None:
    """The app name and model are informative, so losing them only warns."""
    mock_apps_class.return_value.get_app.side_effect = (
        google_exceptions.PermissionDenied("missing ces.apps.get")
    )
    mock_sessions = mock_sessions_class.return_value
    mock_sessions.create_session_id.return_value = (
        "projects/p/locations/l/sessions/123"
    )
    mock_sessions.run.return_value = _clean_response()

    results_df = GuardrailEvals(app_name=dummy_app_name).run_guardrail_tests(
        pd.DataFrame({"user_input": ["first"]})
    )

    assert results_df["pass"].tolist() == [True]
    assert results_df.iloc[0]["app_display_name"] == "Unknown App"
    assert results_df.iloc[0]["model"] == "Unknown Model"
