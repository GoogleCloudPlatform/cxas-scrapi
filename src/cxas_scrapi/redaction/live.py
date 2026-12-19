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

"""Live redaction checks (end-to-end, through the real platform pathway).

A session is run through the Sessions API. Each turn's live response carries
the turn's messages unredacted (``diagnosticInfo``), while the conversation
persisted for the same session has logging redaction applied. Comparing the
two field by field shows exactly what the platform redacted, including
audio transcripts and structured tool/variable values.
"""

from __future__ import annotations

import dataclasses
import enum
import math
import time
import uuid
from typing import TYPE_CHECKING, Any

from cxas_scrapi.redaction.checker import RedactionReport, check_pairs
from cxas_scrapi.redaction.extract import (
    align,
    conversation_to_leaves,
    messages_to_leaves,
    session_outputs_to_messages,
)
from cxas_scrapi.redaction.policy import RedactionExpectations
from cxas_scrapi.redaction.script import (
    LiveScriptConversation,
    LiveScriptTurn,
    compile_audio_turns,
    load_live_script,
    normalize_turn,
)

if TYPE_CHECKING:
    import pathlib
    from collections.abc import Iterable, Sequence

    from cxas_scrapi.redaction.policy import RedactionPolicy

__all__ = [
    "LiveRedactionCheck",
    "LiveScriptConversation",
    "LiveScriptTurn",
    "LiveSessionCapture",
    "load_live_script",
    "response_to_outputs",
    "response_to_turn_messages",
    "response_to_turns_messages",
    "split_outputs_by_turn",
]


def _normalize_modality(modality: Any) -> str:
    raw = modality.value if isinstance(modality, enum.Enum) else str(modality)
    norm = raw.strip().lower()
    if norm not in ("text", "audio"):
        raise ValueError(
            f"Invalid modality: {modality!r}. Must be 'text' or 'audio'."
        )
    return norm


def response_to_outputs(response: Any) -> list[dict[str, Any]]:
    """Converts a session response into a list of output dicts."""
    if response is None:
        return []
    if isinstance(response, dict):
        return list(response.get("outputs") or [])
    from google.protobuf.json_format import MessageToDict  # noqa: PLC0415

    original = getattr(response, "original_response", None)
    if original is None:
        original = getattr(response, "_original_response", response)
    pb = getattr(original, "_pb", original)
    try:
        return list(MessageToDict(pb).get("outputs") or [])
    except Exception:
        return []


