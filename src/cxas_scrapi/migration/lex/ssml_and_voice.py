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

"""Amazon Polly SSML and multi-modal prompt converter for CXAS 2.0."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import LexPromptSpec

# Canonical Affective Delivery & Voice Guidelines block (CV216)
COMPOSITE_V2_VOICE_GUIDELINES = """<voice_and_affective_delivery>
Affective_Delivery_and_Voice_Guidelines:
- You are speaking over a live voice channel powered by Gemini Composite v2.
- Keep spoken responses concise (1 to 2 short sentences per turn) and natural for telephone audio.
- You may use inline angle-bracket delivery tags such as <warm>, <empathetic>, <calm>, <short pause>, and <long pause> to shape vocal tone and pacing.
- When reading back confirmation numbers, account digits, or dates, insert <short pause> between digit groups or use <prosody rate="80%"> followed by <prosody rate="100%"> after the sequence.
- Never read markdown symbols, asterisks, URLs, or internal variable names aloud.
</voice_and_affective_delivery>"""


def convert_polly_ssml_to_composite_v2(ssml_text: str) -> str:
    """Converts Amazon Polly SSML into CXAS Composite v2 inline tags.

    Enforces CV210-CV215:
    - Strips <speak> and </speak> outer wrappers.
    - Converts <break time="Xms"/> or <break strength="..."/> into
      <short pause> or <long pause>.
    - Converts <prosody rate="slow">...</prosody> into
      <prosody rate="75%">...<prosody rate="100%"> (resetting rate to 100%
      instead of emitting closing </prosody> per CV213).
    - Converts <emphasis> into canonical evaluated <empathetic> tags (CV211).
    """
    text = ssml_text.strip()
    text = re.sub(r"</?speak[^>]*>", "", text, flags=re.IGNORECASE).strip()

    def _replace_break(match: re.Match[str]) -> str:
        attrs = match.group(1) or ""
        ms_match = re.search(r"(\d+)\s*ms", attrs, re.IGNORECASE)
        sec_match = re.search(
            r"(\d+(?:\.\d+)?)\s*s(?!\w)", attrs, re.IGNORECASE
        )
        if ms_match and int(ms_match.group(1)) >= 800:
            return " <long pause> "
        if sec_match and float(sec_match.group(1)) >= 0.8:
            return " <long pause> "
        if "strong" in attrs.lower() or "x-strong" in attrs.lower():
            return " <long pause> "
        return " <short pause> "

    text = re.sub(
        r"<break\b([^>]*)/?>", _replace_break, text, flags=re.IGNORECASE
    )

    rate_map = {
        "x-slow": "60%",
        "slow": "75%",
        "medium": "100%",
        "fast": "115%",
        "x-fast": "125%",
    }

    def _replace_prosody(match: re.Match[str]) -> str:
        attrs = match.group(1) or ""
        inner = match.group(2) or ""
        rate_m = re.search(
            r'rate\s*=\s*["\']([^"\']+)["\']', attrs, re.IGNORECASE
        )
        rate_val = "85%"
        if rate_m:
            raw_r = rate_m.group(1).strip().lower()
            rate_val = rate_map.get(
                raw_r, raw_r if raw_r.endswith("%") else "85%"
            )
        return f'<prosody rate="{rate_val}">{inner}<prosody rate="100%">'

    text = re.sub(
        r"<prosody\b([^>]*)>(.*?)</prosody>",
        _replace_prosody,
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(
        r"</prosody>", '<prosody rate="100%">', text, flags=re.IGNORECASE
    )
    text = re.sub(
        r"<emphasis[^>]*>(.*?)</emphasis>",
        r"<empathetic> \1",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(
        r"</?(?:amazon|say-as|sub|phoneme|w)[^>]*>",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", text).strip()


def normalize_lex_placeholders(
    text: str, variable_mapping: dict[str, str] | None = None
) -> str:
    """Converts Lex {SlotName} placeholders into CXAS {snake_case_var}."""
    mapping = variable_mapping or {}

    def _to_snake(raw: str) -> str:
        if raw in mapping:
            return mapping[raw]
        s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw.strip())
        snake = re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()
        return mapping.get(snake, snake)

    def _sub_brace(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner.startswith(("@", "%", "{")):
            return match.group(0)
        return "{" + _to_snake(inner) + "}"

    return re.sub(r"\{([A-Za-z0-9_]+)\}", _sub_brace, text)


def format_prompt_spec_for_cxas(
    prompt_spec: LexPromptSpec | None,
    variable_mapping: dict[str, str] | None = None,
    modality: str = "audio",
) -> str:
    """Formats a LexPromptSpec into CXAS instruction phrasing."""
    if not prompt_spec or not prompt_spec.messages:
        return ""

    plain_msgs: list[str] = []
    ssml_msgs: list[str] = []
    card_msgs: list[str] = []

    for msg in prompt_spec.messages:
        if msg.content_type == "SSML":
            converted = convert_polly_ssml_to_composite_v2(msg.content)
            ssml_msgs.append(
                normalize_lex_placeholders(converted, variable_mapping)
            )
        elif msg.content_type == "ImageResponseCard":
            buttons_str = ", ".join(
                f"{b.get('text', '')} ({b.get('value', '')})"
                for b in msg.buttons
                if b.get("text")
            )
            card_desc = normalize_lex_placeholders(
                msg.title or msg.content, variable_mapping
            )
            if msg.subtitle:
                subtitle = normalize_lex_placeholders(
                    msg.subtitle, variable_mapping
                )
                card_desc += f" — {subtitle}"
            if buttons_str:
                card_desc += f" [Options: {buttons_str}]"
            card_msgs.append(card_desc)
        elif msg.content_type == "PlainText":
            plain_msgs.append(
                normalize_lex_placeholders(msg.content, variable_mapping)
            )

    voice_text = (
        ssml_msgs[0] if ssml_msgs else (plain_msgs[0] if plain_msgs else "")
    )
    text_variant = (
        card_msgs[0]
        if card_msgs
        else (plain_msgs[0] if plain_msgs else voice_text)
    )

    if ssml_msgs and card_msgs:
        return (
            f'{{@startModality_Voice}} Ask or state: "{voice_text}" '
            f"{{@endModality_Voice}} "
            f'{{@startModality_Text}} Present options: "{text_variant}" '
            f"{{@endModality_Text}}"
        )
    if modality == "audio" and voice_text:
        return f'"{voice_text}"'
    return f'"{text_variant or voice_text}"'
