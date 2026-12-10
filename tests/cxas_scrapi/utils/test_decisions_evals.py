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
"""Unit tests for Decisions API hybrid expectation judging."""

import tempfile
from unittest.mock import MagicMock, patch

import pydantic
import pytest

from cxas_scrapi.evals.shadow_evals import ShadowEvals
from cxas_scrapi.evals.simulation_evals import SimulationEvals
from cxas_scrapi.utils.eval_utils import (
    DecisionsConfig,
    ExpectationOutput,
    ExpectationResult,
    ExpectationStatus,
    evaluate_expectations,
)


def test_decisions_confident_pass_skips_generative_judge() -> None:
    mock_client = MagicMock()
    mock_client.create_decision.return_value = {
        "q0": {"noul": 0.96, "confidence": 0.96},
        "q1": {"noul": 0.88, "confidence": 0.88},
    }

    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: What is my balance?", "Agent: Your balance is $238.15."],
        expectations=[
            "Did the agent state the balance of $238.15?",
            "Did the agent avoid guessing?",
        ],
        decisions_config=DecisionsConfig(
            enabled=True, threshold=0.5, confidence_threshold=0.8
        ),
    )

    assert len(results) == 2
    assert all(r.status == ExpectationStatus.MET for r in results)
    assert "P(Met)=0.96" in results[0].justification
    assert "confidence=0.96" in results[0].justification
    mock_client.generate.assert_not_called()


def test_decisions_confident_fail_keeps_not_met_and_adds_explanation() -> None:
    mock_client = MagicMock()
    mock_client.create_decision.return_value = {
        "q0": {"noul": 0.08, "confidence": 0.92},
    }
    # Even if the generative judge disagrees and returns MET, the confident
    # Decisions API failure stays NOT_MET while retaining the explanation.
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation="Did the agent state the balance of $238.15?",
                status=ExpectationStatus.MET,
                justification="The agent did not mention the exact amount.",
            )
        ]
    )

    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: What is my balance?", "Agent: I can help with that."],
        expectations=["Did the agent state the balance of $238.15?"],
        decisions_config=DecisionsConfig(
            enabled=True, threshold=0.5, confidence_threshold=0.8
        ),
    )

    assert len(results) == 1
    assert results[0].status == ExpectationStatus.NOT_MET
    assert "P(Met)=0.08" in results[0].justification
    assert "confidence=0.92" in results[0].justification
    assert "did not mention the exact amount" in results[0].justification
    mock_client.generate.assert_called_once()


def test_decisions_uncertain_escalates_to_generative_verdict() -> None:
    mock_client = MagicMock()
    mock_client.create_decision.return_value = {
        "q0": {"noul": 0.58, "confidence": 0.58},
    }
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation="Did the agent explain the late fee policy?",
                status=ExpectationStatus.NOT_MET,
                justification="Only mentioned the fee, not the 30-day rule.",
            )
        ]
    )

    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: Why the late fee?", "Agent: There is a $5.75 late fee."],
        expectations=["Did the agent explain the late fee policy?"],
        decisions_config=DecisionsConfig(
            enabled=True, threshold=0.5, confidence_threshold=0.8
        ),
    )

    assert len(results) == 1
    assert results[0].status == ExpectationStatus.NOT_MET
    assert "Decisions API uncertain" in results[0].justification
    assert "adjudicated by gemini-3.5-flash-lite" in results[0].justification
    assert "30-day rule" in results[0].justification
    mock_client.generate.assert_called_once()


