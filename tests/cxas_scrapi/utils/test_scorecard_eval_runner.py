"""Unit tests for ScorecardEvalRunner."""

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

import typing
from unittest.mock import MagicMock

import pytest

from cxas_scrapi.utils.scorecard_eval_runner import ScorecardEvalRunner


@pytest.fixture
def mock_gemini() -> typing.Any:
    return MagicMock()


@pytest.fixture
def sample_question() -> dict[str, typing.Any]:
    return {
        "questionBody": "Did the agent confirm the customer's account number?",
        "abbreviation": "confirm_account",
        "answerChoices": [
            {"key": "yes", "body": "Yes, confirmed", "score": 1.0},
            {"key": "no", "body": "No, did not confirm", "score": 0.0},
        ],
        "answerInstructions": "Check if agent asked for and repeated account number.",
    }


def test_evaluate_question_match(
    mock_gemini: typing.Any, sample_question: dict[str, typing.Any]
) -> None:
    mock_gemini.generate.return_value = {
        "answer_key": "yes",
        "rationale": "Agent confirmed account in Turn 2",
        "confidence": 0.95,
    }

    runner = ScorecardEvalRunner(gemini_client=mock_gemini)
    res = runner.evaluate_question(
        question=sample_question,
        conversation="Turn 1 [USER]: Hi\nTurn 2 [AGENT]: Can you confirm account 1234?",
        conversation_id="conv_1",
        expected_answer="yes",
    )

    assert res.predicted_answer == "yes"
    assert res.predicted_score == 1.0
    assert res.is_match is True
    assert res.rationale == "Agent confirmed account in Turn 2"


def test_evaluate_scorecard_on_calibration_set(
    mock_gemini: typing.Any, sample_question: dict[str, typing.Any]
) -> None:
    mock_gemini.generate.return_value = {
        "answer_key": "yes",
        "rationale": "Matches expected criteria",
        "confidence": 1.0,
    }

    scorecard_dict = {
        "qaScorecard": {"displayName": "Test Scorecard"},
        "qaQuestions": [sample_question],
    }
    calibration_dataset = [
        {
            "conversation_id": "case_1",
            "transcript": "Agent confirmed",
            "expected_answers": {"confirm_account": "yes"},
        },
        {
            "conversation_id": "case_2",
            "transcript": "Agent did not confirm",
            "expected_answers": {"confirm_account": "no"},
        },
    ]

    runner = ScorecardEvalRunner(gemini_client=mock_gemini)
    report = runner.evaluate_scorecard_on_calibration_set(
        scorecard_template=scorecard_dict,
        calibration_dataset=calibration_dataset,
    )

    assert report.total_conversations == 2
    assert report.total_evaluations == 2
    assert report.scorecard_display_name == "Test Scorecard"
    assert report.overall_accuracy == 0.5
    assert len(report.discrepancies) == 1
    assert report.discrepancies[0].conversation_id == "case_2"

    df = report.to_dataframe()
    assert len(df) == 2


