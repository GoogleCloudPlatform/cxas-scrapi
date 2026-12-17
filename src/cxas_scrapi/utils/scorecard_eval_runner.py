"""Scorecard Evaluation Runner for rapid prompt engineering against golden conversations."""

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
import logging
from dataclasses import asdict, dataclass, field
from typing import Any

import pandas as pd
from pydantic import BaseModel, Field

import cxas_scrapi.utils.scorecard_template_manager as template_manager
from cxas_scrapi.utils.gemini import DEFAULT_DECISIONS_MODEL, GeminiGenerate

_NA_CHOICE_KEYS = frozenset({"n/a", "na", "not applicable", "not_applicable"})
_VALID_RATIONALE_MODES = frozenset(
    {"discrepancies", "uncertain_only", "none", "all"}
)


def _is_na_choice(choice: dict[str, Any]) -> bool:
    key = str(choice.get("key") or choice.get("value", "")).strip().lower()
    return key in _NA_CHOICE_KEYS


class QuestionEvalOutput(BaseModel):
    """Structured output for question evaluation."""

    answer_key: str = Field(
        description="The key or value of the selected answer choice."
    )
    rationale: str = Field(
        description="Detailed explanation and rationale for the decision, referencing specific conversation turns if applicable."
    )
    confidence: float = Field(
        default=1.0,
        description="Confidence score between 0.0 and 1.0 for the answer.",
    )


@dataclass
class QuestionEvaluationResult:
    """Individual question evaluation result for a conversation."""

    conversation_id: str
    question_id: str
    question_body: str
    predicted_answer: str
    predicted_score: float | None = None
    expected_answer: str | None = None
    expected_score: float | None = None
    is_match: bool | None = None
    rationale: str | None = None
    confidence: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ScorecardEvalReport:
    """Comprehensive evaluation report for a scorecard evaluated against golden conversations."""

    scorecard_display_name: str
    total_conversations: int
    total_evaluations: int
    overall_accuracy: float | None
    question_metrics: dict[str, dict[str, Any]]
    results: list[QuestionEvaluationResult]
    discrepancies: list[QuestionEvaluationResult]

    def to_dataframe(self) -> pd.DataFrame:
        """Converts results into a tidy pandas DataFrame."""
        rows = [asdict(r) for r in self.results]
        return pd.DataFrame(rows)

    def to_dict(self) -> dict[str, Any]:
        """Converts report into a serializable dictionary."""
        return {
            "scorecard_display_name": self.scorecard_display_name,
            "total_conversations": self.total_conversations,
            "total_evaluations": self.total_evaluations,
            "overall_accuracy": self.overall_accuracy,
            "question_metrics": self.question_metrics,
            "results": [asdict(r) for r in self.results],
            "discrepancies": [asdict(d) for d in self.discrepancies],
        }


