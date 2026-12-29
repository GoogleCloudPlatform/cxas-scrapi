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

"""Voice-app classification and deployment manifest discovery for CXAS apps."""

from __future__ import annotations

import typing

from cxas_scrapi.utils.config_io import (
    FIELD_MODEL_SETTINGS,
    YAML_EXTENSIONS,
    get_field,
    load_config_dict,
)

if typing.TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.utils.linter import LintContext

_FIELD_CHANNEL_PROFILE: tuple[str, str] = (
    "channelProfile",
    "channel_profile",
)
_FIELD_DEFAULT_CHANNEL_PROFILE: tuple[str, str] = (
    "defaultChannelProfile",
    "default_channel_profile",
)
_FIELD_CHANNEL_TYPE: tuple[str, str] = ("channelType", "channel_type")
_FIELD_WEB_WIDGET_CONFIG: tuple[str, str] = (
    "webWidgetConfig",
    "web_widget_config",
)

COMPOSITE_V2_MODELS: list[str] = ["gemini-composite-v2"]
LIVE_AUDIO_MODELS: list[str] = [
    "gemini-3.1-flash-live",
    "gemini-3-flash-native-audio",
    "gemini-3.0-flash-native-audio-preview",
    "gemini-2.5-flash-native-audio-preview",
]
VOICE_MODELS: frozenset[str] = frozenset(
    {"gemini-composite-v1", *COMPOSITE_V2_MODELS, *LIVE_AUDIO_MODELS}
)
_VOICE_MODELS_LOWER: frozenset[str] = frozenset(m.lower() for m in VOICE_MODELS)

VOICE_CHANNEL_TYPES = frozenset(
    {
        # CES / SDK ChannelProfile.ChannelType telephony values
        "TWILIO",
        "GOOGLE_TELEPHONY_PLATFORM",
        "CONTACT_CENTER_AS_A_SERVICE",
        "FIVE9",
        "CONTACT_CENTER_INTEGRATION",
        "AUDIOCODES",
        # Legacy telephony aliases used in deployment manifests
        "VOICE_TELEPHONY",
        "TELEPHONY",
        "VOICE",
        "AUDIO",
        "CONTACT_CENTER",
    }
)

VOICE_MODALITIES = frozenset(
    {"VOICE_ONLY", "CHAT_AND_VOICE", "CHAT_VOICE_AND_VIDEO"}
)
_VOICE_MODALITY_INTS = frozenset({1, 2, 4})
NON_VOICE_MODALITIES = frozenset({"CHAT_ONLY"})
_NON_VOICE_MODALITY_INTS = frozenset({3})


def discover_deployment_files(app_root: Path | None) -> list[Path]:
    """Return sorted ``deployments/*.yaml`` and ``*.yml`` skipping symlinks.

    Only scans ``app_root / "deployments"`` so sibling apps in a multi-app
    repo cannot leak deployments.
    """
    if app_root is None:
        return []
    deps_dir = app_root / "deployments"
    if deps_dir.is_symlink() or not deps_dir.is_dir():
        return []
    return sorted(
        {
            f
            for ext in YAML_EXTENSIONS
            for f in deps_dir.glob(f"*{ext}")
            if f.is_file() and not f.is_symlink() and not f.name.startswith(".")
        }
    )