def test_decisions_api_single_pass_mixed_question_types(
    mock_gemini: typing.Any,
) -> None:
    """Evaluates binary Noul, explicit N/A Choice, open-set N/A Choice, and multi-choice in 1 pass."""
    questions = [
        {
            "abbreviation": "q_binary",
            "questionBody": "Did the agent greet politely?",
            "answerChoices": [
                {"key": "Yes", "body": "Greeted politely", "score": 10},
                {"key": "No", "body": "Did not greet", "score": 0},
            ],
        },
        {
            "abbreviation": "q_explicit_na",
            "questionBody": "Did agent give credit ref ID?",
            "answerChoices": [
                {"key": "Yes", "body": "Gave ref ID", "score": 10},
                {"key": "No", "body": "Omitted ref ID", "score": 0},
                {"key": "N/A", "body": "No credit was approved", "score": None},
            ],
        },
        {
            "abbreviation": "q_open_na",
            "questionBody": "Did agent confirm escalation?",
            "answerChoices": [
                {"key": "Yes", "body": "Confirmed transfer", "score": 10},
                {"key": "No", "body": "Refused transfer", "score": 0},
                {"key": "N/A", "body": "", "score": None},
            ],
        },
        {
            "abbreviation": "q_multi",
            "questionBody": "Resolution outcome?",
            "answerChoices": [
                {"key": "RESOLVED", "body": "Fully resolved", "score": 10},
                {"key": "PARTIAL", "body": "Partially resolved", "score": 5},
                {"key": "UNRESOLVED", "body": "Not resolved", "score": 0},
            ],
        },
    ]

    mock_gemini.create_decision.return_value = {
        "q_0": {
            "type": "noul",
            "true_probability": 0.96,
            "confidence": 0.96,
            "applicability": 1.0,
        },
        "q_1": {
            "type": "choice",
            "choice": "N/A",
            "probabilities": {"Yes": 0.02, "No": 0.03, "N/A": 0.95},
            "confidence": 0.95,
            "applicability": 1.0,
        },
        "q_2": {
            "type": "choice",
            "choice": "Yes",
            "probabilities": {"Yes": 0.80, "No": 0.20},
            "confidence": 0.80,
            "applicability": 0.05,  # Open-set abstention -> N/A (conf=0.95)
        },
        "q_3": {
            "type": "choice",
            "choice": "RESOLVED",
            "probabilities": {
                "RESOLVED": 0.94,
                "PARTIAL": 0.04,
                "UNRESOLVED": 0.02,
            },
            "confidence": 0.94,
            "applicability": 1.0,
        },
    }

    runner = ScorecardEvalRunner(
        gemini_client=mock_gemini,
        use_decisions_api=True,
        decisions_confidence_threshold=0.80,
        decisions_rationale_mode="discrepancies",
    )
    report = runner.evaluate_scorecard_on_calibration_set(
        scorecard_template={
            "qaScorecard": {"displayName": "Mixed QA"},
            "qaQuestions": questions,
        },
        calibration_dataset=[
            {
                "conversation_id": "conv_1",
                "transcript": "Turn 1 [USER]: Hi\nTurn 2 [AGENT]: Hello! Your balance is $85.",
                "expected_answers": {
                    "q_binary": "Yes",
                    "q_explicit_na": "N/A",
                    "q_open_na": "N/A",
                    "q_multi": "RESOLVED",
                },
            }
        ],
    )

    # Single Decisions API call for all 4 questions; ZERO generative Gemini calls!
    assert mock_gemini.create_decision.call_count == 1
    assert mock_gemini.generate.call_count == 0
    assert report.overall_accuracy == 1.0
    assert len(report.discrepancies) == 0

    sent_questions = mock_gemini.create_decision.call_args.kwargs["questions"]
    assert "noul" in sent_questions["q_0"]
    assert "N/A" in sent_questions["q_1"]["choice"]["criteria"]
    assert "include_none_of_above" not in sent_questions["q_1"]["choice"]
    assert sent_questions["q_2"]["choice"]["include_none_of_above"] is True
    assert "N/A" not in sent_questions["q_2"]["choice"]["criteria"]

    by_id = {r.question_id: r for r in report.results}
    assert by_id["q_binary"].predicted_answer == "Yes"
    assert by_id["q_binary"].predicted_score == 10
    assert by_id["q_explicit_na"].predicted_answer == "N/A"
    assert by_id["q_open_na"].predicted_answer == "N/A"
    assert by_id["q_open_na"].confidence == pytest.approx(0.95)
    assert by_id["q_multi"].predicted_answer == "RESOLVED"
    assert by_id["q_multi"].metadata["engine"] == "decisions_api"