class ScorecardEvalRunner:
    """Evaluates scorecard questions and prompt instructions directly against

    golden conversation transcripts without waiting for asynchronous cloud
    tuning.
    """

    def __init__(
        self,
        project_id: str = "default-project",
        location: str = "global",
        model_name: str = "gemini-2.5-flash",
        gemini_client: GeminiGenerate | None = None,
        use_decisions_api: bool = False,
        decisions_model: str = DEFAULT_DECISIONS_MODEL,
        decisions_confidence_threshold: float = 0.80,
        decisions_rationale_mode: str = "discrepancies",
        decisions_na_threshold: float = 0.50,
        **kwargs: Any,
    ) -> None:
        if not 0.0 <= decisions_confidence_threshold <= 1.0:
            raise ValueError(
                "decisions_confidence_threshold must be between 0.0 and 1.0."
            )
        if not 0.0 <= decisions_na_threshold <= 1.0:
            raise ValueError(
                "decisions_na_threshold must be between 0.0 and 1.0."
            )
        if decisions_rationale_mode not in _VALID_RATIONALE_MODES:
            raise ValueError(
                f"decisions_rationale_mode must be one of {sorted(_VALID_RATIONALE_MODES)}."
            )
        self.project_id = project_id
        self.location = location
        self.model_name = model_name
        self.use_decisions_api = use_decisions_api
        self.decisions_model = decisions_model
        self.decisions_confidence_threshold = decisions_confidence_threshold
        self.decisions_rationale_mode = decisions_rationale_mode
        self.decisions_na_threshold = decisions_na_threshold
        self.gemini_client = gemini_client or GeminiGenerate(
            project_id=project_id,
            location=location,
            model_name=model_name,
            **kwargs,
        )

    def _format_conversation_transcript(self, conversation_data: Any) -> str:
        """Formats various conversation formats (string, dict, turns list) into a readable transcript."""
        if isinstance(conversation_data, str):
            return conversation_data

        if isinstance(conversation_data, dict):
            # If standard CCAI Insights conversation JSON
            transcript = conversation_data.get("transcript")
            if transcript:
                return transcript

            turns = conversation_data.get("turns") or conversation_data.get(
                "conversationTurns"
            )
            if turns and isinstance(turns, list):
                formatted_turns = []
                for idx, t in enumerate(turns):
                    speaker = (
                        t.get("speaker")
                        or t.get("role")
                        or t.get("participantRole", "USER")
                    )
                    text = (
                        t.get("text")
                        or t.get("content")
                        or t.get("userContent")
                        or t.get("agentContent", "")
                    )
                    formatted_turns.append(
                        f"Turn {idx + 1} [{speaker}]: {text}"
                    )
                return "\n".join(formatted_turns)

            # Fallback to json dump of text content
            return json.dumps(conversation_data, indent=2)

        if isinstance(conversation_data, list):
            formatted_turns = []
            for idx, t in enumerate(conversation_data):
                if isinstance(t, dict):
                    speaker = t.get("speaker") or t.get("role", "UNKNOWN")
                    text = t.get("text") or t.get("content", "")
                    formatted_turns.append(
                        f"Turn {idx + 1} [{speaker}]: {text}"
                    )
                else:
                    formatted_turns.append(f"Turn {idx + 1}: {t}")
            return "\n".join(formatted_turns)

        return str(conversation_data)

    def _build_question_prompt(
        self,
        question: dict[str, Any],
        conversation_transcript: str,
    ) -> str:
        """Builds an evaluation prompt for a single scorecard question."""
        body = question.get("questionBody") or question.get("body", "")
        instructions = question.get("answerInstructions") or question.get(
            "instructions", ""
        )
        answer_choices = question.get("answerChoices") or question.get(
            "choices", []
        )

        choices_desc = []
        for choice in answer_choices:
            key = choice.get("key") or choice.get("value", "")
            choice_body = choice.get("body") or choice.get("description", "")
            score = choice.get("score")
            score_str = f" (Score: {score})" if score is not None else ""
            choices_desc.append(f"- Choice '{key}': {choice_body}{score_str}")

        formatted_choices = (
            "\n".join(choices_desc)
            if choices_desc
            else "Standard Yes / No / NA"
        )

        prompt = f"""You are an expert QA evaluation annotator reviewing customer support conversations according to a QA Scorecard.

### Scorecard Question:
{body}

### Answer Choices:
{formatted_choices}

### Specific Evaluation Instructions & Guidelines:
{instructions or "Evaluate the conversation objectively based on whether the criteria was met."}

### Conversation Transcript to Evaluate:
\"\"\"
{conversation_transcript}
\"\"\"

### Task:
Evaluate the conversation transcript and determine the single most accurate answer choice.
Return a valid JSON object matching the following structure:
{{
  "answer_key": "<The exact key or string of the selected answer choice>",
  "rationale": "<Detailed explanation citing evidence or specific turn numbers from the transcript>",
  "confidence": 1.0
}}
"""
        return prompt

    def evaluate_question(
        self,
        question: dict[str, Any],
        conversation: Any,
        conversation_id: str = "conv_1",
        expected_answer: str | None = None,
    ) -> QuestionEvaluationResult:
        """Evaluates a single question against a single conversation."""
        transcript = self._format_conversation_transcript(conversation)
        prompt = self._build_question_prompt(question, transcript)

        question_body = question.get("questionBody") or question.get("body", "")
        question_id = (
            question.get("name")
            or question.get("abbreviation")
            or question_body[:30]
        )

        try:
            response = self.gemini_client.generate(
                prompt=prompt,
                response_schema=QuestionEvalOutput,
                temperature=0.0,
            )
            data = (
                json.loads(response) if isinstance(response, str) else response
            )
            predicted_answer = data.get("answer_key", "").strip()
            rationale = data.get("rationale", "")
            confidence = data.get("confidence", 1.0)
        except Exception as e:
            logging.warning("Error evaluating question %s: %s", question_id, e)
            # Fallback to standard text generation if structured output fails
            try:
                raw_text = self.gemini_client.generate(
                    prompt=prompt, temperature=0.0
                )
                predicted_answer = raw_text.strip()
                rationale = "Generated from unstructured output."
                confidence = 0.5
            except Exception as inner_e:
                predicted_answer = "ERROR"
                rationale = f"Evaluation failed: {inner_e}"
                confidence = 0.0

        # Calculate score matching if choices define scores
        predicted_score = None
        expected_score = None
        for choice in question.get("answerChoices", []):
            choice_key = str(
                choice.get("key") or choice.get("value", "")
            ).lower()
            if (
                choice_key == predicted_answer.lower()
                or str(choice.get("body", "")).lower()
                == predicted_answer.lower()
            ):
                predicted_score = choice.get("score")
            if expected_answer and (
                choice_key == str(expected_answer).lower()
                or str(choice.get("body", "")).lower()
                == str(expected_answer).lower()
            ):
                expected_score = choice.get("score")

        is_match = None
        if expected_answer is not None:
            is_match = (
                predicted_answer.strip().lower()
                == str(expected_answer).strip().lower()
            )

        return QuestionEvaluationResult(
            conversation_id=conversation_id,
            question_id=question_id,
            question_body=question_body,
            predicted_answer=predicted_answer,
            predicted_score=predicted_score,
            expected_answer=expected_answer,
            expected_score=expected_score,
            is_match=is_match,
            rationale=rationale,
            confidence=confidence,
        )

    def _resolve_choice_scores(
        self,
        question: dict[str, Any],
        predicted_answer: str,
        expected_answer: str | None,
    ) -> tuple[float | None, float | None]:
        """Looks up weighted scores for predicted and expected answer choices."""
        predicted_score = None
        expected_score = None
        for choice in question.get("answerChoices") or question.get(
            "choices", []
        ):
            choice_key = str(
                choice.get("key") or choice.get("value", "")
            ).lower()
            choice_body = str(
                choice.get("body") or choice.get("description", "")
            ).lower()
            if predicted_answer.lower() in (choice_key, choice_body):
                predicted_score = choice.get("score")
            if expected_answer and str(expected_answer).lower() in (
                choice_key,
                choice_body,
            ):
                expected_score = choice.get("score")
        return predicted_score, expected_score

    def _build_decision_questions(
        self, questions: list[dict[str, Any]]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Maps CCAI Insights QA scorecard questions onto Decisions API specs."""
        decision_questions: dict[str, dict[str, Any]] = {}
        question_specs: dict[str, dict[str, Any]] = {}

        for idx, question in enumerate(questions):
            q_body = question.get("questionBody") or question.get("body", "")
            q_instructions = question.get("answerInstructions") or question.get(
                "instructions", ""
            )
            choices = (
                question.get("answerChoices") or question.get("choices") or []
            )
            slot_key = f"q_{idx}"
            instr_text = (
                f"{q_body}\nGuidelines: {q_instructions}"
                if q_instructions
                else q_body
            )

            if not choices:
                decision_questions[slot_key] = {
                    "instructions": {"text": {"text": instr_text}},
                    "noul": {},
                }
                question_specs[slot_key] = {
                    "type": "noul",
                    "yes_key": "Yes",
                    "no_key": "No",
                    "include_na": False,
                    "na_key": None,
                }
                continue

            keys_by_lower = {
                str(c.get("key") or c.get("value", "")).strip().lower(): str(
                    c.get("key") or c.get("value", "")
                ).strip()
                for c in choices
            }
            na_choice = next((c for c in choices if _is_na_choice(c)), None)

            if set(keys_by_lower.keys()) == {"yes", "no"} and na_choice is None:
                decision_questions[slot_key] = {
                    "instructions": {"text": {"text": instr_text}},
                    "noul": {},
                }
                question_specs[slot_key] = {
                    "type": "noul",
                    "yes_key": keys_by_lower["yes"],
                    "no_key": keys_by_lower["no"],
                    "include_na": False,
                    "na_key": None,
                }
                continue

            # Explicit N/A criterion when N/A carries a descriptive body;
            # open-set include_none_of_above when N/A has no description.
            na_body = (
                str(
                    na_choice.get("body") or na_choice.get("description") or ""
                ).strip()
                if na_choice
                else ""
            )
            use_open_set_na = na_choice is not None and not na_body
            active_choices = (
                [c for c in choices if not _is_na_choice(c)]
                if use_open_set_na
                else choices
            )
            criteria: dict[str, str] = {}
            for choice in active_choices:
                ckey = str(
                    choice.get("key") or choice.get("value", "")
                ).strip()
                cbody = str(
                    choice.get("body") or choice.get("description") or ckey
                ).strip()
                criteria[ckey] = f"{ckey}: {cbody}" if cbody != ckey else ckey

            choice_spec: dict[str, Any] = {"criteria": criteria}
            if use_open_set_na:
                choice_spec["include_none_of_above"] = True

            decision_questions[slot_key] = {
                "instructions": {"text": {"text": instr_text}},
                "choice": choice_spec,
            }
            question_specs[slot_key] = {
                "type": "choice",
                "include_na": use_open_set_na,
                "na_key": (
                    str(
                        na_choice.get("key") or na_choice.get("value", "N/A")
                    ).strip()
                    if na_choice
                    else None
                ),
            }

        return decision_questions, question_specs

    def _generate_discrepancy_rationale(
        self,
        question: dict[str, Any],
        transcript: str,
        predicted_answer: str,
        expected_answer: str | None,
    ) -> str:
        """Generates a concise turn-citing rationale explaining a Stage-1 answer."""
        q_body = question.get("questionBody") or question.get("body", "")
        exp_clause = (
            f" The expected calibration label was '{expected_answer}'."
            if expected_answer is not None
            else ""
        )
        prompt = (
            "You are a QA calibration analyst. Explain in 2-3 concise sentences, "
            "citing specific turn numbers from the transcript, why the conversation "
            f"supports or conflicts with answer '{predicted_answer}' for the scorecard "
            f"question below.{exp_clause}\n\n"
            f"Question: {q_body}\n\n"
            f'Transcript:\n"""\n{transcript}\n"""\n'
        )
        try:
            rationale = self.gemini_client.generate(
                prompt=prompt, temperature=0.0
            )
            return str(rationale or "").strip()
        except Exception as exc:
            logging.warning("Stage-2 rationale generation failed: %s", exc)
            return f"Decisions API selected '{predicted_answer}' (rationale unavailable)."

    def evaluate_conversation_decisions(
        self,
        questions: list[dict[str, Any]],
        conversation: Any,
        conversation_id: str = "conv_1",
        expected_answers: dict[str, Any] | None = None,
    ) -> list[QuestionEvaluationResult]:
        """Evaluates all scorecard questions for one conversation in a single Decisions pass."""
        if not questions:
            return []

        expected_answers = expected_answers or {}
        transcript = self._format_conversation_transcript(conversation)
        decision_questions, question_specs = self._build_decision_questions(
            questions
        )
        answers = self.gemini_client.create_decision(
            input_text=transcript,
            questions=decision_questions,
            model_name=self.decisions_model,
            project_id=self.project_id,
            location=self.location,
        )

        # Graceful fallback to per-question generative evaluation on API error / safety block
        if answers is None:
            fallback_results: list[QuestionEvaluationResult] = []
            for question in questions:
                q_body = question.get("questionBody") or question.get(
                    "body", ""
                )
                q_key = (
                    question.get("abbreviation")
                    or question.get("name")
                    or q_body
                )
                expected = (
                    expected_answers.get(q_key)
                    or expected_answers.get(q_body)
                    or expected_answers.get(question.get("abbreviation", ""))
                )
                res = self.evaluate_question(
                    question=question,
                    conversation=conversation,
                    conversation_id=conversation_id,
                    expected_answer=expected,
                )
                res.metadata["engine"] = "gemini_fallback"
                res.metadata["stage2_escalated"] = True
                fallback_results.append(res)
            return fallback_results

        results: list[QuestionEvaluationResult] = []
        for idx, question in enumerate(questions):
            slot_key = f"q_{idx}"
            q_body = question.get("questionBody") or question.get("body", "")
            q_id = (
                question.get("name")
                or question.get("abbreviation")
                or q_body[:30]
            )
            q_key = (
                question.get("abbreviation") or question.get("name") or q_body
            )
            expected = (
                expected_answers.get(q_key)
                or expected_answers.get(q_body)
                or expected_answers.get(question.get("abbreviation", ""))
            )

            spec = question_specs[slot_key]
            ans = answers.get(slot_key)
            if not ans:
                res = self.evaluate_question(
                    question=question,
                    conversation=conversation,
                    conversation_id=conversation_id,
                    expected_answer=expected,
                )
                res.metadata["engine"] = "gemini_fallback"
                res.metadata["stage2_escalated"] = True
                results.append(res)
                continue

            applicability = float(ans.get("applicability", 1.0))
            choice_probs = ans.get("probabilities") or {}
            if spec["type"] == "noul":
                p_true = float(ans.get("true_probability", 0.5))
                predicted = spec["yes_key"] if p_true >= 0.5 else spec["no_key"]
                confidence = p_true if p_true >= 0.5 else (1.0 - p_true)
            else:
                raw_choice = str(ans.get("choice", "")).strip()
                closed_p = float(
                    choice_probs.get(raw_choice, ans.get("confidence", 0.0))
                )
                if (
                    spec["include_na"]
                    and applicability < self.decisions_na_threshold
                ):
                    predicted = spec["na_key"] or "N/A"
                    confidence = max(0.0, 1.0 - applicability)
                else:
                    predicted = raw_choice
                    confidence = (
                        applicability * closed_p
                        if spec["include_na"]
                        else closed_p
                    )

            # Stage-2 uncertain adjudication
            if confidence < self.decisions_confidence_threshold:
                res = self.evaluate_question(
                    question=question,
                    conversation=conversation,
                    conversation_id=conversation_id,
                    expected_answer=expected,
                )
                res.metadata.update(
                    {
                        "engine": "gemini_uncertain_adjudication",
                        "stage2_escalated": True,
                        "stage1_predicted": predicted,
                        "stage1_confidence": round(confidence, 4),
                        "applicability": round(applicability, 4),
                    }
                )
                results.append(res)
                continue

            predicted_score, expected_score = self._resolve_choice_scores(
                question, predicted, expected
            )
            is_match = (
                predicted.strip().lower() == str(expected).strip().lower()
                if expected is not None
                else None
            )

            need_rationale = self.decisions_rationale_mode == "all" or (
                self.decisions_rationale_mode == "discrepancies"
                and is_match is False
            )
            if need_rationale:
                rationale = self._generate_discrepancy_rationale(
                    question=question,
                    transcript=transcript,
                    predicted_answer=predicted,
                    expected_answer=expected,
                )
                engine = "decisions_api+gemini_rationale"
            else:
                rationale = (
                    f"Decisions API confident selection "
                    f"(confidence={confidence:.2f}, applicability={applicability:.2f})."
                )
                engine = "decisions_api"

            results.append(
                QuestionEvaluationResult(
                    conversation_id=conversation_id,
                    question_id=q_id,
                    question_body=q_body,
                    predicted_answer=predicted,
                    predicted_score=predicted_score,
                    expected_answer=expected,
                    expected_score=expected_score,
                    is_match=is_match,
                    rationale=rationale,
                    confidence=round(confidence, 4),
                    metadata={
                        "engine": engine,
                        "stage2_escalated": need_rationale,
                        "applicability": round(applicability, 4),
                        "choice_probabilities": choice_probs,
                    },
                )
            )

        return results

    def evaluate_scorecard_on_calibration_set(
        self,
        scorecard_template: str | dict[str, Any],
        calibration_dataset: list[dict[str, Any]],
    ) -> ScorecardEvalReport:
        """Evaluates a full scorecard template against a list of QA calibration conversation cases.

        Args:
            scorecard_template: Path to a YAML/JSON scorecard file or a dict
              containing 'qaScorecard' and 'qaQuestions'.
            calibration_dataset: List of calibration cases. Each item should have:
              - 'conversation_id' or 'id'
              - 'conversation' or 'transcript' or 'turns'
              - Optional 'expected_answers': dict of {question_identifier: expected_key}

        Returns:
            A ScorecardEvalReport with accuracy, confusion matrices, and discrepancies.
        """
        if isinstance(scorecard_template, str):
            scorecard_dict, questions = (
                template_manager.load_scorecard_template(scorecard_template)
            )
        else:
            scorecard_dict = scorecard_template.get("qaScorecard", {})
            questions = scorecard_template.get("qaQuestions", [])

        display_name = scorecard_dict.get("displayName", "Scorecard")
        results: list[QuestionEvaluationResult] = []
        discrepancies: list[QuestionEvaluationResult] = []

        for case_idx, case in enumerate(calibration_dataset):
            convo_id = (
                case.get("conversation_id")
                or case.get("id")
                or f"case_{case_idx + 1}"
            )
            convo_data = (
                case.get("conversation")
                or case.get("transcript")
                or case.get("turns")
                or case
            )
            expected_answers = (
                case.get("expected_answers")
                or case.get("expectedAnswers")
                or case.get("ground_truth")
                or {}
            )

            if self.use_decisions_api:
                conv_results = self.evaluate_conversation_decisions(
                    questions=questions,
                    conversation=convo_data,
                    conversation_id=convo_id,
                    expected_answers=expected_answers,
                )
                for res in conv_results:
                    results.append(res)
                    if res.is_match is False:
                        discrepancies.append(res)
                continue

            for question in questions:
                q_body = question.get("questionBody") or question.get(
                    "body", ""
                )
                q_key = (
                    question.get("abbreviation")
                    or question.get("name")
                    or q_body
                )

                # Look up expected answer if provided
                expected = (
                    expected_answers.get(q_key)
                    or expected_answers.get(q_body)
                    or expected_answers.get(question.get("abbreviation", ""))
                )

                res = self.evaluate_question(
                    question=question,
                    conversation=convo_data,
                    conversation_id=convo_id,
                    expected_answer=expected,
                )
                results.append(res)
                if res.is_match is False:
                    discrepancies.append(res)

        # Compute Question Metrics
        question_metrics: dict[str, dict[str, Any]] = {}
        total_matches = 0
        total_with_expected = 0

        for question in questions:
            q_body = question.get("questionBody") or question.get("body", "")
            q_key = (
                question.get("abbreviation") or question.get("name") or q_body
            )

            q_results = [r for r in results if r.question_body == q_body]
            q_with_exp = [r for r in q_results if r.expected_answer is not None]
            q_matches = [r for r in q_with_exp if r.is_match is True]

            accuracy = len(q_matches) / len(q_with_exp) if q_with_exp else None
            total_matches += len(q_matches)
            total_with_expected += len(q_with_exp)

            question_metrics[q_key] = {
                "question_body": q_body,
                "total_evaluated": len(q_results),
                "total_with_ground_truth": len(q_with_exp),
                "accuracy": accuracy,
                "discrepancies_count": len(q_with_exp) - len(q_matches),
            }

        overall_accuracy = (
            total_matches / total_with_expected
            if total_with_expected > 0
            else None
        )

        return ScorecardEvalReport(
            scorecard_display_name=display_name,
            total_conversations=len(calibration_dataset),
            total_evaluations=len(results),
            overall_accuracy=overall_accuracy,
            question_metrics=question_metrics,
            results=results,
            discrepancies=discrepancies,
        )

    def evaluate_scorecard_on_goldens(
        self,
        scorecard_template: str | dict[str, Any],
        golden_dataset: list[dict[str, Any]],
    ) -> ScorecardEvalReport:
        """Deprecated alias for evaluate_scorecard_on_calibration_set."""
        return self.evaluate_scorecard_on_calibration_set(
            scorecard_template=scorecard_template,
            calibration_dataset=golden_dataset,
        )