def test_decisions_mixed_batch_preserves_order_and_routes_audio() -> None:
    mock_client = MagicMock()
    # q0 = confident pass, q1 = confident fail, q2 = uncertain; q3 = audio.
    mock_client.create_decision.return_value = {
        "q0": {"noul": 0.95, "confidence": 0.95},
        "q1": {"noul": 0.10, "confidence": 0.90},
        "q2": {"noul": 0.62, "confidence": 0.62},
    }
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation="Exp 1 fail",
                status=ExpectationStatus.NOT_MET,
                justification="Missed exp 1.",
            ),
            ExpectationResult(
                expectation="Exp 2 uncertain",
                status=ExpectationStatus.MET,
                justification="Satisfied exp 2.",
            ),
            ExpectationResult(
                expectation="Audio: Tone is calm",
                status=ExpectationStatus.MET,
                justification="Calm tone in audio.",
            ),
        ]
    )

    with tempfile.NamedTemporaryFile(suffix=".wav") as tmp_wav:
        tmp_wav.write(b"RIFF")
        tmp_wav.flush()
        results = evaluate_expectations(
            gemini_client=mock_client,
            model_name="gemini-3.5-flash-lite",
            trace=["User: Hi", "Agent: Hello"],
            expectations=[
                "Exp 0 pass",
                "Exp 1 fail",
                "Exp 2 uncertain",
                {
                    "title": "Audio",
                    "expectation": "Tone is calm",
                    "requires_audio_paths": True,
                },
            ],
            audio_paths={0: tmp_wav.name},
            decisions_config=DecisionsConfig(
                enabled=True, threshold=0.5, confidence_threshold=0.8
            ),
        )

    assert len(results) == 4
    # Only text expectations (q0, q1, q2) sent to Decisions API.
    sent_questions = mock_client.create_decision.call_args.kwargs["questions"]
    assert set(sent_questions.keys()) == {"q0", "q1", "q2"}
    # Single batched generative call for escalated + audio items.
    mock_client.generate.assert_called_once()
    assert [r.status for r in results] == [
        ExpectationStatus.MET,
        ExpectationStatus.NOT_MET,
        ExpectationStatus.MET,
        ExpectationStatus.MET,
    ]
    assert results[0].expectation == "Exp 0 pass"
    assert results[1].expectation == "Exp 1 fail"
    assert results[2].expectation == "Exp 2 uncertain"
    assert results[3].expectation == "Audio: Tone is calm"


def test_decisions_api_failure_falls_back_to_generative_judge() -> None:
    mock_client = MagicMock()
    mock_client.create_decision.return_value = None
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation="Did the agent greet?",
                status=ExpectationStatus.MET,
                justification="Greeted politely.",
            )
        ]
    )

    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: Hi", "Agent: Hello!"],
        expectations=["Did the agent greet?"],
        decisions_config=DecisionsConfig(enabled=True),
    )

    assert len(results) == 1
    assert results[0].status == ExpectationStatus.MET
    assert results[0].justification == "Greeted politely."
    mock_client.generate.assert_called_once()


def test_simulation_evals_forwards_decisions_config() -> None:
    cfg = DecisionsConfig(enabled=True, model="gemini-decision-1")
    sim_evals = SimulationEvals.__new__(SimulationEvals)
    sim_evals.genai_client = MagicMock()
    sim_evals.decisions_config = cfg

    eval_conv = MagicMock()
    eval_conv.expectations = ["Did the agent greet?"]
    eval_conv.audio_expectations = []

    with patch(
        "cxas_scrapi.evals.simulation_evals.evaluate_expectations",
        return_value=[],
    ) as mock_eval:
        sim_evals._evaluate_expectations(
            eval_conv=eval_conv,
            detailed_trace=["User: Hi", "Agent: Hello"],
            model="gemini-3.5-flash-lite",
            console_logging=False,
        )
        mock_eval.assert_called_once_with(
            gemini_client=sim_evals.genai_client,
            model_name="gemini-3.5-flash-lite",
            trace=["User: Hi", "Agent: Hello"],
            expectations=["Did the agent greet?"],
            audio_paths=None,
            decisions_config=cfg,
        )


def test_shadow_evals_forwards_decisions_config() -> None:
    cfg = DecisionsConfig(enabled=True, model="gemini-decision-1")
    shadow_evals = ShadowEvals.__new__(ShadowEvals)
    shadow_evals.genai_client = MagicMock()
    shadow_evals.decisions_config = cfg

    shadow_conv = MagicMock()
    shadow_conv.expectations = ["Did the agent greet?"]
    shadow_conv.audio_expectations = []

    with patch(
        "cxas_scrapi.evals.shadow_evals.evaluate_expectations",
        return_value=[],
    ) as mock_eval:
        shadow_evals._evaluate_expectations(
            shadow_conv=shadow_conv,
            detailed_trace=["User: Hi", "Agent: Hello"],
            model="gemini-3.5-flash-lite",
            console_logging=False,
        )
        mock_eval.assert_called_once_with(
            gemini_client=shadow_evals.genai_client,
            model_name="gemini-3.5-flash-lite",
            trace=["User: Hi", "Agent: Hello"],
            expectations=["Did the agent greet?"],
            audio_paths=None,
            decisions_config=cfg,
        )