def test_decisions_api_stage2_uncertain_and_discrepancy_escalation(
    mock_gemini: typing.Any, sample_question: dict[str, typing.Any]
) -> None:
    """Uncertain answers escalate to Gemini adjudication; confident discrepancies keep Stage-1 answer + get rationale."""
    q2 = {
        "questionBody": "Did agent close politely?",
        "abbreviation": "polite_close",
        "answerChoices": [
            {"key": "yes", "body": "Yes", "score": 1.0},
            {"key": "no", "body": "No", "score": 0.0},
        ],
    }

    mock_gemini.create_decision.return_value = {
        # q_0: uncertain (0.62 < 0.80) -> escalates to evaluate_question()
        "q_0": {
            "type": "noul",
            "true_probability": 0.62,
            "confidence": 0.62,
            "applicability": 1.0,
        },
        # q_1: confident 'yes' (0.95 >= 0.80) but expected 'no' -> authoritative 'yes' + rationale
        "q_1": {
            "type": "noul",
            "true_probability": 0.95,
            "confidence": 0.95,
            "applicability": 1.0,
        },
    }

    def fake_generate(prompt: str, **kwargs: typing.Any) -> typing.Any:
        if "response_schema" in kwargs:
            return {
                "answer_key": "no",
                "rationale": "Turn 2 did not confirm account.",
                "confidence": 0.91,
            }
        return "Turn 4 included a closing phrase despite abrupt tone."

    mock_gemini.generate.side_effect = fake_generate

    runner = ScorecardEvalRunner(
        gemini_client=mock_gemini,
        use_decisions_api=True,
        decisions_confidence_threshold=0.80,
        decisions_rationale_mode="discrepancies",
    )
    report = runner.evaluate_scorecard_on_calibration_set(
        scorecard_template={
            "qaScorecard": {"displayName": "Escalation QA"},
            "qaQuestions": [sample_question, q2],
        },
        calibration_dataset=[
            {
                "conversation_id": "conv_esc",
                "transcript": "Turn 1 [USER]: Hi\nTurn 2 [AGENT]: Bye.",
                "expected_answers": {
                    "confirm_account": "no",
                    "polite_close": "no",
                },
            }
        ],
    )

    by_id = {r.question_id: r for r in report.results}
    # q_0 escalated to Gemini adjudication and matched expected 'no'
    assert by_id["confirm_account"].predicted_answer == "no"
    assert by_id["confirm_account"].is_match is True
    assert (
        by_id["confirm_account"].metadata["engine"]
        == "gemini_uncertain_adjudication"
    )
    assert by_id["confirm_account"].metadata["stage2_escalated"] is True

    # q_1 kept Stage-1 authoritative 'yes', flagged discrepancy, and got Stage-2 rationale
    assert by_id["polite_close"].predicted_answer == "yes"
    assert by_id["polite_close"].is_match is False
    assert (
        by_id["polite_close"].metadata["engine"]
        == "decisions_api+gemini_rationale"
    )
    assert "Turn 4" in (by_id["polite_close"].rationale or "")
    assert len(report.discrepancies) == 1


def test_decisions_api_graceful_fallback_on_api_error(
    mock_gemini: typing.Any, sample_question: dict[str, typing.Any]
) -> None:
    """Falls back seamlessly to evaluate_question() when create_decision() returns None."""
    mock_gemini.create_decision.return_value = None
    mock_gemini.generate.return_value = {
        "answer_key": "yes",
        "rationale": "Fallback Gemini confirmed.",
        "confidence": 0.9,
    }

    runner = ScorecardEvalRunner(
        gemini_client=mock_gemini, use_decisions_api=True
    )
    report = runner.evaluate_scorecard_on_calibration_set(
        scorecard_template={
            "qaScorecard": {"displayName": "Fallback QA"},
            "qaQuestions": [sample_question],
        },
        calibration_dataset=[
            {
                "conversation_id": "conv_fb",
                "transcript": "Agent confirmed account.",
                "expected_answers": {"confirm_account": "yes"},
            }
        ],
    )

    assert report.overall_accuracy == 1.0
    assert report.results[0].metadata["engine"] == "gemini_fallback"
    assert mock_gemini.generate.call_count == 1


def test_decisions_api_invalid_config_raises(mock_gemini: typing.Any) -> None:
    with pytest.raises(ValueError, match="decisions_confidence_threshold"):
        ScorecardEvalRunner(
            gemini_client=mock_gemini, decisions_confidence_threshold=1.5
        )
    with pytest.raises(ValueError, match="decisions_rationale_mode"):
        ScorecardEvalRunner(
            gemini_client=mock_gemini, decisions_rationale_mode="invalid"
        )


def test_gemini_parse_decision_answers_noul_and_choice() -> None:
    from cxas_scrapi.utils.gemini import GeminiGenerate

    parsed = GeminiGenerate._parse_decision_answers(
        {
            "q_0": {
                "confidence": 0.93,
                "applicability": 1.0,
                "noul": {"true_probability": 0.93},
            },
            "q_1": {
                "confidence": 0.88,
                "applicability": 0.97,
                "choice": {
                    "choice": "RESOLVED",
                    "probabilities": {"RESOLVED": 0.91, "UNRESOLVED": 0.09},
                },
            },
        }
    )

    assert parsed["q_0"]["type"] == "noul"
    assert parsed["q_0"]["true_probability"] == pytest.approx(0.93)
    assert parsed["q_1"]["type"] == "choice"
    assert parsed["q_1"]["choice"] == "RESOLVED"
    assert parsed["q_1"]["applicability"] == pytest.approx(0.97)
    assert parsed["q_1"]["probabilities"]["RESOLVED"] == pytest.approx(0.91)
