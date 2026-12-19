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

"""Script schema, YAML loader, and audio turn compiler for live redaction."""

from __future__ import annotations

import math
import pathlib
from typing import TYPE_CHECKING, Any, Literal

import pydantic
import yaml

from cxas_scrapi.core.dtmf import (
    overlay_pcm,
    read_mono_pcm_file,
    synthesize_dtmf_pcm,
    validate_dtmf_digits,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    TtsFn = Callable[[str, dict[str, Any] | None], bytes]

DEFAULT_OOB_DTMF_DELAY_S = 0.45
_PLAIN_TEXT_TURN_KEYS = frozenset({"user", "text"})


def _check_finite(name: str, value: float, *, positive: bool = False) -> None:
    if not math.isfinite(value) or (value <= 0 if positive else value < 0):
        kind = "positive" if positive else "non-negative"
        raise ValueError(f"{name} must be a {kind} finite number.")


class LiveScriptTurn(pydantic.BaseModel):
    """A structured turn for scripted live redaction checks."""

    model_config = pydantic.ConfigDict(extra="forbid")

    text: str | None = pydantic.Field(
        default=None,
        description="User text (sent directly in text mode, TTS in audio).",
    )
    audio: bytes | None = pydantic.Field(
        default=None,
        description="Raw 16-bit mono 16kHz PCM audio bytes (audio mode only).",
    )
    audio_file: str | None = pydantic.Field(
        default=None,
        description="Path to a mono 16-bit WAV or raw PCM file (audio mode).",
    )
    dtmf: str | None = pydantic.Field(
        default=None,
        description="Keypad DTMF digits (0-9, *, #, A-D).",
    )
    dtmf_mode: Literal["oob", "inband", "both"] = pydantic.Field(
        default="oob",
        description="DTMF delivery mode: oob, inband, or both.",
    )
    dtmf_tone_ms: int | None = pydantic.Field(
        default=None,
        description="Per-digit tone duration in ms (inband/both; default 80).",
    )
    dtmf_gap_ms: int | None = pydantic.Field(
        default=None,
        description="Inter-digit silence gap in ms (inband/both; default 60).",
    )
    dtmf_alaw: bool | None = pydantic.Field(
        default=None,
        description="Apply G.711 A-law companding to in-band DTMF tones.",
    )
    oob_dtmf_delay_s: float | None = pydantic.Field(
        default=None,
        description="Delay before concurrent out-of-band DTMF during audio.",
    )
    event: str | None = pydantic.Field(
        default=None,
        description="Optional CES event name to emit on this turn.",
    )
    pause_s: float | None = pydantic.Field(
        default=None,
        description="Inter-turn pause duration in seconds (silence in audio).",
    )
    hangup: bool = pydantic.Field(
        default=False,
        description="Close the audio WebSocket immediately after sending turn.",
    )
    hangup_after_ms: float | None = pydantic.Field(
        default=None,
        description="Close the audio WebSocket this many ms after streaming.",
    )
    close_after_silence_s: float | None = pydantic.Field(
        default=None,
        description="Stream silence for this many seconds then close.",
    )
    variables: dict[str, Any] = pydantic.Field(
        default_factory=dict,
        description="Session variables to inject before this turn.",
    )
    voice_config: dict[str, Any] | None = pydantic.Field(
        default=None,
        description="Per-turn Cloud TTS voice_config overrides.",
    )

    @pydantic.field_validator("audio", mode="before")
    @classmethod
    def _reject_audio_str(cls, value: Any) -> Any:
        if isinstance(value, str):
            raise ValueError(
                "audio expects raw 16-bit PCM bytes, not a string; "
                "use audio_file for file paths."
            )
        return value

    @pydantic.model_validator(mode="before")
    @classmethod
    def _accept_user_alias(cls, value: Any) -> Any:
        if isinstance(value, dict) and "user" in value:
            if "text" in value:
                raise ValueError("Specify either 'user' or 'text', not both.")
            copied = dict(value)
            copied["text"] = copied.pop("user")
            return copied
        return value

    @pydantic.model_validator(mode="after")
    def _validate_turn(self) -> LiveScriptTurn:
        if self.dtmf is not None:
            self.dtmf = validate_dtmf_digits(self.dtmf)
        if self.audio is not None and self.audio_file is not None:
            raise ValueError(
                "Specify either 'audio' or 'audio_file', not both."
            )
        if self.text is not None and (
            self.audio is not None or self.audio_file is not None
        ):
            raise ValueError(
                "Specify 'text' or 'audio'/'audio_file', not both."
            )
        if self.audio is not None and len(self.audio) % 2 != 0:
            raise ValueError("audio must have an even 16-bit PCM byte length.")
        if self.dtmf_tone_ms is not None and self.dtmf_tone_ms <= 0:
            raise ValueError("dtmf_tone_ms must be positive.")
        if self.dtmf_gap_ms is not None and self.dtmf_gap_ms < 0:
            raise ValueError("dtmf_gap_ms must be non-negative.")
        if self.oob_dtmf_delay_s is not None:
            _check_finite("oob_dtmf_delay_s", self.oob_dtmf_delay_s)
        if self.dtmf is None and self.dtmf_mode != "oob":
            raise ValueError("dtmf_mode requires 'dtmf' digits on the turn.")
        has_inband_opts = any(
            v is not None
            for v in (self.dtmf_alaw, self.dtmf_tone_ms, self.dtmf_gap_ms)
        )
        if has_inband_opts and (self.dtmf is None or self.dtmf_mode == "oob"):
            raise ValueError(
                "dtmf_alaw, dtmf_tone_ms, and dtmf_gap_ms require dtmf with "
                "dtmf_mode='inband' or 'both'."
            )
        if self.oob_dtmf_delay_s is not None and not (
            self.uses_audio_stream()
            and self.dtmf is not None
            and self.dtmf_mode in ("oob", "both")
        ):
            raise ValueError(
                "oob_dtmf_delay_s only applies when combining audio with "
                "concurrent out-of-band DTMF (dtmf_mode='oob' or 'both')."
            )
        action_fields = (
            self.text,
            self.audio,
            self.audio_file,
            self.dtmf,
            self.event,
            self.hangup_after_ms,
            self.close_after_silence_s,
        )
        has_action = self.hangup or any(v is not None for v in action_fields)
        if self.pause_s is not None:
            _check_finite("pause_s", self.pause_s)
            if has_action:
                raise ValueError(
                    "pause_s cannot be combined with speech, audio, DTMF, "
                    "event, or hangup fields in the same turn."
                )
            return self
        if self.hangup_after_ms is not None:
            _check_finite("hangup_after_ms", self.hangup_after_ms)
        if self.close_after_silence_s is not None:
            _check_finite("close_after_silence_s", self.close_after_silence_s)
        if self.close_after_silence_s is not None and (
            self.hangup or self.hangup_after_ms is not None
        ):
            raise ValueError(
                "close_after_silence_s cannot be combined with hangup."
            )
        if not has_action:
            raise ValueError(
                "Turn must specify at least one action (text, audio, "
                "audio_file, dtmf, event, pause_s, or hangup)."
            )
        return self

    def uses_audio_stream(self) -> bool:
        """True when this turn streams caller PCM audio frames."""
        return (
            self.text is not None
            or self.audio is not None
            or self.audio_file is not None
            or (self.dtmf is not None and self.dtmf_mode in ("inband", "both"))
        )


def normalize_turn(
    turn: str | LiveScriptTurn | dict[str, Any],
) -> LiveScriptTurn:
    """Coerces a string, dict, or ``LiveScriptTurn`` into ``LiveScriptTurn``."""
    if isinstance(turn, LiveScriptTurn):
        return turn
    if isinstance(turn, str):
        return LiveScriptTurn(text=turn)
    if isinstance(turn, dict):
        return LiveScriptTurn.model_validate(turn)
    raise TypeError(f"Unsupported turn type: {type(turn).__name__}")


class LiveScriptConversation(pydantic.BaseModel):
    """A scripted conversation for ``cxas redaction live``."""

    model_config = pydantic.ConfigDict(extra="forbid")

    name: str = pydantic.Field(description="Conversation identifier.")
    turns: list[str | LiveScriptTurn] = pydantic.Field(
        description="Ordered user turns (plain strings or structured dicts)."
    )
    variables: dict[str, Any] = pydantic.Field(
        default_factory=dict,
        description="Initial session variables injected on the first turn.",
    )
    redaction_expectations: Any = pydantic.Field(
        default=None,
        description="Optional per-conversation policy/value overrides.",
    )
    voice_config: dict[str, Any] | None = pydantic.Field(
        default=None,
        description="Conversation-level Cloud TTS voice_config overrides.",
    )
    run_timeout_s: float | None = pydantic.Field(
        default=None,
        description="Optional wall-clock timeout (seconds) for audio sessions.",
    )

    @pydantic.model_validator(mode="after")
    def _validate_conversation(self) -> LiveScriptConversation:
        if self.run_timeout_s is not None:
            _check_finite("run_timeout_s", self.run_timeout_s, positive=True)
        return self

    @pydantic.field_validator("turns", mode="before")
    @classmethod
    def _parse_turns(cls, v: Any) -> Any:
        if not isinstance(v, list):
            return v
        out: list[str | LiveScriptTurn] = []
        for item in v:
            if isinstance(item, (str, LiveScriptTurn)):
                out.append(item)
            elif isinstance(item, dict):
                keys = set(item.keys())
                if keys and keys <= _PLAIN_TEXT_TURN_KEYS and len(keys) == 1:
                    val = (
                        item.get("user") if "user" in item else item.get("text")
                    )
                    out.append("" if val is None else str(val))
                else:
                    out.append(LiveScriptTurn.model_validate(item))
            else:
                out.append(str(item))
        return out


def load_live_script(path: str | pathlib.Path) -> list[LiveScriptConversation]:
    """Loads a YAML script: ``conversations: [{name, turns, variables}]``."""
    with pathlib.Path(path).open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    items = data.get("conversations") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError(f"{path}: expected a 'conversations' list")
    common = (
        data.get("common_redaction_expectations")
        if isinstance(data, dict)
        else None
    )
    convs = []
    for item in items:
        conv = LiveScriptConversation.model_validate(item)
        if conv.redaction_expectations is None and common is not None:
            conv.redaction_expectations = common
        convs.append(conv)
    return convs


def _attach_close_controls(item: dict[str, Any], turn: LiveScriptTurn) -> None:
    if turn.close_after_silence_s is not None:
        item["close_after_silence_s"] = turn.close_after_silence_s
    if turn.hangup_after_ms is not None:
        item["hangup_after_ms"] = turn.hangup_after_ms
    elif turn.hangup:
        item["hangup_after_ms"] = 0


def _resolve_turn_voice_config(
    turn: LiveScriptTurn,
    voice_config: dict[str, Any] | None,
    turn_locale: str | None,
    conv_locale: str | None,
) -> dict[str, Any] | None:
    cfg: dict[str, Any] = dict(voice_config) if voice_config else {}
    if turn.voice_config:
        cfg.update(turn.voice_config)
    if not (turn.voice_config and "language_code" in turn.voice_config):
        if turn_locale:
            cfg["language_code"] = turn_locale
        elif "language_code" not in cfg and conv_locale:
            cfg["language_code"] = conv_locale
    return cfg or None


def _build_turn_pcm(
    turn: LiveScriptTurn,
    *,
    tts_fn: TtsFn,
    voice_config: dict[str, Any] | None,
    turn_locale: str | None,
    conv_locale: str | None,
    base_dir: str | pathlib.Path | None,
) -> bytes:
    base_pcm: bytes | None = None
    if turn.audio is not None:
        base_pcm = turn.audio
    elif turn.audio_file is not None:
        audio_path = pathlib.Path(turn.audio_file)
        if not audio_path.is_absolute() and base_dir is not None:
            audio_path = pathlib.Path(base_dir) / audio_path
        base_pcm = read_mono_pcm_file(audio_path)
    elif turn.text is not None:
        turn_vc = _resolve_turn_voice_config(
            turn, voice_config, turn_locale, conv_locale
        )
        base_pcm = tts_fn(turn.text, turn_vc)

    if turn.dtmf is not None and turn.dtmf_mode in ("inband", "both"):
        dtmf_pcm = synthesize_dtmf_pcm(
            turn.dtmf,
            tone_ms=80 if turn.dtmf_tone_ms is None else turn.dtmf_tone_ms,
            gap_ms=60 if turn.dtmf_gap_ms is None else turn.dtmf_gap_ms,
            alaw=bool(turn.dtmf_alaw),
        )
        return overlay_pcm(base_pcm, dtmf_pcm) if base_pcm else dtmf_pcm
    assert base_pcm is not None
    return base_pcm


def compile_audio_turns(
    turns: Sequence[LiveScriptTurn],
    *,
    tts_fn: TtsFn,
    variables: dict[str, Any] | None = None,
    voice_config: dict[str, Any] | None = None,
    base_dir: str | pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Compiles structured turns into single-WebSocket Bidi handler inputs."""
    compiled: list[dict[str, Any]] = []
    pending_conv_vars = dict(variables) if variables else {}
    raw_conv_locale = (variables or {}).get("locale")
    conv_locale = (
        str(raw_conv_locale).strip() or None
        if raw_conv_locale is not None
        else None
    )
    turn_locale: str | None = None

    for turn in turns:
        merged_vars = dict(pending_conv_vars)
        pending_conv_vars = {}
        if turn.variables:
            merged_vars.update(turn.variables)
            raw_turn_locale = turn.variables.get("locale")
            if raw_turn_locale is not None:
                cleaned_locale = str(raw_turn_locale).strip()
                if cleaned_locale:
                    turn_locale = cleaned_locale

        is_audio = turn.uses_audio_stream()
        if merged_vars and (
            turn.pause_s is not None or not is_audio or turn.event is not None
        ):
            compiled.append({"variables": merged_vars, "will_continue": True})
            merged_vars = {}

        if turn.pause_s is not None:
            compiled.append({"pause_s": turn.pause_s})
            continue

        if turn.event is not None and (is_audio or turn.dtmf is not None):
            compiled.append(
                {"event": {"event": turn.event}, "will_continue": True}
            )

        if is_audio:
            pcm = _build_turn_pcm(
                turn,
                tts_fn=tts_fn,
                voice_config=voice_config,
                turn_locale=turn_locale,
                conv_locale=conv_locale,
                base_dir=base_dir,
            )
            audio_payload: dict[str, Any] = {"audio": pcm}
            if turn.text is not None:
                audio_payload["text"] = turn.text
            if merged_vars:
                audio_payload["variables"] = merged_vars
            item: dict[str, Any] = {"audio": audio_payload}
            if turn.dtmf is not None and turn.dtmf_mode in ("oob", "both"):
                item["concurrent_dtmf"] = turn.dtmf
                item["oob_dtmf_delay_s"] = (
                    DEFAULT_OOB_DTMF_DELAY_S
                    if turn.oob_dtmf_delay_s is None
                    else turn.oob_dtmf_delay_s
                )
        else:
            item = {}
            if turn.dtmf is not None:
                item["dtmf"] = turn.dtmf
            elif turn.event is not None:
                item["event"] = {"event": turn.event}

        _attach_close_controls(item, turn)
        compiled.append(item)
        if (
            turn.hangup
            or turn.hangup_after_ms is not None
            or turn.close_after_silence_s is not None
        ):
            break

    return compiled
