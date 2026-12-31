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

"""Shared CES app directory layout and model-slot traversal helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils import yaml_utils as yu
from cxas_scrapi.utils.yaml_utils import MODEL_SETTINGS_KEYS

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

AGENTS_DIRNAME: str = "agents"
GUARDRAILS_DIRNAME: str = "guardrails"
TOOLS_DIRNAME: str = "tools"
FIELD_MODEL: str = "model"

_LLM_PROMPT_SECURITY_KEYS = ("llmPromptSecurity", "llm_prompt_security")
_CUSTOM_POLICY_KEYS = ("customPolicy", "custom_policy")
_MODALITY_TYPE_KEYS = ("modalityType", "modality_type")
_DISABLED_KEY = "disabled"

__all__ = [
    "AGENTS_DIRNAME",
    "FIELD_MODEL",
    "GUARDRAILS_DIRNAME",
    "MODEL_SETTINGS_KEYS",
    "TOOLS_DIRNAME",
    "find_app_config",
    "find_resource_config",
    "is_flat_config",
    "iter_data_store_model_holders",
    "iter_guardrail_configs",
    "iter_guardrail_model_holders",
]


def is_flat_config(entry: Path) -> bool:
    """Return True when ``entry`` is a non-hidden JSON/YAML config file."""
    return (
        not entry.name.startswith(".")
        and entry.is_file()
        and entry.suffix.lower() in yu.CONFIG_EXTENSIONS
        and bool(entry.stem)
    )


def find_app_config(root: Path) -> Path | None:
    """Return ``root/app.{json,yaml,yml}`` in precedence order, or ``None``."""
    return next(
        (p for n in yu.APP_CONFIG_FILENAMES if (p := root / n).is_file()), None
    )


def find_resource_config(res_dir: Path) -> Path | None:
    """Find ``<res_dir>/<res_dir.name>.{json,yaml,yml}`` (preferring JSON)."""
    stem = res_dir.name
    return next(
        (
            p
            for s in yu.CONFIG_EXTENSIONS
            if (p := res_dir / f"{stem}{s}").is_file()
        ),
        None,
    )


def _iter_guardrail_subdir(entry: Path) -> Iterator[Path]:
    preferred = find_resource_config(entry)
    if preferred is not None:
        yield preferred
        return
    for path in sorted(entry.iterdir()):
        if is_flat_config(path):
            yield path


def iter_guardrail_configs(root: Path) -> Iterator[Path]:
    """Yield guardrail config files under ``root/guardrails/``."""
    base = root / GUARDRAILS_DIRNAME
    if not base.is_dir():
        return
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if is_flat_config(entry):
            yield entry
        elif entry.is_dir():
            yield from _iter_guardrail_subdir(entry)


def iter_guardrail_model_holders(
    data: Mapping[str, Any],
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(slot_label, holder_dict)`` for LLM guardrail model slots."""
    if isinstance(pol := yu.get_field(data, yu.LLM_POLICY_KEYS), dict):
        yield "guardrail llmPolicy", pol
    sec = yu.get_field(data, _LLM_PROMPT_SECURITY_KEYS)
    if isinstance(sec, dict) and isinstance(
        custom := yu.get_field(sec, _CUSTOM_POLICY_KEYS), dict
    ):
        yield "guardrail llmPromptSecurity.customPolicy", custom


def _iter_modality_model_holders(
    cfg: Mapping[str, Any],
) -> Iterator[tuple[str, dict[str, Any]]]:
    modality = yu.get_field(cfg, _MODALITY_TYPE_KEYS) or "?"
    for keys in yu.DATA_STORE_SUBCONFIG_KEYS:
        h = yu.get_field(cfg, keys)
        if isinstance(h, dict) and h.get(_DISABLED_KEY) is not True:
            yield f"data store {modality} {keys[0]}", h


def iter_data_store_model_holders(
    data: Mapping[str, Any],
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(slot_label, holder_dict)`` for active data-store model slots."""
    tool = yu.get_field(data, yu.DATA_STORE_TOOL_KEYS)
    cfgs = (
        yu.get_field(tool, yu.MODALITY_CONFIGS_KEYS)
        if isinstance(tool, dict)
        else None
    )
    for cfg in cfgs if isinstance(cfgs, list) else ():
        if isinstance(cfg, dict):
            yield from _iter_modality_model_holders(cfg)
