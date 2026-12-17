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


"""Eval conversation classes for CXAS Scrapi."""

import contextlib
import enum
import functools
import inspect
import json
import logging
import os
import re
import shutil
import threading
import time
import typing
import uuid
import zlib
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import pandas as pd
import pydantic
import yaml
from google import genai
from rich.progress import Progress

from cxas_scrapi.core.apps import Apps
from cxas_scrapi.core.audio_transformer import resolve_noise_config
from cxas_scrapi.core.conversation_history import ConversationHistory
from cxas_scrapi.core.response_parser import ParsedSessionResponse
from cxas_scrapi.core.sessions import BidiSessionError, Sessions
from cxas_scrapi.core.tools import Tools
from cxas_scrapi.core.traces import (
    Traces,
    _parse_pass_fail,
    resolve_audio_analyses,
)
from cxas_scrapi.evals.naturalness import (
    NaturalnessConfig,
    NaturalnessResult,
    evaluate_naturalness,
    extract_agent_turns,
    parse_naturalness_config,
)
from cxas_scrapi.prompts import llm_user_prompts
from cxas_scrapi.redaction.live import (
    LiveRedactionCheck,
    LiveSessionCapture,
    response_to_turn_messages,
)
from cxas_scrapi.redaction.policy import RedactionExpectations
from cxas_scrapi.utils.eval_utils import (
    Conversation as GoldenConversation,
)
from cxas_scrapi.utils.eval_utils import (
    Conversations as GoldenConversations,
)
from cxas_scrapi.utils.eval_utils import (
    ExpectationResult,
    ExpectationStatus,
    ToolCall,
    Turn,
    evaluate_expectations,
)
from cxas_scrapi.utils.gemini import GeminiGenerate, resolve_gemini_location
from cxas_scrapi.utils.rate_limiter import RateLimiter
from cxas_scrapi.utils.tracing import trace_report
from cxas_scrapi.utils.tracing.audio_analysis import (
    AudioAnalysis,
    is_empty_local_wav,
    is_empty_wav_bytes,
)
from cxas_scrapi.utils.tracing.audio_drift import flag_drift
from cxas_scrapi.utils.tracing.audio_metrics import (
    measure_call,
    try_render_join_steps,
)
from cxas_scrapi.utils.tracing.trace_config import TraceConfig

logger = logging.getLogger(__name__)
_LAZY_INIT_LOCK = threading.Lock()


def _traces_needs_remote_audio_buckets(traces: Any) -> bool:
    trace_cfg = getattr(traces, "trace_config", None)
    audio_cfg = getattr(trace_cfg, "audio", None)
    if getattr(audio_cfg, "bucket_override", None):
        return False
    app_cfg = getattr(traces, "app_config", None)
    return not (
        app_cfg is not None
        and callable(getattr(app_cfg, "audio_bucket", None))
        and callable(getattr(app_cfg, "evaluation_audio_bucket", None))
        and app_cfg.audio_bucket()
        and app_cfg.evaluation_audio_bucket()
    )


_FIRST_UTTERANCE = "event: welcome"
_MAX_TURNS = 30
_DEFAULT_SIM_USER_MODEL = "gemini-3.5-flash-lite"
_DEFAULT_EVAL_MODEL = "gemini-3.5-flash-lite"
_DEFAULT_GEMINI_MODEL = _DEFAULT_SIM_USER_MODEL
# How often to re-check whether a finished conversation has been published,
# which is what the naturalness metric reads perceived latency from.
_LATENCY_POLL_INTERVAL_S = 5.0


def _normalize_optional_path(
    value: str | os.PathLike[str] | None, *, name: str
) -> str | None:
    if value is None:
        return None
    if isinstance(value, (str, os.PathLike)):
        normalized = os.fspath(value)
        if isinstance(normalized, str):
            return normalized.strip() or None
    raise TypeError(
        f"{name} must be a str, PathLike[str], or None, not "
        f"{type(value).__name__}."
    )


def _normalize_audio_analysis_metrics(
    value: Sequence[str] | None,
) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(
        value, Sequence
    ):
        raise TypeError(
            "audio_analysis_metrics must be a sequence of metric names "
            f"or None, not {type(value).__name__}."
        )
    seen: set[str] = set()
    normalized: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise TypeError(
                "audio_analysis_metrics items must be str, not "
                f"{type(item).__name__}."
            )
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return tuple(normalized) or None


def _load_local_audio_parts(
    eval_conv: "LLMUserConversation",
) -> tuple[list[genai.types.Part], list[str]]:
    local_paths_dict = getattr(eval_conv, "agent_audio_paths", None)
    if not isinstance(local_paths_dict, Mapping) or not local_paths_dict:
        return [], []

    audio_parts: list[genai.types.Part] = []
    analyzed_basenames: list[str] = []
    for turn_idx in sorted(local_paths_dict.keys()):
        wav_path = local_paths_dict[turn_idx]
        if not isinstance(wav_path, str) or not wav_path:
            continue
        try:
            with open(wav_path, "rb") as wf:
                audio_bytes = wf.read()
        except OSError as read_exc:
            logger.warning(
                "Failed to read local WAV %s: %s", wav_path, read_exc
            )
            continue
        if is_empty_wav_bytes(audio_bytes):
            logger.debug("Skipping empty local WAV %s.", wav_path)
            continue
        audio_parts.append(
            genai.types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav")
        )
        analyzed_basenames.append(os.path.basename(wav_path))
    return audio_parts, analyzed_basenames


def _normalize_modality(modality: Any, default: str | None = "text") -> str:
    """Normalizes string or Enum modality values to lowercase strings."""
    raw = modality.value if isinstance(modality, enum.Enum) else modality
    if raw is None:
        return "" if default is None else default
    normalized = str(raw).strip().lower()
    if not normalized and default is not None:
        return default
    return normalized


class Step(pydantic.BaseModel):
    goal: str = ""
    success_criteria: str = ""
    response_guide: str = ""
    max_turns: int = 0
    barge_in_after_ms: int | None = None

    static_utterance: str = ""
    # Variable injects are only supported for the first step
    inject_variables: dict[str, Any] = {}

    @pydantic.field_validator("inject_variables", mode="before")
    @classmethod
    def _coerce_none_inject_variables(cls, value: Any) -> Any:
        return {} if value is None else value

    def model_dump(self, **kwargs: typing.Any) -> typing.Any:
        kwargs.setdefault("exclude_defaults", True)
        return super().model_dump(**kwargs)


class StepStatus(str, enum.Enum):
    NOT_STARTED = "Not Started"
    IN_PROGRESS = "In Progress"
    COMPLETED = "Completed"


class StepProgress(pydantic.BaseModel):
    step: Step = Step()
    status: StepStatus = StepStatus.NOT_STARTED
    justification: str = ""

    def model_dump(self, **kwargs: typing.Any) -> typing.Any:
        kwargs.setdefault("exclude_defaults", True)
        return super().model_dump(**kwargs)


class SimulationReport:
    """A report containing both Goals and Expectations DataFrames."""

    def __init__(
        self,
        goals_df: pd.DataFrame,
        expectations_df: pd.DataFrame | None = None,
        naturalness_df: pd.DataFrame | None = None,
        naturalness_headline: str = "",
    ) -> None:
        self.goals_df = goals_df
        self.expectations_df = expectations_df
        self.naturalness_df = naturalness_df
        self.naturalness_headline = naturalness_headline

    def __str__(self) -> typing.Any:
        green = "\033[1;32m"
        red = "\033[1;31m"
        reset = "\033[0m"

        goals_str = self.goals_df.to_string()
        goals_str = goals_str.replace("Completed", f"{green}Completed{reset}")
        goals_str = goals_str.replace("Not Started", f"{red}Not Started{reset}")
        goals_str = goals_str.replace(
            "In Progress", f"{green}In Progress{reset}"
        )

        res = "--- Goal Progress ---\n" + goals_str

        if self.expectations_df is not None:
            exp_str = self.expectations_df.to_string()
            exp_str = exp_str.replace("Not Met", f"{red}Not Met{reset}")
            exp_str = re.sub(r"(?<!Not )Met\b", f"{green}Met{reset}", exp_str)

            res += "\n\n--- Expectations ---\n" + exp_str

        if self.naturalness_df is not None:
            nat_str = self.naturalness_df.to_string()
            nat_str = nat_str.replace("Bot-like", f"{red}Bot-like{reset}")
            nat_str = nat_str.replace("Human-like", f"{green}Human-like{reset}")
            res += "\n\n--- Naturalness ---\n"
            if self.naturalness_headline:
                res += self.naturalness_headline + "\n"
            res += nat_str

        return res

    def _repr_html_(self) -> typing.Any:
        html = "<h3>Goal Progress</h3>" + self.goals_df._repr_html_()
        if self.expectations_df is not None:
            html += "<h3>Expectations</h3>" + self.expectations_df._repr_html_()
        if self.naturalness_df is not None:
            html += "<h3>Naturalness</h3>"
            if self.naturalness_headline:
                html += f"<p><b>{self.naturalness_headline}</b></p>"
            html += self.naturalness_df._repr_html_()
        return html


class Conversation:
    """Base class for users."""

    def __init__(self) -> None:
        self.current_turn = 0
        self.utterance_turn = 0
        self.transcript = []

    def get_num_turns(self) -> int:
        """Gets the number of turns in the conversation."""
        return self.current_turn

    def get_transcript(self) -> str:
        """Gets the transcript of the conversation."""
        return "\n".join(self.transcript)

    def _add_agent_response(self, agent_response: str) -> None:
        """Adds an agent response to the transcript."""
        self.transcript.append(f"Agent: {agent_response}")

    def _add_agent_tool_calls(self, tool_calls: list[Any]) -> None:
        """Adds agent tool calls to the transcript."""
        for tc in tool_calls:
            self.transcript.append(
                f"Agent Action: Call Tool {tc.name} with args {tc.args}"
            )

    def _add_user_utterance(self, user_utterance: str) -> None:
        """Adds a user utterance to the transcript."""
        self.transcript.append(f"User: {user_utterance}")

    def next_user_utterance(
        self, last_agent_response: str
    ) -> tuple[str, dict[str, Any]]:
        """Gets the next user utterance and variables to inject."""
        raise NotImplementedError

    def get_parsed_user_utterances(
        self,
    ) -> tuple[list[str], dict[str, str], dict[int, float]]:
        """Gets all user utterances."""
        raise NotImplementedError


class LLMUserConversation(Conversation):
    """An interactive user that provides input from the command line."""

    class Output(pydantic.BaseModel):
        next_user_utterance: str = ""
        step_progresses: list[StepProgress] = []

    def __init__(
        self,
        genai_client: GeminiGenerate,
        genai_model: str,
        test_case: dict[str, Any],
        max_turns: int | None = None,
        initial_utterance: str = _FIRST_UTTERANCE,
    ) -> None:
        super().__init__()
        self.genai_client = genai_client
        self.genai_model = genai_model
        self.test_case = test_case
        self.initial_utterance = initial_utterance
        if max_turns is not None:
            self.max_turns = max_turns
        else:
            self.max_turns = test_case.get("max_turns") or _MAX_TURNS
        self.steps_progress = []
        for step in test_case["steps"]:
            self.steps_progress.append(
                StepProgress(
                    step=Step(**step),
                    status=StepStatus.NOT_STARTED,
                    justification="",
                )
            )
        self.expectations = test_case.get("expectations", [])
        audio_exps = test_case.get("audio_expectations", [])
        self.audio_expectations = []
        # The 'requires_audio_paths' flag informs the evaluation engine
        # (evaluate_expectations) that it must retrieve and attach the raw
        # agent output WAV file for this specific expectation turn. This
        # enables multimodal audio audits while avoiding the latency/cost of
        # uploading audio files for standard text-only expectations.
        for exp in audio_exps:
            if isinstance(exp, dict):
                exp_dict = dict(exp)
                exp_dict["requires_audio_paths"] = True
            else:
                exp_dict = {
                    "expectation": str(exp),
                    "requires_audio_paths": True,
                }
            self.audio_expectations.append(exp_dict)
        self.expectation_results: list[ExpectationResult] = []
        # Populated only when the optional Naturalness Metric is configured.
        self.naturalness_result: NaturalnessResult | None = None
        self.session_ended: bool = False

    def _check_conversation_status(self) -> bool:
        """Checks if the conversation should continue."""
        if self.current_turn >= self.max_turns:
            return False

        # If all steps are completed, then the conversation is complete.
        return not all(
            item.status == StepStatus.COMPLETED for item in self.steps_progress
        )

    def _get_active_step_index(self) -> int | None:
        """Finds the index of the first step that is not completed."""
        for i, prog in enumerate(self.steps_progress):
            if prog.status != StepStatus.COMPLETED:
                return i
        return None

    def peek_barge_in_after_ms(self) -> int | None:
        """Returns barge_in_after_ms for the next active step, if configured."""
        if not self._check_conversation_status():
            return None
        active_idx = self._get_active_step_index()
        if active_idx is not None:
            step = self.steps_progress[active_idx].step
            return step.barge_in_after_ms
        return None

    def _prepare_llm_prompt(self) -> str:
        """Prepares the prompt for the LLM user."""
        step_list = self.test_case["steps"]
        json_step_list = json.dumps(
            [Step(**s).model_dump() for s in step_list], indent=2
        )
        prompt = llm_user_prompts.LLM_USER_PROMPT.replace(
            "{input_user_config}",
            json_step_list,
        )
        prompt = prompt.replace(
            "{current_conversation_history}",
            self.get_transcript(),
        )
        step_progress_list = [step.model_dump() for step in self.steps_progress]
        json_step_progress_list = json.dumps(step_progress_list, indent=2)
        prompt = prompt.replace(
            "{current_step_progress}",
            json_step_progress_list,
        )
        return prompt

    def _opens_with_event(self) -> bool:
        """True if the scenario's first step is a static `event:` utterance."""
        if not self.steps_progress:
            return False
        first = self.steps_progress[0].step.static_utterance or ""
        return _extract_directive(first, "event") is not None

    def _next_user_utterance(self) -> tuple[str, dict[str, Any]]:
        """Generates the next user utterance and variables to inject based
        on the conversation history.

        This method uses an LLM to determine the next utterance, considering the
        current turn, maximum turns, and the completion status of the
        defined steps.

        Returns:
          - The generated next user utterance as a string. Returns an empty
            string if the conversation has reached the maximum number of
            turns or all steps are completed.
          - The variables to inject as a dict.
        """
        if not self._check_conversation_status():
            return "", {}

        # Skip default initial_utterance so an opening event step starts once.
        if self.current_turn == 0 and not self._opens_with_event():
            session_params = self.test_case.get("session_parameters", {})
            return self.initial_utterance, session_params

        active_idx = self._get_active_step_index()
        if active_idx is not None:
            active_step_prog = self.steps_progress[active_idx]
            if active_step_prog.step.static_utterance:
                # Mark static step as completed
                active_step_prog.status = StepStatus.COMPLETED
                active_step_prog.justification = (
                    "Static utterance sent (bypassed LLM)."
                )

                utterance = active_step_prog.step.static_utterance
                if (
                    _extract_directive(utterance, "event") is not None
                    or _extract_directive(utterance, "dtmf") is not None
                ):
                    utterance = utterance.strip()
                session_params = self.test_case.get("session_parameters", {})
                inject_vars = (
                    self.test_case["steps"][active_idx].get("inject_variables")
                    or {}
                )
                merged_vars = {**session_params, **inject_vars}
                return utterance, merged_vars
            elif (
                active_step_prog.step.barge_in_after_ms is not None
                and not getattr(self, "genai_client", None)
            ):
                active_step_prog.status = StepStatus.COMPLETED
                active_step_prog.justification = (
                    "Interruption utterance generated from goal/guide."
                )
                utterance = (
                    active_step_prog.step.response_guide
                    or active_step_prog.step.goal
                    or "Excuse me"
                )
                return utterance, {}

        prompt = self._prepare_llm_prompt()

        output: LLMUserConversation.Output = self.genai_client.generate(
            prompt=prompt,
            model_name=self.genai_model,
            response_mime_type="application/json",
            response_schema=LLMUserConversation.Output,
        )

        if output:
            orig_steps = self.test_case.get("steps", [])
            for i, prog in enumerate(output.step_progresses):
                if i < len(orig_steps):
                    orig = orig_steps[i]
                    if isinstance(orig, dict):
                        if (
                            "barge_in_after_ms" in orig
                            and prog.step.barge_in_after_ms is None
                        ):
                            prog.step.barge_in_after_ms = orig[
                                "barge_in_after_ms"
                            ]
                        if (
                            "static_utterance" in orig
                            and not prog.step.static_utterance
                        ):
                            prog.step.static_utterance = orig[
                                "static_utterance"
                            ]
                        if (
                            orig.get("inject_variables")
                            and not prog.step.inject_variables
                        ):
                            prog.step.inject_variables = orig[
                                "inject_variables"
                            ]
            self.steps_progress = output.step_progresses
            return output.next_user_utterance, {}

        return "", {}

    def generate_barge_in_utterance(self) -> tuple[str, dict[str, Any]]:
        """Generates the next user utterance for barge-in without adding it to
        transcript.
        """
        return self._next_user_utterance()

    def record_user_utterance(self, utterance: str) -> None:
        """Records a user utterance to transcript and advances current turn."""
        self._add_user_utterance(utterance)
        self.current_turn += 1

    def next_user_utterance(
        self, last_agent_response: str = ""
    ) -> tuple[str, dict[str, Any]]:
        """Returns the next user utterance from the LLM user."""
        if last_agent_response:
            self._add_agent_response(last_agent_response)
        next_user_utterance, variables_to_inject = self._next_user_utterance()
        self.record_user_utterance(next_user_utterance)
        return next_user_utterance, variables_to_inject

    def generate_report(self) -> Any:
        """
        Generates a pandas DataFrame report of the conversation step
        progress.
        """
        records = []
        for prog in self.steps_progress:
            records.append(
                {
                    "goal": prog.step.goal,
                    "success_criteria": prog.step.success_criteria,
                    "status": prog.status.value,
                    "justification": prog.justification,
                }
            )
        goals_df = pd.DataFrame(records)

        expectations_df = None
        if self.expectation_results:
            exp_records = []
            for res in self.expectation_results:
                exp_records.append(
                    {
                        "expectation": res.expectation,
                        "status": res.status.value,
                        "justification": res.justification,
                    }
                )
            expectations_df = pd.DataFrame(exp_records)

        naturalness_df = None
        naturalness_headline = ""
        result = self.naturalness_result
        if result:
            nat_records = []
            for turn in result.turns:
                record: dict[str, Any] = {
                    "turn": turn.turn_index,
                    "label": turn.label.value,
                    "score": turn.score,
                }
                # The measured value, alongside the 1-5 band it maps to, so a
                # slow turn is legible without decoding the band.
                latency_ms = result.latency_ms_by_turn.get(turn.turn_index)
                if latency_ms is not None:
                    record["latency_s"] = round(latency_ms / 1000.0, 2)
                # One column per graded quality keeps the table scannable.
                for factor in turn.factors:
                    if factor.quality:
                        record[factor.quality] = factor.score
                record["justification"] = turn.justification
                nat_records.append(record)
            naturalness_df = pd.DataFrame(nat_records)
            naturalness_headline = (
                f"Overall: {result.overall_score}/5 "
                f"({result.overall_label.value})"
            )
            if result.pass_threshold is not None:
                verdict = "PASS" if result.passed else "FAIL"
                naturalness_headline += (
                    f" | threshold {result.pass_threshold} -> {verdict}"
                )
            # A hard failure can sink a run that scored well, so name it.
            for reason in result.failure_reasons:
                naturalness_headline += f" | FAILED: {reason}"

        return SimulationReport(
            goals_df,
            expectations_df,
            naturalness_df=naturalness_df,
            naturalness_headline=naturalness_headline,
        )