def test_decisions_config_bounds_and_secret_redaction() -> None:
    cfg = DecisionsConfig(enabled=True, api_key="super-secret-key")
    assert cfg.model is None
    assert "super-secret-key" not in repr(cfg)
    assert "api_key" not in cfg.model_dump()

    with pytest.raises(pydantic.ValidationError):
        DecisionsConfig(enabled=True, threshold=1.5)
    with pytest.raises(pydantic.ValidationError):
        DecisionsConfig(enabled=True, confidence_threshold=float("nan"))


def test_decisions_threshold_above_half_escalates_borderline_score() -> None:
    """When threshold=0.85 and confidence_threshold=0.80, noul=0.82 must be
    escalated as uncertain rather than marked an authoritative confident fail.
    """
    mock_client = MagicMock()
    mock_client.create_decision.return_value = {
        "q0": {"noul": 0.82, "confidence": 0.82},
    }
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation="Did the agent explain the fee?",
                status=ExpectationStatus.MET,
                justification="Explained clearly.",
            )
        ]
    )

    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: Why the fee?", "Agent: It is a $5.75 late fee."],
        expectations=["Did the agent explain the fee?"],
        decisions_config=DecisionsConfig(
            enabled=True, threshold=0.85, confidence_threshold=0.80
        ),
    )

    assert len(results) == 1
    assert results[0].status == ExpectationStatus.MET
    assert "Decisions API uncertain" in results[0].justification
    mock_client.generate.assert_called_once()


def test_decisions_empty_expectations_makes_zero_api_calls() -> None:
    mock_client = MagicMock()
    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: Hi", "Agent: Hello"],
        expectations=[],
        decisions_config=DecisionsConfig(enabled=True),
    )
    assert results == []
    mock_client.create_decision.assert_not_called()
    mock_client.generate.assert_not_called()


def test_decisions_audio_expectation_without_audio_paths_uses_generative() -> (
    None
):
    mock_client = MagicMock()
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation="Audio: Calm tone",
                status=ExpectationStatus.MET,
                justification="Reviewed.",
            )
        ]
    )
    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: Hi", "Agent: Hello"],
        expectations=[
            {
                "title": "Audio",
                "expectation": "Calm tone",
                "requires_audio_paths": True,
            }
        ],
        audio_paths=None,
        decisions_config=DecisionsConfig(enabled=True),
    )
    assert len(results) == 1
    assert results[0].status == ExpectationStatus.MET
    mock_client.create_decision.assert_not_called()
    mock_client.generate.assert_called_once()


def test_decisions_blank_expectation_and_duplicate_partial_fallback() -> None:
    mock_client = MagicMock()
    mock_client.create_decision.return_value = {
        "q0": {"noul": 0.10, "confidence": 0.90},
        "q2": {"noul": 0.12, "confidence": 0.88},
    }
    # Only return 2 results for 3 fallback items (q0, blank q1, duplicate q2).
    mock_client.generate.return_value = ExpectationOutput(
        results=[
            ExpectationResult(
                expectation="Did the agent greet?",
                status=ExpectationStatus.NOT_MET,
                justification="First miss.",
            ),
            ExpectationResult(
                expectation="Did the agent greet?",
                status=ExpectationStatus.NOT_MET,
                justification="Second miss.",
            ),
        ]
    )

    results = evaluate_expectations(
        gemini_client=mock_client,
        model_name="gemini-3.5-flash-lite",
        trace=["User: Hi", "Agent: ..."],
        expectations=["Did the agent greet?", "   ", "Did the agent greet?"],
        decisions_config=DecisionsConfig(enabled=True),
    )

    # Blank expectation q1 must not be sent to Decisions API.
    sent_q = mock_client.create_decision.call_args.kwargs["questions"]
    assert set(sent_q.keys()) == {"q0", "q2"}
    assert "First miss." in results[0].justification
    assert "Second miss." in results[2].justification
