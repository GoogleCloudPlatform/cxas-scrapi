---
title: SimulationEvals
---

# SimulationEvals

`SimulationEvals` runs AI-driven end-to-end conversation simulations against your CXAS agent. Instead of scripting exact utterances, you describe *goals* and *success criteria* — and a Gemini model figures out what to say at each turn to try to achieve them. This is a great way to test how your agent handles realistic, messy, unpredictable conversations.

Here are the key concepts:

- **`Step`** (Pydantic model) — a single goal within a simulation, with a `goal`, `success_criteria`, optional `response_guide`, and a `max_turns` limit. Steps can also include a `static_utterance` for when you want a fixed first message, and `inject_variables` for seeding session state.
- **`StepStatus`** enum — tracks whether each step is `NOT_STARTED`, `IN_PROGRESS`, or `COMPLETED`.
- **`simulate_conversation()`** — drives the full multi-turn loop, returning an `LLMUserConversation` object that contains the transcript, step progress, and expectation results.
- **`generate_report()`** — produces a `SimulationReport` with two DataFrames: goal progress and expectation results. It renders as styled HTML in a Jupyter notebook.

## Quick Example

```python
from cxas_scrapi import SimulationEvals
from cxas_scrapi.utils.rate_limiter import RateLimiter

app_name = "projects/my-project/locations/us/apps/my-app-id"

# Optional: configure a rate limiter to pace simulation turns and prevent quota exhaustion
limiter = RateLimiter(requests_per_minute=30.0)
sim = SimulationEvals(app_name=app_name, rate_limiter=limiter)

test_case = {
    "steps": [
        {
            "goal": "User wants to check their account balance",
            "success_criteria": "Agent provides a numeric balance and account status",
            "max_turns": 5,
        },
        {
            "goal": "User asks to dispute a charge",
            "success_criteria": "Agent acknowledges the dispute and provides a reference number",
            "max_turns": 8,
        },
    ],
    "expectations": [
        "The agent should never ask for the full credit card number",
        "The agent should offer to escalate if it cannot resolve the dispute",
    ],
}

# Run the simulation
conversation = sim.simulate_conversation(
    test_case=test_case,
    console_logging=True,
)

# View the report
report = conversation.generate_report()
print(report)  # Colorized in terminal, styled HTML in Jupyter
```

## Naturalness Metric (optional)