def cleanup_session_dir(func: typing.Any) -> typing.Any:
    """Decorator to ensure session temporary directory is deleted on exit."""
    sig = inspect.signature(func)

    @functools.wraps(func)
    def wrapper(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:  # noqa: ANN001
        bound = sig.bind(self, *args, **kwargs)
        bound.apply_defaults()

        session_id = bound.arguments.get("session_id")
        if session_id is None:
            session_id = str(uuid.uuid4())
            bound.arguments["session_id"] = session_id

        try:
            return func(*bound.args, **bound.kwargs)
        finally:
            try:
                if bound.arguments.get("capture_agent_audio"):
                    output_dir = bound.arguments.get("output_dir")
                    if output_dir:
                        dest_dir = os.path.join(output_dir, session_id)
                        os.makedirs(dest_dir, exist_ok=True)
                        src_dir = f"/tmp/scrapi_evals/{session_id}"
                        if os.path.exists(src_dir):
                            for fname in os.listdir(src_dir):
                                if fname.endswith(".wav"):
                                    shutil.copy2(
                                        os.path.join(src_dir, fname),
                                        os.path.join(dest_dir, fname),
                                    )
            finally:
                shutil.rmtree(
                    f"/tmp/scrapi_evals/{session_id}", ignore_errors=True
                )

    return wrapper


_DEFAULT_LOCALE = "en-US"
_SPANISH_LOCALE = "es-US"
_REGIONAL_BCP47_LOCALE_RE = re.compile(
    r"\A([A-Za-z]{2,3})(?:-[A-Za-z]{4})?-([A-Za-z]{2}|[0-9]{3})\Z"
)
_BARE_LANG_RE = re.compile(r"\A[a-z]{2,3}\Z")


def _normalize_bcp47_locale(raw: Any) -> str | None:
    """Canonicalizes a regional BCP-47 tag to `<lang>-<REGION>`, else None."""
    if raw is None:
        return None
    cleaned = str(raw).strip()
    match = _REGIONAL_BCP47_LOCALE_RE.fullmatch(cleaned)
    if not match:
        return None
    return f"{match.group(1).lower()}-{match.group(2).upper()}"


def _parse_voice_spec(voice_spec: str) -> tuple[str, str]:
    """Splits optional `<locale>:<voice_name>` into `(locale, voice_name)`."""
    if ":" in voice_spec:
        locale_part, voice_part = voice_spec.split(":", 1)
        return locale_part.strip(), voice_part.strip()
    return "", voice_spec.strip()


def _is_gemini_voice(voice_name: str) -> bool:
    """Returns True for bare multilingual Gemini voice names (e.g. 'Aoede')."""
    cleaned = voice_name.strip()
    return bool(cleaned) and "-" not in cleaned


def _voice_locale(voice_spec: str) -> str:
    """Extracts the BCP-47 locale prefix from a TTS voice specification."""
    explicit_locale, voice_name = _parse_voice_spec(voice_spec)
    if not voice_name:
        return ""
    if explicit_locale:
        return _normalize_bcp47_locale(explicit_locale) or explicit_locale
    if _is_gemini_voice(voice_name):
        return ""
    parts = voice_name.split("-")
    if len(parts) >= 3:
        normalized = _normalize_bcp47_locale("-".join(parts[:3]))
        if normalized:
            return normalized
    if len(parts) >= 2:
        normalized = _normalize_bcp47_locale("-".join(parts[:2]))
        if normalized:
            return normalized
    return ""


def _voice_language_prefix(voice_spec: str) -> str:
    """Returns the primary language subtag of a TTS voice, e.g. 'fr'."""
    loc = _voice_locale(voice_spec)
    return loc.split("-", 1)[0].lower() if loc else ""


def _scenario_locale(
    session_parameters: Mapping[str, Any] | None,
    test_case: Mapping[str, Any] | None = None,
) -> str:
    """Determines the target BCP-47 locale from scenario params or test case."""
    params = (
        session_parameters if isinstance(session_parameters, Mapping) else {}
    )
    candidates = (
        params.get("locale"),
        params.get("language_code"),
        test_case.get("language_code")
        if isinstance(test_case, Mapping)
        else None,
        params.get("language"),
    )
    for raw in candidates:
        normalized = _normalize_bcp47_locale(raw)
        if normalized:
            return normalized
    user_lang = str(params.get("user_lang") or "").strip().upper()
    if user_lang in {"S", "ES"} or user_lang.startswith("ES"):
        return _SPANISH_LOCALE
    return _DEFAULT_LOCALE


def _extract_directive(text: Any, prefix: str) -> str | None:
    """Returns trimmed payload if text starts with `<prefix>:`."""
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped.lower().startswith(f"{prefix.lower()}:"):
        return stripped[len(prefix) + 1 :].strip()
    return None


def _is_opening_or_welcome_event(payload: Any, turn_index: int) -> bool:
    """True for welcome triggers or any opening `event:` at index 0."""
    if not isinstance(payload, str):
        return False
    stripped = payload.strip()
    if stripped.lower() == "event":
        return turn_index == 0
    event_name = _extract_directive(stripped, "event")
    if event_name is None:
        return False
    return turn_index == 0 or event_name.lower() in ("", "welcome")


def _is_user_event_line(line: str, *, allow_bare: bool = False) -> bool:
    """True if a transcript `User:` line carries an `event:` directive."""
    stripped = line.strip()
    if not stripped.startswith("User:"):
        return False
    payload = stripped.removeprefix("User:").strip()
    if allow_bare and payload.lower() == "event":
        return True
    return _extract_directive(payload, "event") is not None


def _count_caller_turns_from_lines(entries: Sequence[Any]) -> int:
    user_payloads: list[str] = []
    for entry in entries:
        for line in str(entry).splitlines():
            stripped = line.strip()
            if not stripped.startswith("User:"):
                continue
            payload = stripped.removeprefix("User:").strip()
            if payload:
                user_payloads.append(payload)
    return sum(
        1
        for idx, payload in enumerate(user_payloads)
        if not _is_opening_or_welcome_event(payload, idx)
    )


def expected_caller_turns(tc: Mapping[str, Any]) -> int:
    """Returns the number of expected caller turns/steps in a scenario."""
    steps = tc.get("steps") or []
    if isinstance(steps, list) and steps:
        return sum(
            1
            for idx, step in enumerate(steps)
            if not _is_opening_or_welcome_event(
                step.get("static_utterance")
                if isinstance(step, Mapping)
                else None,
                idx,
            )
        )
    turns = tc.get("turns") or tc.get("conversation_Turns") or []
    if isinstance(turns, list) and turns:
        return len(turns)
    return 0


def actual_caller_turns(row: Mapping[str, Any]) -> int:
    """Counts actual caller turns, excluding opening/welcome events."""
    transcript = str(row.get("transcript") or "")
    if transcript.strip():
        return _count_caller_turns_from_lines(transcript.splitlines())
    detailed_trace = row.get("detailed_trace")
    if isinstance(detailed_trace, list) and detailed_trace:
        return _count_caller_turns_from_lines(detailed_trace)
    turns = row.get("conversation_Turns") or row.get("conversation_turns")
    if isinstance(turns, list):
        return len(turns)
    turn_count = row.get("turns")
    if isinstance(turn_count, int) and not isinstance(turn_count, bool):
        return turn_count
    return 0


class SimulationEvals(Apps):
    """Wrapper class to simulate entire multi-turn conversations with a
    CXAS Agent."""

    max_retries: int = 3
    retry_delay_base: int = 2

    def __init__(
        self,
        app_name: str,
        rate_limiter: RateLimiter | None = None,
        expectations_only: bool = False,
        deployment_id: str | None = None,
        vertex_location: str | None = None,
        naturalness: bool | dict[str, Any] | None = None,
        audio_analysis: bool = False,
        trace_config_path: str | os.PathLike[str] | None = None,
        audio_analysis_questions_path: str | os.PathLike[str] | None = None,
        audio_analysis_metrics: Sequence[str] | None = None,
        sim_user_voices: Sequence[str] | None = None,
        sim_user_tts_model: str | None = None,
        gemini_location: str | None = None,
        **kwargs: typing.Any,
    ) -> None:
        """Initializes SimulationEvals.

        `gemini_location` (or legacy `vertex_location`) defaults to
        `GOOGLE_CLOUD_LOCATION` or `'global'`.
        """
        self.expectations_only = expectations_only
        self.gemini_location = resolve_gemini_location(
            gemini_location, vertex_location
        )
        self.vertex_location = self.gemini_location
        # Run-level override for the optional Naturalness Metric. `None`
        # defers entirely to each test case; True enables it everywhere with
        # defaults; a dict is merged over the test case's own block.
        self.naturalness = naturalness
        self.audio_analysis = audio_analysis
        self.trace_config_path: str | None = _normalize_optional_path(
            trace_config_path, name="trace_config_path"
        )
        self.audio_analysis_questions_path: str | None = (
            _normalize_optional_path(
                audio_analysis_questions_path,
                name="audio_analysis_questions_path",
            )
        )
        self.audio_analysis_metrics: tuple[str, ...] | None = (
            _normalize_audio_analysis_metrics(audio_analysis_metrics)
        )
        self.sim_user_voices: list[str] = [
            v.strip() for v in (sim_user_voices or []) if v and v.strip()
        ]
        self.sim_user_tts_model: str | None = (
            sim_user_tts_model.strip()
            if sim_user_tts_model is not None
            else None
        )
        project_id = app_name.split("/")[1]
        location = app_name.split("/")[3]
        super().__init__(project_id=project_id, location=location, **kwargs)
        # Must follow super().__init__: `Common` assigns `self.app_name`
        # unconditionally, and it is not handed the app name here, so setting
        # this any earlier would be silently overwritten with `None`.
        self.app_name = app_name
        self.sessions_client = Sessions(
            app_name,
            deployment_id=deployment_id,
            rate_limiter=rate_limiter,
            gemini_location=self.gemini_location,
            **kwargs,
        )
        self.tools_map = Tools(app_name=app_name, **kwargs).get_tools_map()

        self.genai_client = GeminiGenerate(
            project_id=self.project_id,
            location=self.gemini_location,
            credentials=self.creds,
        )
        self._client_local = threading.local()
        self._remote_audio_buckets_lock = threading.Lock()
        self._remote_audio_buckets_cache: (
            tuple[str | None, str | None] | None
        ) = None
        self._audio_check_executor: ThreadPoolExecutor | None = None

    def _voice_config_for(
        self, test_case: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Deterministically selects a TTS voice_config for a test case."""
        model = self.sim_user_tts_model
        raw_session_params = test_case.get("session_parameters")
        session_params = (
            raw_session_params
            if isinstance(raw_session_params, Mapping)
            else {}
        )
        locale = _scenario_locale(session_params, test_case)
        raw_session_locale = session_params.get("locale")
        has_conflicting_raw_locale = (
            raw_session_locale is not None
            and str(raw_session_locale).lower() != locale.lower()
        )
        needs_locale_override = (
            locale.lower() != _DEFAULT_LOCALE.lower()
            or has_conflicting_raw_locale
        )
        raw_existing = test_case.get("voice_config")
        existing = (
            dict(raw_existing) if isinstance(raw_existing, Mapping) else {}
        )
        existing_voice_name = str(existing.get("voice_name") or "").strip()
        if existing_voice_name:
            config = dict(existing)
            if (
                not str(config.get("language_code") or "").strip()
                and needs_locale_override
            ):
                voice_prefix = _normalize_bcp47_locale(
                    _voice_locale(existing_voice_name)
                )
                config["language_code"] = voice_prefix or locale
            if model is not None and (
                model == "" or _is_gemini_voice(existing_voice_name)
            ):
                config.setdefault("model_name", model)
            return config

        existing_lang_raw = str(existing.get("language_code") or "").strip()
        existing_lang = (
            _normalize_bcp47_locale(existing_lang_raw) or existing_lang_raw
        )
        target_locale = existing_lang or locale

        candidates: list[str] = []
        has_bare_non_en_lang = False
        if self.sim_user_voices:
            if (
                not existing_lang_raw
                and target_locale.lower() == _DEFAULT_LOCALE.lower()
            ):
                bare_lang = (
                    str(session_params.get("language") or "").strip().lower()
                )
                if _BARE_LANG_RE.fullmatch(bare_lang) and bare_lang != "en":
                    has_bare_non_en_lang = True
                    candidates = [
                        v
                        for v in self.sim_user_voices
                        if _voice_language_prefix(v) == bare_lang
                    ]
            if not candidates and not has_bare_non_en_lang:
                candidates = [
                    v
                    for v in self.sim_user_voices
                    if _voice_locale(v).lower() == target_locale.lower()
                ]
            if not candidates:
                candidates = [
                    v
                    for v in self.sim_user_voices
                    if not _voice_locale(v)
                    and _is_gemini_voice(_parse_voice_spec(v)[1])
                ]

        if candidates:
            name = str(test_case.get("name") or "")
            picked = candidates[
                zlib.crc32(name.encode("utf-8")) % len(candidates)
            ]
            _, voice_name = _parse_voice_spec(picked)
            resolved_locale = _voice_locale(picked) or target_locale
            config = {
                **existing,
                "voice_name": voice_name,
                "language_code": existing_lang or resolved_locale,
            }
            if model is not None and (
                model == "" or _is_gemini_voice(voice_name)
            ):
                config.setdefault("model_name", model)
            return config

        if existing:
            config = dict(existing)
            if (
                not str(config.get("language_code") or "").strip()
                and needs_locale_override
            ):
                config["language_code"] = locale
            if model is not None:
                config.setdefault("model_name", model)
            return config

        if needs_locale_override:
            config = {"language_code": locale}
            if model is not None:
                config.setdefault("model_name", model)
            return config

        return None if model is None else {"model_name": model}

    @staticmethod
    def requires_local_execution(
        test_case: dict[str, Any],
    ) -> tuple[bool, str]:
        """Checks if a test case requires local execution (cannot be run as a
        platform Milestone eval).

        Returns:
            (requires_local: bool, reason: str)
        """
        if _normalize_modality(test_case.get("modality")) == "audio":
            return True, "Audio modality requires local client simulation"
        if test_case.get("audio_expectations"):
            return True, "audio_expectations requires local client simulation"
        if test_case.get("audio_analysis"):
            return True, "audio_analysis requires local client simulation"
        if test_case.get("voice_config"):
            return True, "voice_config requires local client simulation"
        if parse_naturalness_config(test_case) is not None:
            return True, "naturalness_metric requires local client evaluation"
        if test_case.get("tool_expectations"):
            return True, "tool_expectations requires local client evaluation"
        if test_case.get("redaction_expectations"):
            return (
                True,
                "redaction_expectations requires local client evaluation",
            )
        cfg = test_case.get("config")
        cfg_dict = cfg if isinstance(cfg, Mapping) else {}
        bg_noise = test_case.get("background_noise")
        if bg_noise is None:
            bg_noise = cfg_dict.get("background_noise")
        bg_noise_file = test_case.get("background_noise_file")
        if bg_noise_file is None:
            bg_noise_file = cfg_dict.get("background_noise_file")
        if (
            bg_noise is not False
            and bg_noise_file is not False
            and (bg_noise or bg_noise_file)
        ):
            return True, "background_noise requires local audio simulation"
        burst_noise = test_case.get("burst_noise")
        if burst_noise is None:
            burst_noise = cfg_dict.get("burst_noise")
        burst_noise_files = test_case.get("burst_noise_files")
        if burst_noise_files is None:
            burst_noise_files = cfg_dict.get("burst_noise_files")
        if (
            burst_noise is not False
            and burst_noise_files is not False
            and (burst_noise or burst_noise_files)
        ):
            return True, "burst_noise requires local audio simulation"
        barge_in = test_case.get("barge_in_after_ms")
        if barge_in is not None and barge_in is not False:
            return True, "barge_in_after_ms requires local audio bidi session"
        for step in test_case.get("steps") or []:
            if isinstance(step, dict):
                step_barge_in = step.get("barge_in_after_ms")
                if step_barge_in is not None and step_barge_in is not False:
                    return (
                        True,
                        "Step barge_in_after_ms requires local bidi session",
                    )
        return False, ""

    def to_milestone_yaml(
        self, test_cases: list[dict[str, Any]] | dict[str, Any]
    ) -> str:
        """Converts simulation test case(s) into CES Platform Milestone YAML."""
        from cxas_scrapi.utils.eval_utils import (  # noqa: PLC0415
            EvalUtils,
        )

        return EvalUtils.convert_sim_evals_to_milestone_yaml(test_cases)

    def push_to_platform(
        self,
        test_cases: list[dict[str, Any]] | dict[str, Any],
        conflict_strategy: str = "OVERWRITE",
    ) -> Any:
        """Pushes simulation test case(s) to CES as Milestone evaluations."""
        from cxas_scrapi.utils.eval_utils import (  # noqa: PLC0415
            EvalUtils,
        )

        eval_utils = EvalUtils(app_name=self.app_name, creds=self.creds)
        return eval_utils.push_milestone_evals_from_yaml(
            source=test_cases,
            app_name=self.app_name,
            conflict_strategy=conflict_strategy,
        )

    def run_simulations_on_platform(
        self,
        test_cases: list[dict[str, Any]],
        runs: int = 1,
        timeout_seconds: int = 600,
        use_tool_fakes: bool | None = None,
        app_version: str | None = None,
    ) -> list[dict[str, Any]]:
        """Pushes and runs simulations on the CES platform via RunEvaluation,
        returning results formatted as simulation result dictionaries.
        """
        from cxas_scrapi.core.evaluations import (  # noqa: PLC0415
            Evaluations,
        )
        from cxas_scrapi.utils.eval_utils import (  # noqa: PLC0415
            EvalUtils,
        )

        eval_client = Evaluations(app_name=self.app_name, creds=self.creds)
        eval_utils = EvalUtils(app_name=self.app_name, creds=self.creds)

        import_op = self.push_to_platform(test_cases)

        eval_names: list[str] = []
        if isinstance(import_op, dict):
            imported_evals = import_op.get("response", {}).get(
                "evaluations", []
            )
            if isinstance(imported_evals, list):
                eval_names = [
                    e["name"]
                    for e in imported_evals
                    if isinstance(e, dict) and "name" in e
                ]

        if not eval_names:
            eval_names = [
                tc["name"]
                for tc in test_cases
                if isinstance(tc, dict) and "name" in tc
            ]
        if not eval_names:
            return []

        run_eval_kwargs: dict[str, Any] = {
            "evaluations": eval_names,
            "app_name": self.app_name,
            "modality": "text",
            "run_count": runs,
        }
        if use_tool_fakes is not None:
            run_eval_kwargs["use_tool_fakes"] = use_tool_fakes
        if app_version:
            run_eval_kwargs["app_version"] = app_version

        try:
            run_op = eval_client.run_evaluation(**run_eval_kwargs)
        except Exception:
            resolved_names = []
            evals_map = None
            for e_name in eval_names:
                if e_name.startswith("projects/") and "/evaluations/" in e_name:
                    resolved_names.append(e_name)
                else:
                    if evals_map is None:
                        evals_map = eval_client._get_or_load_evals_map(
                            self.app_name
                        )
                    r_name = evals_map.get("scenarios", {}).get(
                        e_name
                    ) or evals_map.get("goldens", {}).get(e_name)
                    if r_name:
                        resolved_names.append(r_name)
            rest_kwargs: dict[str, Any] = {
                "evaluations": resolved_names or eval_names,
                "app_name": self.app_name,
                "modality": "text",
                "run_count": runs,
            }
            if use_tool_fakes is not None:
                rest_kwargs["use_tool_fakes"] = use_tool_fakes
            if app_version:
                rest_kwargs["app_version"] = app_version
            run_op = eval_client.run_evaluation_rest(**rest_kwargs)

        meta_run = getattr(
            getattr(run_op, "metadata", None), "evaluation_run", None
        )
        run_id = (
            meta_run
            if isinstance(meta_run, str) and meta_run
            else getattr(run_op, "name", None)
        )
        if not isinstance(run_id, str) or not run_id:
            run_id = None
        if not run_id and hasattr(run_op, "operation"):
            op_name_attr = getattr(run_op.operation, "name", None)
            if isinstance(op_name_attr, str) and op_name_attr:
                run_id = op_name_attr
        if not run_id and isinstance(run_op, dict):
            run_id = (
                run_op.get("evaluationRun")
                or run_op.get("metadata", {}).get("evaluationRun")
                or run_op.get("response", {}).get("evaluationRun")
                or run_op.get("name")
            )

        if (
            run_id
            and "/evaluationRuns/" not in run_id
            and hasattr(run_op, "_refresh")
        ):
            from google.cloud.ces_v1beta.types import (  # noqa: PLC0415
                RunEvaluationOperationMetadata,
            )

            for _ in range(12):
                with contextlib.suppress(Exception):
                    refreshed = run_op._refresh(None)
                    meta = RunEvaluationOperationMetadata()
                    meta._pb.ParseFromString(refreshed.metadata.value)
                    if meta.evaluation_run:
                        run_id = meta.evaluation_run
                        break
                time.sleep(5)

        if (
            run_id
            and "/evaluationRuns/" not in run_id
            and "/operations/" in run_id
        ):
            op_name = run_id
            for _ in range(12):
                with contextlib.suppress(Exception):
                    op_state = eval_client.get_operation_rest(op_name)
                    candidate = op_state.get("metadata", {}).get(
                        "evaluationRun"
                    ) or op_state.get("response", {}).get("evaluationRun")
                    if candidate:
                        run_id = candidate
                        break
                time.sleep(5)

        raw_results = []
        if run_id and "/evaluationRuns/" in run_id:
            raw_results = eval_utils.wait_for_run_and_get_results(
                run_id, timeout_seconds=timeout_seconds
            )

        df_dict = eval_utils.evals_to_dataframe(results=raw_results)
        df_summary = df_dict.get("summary", pd.DataFrame())
        df_metadata = df_dict.get("metadata", pd.DataFrame())
        df_failures = df_dict.get("failures", pd.DataFrame())

        sim_results: list[dict[str, Any]] = []
        tc_map = {
            tc.get("name"): tc for tc in test_cases if isinstance(tc, dict)
        }

        for tc_name, tc_def in tc_map.items():
            tc_runs = (
                df_summary[df_summary["display_name"] == tc_name]
                if not df_summary.empty
                else pd.DataFrame()
            )
            if tc_runs.empty:
                sim_results.append(
                    {
                        "name": tc_name,
                        "passed": False,
                        "status": "FAIL",
                        "goals": "0/0",
                        "expectations": "0/0",
                        "duration_s": 0.0,
                        "run": 1,
                        "runs": runs,
                        "platform": True,
                        "step_details": [],
                        "expectation_details": [],
                        "session_parameters": tc_def.get(
                            "session_parameters", {}
                        ),
                    }
                )
                continue

            tc_steps = (
                tc_def.get("steps", [])
                if isinstance(tc_def.get("steps"), list)
                else []
            )

            for run_idx, (_, row) in enumerate(tc_runs.iterrows()):
                res_id = row.get("eval_result_id", "")
                res_meta = (
                    df_metadata[df_metadata["eval_result_id"] == res_id]
                    if not df_metadata.empty
                    else pd.DataFrame()
                )
                res_fails = (
                    df_failures[df_failures["eval_result_id"] == res_id]
                    if not df_failures.empty
                    else pd.DataFrame()
                )

                milestone_rows = (
                    res_meta[res_meta["type"] == "Milestone"]
                    if not res_meta.empty and "type" in res_meta.columns
                    else pd.DataFrame()
                )
                exp_rows = (
                    res_meta[res_meta["type"] == "Custom Expectation"]
                    if not res_meta.empty and "type" in res_meta.columns
                    else pd.DataFrame()
                )

                milestones_met = (
                    sum(milestone_rows["outcome"] == "PASS")
                    if not milestone_rows.empty
                    else 0
                )
                total_milestones = len(milestone_rows)
                exps_met = (
                    sum(exp_rows["outcome"] == "PASS")
                    if not exp_rows.empty
                    else 0
                )
                total_exps = len(exp_rows)

                step_details = []
                for step_idx, (_, m_row) in enumerate(
                    milestone_rows.iterrows()
                ):
                    raw_score = str(m_row.get("score", "")).upper()
                    if (
                        raw_score == "COMPLETED"
                        or m_row.get("outcome") == "PASS"
                    ):
                        step_status = "Completed"
                    elif raw_score == "IN_PROGRESS":
                        step_status = "In Progress"
                    else:
                        step_status = "Not Started"
                    criteria = str(m_row.get("success_criteria") or "")
                    if (
                        not criteria
                        and step_idx < len(tc_steps)
                        and isinstance(tc_steps[step_idx], dict)
                    ):
                        criteria = str(
                            tc_steps[step_idx].get("success_criteria")
                            or tc_steps[step_idx].get("successCriteria")
                            or ""
                        )
                    step_details.append(
                        {
                            "goal": str(m_row.get("expected", "")),
                            "success_criteria": criteria,
                            "status": step_status,
                            "justification": str(m_row.get("actual", "")),
                        }
                    )

                expectation_details = []
                for _, e_row in exp_rows.iterrows():
                    expectation_details.append(
                        {
                            "expectation": str(e_row.get("expected", "")),
                            "status": (
                                "Met"
                                if e_row.get("outcome") == "PASS"
                                else "Not Met"
                            ),
                            "justification": str(e_row.get("actual", "")),
                        }
                    )

                status_val = str(row.get("evaluation_status", "")).upper()
                exec_state_val = str(row.get("execution_state", "")).upper()
                passed = (
                    status_val == "PASS"
                    and exec_state_val not in ("ERROR", "ERRORED", "CANCELLED")
                    and res_fails.empty
                )
                conv_name = str(row.get("conversation", ""))
                sess_id = (
                    conv_name.rsplit("/", 1)[-1]
                    if "/" in conv_name
                    else conv_name
                )

                result_entry: dict[str, Any] = {
                    "name": tc_name,
                    "passed": passed,
                    "status": "PASS" if passed else "FAIL",
                    "goals": f"{milestones_met}/{total_milestones}",
                    "expectations": f"{exps_met}/{total_exps}",
                    "duration_s": 0.0,
                    "run": run_idx + 1,
                    "runs": runs,
                    "platform": True,
                    "eval_result_id": res_id,
                    "evaluation_run": str(
                        row.get("evaluation_run", "") or run_id or ""
                    ),
                    "conversation_name": conv_name,
                    "session_id": sess_id,
                    "step_details": step_details,
                    "expectation_details": expectation_details,
                    "session_parameters": tc_def.get("session_parameters", {}),
                }
                if exec_state_val in (
                    "ERROR",
                    "ERRORED",
                ) or status_val in ("ERROR", "ERRORED"):
                    result_entry["error"] = str(
                        row.get("error_message") or "Unknown Agent Exception"
                    )

                sim_results.append(result_entry)

        return sim_results

    def _parse_agent_response(
        self, response: Any
    ) -> tuple[str, list[str], bool, list[Any]]:
        """Parses the agent response to extract text and trace information.

        Returns:
            A tuple of (agent_text, trace_chunks, session_ended, tool_calls)
        """
        parsed = ParsedSessionResponse(response, tools_map=self.tools_map)
        return (
            parsed.consolidated_agent_text,
            parsed.detailed_trace,
            parsed.session_ended,
            parsed.tool_calls,
        )

    def _evaluate_expectations(
        self,
        eval_conv: LLMUserConversation,
        detailed_trace: list[str],
        model: str,
        console_logging: bool,
        capture_agent_audio: bool = False,
    ) -> None:
        """Evaluates expectations against the conversation trace.

        Modifies `eval_conv.expectation_results` in place.
        """
        audio_paths = (
            getattr(eval_conv, "agent_audio_paths", None)
            if capture_agent_audio
            else None
        )

        all_expectations = []
        if eval_conv.expectations:
            all_expectations.extend(eval_conv.expectations)
        if (
            hasattr(eval_conv, "audio_expectations")
            and eval_conv.audio_expectations
        ):
            all_expectations.extend(eval_conv.audio_expectations)

        if all_expectations:
            if console_logging:
                print("\nEvaluating Expectations...")

            eval_conv.expectation_results = evaluate_expectations(
                gemini_client=self.genai_client,
                model_name=model,
                trace=detailed_trace,
                expectations=all_expectations,
                audio_paths=audio_paths,
            )

    def _get_client_local(self) -> threading.local:
        local = self.__dict__.get("_client_local")
        if local is None:
            with _LAZY_INIT_LOCK:
                local = self.__dict__.setdefault(
                    "_client_local", threading.local()
                )
        return local

    def _get_rest_history(self) -> ConversationHistory:
        local = self._get_client_local()
        cached = getattr(local, "rest_history", None)
        if (
            cached is not None
            and cached[0] is ConversationHistory
            and cached[1] == self.app_name
            and cached[2] is self.creds
        ):
            return cached[3]
        history = ConversationHistory(
            app_name=self.app_name, creds=self.creds, transport="rest"
        )
        local.rest_history = (
            ConversationHistory,
            self.app_name,
            self.creds,
            history,
        )
        return history

    def _get_traces(self) -> Traces:
        local = self._get_client_local()
        trace_cfg_path = getattr(self, "trace_config_path", None)
        gemini_location = getattr(self, "gemini_location", None)
        cached = getattr(local, "traces", None)
        if (
            cached is not None
            and cached[0] is Traces
            and cached[1] == self.app_name
            and cached[2] is self.creds
            and cached[3] == trace_cfg_path
            and cached[4] == gemini_location
        ):
            traces = cached[5]
        else:
            traces = Traces(
                app_name=self.app_name,
                creds=self.creds,
                trace_config_path=trace_cfg_path,
                gemini_location=gemini_location,
            )
            local.traces = (
                Traces,
                self.app_name,
                self.creds,
                trace_cfg_path,
                gemini_location,
                traces,
            )
        if isinstance(Traces, type) and isinstance(traces, Traces):
            buckets = self.__dict__.get("_remote_audio_buckets_cache")
            if buckets is not None:
                traces._remote_audio_buckets_cache = buckets
            elif getattr(
                traces, "_remote_audio_buckets_cache", None
            ) is None and _traces_needs_remote_audio_buckets(traces):
                lock = self.__dict__.get("_remote_audio_buckets_lock")
                if lock is None:
                    with _LAZY_INIT_LOCK:
                        lock = self.__dict__.setdefault(
                            "_remote_audio_buckets_lock", threading.Lock()
                        )
                with lock:
                    buckets = self.__dict__.get("_remote_audio_buckets_cache")
                    if buckets is not None:
                        traces._remote_audio_buckets_cache = buckets
                    else:
                        traces._get_remote_audio_buckets()
                        resolved = getattr(
                            traces, "_remote_audio_buckets_cache", None
                        )
                        if resolved is not None:
                            self._remote_audio_buckets_cache = resolved
        return traces

    def _conversation_latency(
        self, session_id: str, timeout_s: float = 120.0
    ) -> tuple[dict[int, float], Any]:
        """Reads per-turn perceived latency from the platform conversation.

        A conversation is published some time after the call ends — commonly
        under a minute, but not instantly — so a fetch straight after a
        simulation reliably 404s. This polls until it appears or `timeout_s`
        is spent. The interval is fixed rather than backing off: we are
        waiting on an event that is known to be coming, so backing off would
        only overshoot the moment it lands.

        Returns `({turn_index: latency_ms}, start_time)`. Giving up is logged
        and returns empty values: latency is a nice-to-have, and an
        unreachable trace must not fail an otherwise healthy simulation.
        """
        try:
            # Over REST, because a conversation carrying audio comfortably
            # exceeds gRPC's 4 MB response limit.
            history = self._get_rest_history()
        except Exception as exc:  # noqa: BLE001 - never break a run
            logger.warning(
                "Naturalness: could not reach conversation history for %s "
                "(%s); the perceivedLatency dimension will be omitted.",
                session_id,
                exc,
            )
            return {}, None

        deadline = time.monotonic() + max(timeout_s, 0.0)
        normalized = None

        while normalized is None:
            remaining = deadline - time.monotonic()
            rpc_timeout = (
                max(5.0, min(remaining, 30.0)) if timeout_s > 0.0 else 15.0
            )
            try:
                conversation = history.get_conversation(
                    session_id, timeout=rpc_timeout
                )
                normalized = trace_report.normalize(conversation)
            except Exception as exc:  # noqa: BLE001 - never break a run
                if time.monotonic() + _LATENCY_POLL_INTERVAL_S > deadline:
                    logger.warning(
                        "Naturalness: conversation %s was not published "
                        "within %.0fs (%s); the perceivedLatency dimension "
                        "will be omitted.",
                        session_id,
                        timeout_s,
                        exc,
                    )
                    return {}, None
                logger.debug(
                    "Naturalness: conversation %s not published yet (%s); "
                    "polling again.",
                    session_id,
                    exc,
                )
                time.sleep(_LATENCY_POLL_INTERVAL_S)

        latencies: dict[int, float] = {}
        for metrics in normalized.get("turn_metrics", []) or []:
            latency_ms = metrics.get("perceived_latency_ms")
            if latency_ms is None:
                continue
            latencies[int(metrics.get("turn", 0))] = float(latency_ms)
        return latencies, normalized.get("start_time")

    def _resolve_agent_audio(
        self,
        eval_conv: LLMUserConversation,
        session_id: str,
        start_time: Any,
        config: NaturalnessConfig,
        speech_index_by_turn: dict[int, int] | None = None,
    ) -> dict[int, str]:
        """Maps `speech_index` to the agent's recorded audio for that turn.

        Prefers the platform's recording bucket, which holds real
        post-synthesis audio for every turn, and falls back to WAVs captured
        locally during the run. Returns an empty map when neither is
        available, which downgrades grading to transcript-only.

        Both sources are normalised onto `speech_index` (see
        `extract_agent_turns`). The bucket already numbers recordings over
        speaking turns only, whereas the local capture is keyed by simulation
        turn, so the latter is translated.
        """
        source = (config.audio_source or "auto").lower()
        if source == "none":
            return {}

        if source in ("auto", "gcs") and session_id:
            try:
                traces = self._get_traces()
                eval_conv._session_traces = traces
                uris = traces.get_agent_audio_uris(
                    session_id, start_time=start_time
                )
            except Exception as exc:  # noqa: BLE001 - never break a run
                logger.warning(
                    "Naturalness: could not list agent audio for %s (%s).",
                    session_id,
                    exc,
                )
                uris = {}
            if uris:
                # Filenames are 1-based: agent-turn-N is speech_index N-1.
                return {number - 1: uri for number, uri in uris.items()}
            if source == "gcs":
                logger.info(
                    "Naturalness: no agent recordings found for %s.",
                    session_id,
                )
                return {}

        local = {
            turn: path
            for turn, path in (
                getattr(eval_conv, "agent_audio_paths", None) or {}
            ).items()
            if isinstance(path, str) and path and not is_empty_local_wav(path)
        }
        if not local or not speech_index_by_turn:
            return local
        return {
            speech_index_by_turn[turn]: path
            for turn, path in local.items()
            if turn in speech_index_by_turn
        }

    def _evaluate_naturalness(
        self,
        eval_conv: LLMUserConversation,
        detailed_trace: list[str],
        model: str,
        console_logging: bool,
        config: NaturalnessConfig | None,
        session_id: str = "",
        modality: str = "text",
    ) -> None:
        """Runs the optional Naturalness Metric.

        Does nothing when the metric is not configured, which keeps existing
        simulation YAML files working unchanged.

        Modifies `eval_conv.naturalness_result` in place.
        """
        if config is None:
            return

        if console_logging:
            print("\nEvaluating Naturalness...")

        # In audio modality how the agent sounds is the thing being judged,
        # so listen to it by default rather than reading a transcript of it.
        if _normalize_modality(modality) == "audio" and not config.use_audio:
            config = config.model_copy(update={"use_audio": True})

        latencies, start_time = self._conversation_latency(
            session_id, timeout_s=config.latency_fetch_timeout_s
        )

        speech_index_by_turn = {
            t.turn_index: t.speech_index
            for t in extract_agent_turns(detailed_trace)
        }

        audio_paths = (
            self._resolve_agent_audio(
                eval_conv,
                session_id,
                start_time,
                config,
                speech_index_by_turn=speech_index_by_turn,
            )
            if config.use_audio
            else None
        )

        eval_conv.naturalness_result = evaluate_naturalness(
            gemini_client=self.genai_client,
            model_name=model,
            trace=detailed_trace,
            config=config,
            audio_paths=audio_paths,
            latency_ms_by_turn=latencies,
        )

    def _resolve_local_audio_analyses(
        self,
        traces: Traces | None,
    ) -> list[tuple[str, AudioAnalysis]]:
        registry: dict[str, AudioAnalysis] | None = None
        if traces is not None:
            resolver = getattr(traces, "_resolve_audio_analyses", None)
            if callable(resolver):
                candidate = resolver(
                    questions_path=self.audio_analysis_questions_path
                )
                if isinstance(candidate, dict) and candidate:
                    registry = candidate
        if registry is None:
            raw_cfg = (
                getattr(traces, "trace_config", None)
                if traces is not None
                else None
            )
            trace_cfg = (
                raw_cfg if isinstance(raw_cfg, TraceConfig) else TraceConfig()
            )
            registry = resolve_audio_analyses(
                trace_cfg,
                trace_config_path=self.trace_config_path,
                questions_path=self.audio_analysis_questions_path,
            )

        if not self.audio_analysis_metrics:
            return list(registry.items())

        selected = [
            (name, registry[name])
            for name in self.audio_analysis_metrics
            if name in registry
        ]
        unknown = [
            name for name in self.audio_analysis_metrics if name not in registry
        ]
        if unknown:
            logger.warning(
                "Skipping unknown audio analyses: %s. Available: %s",
                unknown,
                sorted(registry),
            )
        return selected

    def _evaluate_local_audio_checks(
        self,
        traces: Traces | None,
        eval_conv: LLMUserConversation,
        *,
        metric_names: Collection[str] | None = None,
        eval_model: str | None = None,
    ) -> dict[str, Any] | None:
        selected = self._resolve_local_audio_analyses(traces)
        if metric_names is not None:
            selected = [
                (name, analysis)
                for name, analysis in selected
                if name in metric_names
                and name != "no_long_pauses"
                and analysis.filter_files(["agent-turn-1.wav"])
            ]
        if not selected:
            return None

        audio_parts, analyzed_basenames = _load_local_audio_parts(eval_conv)
        if not audio_parts:
            return None

        extra_generate_kwargs: dict[str, Any] = {}
        explicit_model = False
        if self.trace_config_path and traces is not None:
            trace_cfg = getattr(traces, "trace_config", None)
            trace_gemini = (
                trace_cfg.gemini if isinstance(trace_cfg, TraceConfig) else None
            )
            if trace_gemini is not None:
                if (
                    "model" in trace_gemini.model_fields_set
                    and trace_gemini.model
                ):
                    extra_generate_kwargs["model_name"] = trace_gemini.model
                    explicit_model = True
                if "thinking_level" in trace_gemini.model_fields_set:
                    extra_generate_kwargs["thinking_level"] = (
                        trace_gemini.thinking_level
                    )
        if not explicit_model and eval_model:
            extra_generate_kwargs["model_name"] = eval_model

        per_name: dict[str, dict[str, Any]] = {}
        runnable: list[tuple[str, AudioAnalysis]] = []
        for analysis_name, analysis in selected:
            if analysis_name == "no_long_pauses" or not analysis.filter_files(
                ["agent-turn-1.wav"]
            ):
                justification = (
                    "Full session audio not available for pause analysis."
                    if analysis_name == "no_long_pauses"
                    else "Required audio files not available locally."
                )
                per_name[analysis_name] = {
                    "result": "SKIP",
                    "justification": justification,
                    "files_analyzed": [],
                }
                continue
            runnable.append((analysis_name, analysis))

        def _run_local(
            analysis_name: str, analysis: AudioAnalysis
        ) -> tuple[str, dict[str, Any]]:
            try:
                parts: list[Any] = [*audio_parts, analysis.prompt]
                resp = self.genai_client.generate_with_parts(
                    parts=parts, **extra_generate_kwargs
                )
                parsed = _parse_pass_fail(resp)
                return analysis_name, {
                    **parsed,
                    "files_analyzed": list(analyzed_basenames),
                }
            except Exception as check_exc:
                logger.warning(
                    "Audio check %s failed: %s", analysis_name, check_exc
                )
                return analysis_name, {
                    "result": "ERROR",
                    "justification": str(check_exc),
                    "files_analyzed": [],
                }

        worker_count = min(5, len(runnable))
        shared_pool = self.__dict__.get("_audio_check_executor")
        if shared_pool is not None and getattr(shared_pool, "_shutdown", False):
            shared_pool = None
        if worker_count <= 1:
            for analysis_name, analysis in runnable:
                done_name, entry = _run_local(analysis_name, analysis)
                per_name[done_name] = entry
        elif shared_pool is not None:
            futures = [
                shared_pool.submit(_run_local, analysis_name, analysis)
                for analysis_name, analysis in runnable
            ]
            for fut in as_completed(futures):
                done_name, entry = fut.result()
                per_name[done_name] = entry
        else:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = [
                    pool.submit(_run_local, analysis_name, analysis)
                    for analysis_name, analysis in runnable
                ]
                for fut in as_completed(futures):
                    done_name, entry = fut.result()
                    per_name[done_name] = entry

        return {
            analysis_name: per_name[analysis_name]
            for analysis_name, _ in selected
        }

    def _evaluate_audio_analysis(
        self,
        eval_conv: LLMUserConversation,
        detailed_trace: list[str],
        turn_traces: list[dict[str, Any]],
        eval_model: str,
        console_logging: bool,
        session_id: str = "",
        modality: str = "text",
    ) -> None:
        """Runs comprehensive audio analysis (multimodal audio checks,
        signal-level acoustic metrics, and voice drift detection).

        Sets `eval_conv.audio_analysis_result`,
        `eval_conv.audio_metrics_result`, and `eval_conv.audio_drift_result`.
        """
        if console_logging:
            print("\nEvaluating Audio Analysis...")

        traces: Traces | None = None
        cached_files: list[str] | None = None
        # 1. Multimodal Gemini Audio Checks
        try:
            existing_traces = vars(eval_conv).get("_session_traces")
            if isinstance(Traces, type) and isinstance(existing_traces, Traces):
                traces = existing_traces
            else:
                traces = self._get_traces()
            cached_map = getattr(traces, "_last_listed_audio_files", None)
            if isinstance(cached_map, dict):
                maybe_files = cached_map.get(session_id)
                if (
                    isinstance(maybe_files, list)
                    and maybe_files
                    and any("agent-turn" in str(f) for f in maybe_files)
                ):
                    cached_files = list(maybe_files)

            metrics_list = (
                list(self.audio_analysis_metrics)
                if self.audio_analysis_metrics
                else None
            )
            analyze_kwargs: dict[str, Any] = {
                "metrics": metrics_list,
                "questions_path": self.audio_analysis_questions_path,
            }
            trace_cfg = getattr(traces, "trace_config", None)
            explicit_trace_model = (
                bool(self.trace_config_path)
                and isinstance(trace_cfg, TraceConfig)
                and "model" in trace_cfg.gemini.model_fields_set
                and bool(trace_cfg.gemini.model)
            )
            if not explicit_trace_model and eval_model:
                analyze_kwargs["model_name"] = eval_model
            if cached_files is not None:
                analyze_kwargs["audio_files"] = cached_files

            shared_pool = self.__dict__.get("_audio_check_executor")
            bind_pool = (
                shared_pool is not None
                and isinstance(Traces, type)
                and isinstance(traces, Traces)
            )
            prev_pool = getattr(traces, "_audio_executor", None)
            if bind_pool:
                traces._audio_executor = shared_pool
            try:
                res = traces.analyze_audio(session_id, **analyze_kwargs)
            except Exception as analyze_exc:
                logger.warning("GCS audio analysis failed: %s", analyze_exc)
                res = None
            finally:
                if bind_pool:
                    traces._audio_executor = prev_pool

            if cached_files is None and isinstance(cached_map, dict):
                maybe_files = cached_map.get(session_id)
                if (
                    isinstance(maybe_files, list)
                    and maybe_files
                    and any("agent-turn" in str(f) for f in maybe_files)
                ):
                    cached_files = list(maybe_files)

            if isinstance(res, dict) and not res.get("error"):
                skipped_metrics = {
                    name
                    for name, entry in res.items()
                    if isinstance(entry, Mapping)
                    and entry.get("result") == "SKIP"
                }
                checks_result: dict[str, Any] | None = res
                if skipped_metrics:
                    local_result = self._evaluate_local_audio_checks(
                        traces,
                        eval_conv,
                        metric_names=skipped_metrics,
                        eval_model=eval_model,
                    )
                    if local_result:
                        checks_result = {**res, **local_result}
            else:
                checks_result = self._evaluate_local_audio_checks(
                    traces, eval_conv, eval_model=eval_model
                )

            if checks_result is not None:
                eval_conv.audio_analysis_result = checks_result
        except Exception as exc:
            logger.warning("Multimodal audio checks failed: %s", exc)

        # 2. Signal-level acoustic metrics and voice drift
        try:
            measured: dict[str, Any] | None = None
            if traces is not None:
                try:
                    if cached_files is not None:
                        measured_res = traces.measure_audio(
                            session_id, audio_files=cached_files
                        )
                    else:
                        measured_res = traces.measure_audio(session_id)
                    if isinstance(measured_res, dict) and not measured_res.get(
                        "error"
                    ):
                        measured = measured_res
                except Exception as meas_exc:
                    logger.debug(
                        "GCS signal-level audio metrics failed: %s", meas_exc
                    )

            if not measured:
                local_paths_dict = getattr(eval_conv, "agent_audio_paths", None)
                if isinstance(local_paths_dict, Mapping) and local_paths_dict:
                    local_turn_wavs = [
                        (int(turn) + 1, path)
                        for turn in sorted(local_paths_dict.keys())
                        if isinstance((path := local_paths_dict[turn]), str)
                        and path
                        and os.path.exists(path)
                        and not is_empty_local_wav(path)
                    ]
                    if local_turn_wavs:
                        turn_by_path = {
                            path: turn_num for turn_num, path in local_turn_wavs
                        }
                        local_wavs = [path for _, path in local_turn_wavs]
                        try:
                            call, turns = measure_call(local_wavs)
                            for turn_item in turns:
                                if not turn_item.get("turn"):
                                    turn_num = turn_by_path.get(
                                        turn_item.get("path", "")
                                    )
                                    if turn_num is not None:
                                        turn_item["turn"] = turn_num
                            call["conversation_id"] = session_id
                            measured = {"call": call, "turns": turns}
                        except Exception as meas_exc:
                            logger.warning(
                                "Signal-level measurement failed: %s", meas_exc
                            )

            if (
                isinstance(measured, dict)
                and "call" in measured
                and "turns" in measured
            ):
                eval_conv.audio_metrics_result = {
                    "call": measured.get("call", {}),
                    "turns": measured.get("turns", []),
                }

                agent_text_by_turn: dict[int, list[str]] = {}
                for t in extract_agent_turns(detailed_trace):
                    agent_text_by_turn.setdefault(t.turn_index, []).append(
                        t.agent
                    )

                rows = []
                for turn_item in measured.get("turns", []):
                    if turn_item.get("skipped"):
                        continue
                    t_idx = int(turn_item.get("turn", 0))
                    conv_turn = t_idx - 1
                    rows.append(
                        {
                            "turn": t_idx,
                            "dur_s": turn_item.get("dur_s"),
                            "lufs": turn_item.get("lufs"),
                            "f0_median_hz": turn_item.get("f0_median_hz"),
                            "artic_rate": turn_item.get("artic_rate"),
                            "n_syl": turn_item.get("n_syl"),
                            "seams": turn_item.get("seams", []),
                            "agent_text": " | ".join(
                                agent_text_by_turn.get(conv_turn, [])
                            ),
                            "joins": try_render_join_steps(
                                turn_item.get("path"),
                                agent_text_by_turn.get(conv_turn, []),
                            ),
                        }
                    )
                rows.sort(key=lambda r: r["turn"])
                flagged = flag_drift(rows)
                eval_conv.audio_drift_result = {
                    "rows": rows,
                    "flagged": flagged,
                }
        except Exception as exc:
            logger.warning("Audio metrics and drift analysis failed: %s", exc)

    def _send_request_with_retry(
        self,
        session_id: str,
        user_utterance: str,
        variables: dict[str, Any],
        modality: str,
        console_logging: bool,
        turn_num: int | None = None,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float = 15.0,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float = 5.0,
        use_tool_fakes: bool = False,
        voice_config: dict[str, Any] | None = None,
    ) -> Any:
        """Sends a request to the CES Agent with exponential backoff for
        transient errors.
        """
        run_kwargs = {
            "session_id": session_id,
            "variables": variables,
            "modality": modality,
            "turn_num": turn_num,
            "capture_agent_audio": capture_agent_audio,
            "background_noise_file": background_noise_file,
            "burst_noise_files": burst_noise_files,
            "use_tool_fakes": use_tool_fakes,
        }
        if background_noise_file is not None:
            run_kwargs["bg_noise_snr"] = bg_noise_snr
        if burst_noise_files is not None:
            run_kwargs["burst_noise_snr"] = burst_noise_snr
        if voice_config is not None:
            run_kwargs["voice_config"] = voice_config

        response = None
        for attempt in range(self.max_retries):
            try:
                event_name = _extract_directive(user_utterance, "event")
                dtmf_digits = _extract_directive(user_utterance, "dtmf")
                if event_name is not None:
                    response = self.sessions_client.run(
                        event=event_name,
                        **run_kwargs,
                    )
                elif dtmf_digits is not None:
                    response = self.sessions_client.run(
                        dtmf=dtmf_digits,
                        **run_kwargs,
                    )
                else:
                    response = self.sessions_client.run(
                        text=user_utterance,
                        **run_kwargs,
                    )
                break
            except Exception as e:
                if attempt == self.max_retries - 1:
                    raise e
                if console_logging:
                    print(
                        "Warning: CXAS Agent request failed "
                        f"({e}). Retrying in "
                        f"{self.retry_delay_base**attempt}s..."
                    )
                time.sleep(self.retry_delay_base**attempt)
        return response

    @staticmethod
    def _handle_bidi_session_ended(
        response: Any,
        eval_conv: LLMUserConversation,
    ) -> bool:
        """Handles bidi end-of-session sentinels; returns True to break."""
        if not (isinstance(response, dict) and response.get("session_ended")):
            return False
        if (
            "connection_error" in response
            and response["connection_error"] is not None
        ):
            err_msg = (
                "Interactive session WebSocket error: "
                f"{response['connection_error']}"
            )
            raise BidiSessionError(err_msg)
        if not response.get("connection_closed"):
            eval_conv.session_ended = True
        return True

    @staticmethod
    def _reconcile_completed_steps(
        eval_conv: LLMUserConversation,
        session_ended: bool = False,
    ) -> None:
        """Reconciles steps marked ready for completion to COMPLETED status.

        In the simulated user protocol, steps whose criteria are met are primed
        with 'ready for completion' in their justification while status remains
        IN_PROGRESS awaiting a transition turn. When a conversation finishes or
        the session ends, any uncompleted step whose justification indicates
        it was ready for completion (or whose criteria match session
        termination) is transitioned to StepStatus.COMPLETED.
        """
        harness_error = getattr(eval_conv, "harness_error", None)
        if harness_error and not type(harness_error).__module__.startswith(
            "unittest.mock"
        ):
            return

        for prog in getattr(eval_conv, "steps_progress", []) or []:
            if getattr(prog, "status", None) == StepStatus.COMPLETED:
                continue

            justification = (getattr(prog, "justification", "") or "").lower()
            step = getattr(prog, "step", None)
            criteria = (getattr(step, "success_criteria", "") or "").lower()

            if session_ended and (
                "escalat" in criteria
                or "transfer" in criteria
                or "being transferred" in criteria
            ):
                prog.status = StepStatus.COMPLETED
                prog.justification = (
                    "Agent ended session via escalation/transfer — "
                    "matches success criteria."
                )
            elif "ready for completion" in justification:
                prog.status = StepStatus.COMPLETED
                suffix = (
                    "on session end"
                    if session_ended
                    else "on conversation completion"
                )
                if "(reconciled" not in justification:
                    prog.justification = (
                        f"{prog.justification} "
                        f"(Reconciled to completed {suffix})."
                        if prog.justification
                        else (
                            f"Goal criteria met "
                            f"(Reconciled to completed {suffix})."
                        )
                    )

    def _print_completion_status(self, eval_conv: LLMUserConversation) -> None:
        """Prints the final step progress of the conversation."""
        print("\n--- Conversation Complete ---")
        print("Final Step Progress:")
        for step_prog in eval_conv.steps_progress:
            print(
                f"- Goal: {step_prog.step.goal} | "
                f"Status: {step_prog.status.value}"
            )
            if step_prog.justification:
                print(f"  Justification: {step_prog.justification}")

    @cleanup_session_dir
    def simulate_conversation(
        self,
        test_case: dict[str, Any],
        sim_user_model: str | None = _DEFAULT_SIM_USER_MODEL,
        eval_model: str | None = _DEFAULT_EVAL_MODEL,
        session_id: str | None = None,
        console_logging: bool = True,
        modality: str = "text",
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float | None = None,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float | None = None,
        use_tool_fakes: bool = False,
        voice_config: dict[str, Any] | None = None,
        initial_utterance: str = _FIRST_UTTERANCE,
        skip_playback_wait: bool = False,
        single_bidi_stream: bool = False,
        max_turns: int | None = None,
        naturalness: bool | dict[str, Any] | None = None,
        audio_analysis: bool | None = None,
        **kwargs: Any,
    ) -> LLMUserConversation:
        """Runs the simulated conversation loop.

        Args:
            test_case: The test case dictionary defining evaluation steps.
            sim_user_model: The Gemini model used for the simulated user.
            eval_model: The Gemini model used for evaluating expectations.
            console_logging: Whether to print interaction transcript to
                the console.
            single_bidi_stream: For audio modality, keep one persistent
                bidi WebSocket open for the whole conversation instead of
                opening a new connection per turn (the default).
            max_turns: Maximum number of conversation turns. Defaults to
                the test_case's max_turns setting, or 30 if unspecified.
            naturalness: Overrides the test case's `naturalness_metric`
                block. `None` (the default) defers to the test case, so
                simulations that never declare the metric are unaffected.
            audio_analysis: Run multimodal audio checks, acoustic metrics,
                and voice drift analysis. Defaults to instance setting.
        """
        modality = _normalize_modality(modality, default=None)
        sim_user_model = sim_user_model or _DEFAULT_SIM_USER_MODEL
        eval_model = eval_model or _DEFAULT_EVAL_MODEL
        if session_id is None:
            session_id = str(uuid.uuid4())
        effective_audio_analysis = (
            audio_analysis
            if audio_analysis is not None
            else getattr(self, "audio_analysis", False)
        )
        if (
            effective_audio_analysis
            and naturalness is None
            and getattr(self, "naturalness", None) is None
        ):
            effective_naturalness = True
        else:
            effective_naturalness = (
                naturalness if naturalness is not None else self.naturalness
            )
        naturalness_config = parse_naturalness_config(
            test_case,
            effective_naturalness,
        )
        voice_config = voice_config or test_case.get("voice_config")
        eval_conv = LLMUserConversation(
            genai_client=self.genai_client,
            genai_model=sim_user_model,
            test_case=test_case,
            max_turns=max_turns,
            initial_utterance=initial_utterance,
        )

        # Initialize audio paths and session-end tracking
        eval_conv.agent_audio_paths = {}
        eval_conv.session_ended = False
        current_sim_turn = 0

        has_barge_in_step = any(
            isinstance(s, dict) and s.get("barge_in_after_ms") is not None
            for s in test_case.get("steps", [])
        )
        if has_barge_in_step and modality != "audio":
            logging.warning(
                "Test case has barge_in_after_ms configured, but modality is "
                f"'{modality}'. Barge-in evaluation requires audio modality."
            )
        if has_barge_in_step and modality == "audio":
            single_bidi_stream = True
            skip_playback_wait = False

        resolved_noise = resolve_noise_config(
            config_or_case=test_case,
            background_noise_file=background_noise_file,
            bg_noise_snr=bg_noise_snr,
            burst_noise_files=burst_noise_files,
            burst_noise_snr=burst_noise_snr,
        )
        effective_bg_file = resolved_noise["background_noise_file"]
        effective_bg_snr = resolved_noise["bg_noise_snr"]
        effective_burst_files = resolved_noise["burst_noise_files"]
        effective_burst_snr = resolved_noise["burst_noise_snr"]

        interactive_session = None
        if modality == "audio" and single_bidi_stream:
            client = self.sessions_client
            create_kwargs: dict[str, Any] = {
                "session_id": session_id,
                "capture_agent_audio": capture_agent_audio,
                "background_noise_file": effective_bg_file,
                "use_tool_fakes": use_tool_fakes,
                "skip_playback_wait": skip_playback_wait,
                "voice_config": voice_config,
            }
            if effective_bg_file is not None:
                create_kwargs["bg_noise_snr"] = effective_bg_snr
            if effective_burst_files is not None:
                create_kwargs["burst_noise_files"] = effective_burst_files
                create_kwargs["burst_noise_snr"] = effective_burst_snr
            interactive_session = client.create_interactive_session(
                **create_kwargs
            )
            interactive_session.start()

        try:
            if console_logging:
                print(
                    f"Starting simulated conversation with session ID: "
                    f"{session_id}"
                )

            # Initialize the first turn manually
            user_utterance, variables = eval_conv.next_user_utterance()
            accumulated_variables = {}
            if variables:
                accumulated_variables.update(variables)

            detailed_trace = []
            detailed_trace.append(f"User: {user_utterance}")
            turn_traces: list[dict[str, Any]] = []
            # Raw (unredacted) messages per turn, used by redaction checks.
            turn_messages: list[list[dict[str, Any]]] = []
            capture_turn_messages = bool(
                test_case.get("redaction_expectations")
            )

            while user_utterance:
                barge_in_offset = (
                    eval_conv.peek_barge_in_after_ms()
                    if hasattr(eval_conv, "peek_barge_in_after_ms")
                    else None
                )
                if (
                    modality == "audio"
                    and interactive_session
                    and isinstance(barge_in_offset, int)
                ):
                    barge_in_utterance, barge_in_vars = (
                        eval_conv.generate_barge_in_utterance()
                    )
                    barge_vars = accumulated_variables.copy()
                    if barge_in_vars:
                        barge_vars.update(barge_in_vars)

                    resp_n, response = (
                        interactive_session.send_turn_with_barge_in(
                            text=user_utterance,
                            barge_in_text=barge_in_utterance,
                            barge_in_after_ms=barge_in_offset,
                            variables=accumulated_variables,
                            barge_in_variables=barge_vars,
                        )
                    )

                    if self._handle_bidi_session_ended(resp_n, eval_conv):
                        break

                    if resp_n and getattr(resp_n, "agent_audio_paths", None):
                        audio_path_n = resp_n.agent_audio_paths.get(0)
                        if audio_path_n:
                            eval_conv.agent_audio_paths[current_sim_turn] = (
                                audio_path_n
                            )

                    agent_text_n, trace_chunks_n, _, tool_calls_n = (
                        self._parse_agent_response(resp_n)
                    )
                    parsed_n = ParsedSessionResponse(resp_n)
                    if (
                        parsed_n.barge_in_metadata
                        and parsed_n.barge_in_metadata.interrupted
                    ):
                        heard = parsed_n.barge_in_metadata.estimated_heard_text
                        eval_conv._add_agent_response(
                            f"{heard}... [interrupted]"
                        )
                    elif agent_text_n:
                        eval_conv._add_agent_response(agent_text_n)

                    eval_conv._add_agent_tool_calls(tool_calls_n)
                    detailed_trace.append("\n".join(trace_chunks_n))
                    turn_root_span_n = ParsedSessionResponse.extract_root_span(
                        resp_n
                    )
                    if isinstance(turn_root_span_n, dict) and turn_root_span_n:
                        turn_traces.append(
                            {
                                "turn_index": current_sim_turn,
                                "user_utterance": user_utterance,
                                "agent_text": agent_text_n,
                                "root_span": turn_root_span_n,
                            }
                        )
                    current_sim_turn += 1

                    eval_conv.record_user_utterance(barge_in_utterance)
                    detailed_trace.append(
                        f"User: [Barge-In] {barge_in_utterance}"
                    )

                    if self._handle_bidi_session_ended(response, eval_conv):
                        break

                    user_utterance = barge_in_utterance
                    accumulated_variables = barge_vars
                elif modality == "audio" and interactive_session:
                    response = interactive_session.send_turn(
                        user_utterance,
                        accumulated_variables,
                    )
                    # Check if session ended via WebSocket endSession
                    if self._handle_bidi_session_ended(response, eval_conv):
                        break
                else:
                    response = self._send_request_with_retry(
                        session_id=session_id,
                        user_utterance=user_utterance,
                        variables=accumulated_variables,
                        modality=modality,
                        console_logging=console_logging,
                        turn_num=current_sim_turn,
                        capture_agent_audio=capture_agent_audio,
                        background_noise_file=effective_bg_file,
                        bg_noise_snr=effective_bg_snr,
                        burst_noise_files=effective_burst_files,
                        burst_noise_snr=effective_burst_snr,
                        use_tool_fakes=use_tool_fakes,
                        voice_config=voice_config,
                    )
                if not response:
                    break

                if capture_turn_messages:
                    turn_messages.append(response_to_turn_messages(response))

                # Extract and save the agent turn audio WAV if present
                # in response.
                if response and getattr(response, "agent_audio_paths", None):
                    audio_path = response.agent_audio_paths.get(0)
                    if audio_path:
                        paths = eval_conv.agent_audio_paths
                        paths[current_sim_turn] = audio_path

                if console_logging:
                    self.sessions_client.parse_result(response)

                agent_text, trace_chunks, session_ended, tool_calls = (
                    self._parse_agent_response(response)
                )
                detailed_trace.append("\n".join(trace_chunks))

                turn_root_span = ParsedSessionResponse.extract_root_span(
                    response
                )
                if isinstance(turn_root_span, dict) and turn_root_span:
                    turn_traces.append(
                        {
                            "turn_index": current_sim_turn,
                            "user_utterance": user_utterance,
                            "agent_text": agent_text,
                            "root_span": turn_root_span,
                        }
                    )

                if session_ended:
                    eval_conv.session_ended = True
                    if agent_text:
                        eval_conv._add_agent_response(agent_text)
                    eval_conv._add_agent_tool_calls(tool_calls)
                    # Ensure the final agent response is evaluated
                    # so that steps_progress is updated on session end.
                    eval_conv._next_user_utterance()
                    if console_logging:
                        print(
                            "\nSession has been closed by the Agent via "
                            "end_session tool."
                        )
                    break

                # Get the next simulated user utterance based on the agent's
                # response
                eval_conv._add_agent_tool_calls(tool_calls)
                user_utterance, variables = eval_conv.next_user_utterance(
                    agent_text
                )
                if variables:
                    accumulated_variables.update(variables)
                if user_utterance:
                    detailed_trace.append(f"User: {user_utterance}")

                current_sim_turn += 1

            if interactive_session:
                interactive_session.close()
                interactive_session = None

            self._reconcile_completed_steps(
                eval_conv,
                session_ended=getattr(eval_conv, "session_ended", False)
                is True,
            )

            if console_logging:
                self._print_completion_status(eval_conv)

            self._evaluate_expectations(
                eval_conv,
                detailed_trace,
                eval_model,
                console_logging,
                capture_agent_audio=capture_agent_audio,
            )
            self._evaluate_naturalness(
                eval_conv,
                detailed_trace,
                eval_model,
                console_logging,
                naturalness_config,
                session_id=session_id,
                modality=modality,
            )
            if effective_audio_analysis:
                self._evaluate_audio_analysis(
                    eval_conv=eval_conv,
                    detailed_trace=detailed_trace,
                    turn_traces=turn_traces,
                    eval_model=eval_model,
                    console_logging=console_logging,
                    session_id=session_id,
                    modality=modality,
                )
            eval_conv._session_id = session_id
            eval_conv.session_id = session_id
            eval_conv._detailed_trace = detailed_trace
            eval_conv.detailed_trace = detailed_trace
            eval_conv._turn_traces = turn_traces
            eval_conv.turn_traces = turn_traces
            eval_conv.turn_messages = turn_messages
            if turn_traces and session_id:
                with contextlib.suppress(Exception):
                    cache_dir = "/tmp/scrapi_traces"
                    os.makedirs(cache_dir, exist_ok=True)
                    cache_path = os.path.join(cache_dir, f"{session_id}.json")
                    with open(cache_path, "w") as f:
                        json.dump(
                            {"session_id": session_id, "turns": turn_traces}, f
                        )
            return eval_conv
        finally:
            if interactive_session:
                interactive_session.close()

    def _prepare_simulation_jobs(
        self, test_cases: list[dict[str, Any]], runs: int
    ) -> list[tuple[dict[str, Any], int]]:
        """Prepares a list of simulation jobs to run."""
        jobs = []
        for tc in test_cases:
            for run_idx in range(runs):
                jobs.append((tc, run_idx))
        return jobs

    def _run_single_simulation_job(
        self,
        tc: dict[str, Any],
        run_idx: int,
        runs: int,
        sim_user_model: str,
        eval_model: str,
        modality: str,
        verbose: bool,
        parallel: int,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float | None = None,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float | None = None,
        use_tool_fakes: bool = False,
        skip_playback_wait: bool = False,
        single_bidi_stream: bool = False,
    ) -> dict[str, Any]:
        """Runs a single simulation job and returns the results.

        The Naturalness Metric override is read from `self.naturalness`
        rather than passed in, so that wrappers which monkeypatch this
        method with a fixed signature keep working.
        """
        name = tc["name"]
        label = f"{name} (run {run_idx + 1}/{runs})"
        session_id = str(uuid.uuid4())
        voice_config = self._voice_config_for(tc)
        if voice_config is not None and voice_config != tc.get("voice_config"):
            tc = {**tc, "voice_config": voice_config}
        try:
            _start = time.time()

            conv = self.simulate_conversation(
                test_case=tc,
                sim_user_model=sim_user_model,
                eval_model=eval_model,
                session_id=session_id,
                console_logging=verbose and parallel <= 1,
                modality=modality,
                capture_agent_audio=capture_agent_audio,
                background_noise_file=background_noise_file,
                bg_noise_snr=bg_noise_snr,
                burst_noise_files=burst_noise_files,
                burst_noise_snr=burst_noise_snr,
                use_tool_fakes=use_tool_fakes,
                skip_playback_wait=skip_playback_wait,
                single_bidi_stream=single_bidi_stream,
            )
            duration_s = round(time.time() - _start, 1)

            conv_session_ended = getattr(conv, "session_ended", False) is True
            self._reconcile_completed_steps(
                conv, session_ended=conv_session_ended
            )

            goals_completed = sum(
                1
                for p in conv.steps_progress
                if p.status == StepStatus.COMPLETED
            )
            total_goals = len(conv.steps_progress)
            expectations_met = sum(
                1
                for r in conv.expectation_results
                if r.status == ExpectationStatus.MET
            )
            total_exp = len(conv.expectation_results)
            declared_exp = self._declared_expectations_count(
                tc, conv, include_tool_expectations=False
            )

            passed = goals_completed == total_goals
            if declared_exp > 0 and total_exp == 0:
                passed = False
            elif getattr(self, "expectations_only", False) and total_exp > 0:
                passed = expectations_met == total_exp
            elif total_exp > 0:
                passed = passed and (expectations_met == total_exp)

            # The naturalness metric affects pass/fail when the test case
            # opted in with an explicit pass_threshold, or when a turn broke
            # the perceived-latency limit.
            naturalness_result = conv.naturalness_result
            naturalness_note = ""
            if naturalness_result:
                naturalness_note = (
                    f" | naturalness: {naturalness_result.overall_score}/5 "
                    f"({naturalness_result.overall_label.value})"
                )
                for reason in naturalness_result.failure_reasons:
                    naturalness_note += f" | FAILED: {reason}"
                if naturalness_result.passed is not None:
                    passed = passed and naturalness_result.passed

            # Optional redaction check: compare the live (raw) turns with
            # the persisted, redacted conversation for this session.
            redaction_summary = self._check_redaction(tc, conv, session_id)
            redaction_note = ""
            if redaction_summary is not None:
                ok = redaction_summary.get("passed", False)
                passed = passed and ok
                counts = redaction_summary.get("summary", {})
                redaction_note = f" | redaction: {'ok' if ok else 'FAILED'}" + (
                    f" (leaks {counts.get('leak', 0)}, partial "
                    f"{counts.get('partial_leak', 0)}, over-redacted "
                    f"{counts.get('over_redaction', 0)})"
                    if counts
                    else f" ({redaction_summary.get('error')})"
                )

            raw_turn_traces = getattr(
                conv,
                "_turn_traces",
                getattr(conv, "turn_traces", []),
            )
            turn_traces_out = (
                raw_turn_traces if isinstance(raw_turn_traces, list) else []
            )

            result: dict[str, Any] = {
                "name": name,
                "run": run_idx + 1,
                "passed": passed,
                "goals": f"{goals_completed}/{total_goals}",
                "expectations": f"{expectations_met}/{total_exp}",
                "turns": conv.current_turn,
                "duration_s": duration_s,
                "session_id": session_id,
                "session_parameters": tc.get("session_parameters", {}),
                "transcript": conv.get_transcript(),
                "detailed_trace": getattr(
                    conv,
                    "_detailed_trace",
                    getattr(conv, "detailed_trace", []),
                ),
                "turn_traces": turn_traces_out,
                "step_details": [
                    {
                        "goal": p.step.goal,
                        "success_criteria": p.step.success_criteria,
                        "status": p.status.value,
                        "justification": p.justification,
                    }
                    for p in conv.steps_progress
                ],
                "expectation_details": [
                    {
                        "expectation": r.expectation,
                        "status": r.status.value,
                        "justification": r.justification,
                    }
                    for r in conv.expectation_results
                ],
            }

            if conv_session_ended:
                result["session_ended"] = True

            # Only present when the metric was configured, so existing
            # consumers of sim_results.json see an unchanged payload.
            if naturalness_result:
                result["naturalness"] = f"{naturalness_result.overall_score}/5"
                result["naturalness_label"] = (
                    naturalness_result.overall_label.value
                )
                result["naturalness_details"] = naturalness_result.model_dump()

            audio_analysis_res = getattr(conv, "audio_analysis_result", None)
            if audio_analysis_res and not audio_analysis_res.get("error"):
                result["audio_analysis"] = audio_analysis_res

            audio_metrics_res = getattr(conv, "audio_metrics_result", None)
            if audio_metrics_res and not audio_metrics_res.get("error"):
                result["audio_metrics"] = audio_metrics_res

            audio_drift_res = getattr(conv, "audio_drift_result", None)
            if audio_drift_res and not audio_drift_res.get("error"):
                result["audio_drift"] = audio_drift_res

            noise_cfg = resolve_noise_config(
                tc,
                background_noise_file=background_noise_file,
                bg_noise_snr=bg_noise_snr,
                burst_noise_files=burst_noise_files,
                burst_noise_snr=burst_noise_snr,
            )
            if noise_cfg["background_noise_file"]:
                result["background_noise_file"] = noise_cfg[
                    "background_noise_file"
                ]
                result["bg_noise_snr"] = noise_cfg["bg_noise_snr"]
                result["bg_noise_level"] = noise_cfg["bg_noise_level"]
            if noise_cfg["burst_noise_files"]:
                result["burst_noise_files"] = noise_cfg["burst_noise_files"]
                result["burst_noise_snr"] = noise_cfg["burst_noise_snr"]
                result["burst_noise_level"] = noise_cfg["burst_noise_level"]

            if (
                voice_config
                and voice_config.get("voice_name")
                and isinstance(result, dict)
            ):
                result.setdefault("sim_user_voice", voice_config["voice_name"])

            if redaction_summary is not None:
                result["redaction"] = redaction_summary

            failed_checks = []
            if tc.get("tool_expectations") and isinstance(result, dict):
                from cxas_scrapi.evals import tool_expectations  # noqa: PLC0415

                checks = tool_expectations.apply_to_result(tc, result)
                failed_checks = [c for c in checks if not c.met]

            status = "PASS" if result["passed"] else "FAIL"
            if parallel > 1 or not verbose:
                print(
                    f"  {status}  {label} | goals: "
                    f"{goals_completed}/{total_goals} | "
                    f"expectations: {result['expectations']} | "
                    f"turns: {conv.current_turn} | {duration_s}s"
                    f"{naturalness_note}{redaction_note}"
                )
                if failed_checks:
                    reasons = "; ".join(
                        f"{c.operator}: {c.justification}"
                        for c in failed_checks
                    )
                    print(
                        f"  FAIL  {name} (run {run_idx + 1}/{runs})"
                        f" [tool_expectations] {reasons}"
                    )

            return result
        except Exception as e:
            print(f"  ERROR  {label}: {e}")
            err_result: dict[str, Any] = {
                "name": name,
                "run": run_idx + 1,
                "passed": False,
                "error": str(e),
                "session_id": session_id,
                "session_parameters": tc.get("session_parameters", {}),
                "goals": f"0/{len(tc.get('steps') or [])}",
                "expectations": (f"0/{self._declared_expectations_count(tc)}"),
                "turns": 0,
            }
            if voice_config and voice_config.get("voice_name"):
                err_result["sim_user_voice"] = voice_config["voice_name"]
            return err_result

    def _check_redaction(
        self, tc: dict[str, Any], conv: Any, session_id: str
    ) -> dict[str, Any] | None:
        """Runs the optional ``redaction_expectations`` check for a sim.

        Returns ``None`` when the test case does not opt in, otherwise the
        redaction report as a dict (or ``{"passed": False, "error": ...}``).
        """
        raw = tc.get("redaction_expectations")
        if not raw:
            return None
        try:
            expectations = RedactionExpectations.parse(raw)
            if expectations is None:
                return None
            policy = expectations.resolve_policy(tc.get("_redaction_base_dir"))
            capture = LiveSessionCapture(
                session_id=session_id,
                turn_messages=list(getattr(conv, "turn_messages", []) or []),
            )
            check = LiveRedactionCheck(
                app_name=self.app_name, policy=policy, creds=self.creds
            )
            report = check.check_capture(
                capture, require=expectations.require, source=tc["name"]
            )
            return report.to_dict()
        except Exception as e:
            logger.warning("Redaction check failed for %s: %s", tc["name"], e)
            return {"passed": False, "error": str(e)}

    @staticmethod
    def _declared_expectations_count(
        tc: dict[str, Any],
        conv: Any = None,
        *,
        include_tool_expectations: bool = True,
    ) -> int:
        tc_exp = len(tc.get("expectations") or []) + len(
            tc.get("audio_expectations") or []
        )
        if include_tool_expectations:
            tc_exp += len(tc.get("tool_expectations") or [])
        if tc_exp > 0:
            return tc_exp
        if conv is not None:
            conv_exp = getattr(conv, "expectations", None)
            conv_audio_exp = getattr(conv, "audio_expectations", None)
            conv_tool_exp = getattr(conv, "tool_expectations", None)
            count = 0
            if isinstance(conv_exp, (list, tuple)):
                count += len(conv_exp)
            if isinstance(conv_audio_exp, (list, tuple)):
                count += len(conv_audio_exp)
            if include_tool_expectations and isinstance(
                conv_tool_exp, (list, tuple)
            ):
                count += len(conv_tool_exp)
            return count
        return 0

    @staticmethod
    def _transcript_lines(row: dict[str, Any]) -> list[str]:
        return [
            line
            for line in (row.get("transcript") or "").split("\n")
            if line.startswith(("User:", "Agent:", "Agent Action:"))
            and line.strip() != "User:"
        ]

    @staticmethod
    def _ends_unanswered(row: dict[str, Any]) -> bool:
        lines = SimulationEvals._transcript_lines(row)
        return (
            bool(lines)
            and lines[-1].startswith("User:")
            and not _is_user_event_line(lines[-1], allow_bare=len(lines) == 1)
        )

    @staticmethod
    def _agent_ended_call(turn: dict[str, Any]) -> bool:
        for message in turn.get("messages") or []:
            for chunk in message.get("chunks") or []:
                payload = chunk.get("payload")
                if isinstance(payload, dict):
                    if any(
                        str(k).startswith(("transferTo", "transfer_to"))
                        for k in payload
                    ):
                        return True
                    if payload.get("action") == "end":
                        return True
                    if any(
                        isinstance(v, dict) and v.get("action") == "end"
                        for v in payload.values()
                    ):
                        return True
                tc = chunk.get("toolCall") or chunk.get("tool_call") or {}
                if isinstance(tc, dict):
                    dname = (
                        tc.get("displayName") or tc.get("display_name") or ""
                    )
                    tool_ref = str(tc.get("tool") or "")
                    if dname == "end_session" or tool_ref.endswith(
                        "/end_session"
                    ):
                        return True
        return False

    @staticmethod
    def _lost_turn(
        row: dict[str, Any], conv: dict[str, Any] | None
    ) -> str | None:
        if not conv or not conv.get("turns"):
            return None
        if SimulationEvals._agent_ended_call(conv["turns"][-1]):
            return None
        lines = SimulationEvals._transcript_lines(row)
        sent = [line for line in lines if line.startswith("User:")]
        spoken = [
            line
            for idx, line in enumerate(sent)
            if not _is_user_event_line(line, allow_bare=idx == 0)
        ]
        input_types = conv.get("inputTypes") or conv.get("input_types") or []
        if spoken and "INPUT_TYPE_AUDIO" not in input_types:
            return "caller audio never reached CES"
        turn_count = int(conv.get("turnCount") or conv.get("turn_count") or 0)
        if turn_count < len(sent):
            return "caller's last turn never reached CES"
        return None

    def _ces_conversation_lookup(
        self,
    ) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
        cache: dict[str, dict[str, Any] | None] = {}
        history_holder: list[Any] = []

        def lookup(row: dict[str, Any]) -> dict[str, Any] | None:
            sid = row.get("session_id")
            if not sid:
                return None
            if sid not in cache:
                try:
                    if not history_holder:
                        history_holder.append(
                            ConversationHistory(
                                app_name=self.app_name,
                                creds=self.creds,
                                transport="rest",
                            )
                        )
                    conv_obj = history_holder[0].get_conversation(sid)
                    if isinstance(conv_obj, dict):
                        cache[sid] = conv_obj
                    elif hasattr(type(conv_obj), "to_dict"):
                        cache[sid] = type(conv_obj).to_dict(conv_obj)
                    else:
                        cache[sid] = None
                except Exception:  # noqa: BLE001
                    cache[sid] = None
            return cache[sid]

        return lookup

    @staticmethod
    def _inconclusive_reason(
        row: dict[str, Any],
        declared_by_name: dict[str, int],
        lookup: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        expected_turns_by_name: Mapping[str, int] | None = None,
    ) -> str | None:
        if row.get("error"):
            return f"session died: {str(row['error'])[:80]}"
        name = str(row.get("name") or "")
        expected_turns = (expected_turns_by_name or {}).get(name, 0)
        has_turn_data = any(
            k in row
            for k in (
                "transcript",
                "detailed_trace",
                "conversation_Turns",
                "conversation_turns",
                "turns",
            )
        )
        if (
            expected_turns > 0
            and row.get("session_ended") is not True
            and (has_turn_data or not row.get("passed"))
            and actual_caller_turns(row) == 0
        ):
            return "caller turns never reached agent (0 turns)"
        if declared_by_name.get(name, 0) > 0 and str(
            row.get("expectations", "")
        ).endswith("/0"):
            return "judge returned no verdicts"
        if lookup is not None and SimulationEvals._ends_unanswered(row):
            return SimulationEvals._lost_turn(row, lookup(row))
        return None

    def _aggregate_simulation_results(
        self,
        jobs: list[tuple[dict[str, Any], int]],
        runs: int,
        parallel: int,
        sim_user_model: str,
        eval_model: str,
        modality: str,
        verbose: bool,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float | None = None,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float | None = None,
        use_tool_fakes: bool = False,
        skip_playback_wait: bool = False,
        single_bidi_stream: bool = False,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregates results from multiple simulation jobs."""
        results = []
        with Progress() as progress:
            task_id = progress.add_task("Running Simulations", total=len(jobs))

            if parallel <= 1:
                for tc, run_idx in jobs:
                    results.append(
                        self._run_single_simulation_job(
                            tc,
                            run_idx,
                            runs,
                            sim_user_model,
                            eval_model,
                            modality,
                            verbose,
                            parallel,
                            capture_agent_audio=capture_agent_audio,
                            background_noise_file=background_noise_file,
                            burst_noise_files=burst_noise_files,
                            use_tool_fakes=use_tool_fakes,
                            skip_playback_wait=skip_playback_wait,
                            single_bidi_stream=single_bidi_stream,
                        )
                    )
                    progress.update(task_id, advance=1)
                    if progress_callback:
                        progress_callback(len(results), len(jobs))
            else:
                max_workers = parallel
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = {
                        executor.submit(
                            self._run_single_simulation_job,
                            tc,
                            run_idx,
                            runs,
                            sim_user_model,
                            eval_model,
                            modality,
                            verbose,
                            parallel,
                            capture_agent_audio=capture_agent_audio,
                            background_noise_file=background_noise_file,
                            burst_noise_files=burst_noise_files,
                            use_tool_fakes=use_tool_fakes,
                            skip_playback_wait=skip_playback_wait,
                            single_bidi_stream=single_bidi_stream,
                        ): (tc["name"], run_idx)
                        for tc, run_idx in jobs
                    }
                    for future in as_completed(futures):
                        results.append(future.result())
                        progress.update(task_id, advance=1)
                        if progress_callback:
                            progress_callback(len(results), len(jobs))

        return results

    def run_simulations(
        self,
        test_cases: list[dict[str, Any]],
        runs: int = 1,
        parallel: int = 1,
        sim_user_model: str | None = _DEFAULT_SIM_USER_MODEL,
        eval_model: str | None = _DEFAULT_EVAL_MODEL,
        modality: str = "text",
        verbose: bool = False,
        capture_agent_audio: bool = False,
        background_noise_file: str | None = None,
        bg_noise_snr: float | None = None,
        burst_noise_files: list[str] | None = None,
        burst_noise_snr: float | None = None,
        use_tool_fakes: bool = False,
        expectations_only: bool | None = None,
        skip_playback_wait: bool = False,
        single_bidi_stream: bool = False,
        progress_callback: Callable[[int, int], None] | None = None,
        naturalness: bool | dict[str, Any] | None = None,
        audio_analysis: bool | None = None,
        infra_retries: int = 2,
        retry_parallel: int | None = None,
        retry_cooldown: float = 60.0,
        run_on_platform: bool = False,
        platform_timeout: int = 600,
        sim_user_voices: Sequence[str] | None = None,
        sim_user_tts_model: str | None = None,
        app_version: str | None = None,
    ) -> list[dict[str, Any]]:
        """Runs multiple simulations, optionally in parallel.

        Args:
            test_cases: List of test case dictionaries.
            runs: Number of runs per test case.
            parallel: Number of parallel workers (capped at 25).
            sim_user_model: Gemini model to use for simulated user.
            eval_model: Gemini model to use for evaluating expectations.
            modality: 'text' or 'audio'.
            verbose: Whether to log to console (only active if parallel=1).
            use_tool_fakes: Use fake tools for the session if available.
            capture_agent_audio: If True, capture real-time agent audio WAVs.
            naturalness: Run-level override for the optional Naturalness
                Metric. Leave as None to honour each test case's own
                `naturalness_metric` block.
            audio_analysis: Run multimodal audio checks, acoustic metrics,
                and voice drift analysis. Defaults to instance setting.
            run_on_platform: If True, executes platform-compatible cases via
                CES Milestone evals.
            platform_timeout: Max seconds to wait for platform evaluation run.
            sim_user_voices: TTS voice pool for simulated callers. Accepts
                regional Cloud TTS voices (e.g. ``en-US-Journey-D``),
                locale-tagged Gemini voices (e.g. ``fr-CA:Aoede``), or bare
                multilingual Gemini voices (e.g. ``Aoede``).
            sim_user_tts_model: TTS model for simulated callers. Leave as
                None for the default; "" uses plain Cloud TTS (no model).
                Non-empty Gemini TTS models attach only to Gemini voices.
        """
        modality = _normalize_modality(modality, default=None)
        if expectations_only is not None:
            self.expectations_only = expectations_only
        if sim_user_voices is not None:
            self.sim_user_voices = [
                v.strip() for v in sim_user_voices if v and v.strip()
            ]
        if sim_user_tts_model is not None:
            self.sim_user_tts_model = sim_user_tts_model.strip()
        if self.sim_user_tts_model == "" and not self.sim_user_voices:
            missing = [
                str(tc.get("name") or "")
                for tc in test_cases
                if isinstance(tc, Mapping)
                and _normalize_modality(
                    tc.get("modality"), default=modality or "text"
                )
                == "audio"
                and not (
                    isinstance(tc.get("voice_config"), Mapping)
                    and (
                        tc["voice_config"].get("voice_name")
                        or tc["voice_config"].get("model_name")
                    )
                )
            ]
            if missing:
                raise ValueError(
                    'sim_user_tts_model="" (plain Cloud TTS) needs a Cloud '
                    "TTS voice: pass sim_user_voices or set "
                    "voice_config.voice_name on each test case. Missing for: "
                    + ", ".join(missing[:5])
                )
        if run_on_platform:
            platform_cases: list[dict[str, Any]] = []
            local_cases: list[dict[str, Any]] = []
            effective_naturalness = (
                naturalness
                if naturalness is not None
                else getattr(self, "naturalness", False)
            )
            effective_audio_analysis = (
                audio_analysis
                if audio_analysis is not None
                else getattr(self, "audio_analysis", False)
            )
            has_audio_capture_or_noise = bool(
                capture_agent_audio
                or background_noise_file
                or burst_noise_files
            )
            for tc in test_cases:
                effective_tc = dict(tc) if isinstance(tc, dict) else {}
                if (
                    modality
                    and modality != "text"
                    and not _normalize_modality(
                        effective_tc.get("modality"), default=None
                    )
                ):
                    effective_tc["modality"] = modality
                if (
                    effective_audio_analysis or has_audio_capture_or_noise
                ) and not effective_tc.get("audio_analysis"):
                    effective_tc["audio_analysis"] = True
                if effective_naturalness and not effective_tc.get(
                    "naturalness_metric"
                ):
                    effective_tc["naturalness_metric"] = True
                requires_local, reason = self.requires_local_execution(
                    effective_tc
                )
                if requires_local:
                    logger.info(
                        "Test case '%s' routed to local simulation (%s)",
                        tc.get("name", "unnamed"),
                        reason,
                    )
                    local_cases.append(tc)
                else:
                    platform_cases.append(tc)

            results: list[dict[str, Any]] = []
            if platform_cases:
                fakes_cases: list[dict[str, Any]] = []
                non_fakes_cases: list[dict[str, Any]] = []
                for ptc in platform_cases:
                    case_fakes = (
                        ptc.get("use_tool_fakes")
                        if ptc.get("use_tool_fakes") is not None
                        else use_tool_fakes
                    )
                    if case_fakes:
                        fakes_cases.append(ptc)
                    else:
                        non_fakes_cases.append(ptc)

                platform_extra: dict[str, Any] = {}
                if app_version is not None:
                    platform_extra["app_version"] = app_version
                if fakes_cases:
                    results.extend(
                        self.run_simulations_on_platform(
                            fakes_cases,
                            runs=runs,
                            timeout_seconds=platform_timeout,
                            use_tool_fakes=True,
                            **platform_extra,
                        )
                    )
                if non_fakes_cases:
                    results.extend(
                        self.run_simulations_on_platform(
                            non_fakes_cases,
                            runs=runs,
                            timeout_seconds=platform_timeout,
                            **platform_extra,
                        )
                    )
            if local_cases:
                results.extend(
                    self.run_simulations(
                        test_cases=local_cases,
                        runs=runs,
                        parallel=parallel,
                        sim_user_model=sim_user_model,
                        eval_model=eval_model,
                        modality=modality,
                        verbose=verbose,
                        capture_agent_audio=capture_agent_audio,
                        background_noise_file=background_noise_file,
                        bg_noise_snr=bg_noise_snr,
                        burst_noise_files=burst_noise_files,
                        burst_noise_snr=burst_noise_snr,
                        use_tool_fakes=use_tool_fakes,
                        expectations_only=expectations_only,
                        skip_playback_wait=skip_playback_wait,
                        single_bidi_stream=single_bidi_stream,
                        progress_callback=progress_callback,
                        naturalness=naturalness,
                        audio_analysis=audio_analysis,
                        infra_retries=infra_retries,
                        retry_parallel=retry_parallel,
                        retry_cooldown=retry_cooldown,
                        run_on_platform=False,
                        sim_user_voices=sim_user_voices,
                        sim_user_tts_model=sim_user_tts_model,
                    )
                )
            return results

        sim_user_model = sim_user_model or _DEFAULT_SIM_USER_MODEL
        eval_model = eval_model or _DEFAULT_EVAL_MODEL
        if naturalness is not None:
            # Persist on the instance so wrappers that reimplement the
            # aggregation loop still see the override.
            self.naturalness = naturalness
        if audio_analysis is not None:
            self.audio_analysis = audio_analysis
        jobs = self._prepare_simulation_jobs(test_cases, runs)
        owned_audio_executor: ThreadPoolExecutor | None = None
        if self.__dict__.get("_audio_check_executor") is None and bool(
            getattr(self, "audio_analysis", False)
        ):
            owned_audio_executor = ThreadPoolExecutor(
                max_workers=max(5, min(100, parallel * 5))
            )
            self._audio_check_executor = owned_audio_executor
        try:
            return self._run_local_simulation_jobs(
                test_cases=test_cases,
                jobs=jobs,
                runs=runs,
                parallel=parallel,
                sim_user_model=sim_user_model,
                eval_model=eval_model,
                modality=modality,
                verbose=verbose,
                capture_agent_audio=capture_agent_audio,
                background_noise_file=background_noise_file,
                bg_noise_snr=bg_noise_snr,
                burst_noise_files=burst_noise_files,
                burst_noise_snr=burst_noise_snr,
                use_tool_fakes=use_tool_fakes,
                skip_playback_wait=skip_playback_wait,
                single_bidi_stream=single_bidi_stream,
                progress_callback=progress_callback,
                infra_retries=infra_retries,
                retry_parallel=retry_parallel,
                retry_cooldown=retry_cooldown,
            )
        finally:
            if owned_audio_executor is not None:
                self._audio_check_executor = None
                owned_audio_executor.shutdown(wait=True)

    def _run_local_simulation_jobs(
        self,
        *,
        test_cases: list[dict[str, Any]],
        jobs: list[tuple[dict[str, Any], int]],
        runs: int,
        parallel: int,
        sim_user_model: str,
        eval_model: str,
        modality: str,
        verbose: bool,
        capture_agent_audio: bool,
        background_noise_file: str | None,
        bg_noise_snr: float | None,
        burst_noise_files: list[str] | None,
        burst_noise_snr: float | None,
        use_tool_fakes: bool,
        skip_playback_wait: bool,
        single_bidi_stream: bool,
        progress_callback: Callable[[int, int], None] | None,
        infra_retries: int,
        retry_parallel: int | None,
        retry_cooldown: float,
    ) -> list[dict[str, Any]]:
        results = self._aggregate_simulation_results(
            jobs,
            runs,
            parallel,
            sim_user_model,
            eval_model,
            modality,
            verbose,
            capture_agent_audio=capture_agent_audio,
            background_noise_file=background_noise_file,
            bg_noise_snr=bg_noise_snr,
            burst_noise_files=burst_noise_files,
            burst_noise_snr=burst_noise_snr,
            use_tool_fakes=use_tool_fakes,
            skip_playback_wait=skip_playback_wait,
            single_bidi_stream=single_bidi_stream,
            progress_callback=progress_callback,
        )

        declared_by_name = {
            tc.get("name", ""): self._declared_expectations_count(
                tc, include_tool_expectations=False
            )
            for tc in test_cases
            if isinstance(tc, dict) and tc.get("name")
        }
        expected_turns_by_name = {
            tc.get("name", ""): expected_caller_turns(tc)
            for tc in test_cases
            if isinstance(tc, dict) and tc.get("name")
        }
        tc_by_name = {
            tc.get("name", ""): tc
            for tc in test_cases
            if isinstance(tc, dict) and tc.get("name")
        }

        conv_lookup = (
            self._ces_conversation_lookup()
            if modality.lower() == "audio"
            else None
        )

        for attempt in range(1, max(0, infra_retries) + 1):
            bad = [
                (idx, why)
                for idx, row in enumerate(results)
                if isinstance(row, dict)
                and (
                    why := self._inconclusive_reason(
                        row,
                        declared_by_name,
                        lookup=conv_lookup,
                        expected_turns_by_name=expected_turns_by_name,
                    )
                )
            ]
            if not bad:
                break
            need_names = {results[idx].get("name") for idx, _ in bad}
            print(
                f"[infra] retry {attempt}/{infra_retries}: {len(bad)} "
                f"inconclusive run(s) across {len(need_names)} case(s); "
                f"cooling down {retry_cooldown}s"
            )
            if retry_cooldown > 0:
                time.sleep(retry_cooldown)

            retry_jobs = [
                (
                    tc_by_name[results[idx]["name"]],
                    max(0, int(results[idx].get("run", 1)) - 1),
                )
                for idx, _ in bad
                if results[idx].get("name") in tc_by_name
            ]
            if not retry_jobs:
                break
            effective_retry_parallel = max(
                1,
                min(
                    retry_parallel
                    if retry_parallel is not None
                    else max(1, parallel // 2),
                    len(retry_jobs),
                ),
            )
            fresh_rows = self._aggregate_simulation_results(
                retry_jobs,
                runs,
                effective_retry_parallel,
                sim_user_model,
                eval_model,
                modality,
                verbose,
                capture_agent_audio=capture_agent_audio,
                background_noise_file=background_noise_file,
                bg_noise_snr=bg_noise_snr,
                burst_noise_files=burst_noise_files,
                burst_noise_snr=burst_noise_snr,
                use_tool_fakes=use_tool_fakes,
                skip_playback_wait=skip_playback_wait,
                single_bidi_stream=single_bidi_stream,
            )
            fresh_by_key: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
            for r in fresh_rows or []:
                if isinstance(r, dict):
                    fresh_by_key.setdefault(
                        (r.get("name"), r.get("run")), []
                    ).append(r)

            for idx, why in bad:
                orig = results[idx]
                key = (orig.get("name"), orig.get("run"))
                pool = fresh_by_key.get(key)
                if pool:
                    new_row = pool.pop(0)
                    new_row.update(
                        run=orig.get("run"),
                        infra_retries=attempt,
                        retried_because=why,
                    )
                    results[idx] = new_row

        still = [
            (row, why)
            for row in results
            if isinstance(row, dict)
            and (
                why := self._inconclusive_reason(
                    row,
                    declared_by_name,
                    lookup=conv_lookup,
                    expected_turns_by_name=expected_turns_by_name,
                )
            )
        ]
        for row, _ in still:
            if row.get("passed"):
                row["passed"] = False
        if still and infra_retries > 0:
            print(
                f"[infra] {len(still)} run(s) still inconclusive after "
                f"{infra_retries} retries -- counted as FAIL:"
            )
            for row, why in still:
                print(
                    f"        - {row.get('name')} run {row.get('run')}: {why}"
                )

        return results

    def _add_agent_text(self, turn: Turn, text: str) -> None:
        """Consistently handles adding agent text to a Turn."""
        if not text:
            return
        if turn.agent:
            if isinstance(turn.agent, list):
                turn.agent.append(text)
            else:
                turn.agent = [turn.agent, text]
        else:
            turn.agent = text

    def _match_tool_response(
        self, turn: Turn, tool_name: str, response: Any
    ) -> None:
        """Matches a tool response to the latest call for the same tool."""
        if not turn or not turn.tool_calls:
            return

        for tc_obj in reversed(turn.tool_calls):
            if tc_obj.action == tool_name and tc_obj.output is None:
                tc_obj.output = response
                break

    def _handle_text_chunk(self, chunk: dict[str, Any], turn: Turn) -> None:
        """Processes a text chunk from the platform response."""
        text = chunk.get("text", "").strip()
        if text:
            self._add_agent_text(turn, text)

    def _handle_tool_call_chunk(
        self, chunk: dict[str, Any], turn: Turn
    ) -> None:
        """Processes a tool call chunk from the platform response."""
        tc = chunk["tool_call"]
        tool_name = tc.get("display_name") or tc.get("tool")
        args = Sessions._expand_pb_struct(tc.get("args", {}))
        turn.tool_calls.append(ToolCall(action=tool_name, args=args))

    def _handle_tool_response_chunk(
        self, chunk: dict[str, Any], turn: Turn
    ) -> None:
        """Processes a tool response chunk from the platform response."""
        tr = chunk["tool_response"]
        tool_name = tr.get("display_name") or tr.get("tool")
        response = Sessions._expand_pb_struct(tr.get("response", {}))
        self._match_tool_response(turn, tool_name, response)

    def _handle_agent_transfer_chunk(
        self, chunk: dict[str, Any], turn: Turn
    ) -> None:
        """Processes an agent transfer chunk from the platform response."""
        # For golden export, we represent this as a special tool call or skip if
        # model doesn't support. eval_utils uses it for expectations.
        at = chunk["agent_transfer"]
        target = at.get("display_name") or at.get("target_agent", "unknown")
        # Standardizing as a 'transfer_to_agent' tool call for parity with
        # eval_utils._process_dataset_turn
        turn.tool_calls.append(
            ToolCall(action="transfer_to_agent", args={"agent": target})
        )

    def _handle_payload_chunk(self, chunk: dict[str, Any], turn: Turn) -> None:
        """Processes a custom payload chunk from the platform response."""
        # Custom payloads don't have a direct field in Turn/ToolCall model
        # for golden export usually, but we could add to agent text as a note
        payload = Sessions._expand_pb_struct(chunk.get("payload", {}))
        self._add_agent_text(turn, f"[Custom Payload]: {json.dumps(payload)}")

    def _process_platform_chunk(
        self, chunk: dict[str, Any], turn: Turn
    ) -> None:
        """Dispatches platform chunks to their respective handlers."""
        if "text" in chunk:
            self._handle_text_chunk(chunk, turn)
        elif "tool_call" in chunk:
            self._handle_tool_call_chunk(chunk, turn)
        elif "tool_response" in chunk:
            self._handle_tool_response_chunk(chunk, turn)
        elif "agent_transfer" in chunk:
            self._handle_agent_transfer_chunk(chunk, turn)
        elif "payload" in chunk:
            self._handle_payload_chunk(chunk, turn)

    def _parse_platform_messages(
        self, messages: list[dict[str, Any]], turns: list[Turn]
    ) -> Turn | None:
        """Parses a list of platform messages into turns."""
        current_turn = turns[-1] if turns else None

        for msg in messages:
            role = msg.get("role", "")
            chunks = msg.get("chunks", [])

            if role == "user":
                text = " ".join(
                    [c.get("text", "") for c in chunks if "text" in c]
                ).strip()
                current_turn = Turn(user=text, tool_calls=[])
                turns.append(current_turn)
            else:
                if not current_turn:
                    current_turn = Turn(tool_calls=[])
                    turns.append(current_turn)

                for chunk in chunks:
                    self._process_platform_chunk(chunk, current_turn)

        return current_turn

    def _get_turns_from_platform(self, session_id: str) -> list[Turn]:
        """Fetches and parses turns from the platform conversation history."""
        ch = ConversationHistory(app_name=self.app_name, creds=self.creds)
        conv_obj = ch.get_conversation(session_id)
        conv_dict = type(conv_obj).to_dict(conv_obj)

        turns = []
        for p_turn in conv_dict.get("turns", []):
            self._parse_platform_messages(p_turn.get("messages", []), turns)
        return turns

    def _parse_trace_line(self, line: str, turns: list[Turn]) -> Turn | None:
        """Parses a single line from the local trace."""
        current_turn = turns[-1] if turns else None

        if line.startswith("User: "):
            current_turn = Turn(user=line[6:].strip(), tool_calls=[])
            turns.append(current_turn)
        elif line.startswith("Agent Text: "):
            if not current_turn:
                current_turn = Turn(tool_calls=[])
                turns.append(current_turn)
            self._add_agent_text(current_turn, line[12:].strip())
        elif line.startswith("Agent Transfer: "):
            if not current_turn:
                current_turn = Turn(tool_calls=[])
                turns.append(current_turn)
            target = line[16:].strip().removeprefix("Transferred to ")
            current_turn.tool_calls.append(
                ToolCall(action="transfer_to_agent", args={"agent": target})
            )
        elif line.startswith("Custom Payload: "):
            if not current_turn:
                current_turn = Turn(tool_calls=[])
                turns.append(current_turn)
            self._add_agent_text(
                current_turn, f"[Custom Payload]: {line[16:].strip()}"
            )

        return current_turn

    def _get_turns_from_local_trace(self, trace: list[str]) -> list[Turn]:
        """Parses turns from the local simulation trace (fallback)."""
        turns = []
        for line in trace:
            self._parse_trace_line(line, turns)
        return turns

    def _get_turns(self, res: dict[str, Any]) -> list[Turn]:
        """Orchestrates turn retrieval with platform-to-local fallback."""
        session_id = res.get("session_id")
        if not session_id:
            return []

        try:
            return self._get_turns_from_platform(session_id)
        except Exception as e:
            print(
                f"Warning: Failed to fetch conversation {session_id} "
                f"from platform: {e}. Falling back to local trace."
            )
            return self._get_turns_from_local_trace(
                res.get("detailed_trace", [])
            )

    def export_results_to_golden(
        self,
        results: list[dict[str, Any]],
        output_path: str | None = None,
    ) -> str:
        """Exports simulation results to a Golden Evaluation YAML file.

        Fetches the full conversation trace for each simulation from the
        platform to ensure accuracy.

        Args:
            results: The list of results returned by run_simulations.
            output_path: Optional local path to save the generated YAML.

        Returns:
            The generated YAML string.
        """
        conversations_list = []

        for res in results:
            turns = self._get_turns(res)
            if not turns:
                continue

            expectations = [
                e["expectation"] for e in res.get("expectation_details", [])
            ]
            params = res.get("session_parameters", {})

            conversations_list.append(
                GoldenConversation(
                    conversation=res.get("name", "Simulated_Conversation"),
                    turns=turns,
                    expectations=expectations,
                    session_parameters=params,
                )
            )

        dataset = GoldenConversations(conversations=conversations_list)
        yaml_content = yaml.dump(
            dataset.model_dump(exclude_none=True),
            sort_keys=False,
            allow_unicode=True,
        )

        if output_path:
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(yaml_content)

        return yaml_content


_reconcile_completed_steps = SimulationEvals._reconcile_completed_steps