def _classify_modality(raw: typing.Any) -> bool | None:
    """Return True for voice modality, False for CHAT_ONLY, else None."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        if raw in _VOICE_MODALITY_INTS:
            return True
        if raw in _NON_VOICE_MODALITY_INTS:
            return False
        return None
    if isinstance(raw, str):
        norm = raw.strip().upper()
        if norm in VOICE_MODALITIES:
            return True
        if norm in NON_VOICE_MODALITIES:
            return False
    return None


def _channel_profile_modality(cp: dict[str, typing.Any]) -> bool | None:
    """Classify modality from ``channelProfile`` or its ``webWidgetConfig``."""
    direct = _classify_modality(cp.get("modality"))
    if direct is not None:
        return direct
    for ww_key in _FIELD_WEB_WIDGET_CONFIG:
        ww = cp.get(ww_key)
        if isinstance(ww, dict):
            nested = _classify_modality(ww.get("modality"))
            if nested is not None:
                return nested
    return None


def _deployment_modality(data: dict[str, typing.Any]) -> bool | None:
    """Classify explicit modality declared in a deployment manifest dict."""
    top = _classify_modality(data.get("modality"))
    if top is not None:
        return top
    for cp_key in _FIELD_CHANNEL_PROFILE:
        cp = data.get(cp_key)
        if isinstance(cp, dict):
            cp_mod = _channel_profile_modality(cp)
            if cp_mod is not None:
                return cp_mod
    return None


def _deployment_channel_candidates(
    data: dict[str, typing.Any],
) -> list[str]:
    """Extract non-empty channel strings from a deployment manifest dict."""
    raw_values: list[object] = [data.get("channel")]
    for cp_key in _FIELD_CHANNEL_PROFILE:
        cp = data.get(cp_key)
        if isinstance(cp, dict):
            raw_values.extend(cp.get(k) for k in _FIELD_CHANNEL_TYPE)
    return [v.strip() for v in raw_values if isinstance(v, str) and v.strip()]


def check_deployment_files_voice(deployment_files: list[Path]) -> bool | None:
    """Return True/False if any deployment declares modality/channel."""
    saw_signal = False
    for dep_file in deployment_files:
        data = load_config_dict(dep_file)
        if data is None:
            continue
        modality_voice = _deployment_modality(data)
        if modality_voice is not None:
            saw_signal = True
            if modality_voice:
                return True
            continue
        for ch in _deployment_channel_candidates(data):
            saw_signal = True
            if ch.upper() in VOICE_CHANNEL_TYPES:
                return True
    return False if saw_signal else None


def app_channel_is_voice(app_cfg: dict[str, typing.Any] | None) -> bool | None:
    """Return True/False if ``defaultChannelProfile`` declares voice/text."""
    if not isinstance(app_cfg, dict):
        return None
    cp = get_field(app_cfg, _FIELD_DEFAULT_CHANNEL_PROFILE)
    if not isinstance(cp, dict):
        return None
    modality_voice = _channel_profile_modality(cp)
    if modality_voice is not None:
        return modality_voice
    ch = get_field(cp, _FIELD_CHANNEL_TYPE)
    if isinstance(ch, str) and ch.strip():
        return ch.strip().upper() in VOICE_CHANNEL_TYPES
    return None


def app_model_is_voice(
    model: str | None,
    agent_models: dict[str, str] | None,
    app_cfg: dict[str, typing.Any] | None,
) -> bool:
    """Return True if the app or any agent configures a known voice model."""
    candidates: list[str] = []
    if isinstance(model, str) and model.strip():
        candidates.append(model)
    elif isinstance(app_cfg, dict):
        ms = get_field(app_cfg, FIELD_MODEL_SETTINGS)
        if isinstance(ms, dict) and isinstance(ms.get("model"), str):
            candidates.append(ms["model"])
    if isinstance(agent_models, dict):
        candidates.extend(
            m for m in agent_models.values() if isinstance(m, str)
        )
    return any(m.strip().lower() in _VOICE_MODELS_LOWER for m in candidates)


def is_voice_app(context: LintContext) -> bool:
    """Return True if deployment manifests, channel profile, or model is voice.

    Precedence:
    1. ``deployments/*.{yaml,yml}`` explicit ``modality`` (``VOICE_ONLY``,
       ``CHAT_AND_VOICE``, ``CHAT_VOICE_AND_VIDEO`` -> True; ``CHAT_ONLY`` ->
       False), falling back to ``channel``/``channelType`` when unset.
    2. ``app.{json,yaml,yml}`` ``defaultChannelProfile`` ``modality`` (direct
       or ``webWidgetConfig.modality``), falling back to ``channelType``.
    3. App or agent model (``context.model``, ``modelSettings.model``, or
       ``context.agent_models``) matching a known voice model
       (``VOICE_MODELS``).
    4. ``False`` otherwise (bare ``audioProcessingConfig`` is not treated as
       a voice signal because CES defaults include it on text/web apps).
    """
    return context.get_workspace().is_voice_app(
        model=context.model,
        agent_models=context.agent_models,
    )