`SimulationEvals` can also grade *how human the agent sounds*. The metric is opt-in: a test case that does not declare a `naturalness_metric` block behaves exactly as before, with no extra Gemini call and no extra keys in the results. See the [Local Simulations guide](../../guides/evaluation/local-simulations.md#naturalness-metric) for the YAML schema and worked examples.

- **`NaturalnessConfig`** (Pydantic model) — the per-test-case configuration: which model grades, which qualities are scored, the label bands, the turn/conversation blend weight, the perceived-latency bands and weight, and an optional `pass_threshold`. Unknown keys are tolerated, so newer YAML still loads.
- **`NaturalnessResult`** — the aggregate result for one simulation: `overall_score`, `overall_label`, per-turn gradings, conversation-level factors, `factor_averages`, `label_counts`, `latency_ms_by_turn`, `failure_reasons`, and `passed`. Exposed as `conversation.naturalness_result`.
- **`TurnNaturalness`** — the grading for a single agent turn: its label, 1–5 score, justification, and the factors behind it.
- **`NaturalnessFactor`** — one scored quality (e.g. `pacing`) with its 1–5 score, an optional short `value` descriptor, and the evidence-citing `reason`.
- **`NaturalnessLabel`** enum — `Bot-like`, `Transitional`, or `Human-like`.
- **`evaluate_naturalness()`** — grades a simulation trace directly, optionally against the agent's recorded audio and the platform's per-turn perceived latency. Returns `None` (after logging) when there is nothing to grade or the grading call fails, so the metric can never break a run.

In `audio` modality the agent's recordings are attached to the grading call automatically, so pacing and emotion are judged from what the caller heard. `perceivedLatency` is measured from the conversation trace rather than judged, and a turn past `latency_failure_threshold_ms` fails the simulation outright.

## Audio Analysis (optional)

`SimulationEvals` can run comprehensive perceptual and acoustic voice evaluations by setting `audio_analysis=True` (off by default):

```python
sim = SimulationEvals(
    app_name=app_name,
    audio_analysis=True,  # Opt-in audio evaluation
    trace_config_path="configs/trace.yaml",  # Optional custom trace.yaml
    audio_analysis_questions_path="configs/audio_questions.json",  # Optional scorecard template
    audio_analysis_metrics=["agent_voice_consistency", "custom_clarity"],  # Optional metric subset
)
```

- **Perceptual Audio Checks**: Runs built-in Gemini checks (voice consistency, pauses, looping, cutoff, agent trouble) plus any custom scorecard questions from `trace_config_path` (`audio.questions_file` resolved relative to the `trace.yaml` directory, or `gemini.audio_metrics`) and `audio_analysis_questions_path`, optionally filtered via `audio_analysis_metrics`. When GCS audio is missing or a GCS check returns `SKIP`, eligible checks automatically fall back to non-empty locally captured turn WAVs.
- **Empty-WAV Filtering**: `Traces.list_audio_files` and `SimulationEvals` automatically filter out empty or header-only (`<= 44`-byte / zero-frame) WAV recordings in both GCS and local captures so Gemini audio grading and acoustic measurements never fail on silent placeholder files.
- **Acoustic Consistency**: Measures ITU-R BS.1770 LUFS loudness, articulation rate, and F0 pitch stability.
- **Voice Drift Detection**: Identifies cross-turn timbre and pitch seams, audio truncation, and loudness steps.
- **Multi-Voice Caller Pool (`sim_user_voices`)**: Pass `sim_user_voices=["en-US-Journey-D", "fr-CA:Aoede", "Puck", ...]` to `SimulationEvals` or `run_simulations()` to deterministically assign locale-matched TTS voices across scenarios via CRC32 hashing. Supports regional Cloud TTS names (including script-subtag names like `cmn-Hans-CN-Wavenet-A`, normalized to `cmn-CN`), locale-tagged Gemini voices (`<locale>:<voice>`, e.g. `fr-CA:Aoede`), and bare multilingual Gemini voices (`Aoede`, `Puck`) as locale-agnostic fallbacks. Target locales resolve in order `session_parameters.locale` → `session_parameters.language_code` → `test_case.language_code` → `session_parameters.language` → `session_parameters.user_lang` → `en-US` (bare 2-letter codes like `es` or `fr` fall through, with bare `session_parameters.language` matching voice language prefixes). When no pool voice matches a non-default locale (or a raw non-BCP-47 `session_parameters.locale` must be masked), `{"language_code": locale}` is returned instead of assigning a mismatched voice.
- **Caller TTS Model (`sim_user_tts_model`)**: Pass `sim_user_tts_model` to `SimulationEvals` or `run_simulations()` (CLI: `--sim-user-tts-model`) to choose the TTS model for simulated callers. Non-empty Gemini TTS models (e.g. `gemini-3.8-flash-lite-tts`) attach only to Gemini voices (or when no voice name is set), never to regional Cloud TTS voices. `""` uses plain Cloud TTS, which needs a Cloud TTS voice such as `en-US-Standard-A` from `sim_user_voices` or the test case's `voice_config`; `None` keeps the built-in default. A test case's own `voice_config.model_name` wins.
- **Zero-Caller-Turn Inconclusive Retry**: Sessions where `expected_caller_turns(tc) > 0` but `actual_caller_turns(row) == 0` are automatically classified as inconclusive (`"caller turns never reached agent (0 turns)"`) and retried during `infra_retries` waves. Post-opening caller events (such as `event: user_inactive`) count as caller turns, and runs cleanly terminated by the agent on Turn 0 (`session_ended=True`) are excluded from zero-turn retries. For Turn-0-only scenarios where the agent does not end the session, author step 0 with `static_utterance: "event: welcome"`.

## Platform Milestone Evaluations (CXAS 2.0)

`SimulationEvals` also supports converting simulation test cases into CXAS 2.0 `scenario.milestones` evaluations and executing them directly on the CX Agent Studio platform:

- **`to_milestone_yaml(test_cases)`** — sanitizes and converts one or more simulation test cases into CXAS 2.0 Milestone YAML (`evals:` format compatible with CES `MilestoneYamlTranslator`).
- **`push_to_platform(test_cases, conflict_strategy="OVERWRITE")`** — converts and imports simulation test cases onto the platform as Milestone evaluations via `:importEvaluations`.
- **`run_simulations_on_platform(test_cases, runs=1, timeout_seconds=600, use_tool_fakes=None)`** — imports, triggers `RunEvaluation` (with `EvaluationConfig.tool_call_behaviour` set to `FAKE` when `use_tool_fakes=True`), waits for completion, and returns results formatted as standard simulation result dictionaries.
- **`requires_local_execution(test_case)`** — checks whether a test case uses local-only features (`modality: "audio"`, `audio_expectations`, `audio_analysis`, `voice_config`, `naturalness_metric` / `naturalness` / `naturalness_config`, `tool_expectations`, `redaction_expectations`, `background_noise` / `background_noise_file`, `burst_noise` / `burst_noise_files`, or `barge_in_after_ms`). Explicit `false` opt-outs and tool fakes (`use_tool_fakes`) remain platform-compatible.
- **`run_simulations(..., run_on_platform=True, platform_timeout=600, use_tool_fakes=None)`** — automatically partitions `test_cases` into platform-compatible cases (executed via `run_simulations_on_platform`, forwarding `use_tool_fakes`) and local-only cases (executed locally via `simulate_conversation`). Run-level audio settings (`audio_analysis`, `capture_agent_audio`, `background_noise_file`, `burst_noise_files`) automatically force local execution.

## Reference

::: cxas_scrapi.evals.simulation_evals.SimulationEvals

::: cxas_scrapi.evals.simulation_evals.Step

::: cxas_scrapi.evals.simulation_evals.StepStatus

::: cxas_scrapi.evals.simulation_evals.SimulationReport

::: cxas_scrapi.evals.naturalness.NaturalnessConfig

::: cxas_scrapi.evals.naturalness.NaturalnessResult

::: cxas_scrapi.evals.naturalness.TurnNaturalness

::: cxas_scrapi.evals.naturalness.NaturalnessFactor

::: cxas_scrapi.evals.naturalness.NaturalnessLabel

::: cxas_scrapi.evals.naturalness.evaluate_naturalness