def split_outputs_by_turn(
    outputs: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Splits flat multi-turn Bidi session outputs into per-turn groups.

    Groups outputs by positive ``turnIndex`` and ``turnCompleted`` markers so
    completed turns, trailing frames carrying the same ``turnIndex`` (such as
    post-completion ``diagnosticInfo`` or audio), and trailing partial turns
    (for example on mid-turn client hangup) stay aligned without duplicating
    or collapsing turns.
    """
    turns: list[list[dict[str, Any]]] = []
    turn_indices: list[int | None] = []
    current: list[dict[str, Any]] = []
    current_turn_idx: int | None = None
    current_has_messages = False

    def _has_messages(out: dict[str, Any]) -> bool:
        diag = out.get("diagnosticInfo") or out.get("diagnostic_info")
        return isinstance(diag, dict) and bool(diag.get("messages"))

    def _flush() -> None:
        nonlocal current, current_turn_idx, current_has_messages
        if current:
            turns.append(current)
            turn_indices.append(current_turn_idx)
            current = []
            current_turn_idx = None
            current_has_messages = False

    for output in outputs or []:
        if not isinstance(output, dict):
            continue
        raw_idx = output.get("turnIndex", output.get("turn_index"))
        turn_idx = (
            raw_idx
            if isinstance(raw_idx, int)
            and not isinstance(raw_idx, bool)
            and raw_idx > 0
            else None
        )
        turn_completed = bool(
            output.get("turnCompleted") or output.get("turn_completed")
        )
        if turn_idx is not None:
            if (
                turns
                and turn_indices[-1] == turn_idx
                and (
                    not current
                    or (current_turn_idx is None and not current_has_messages)
                )
            ):
                if current:
                    turns[-1].extend(current)
                    current = []
                turns[-1].append(output)
                continue
            if current and (
                (current_turn_idx is not None and turn_idx != current_turn_idx)
                or (current_turn_idx is None and current_has_messages)
            ):
                _flush()
            current_turn_idx = turn_idx
        current.append(output)
        if _has_messages(output):
            current_has_messages = True
        if turn_completed:
            _flush()

    _flush()
    return turns


def response_to_turn_messages(response: Any) -> list[dict[str, Any]]:
    """Returns the raw (unredacted) messages for a single-turn response."""
    return session_outputs_to_messages(response_to_outputs(response))


def _group_is_turn(group: list[dict[str, Any]]) -> bool:
    """True when an output group is a server turn rather than control noise."""
    for out in group:
        raw_idx = out.get("turnIndex", out.get("turn_index"))
        if (
            isinstance(raw_idx, int)
            and not isinstance(raw_idx, bool)
            and raw_idx > 0
        ):
            return True
        if out.get("turnCompleted") or out.get("turn_completed"):
            return True
    return False


def response_to_turns_messages(response: Any) -> list[list[dict[str, Any]]]:
    """Extracts per-turn raw messages from a single-stream session response.

    Preserves empty ``[]`` placeholders for completed or indexed turns lacking
    ``diagnosticInfo.messages`` so subsequent turns remain 1-to-1 aligned with
    persisted conversation history.
    """
    turns: list[list[dict[str, Any]]] = []
    for group in split_outputs_by_turn(response_to_outputs(response)):
        msgs = session_outputs_to_messages(group)
        if msgs or _group_is_turn(group):
            turns.append(msgs)
    return turns


@dataclasses.dataclass
class LiveSessionCapture:
    """Raw per-turn messages captured while running a session."""

    session_id: str
    turn_messages: list[list[dict[str, Any]]] = dataclasses.field(
        default_factory=list
    )
    expected_turns: int | None = None


_DEFAULT_AUDIO_TURN_TIMEOUT_S = 120.0


def _count_executable_turns(turns: Sequence[LiveScriptTurn]) -> int:
    """Counts non-pause turns up through any terminating hangup/close turn."""
    count = 0
    for turn in turns:
        if turn.pause_s is not None:
            continue
        count += 1
        if (
            turn.hangup
            or turn.hangup_after_ms is not None
            or turn.close_after_silence_s is not None
        ):
            break
    return count


class LiveRedactionCheck:
    """Compares live (raw) session turns with the persisted conversation."""

    def __init__(
        self,
        app_name: str,
        policy: RedactionPolicy,
        creds: Any = None,
        deployment_id: str | None = None,
        persist_timeout_s: float = 90.0,
        poll_interval_s: float = 3.0,
        ws_host: str | None = None,
        run_timeout_s: float | None = None,
        voice_config: dict[str, Any] | None = None,
        skip_playback_wait: bool = False,
    ) -> None:
        if run_timeout_s is not None and (
            isinstance(run_timeout_s, bool)
            or not math.isfinite(run_timeout_s)
            or run_timeout_s <= 0
        ):
            raise ValueError(
                f"run_timeout_s must be a positive finite number, "
                f"got {run_timeout_s}"
            )
        self.app_name = app_name
        self.policy = policy
        self.creds = creds
        self.deployment_id = deployment_id
        self.persist_timeout_s = persist_timeout_s
        self.poll_interval_s = poll_interval_s
        self.ws_host = ws_host
        self.run_timeout_s = run_timeout_s
        self.voice_config = voice_config
        self.skip_playback_wait = skip_playback_wait
        self._history = None
        self._sessions = None

    @property
    def history(self) -> Any:
        if self._history is None:
            from cxas_scrapi.core.conversation_history import (  # noqa: PLC0415
                ConversationHistory,
            )

            self._history = ConversationHistory(
                app_name=self.app_name, creds=self.creds
            )
        return self._history

    @property
    def sessions(self) -> Any:
        if self._sessions is None:
            from cxas_scrapi.core.sessions import Sessions  # noqa: PLC0415

            self._sessions = Sessions(
                app_name=self.app_name,
                deployment_id=self.deployment_id,
                creds=self.creds,
                ws_host=self.ws_host,
            )
        return self._sessions

    def fetch_persisted(
        self, session_id: str, min_turns: int = 1
    ) -> dict[str, Any]:
        """Waits for the persisted conversation to contain ``min_turns``."""
        from google.protobuf.json_format import MessageToDict  # noqa: PLC0415

        deadline = time.monotonic() + self.persist_timeout_s
        last_error: Exception | None = None
        conv: dict[str, Any] = {}
        while True:
            try:
                conv = MessageToDict(
                    self.history.get_conversation(session_id)._pb
                )
                if len(conv.get("turns") or []) >= min_turns:
                    return conv
            except Exception as e:  # not persisted yet
                last_error = e
            if time.monotonic() >= deadline:
                break
            time.sleep(self.poll_interval_s)
        if conv:
            return conv
        raise TimeoutError(
            f"conversation {session_id} was not persisted within "
            f"{self.persist_timeout_s:.0f}s: {last_error}"
        )

    def check_capture(
        self,
        capture: LiveSessionCapture,
        require: Iterable[str] = (),
        source: str | None = None,
        policy: RedactionPolicy | None = None,
    ) -> RedactionReport:
        """Checks captured raw turns against the persisted conversation."""
        policy = policy or self.policy
        raw = [
            leaf
            for t_idx, msgs in enumerate(capture.turn_messages)
            for leaf in messages_to_leaves(msgs, t_idx)
        ]
        min_turns = len(capture.turn_messages)
        if min_turns == 0 and (capture.expected_turns or 0) > 0:
            min_turns = 1
        persisted = self.fetch_persisted(
            capture.session_id, min_turns=min_turns
        )
        stored = conversation_to_leaves(persisted)
        pairs = align(raw, stored)
        matched_stored_ids = {
            id(p.stored) for p in pairs if p.stored is not None
        }
        extra_stored = [s for s in stored if id(s) not in matched_stored_ids]
        report = check_pairs(
            pairs,
            policy,
            source=source or capture.session_id,
            mode="live",
            require=require,
            extra_stored=extra_stored,
        )
        unmatched = sum(1 for p in pairs if p.stored is None)
        report.metadata.update(
            {
                "session_id": capture.session_id,
                "turns": len(capture.turn_messages),
                "unmatched_leaves": unmatched,
            }
        )
        return report

    def _synthesize_speech(
        self,
        text: str,
        variables: dict[str, Any] | None,
        voice_config: dict[str, Any] | None,
    ) -> bytes:
        from cxas_scrapi.core.sessions import AudioTransformer  # noqa: PLC0415

        lang_code = "en-US"
        raw_locale = (variables or {}).get("locale")
        if raw_locale is not None:
            locale_str = str(raw_locale).strip()
            if locale_str:
                lang_code = locale_str
        cfg = dict(voice_config or {})
        cfg.setdefault("language_code", lang_code)
        data = AudioTransformer().text_to_speech_bytes(
            text=text,
            credentials=self.sessions.creds,
            project_id=self.sessions.project_id,
            voice_config=cfg,
        )
        audio_bytes = data.get("audio_bytes")
        if not audio_bytes:
            raise RuntimeError(f"TTS produced no audio for {text!r}")
        return bytes(audio_bytes)

    def _run_text_conversation(
        self,
        session_id: str,
        turns: Sequence[LiveScriptTurn],
        variables: dict[str, Any] | None,
    ) -> LiveSessionCapture:
        capture = LiveSessionCapture(
            session_id=session_id,
            expected_turns=_count_executable_turns(turns),
        )
        pending_conv_vars = dict(variables) if variables else {}
        has_unflushed_turn_vars = False
        for turn in turns:
            if (
                turn.audio is not None
                or turn.audio_file is not None
                or (
                    turn.dtmf is not None
                    and turn.dtmf_mode in ("inband", "both")
                )
                or turn.hangup
                or turn.hangup_after_ms is not None
                or turn.close_after_silence_s is not None
            ):
                raise ValueError(
                    "Audio payloads, in-band DTMF, silence-tail close, and "
                    "mid-turn hangup require modality='audio'."
                )
            if turn.pause_s is not None:
                if turn.variables:
                    pending_conv_vars.update(turn.variables)
                    has_unflushed_turn_vars = True
                if turn.pause_s > 0:
                    time.sleep(turn.pause_s)
                continue
            merged_vars = dict(pending_conv_vars)
            pending_conv_vars = {}
            has_unflushed_turn_vars = False
            if turn.variables:
                merged_vars.update(turn.variables)
            kwargs: dict[str, Any] = {"modality": "text"}
            if merged_vars:
                kwargs["variables"] = merged_vars
            if turn.text is not None:
                kwargs["text"] = turn.text
            if turn.dtmf is not None:
                kwargs["dtmf"] = turn.dtmf
            if turn.event is not None:
                kwargs["event"] = turn.event
            response = self.sessions.run(session_id=session_id, **kwargs)
            capture.turn_messages.append(response_to_turn_messages(response))
        if has_unflushed_turn_vars and pending_conv_vars:
            response = self.sessions.run(
                session_id=session_id,
                modality="text",
                variables=pending_conv_vars,
            )
            msgs = response_to_turn_messages(response)
            if msgs:
                capture.turn_messages.append(msgs)
        return capture

    def _run_audio_conversation(
        self,
        session_id: str,
        turns: Sequence[LiveScriptTurn],
        variables: dict[str, Any] | None,
        *,
        voice_config: dict[str, Any] | None = None,
        run_timeout_s: float | None = None,
        base_dir: str | pathlib.Path | None = None,
    ) -> LiveSessionCapture:
        expected_turns = _count_executable_turns(turns)
        capture = LiveSessionCapture(
            session_id=session_id, expected_turns=expected_turns
        )
        if not turns:
            return capture

        from cxas_scrapi.core.sessions import (  # noqa: PLC0415
            SAMPLE_RATE,
            types,
        )

        merged_voice_config: dict[str, Any] | None = None
        if self.voice_config or voice_config:
            merged_voice_config = dict(self.voice_config or {})
            if voice_config:
                merged_voice_config.update(voice_config)

        compiled_inputs = compile_audio_turns(
            turns,
            tts_fn=lambda text, vc: self._synthesize_speech(
                text, variables, vc
            ),
            variables=variables,
            voice_config=merged_voice_config,
            base_dir=base_dir,
        )
        config: dict[str, Any] = {
            "session": f"{self.app_name}/sessions/{session_id}",
            "use_tool_fakes": False,
            "input_audio_config": types.InputAudioConfig(
                audio_encoding=types.AudioEncoding.LINEAR16,
                sample_rate_hertz=SAMPLE_RATE,
            ),
            "output_audio_config": types.OutputAudioConfig(
                audio_encoding=types.AudioEncoding.LINEAR16,
                sample_rate_hertz=SAMPLE_RATE,
            ),
        }
        dep_id = self.deployment_id or getattr(
            self.sessions, "deployment_id", None
        )
        if dep_id:
            config["deployment"] = f"{self.app_name}/deployments/{dep_id}"

        effective_timeout = (
            run_timeout_s if run_timeout_s is not None else self.run_timeout_s
        )
        if effective_timeout is None:
            effective_timeout = _DEFAULT_AUDIO_TURN_TIMEOUT_S * max(
                1, expected_turns
            )

        response = self.sessions.async_bidi_run_session(
            config=config,
            inputs=compiled_inputs,
            skip_playback_wait=self.skip_playback_wait,
            run_timeout_s=effective_timeout,
            ws_host=self.ws_host,
        )
        capture.turn_messages = response_to_turns_messages(response)
        return capture

    def run_conversation(
        self,
        turns: Sequence[str | LiveScriptTurn | dict[str, Any]],
        variables: dict[str, Any] | None = None,
        modality: str = "text",
        session_id: str | None = None,
        *,
        voice_config: dict[str, Any] | None = None,
        run_timeout_s: float | None = None,
        base_dir: str | pathlib.Path | None = None,
    ) -> LiveSessionCapture:
        """Runs scripted user turns and captures the raw turn messages.

        In ``audio`` modality all turns execute over a single persistent
        ``BidiRunSession`` WebSocket connection.
        """
        norm_modality = _normalize_modality(modality)
        session_id = session_id or f"redaction-{uuid.uuid4().hex[:12]}"
        normalized_turns = [normalize_turn(t) for t in turns]
        if norm_modality == "audio":
            return self._run_audio_conversation(
                session_id=session_id,
                turns=normalized_turns,
                variables=variables,
                voice_config=voice_config,
                run_timeout_s=run_timeout_s,
                base_dir=base_dir,
            )
        return self._run_text_conversation(
            session_id=session_id,
            turns=normalized_turns,
            variables=variables,
        )

    def run_script(
        self,
        conversations: Iterable[LiveScriptConversation],
        modality: str = "text",
        base_dir: str | pathlib.Path | None = None,
    ) -> RedactionReport:
        """Runs scripted conversations and checks each one."""
        report = RedactionReport(mode="live", policy=self.policy)
        report.sources.clear()
        for conv in conversations:
            expectations = RedactionExpectations.parse(
                conv.redaction_expectations
            )
            policy = self.policy
            require: list[str] = []
            if expectations is not None:
                policy = (
                    expectations.resolve_policy(base_dir)
                    if expectations.policy
                    else self.policy.with_values(expectations.values)
                )
                require = expectations.require
            # Explicit check/CLI run_timeout_s takes precedence over YAML.
            timeout_override = (
                self.run_timeout_s
                if self.run_timeout_s is not None
                else conv.run_timeout_s
            )
            capture = self.run_conversation(
                conv.turns,
                conv.variables,
                modality=modality,
                voice_config=conv.voice_config,
                run_timeout_s=timeout_override,
                base_dir=base_dir,
            )
            report.merge(
                self.check_capture(
                    capture,
                    require=require,
                    source=f"{conv.name} ({capture.session_id})",
                    policy=policy,
                )
            )
        return report
