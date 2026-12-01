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

"""Shared CES app directory layout and model-slot traversal helpers.

Single source of truth for config file discovery (``app.{json,yaml,yml}``,
``agents/``, ``tools/``, ``guardrails/``) and CES model-slot containers used
by both ``cxas_scrapi.build`` (model pinning) and
``cxas_scrapi.utils.lint_rules.polymorphic`` (P005).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

AGENTS_DIRNAME: str = "agents"
TOOLS_DIRNAME: str = "tools"
MODEL_SETTINGS_KEYS: tuple[str, str] = ("modelSettings", "model_settings")
FIELD_MODEL: str = "model"

_GUARDRAILS_DIRNAME: str = "guardrails"
_LLM_POLICY_KEYS: tuple[str, str] = ("llmPolicy", "llm_policy")
_LLM_PROMPT_SECURITY_KEYS: tuple[str, str] = (
    "llmPromptSecurity",
    "llm_prompt_security",
)
_CUSTOM_POLICY_KEYS: tuple[str, str] = ("customPolicy", "custom_policy")
_DATA_STORE_TOOL_KEYS: tuple[str, str] = ("dataStoreTool", "data_store_tool")
_MODALITY_CONFIGS_KEYS: tuple[str, str] = (
    "modalityConfigs",
    "modality_configs",
)
_MODALITY_TYPE_KEYS: tuple[str, str] = ("modalityType", "modality_type")
_REWRITER_CONFIG_KEYS: tuple[str, str] = ("rewriterConfig", "rewriter_config")
_SUMMARIZATION_CONFIG_KEYS: tuple[str, str] = (
    "summarizationConfig",
    "summarization_config",
)
_DISABLED_KEY: str = "disabled"

_DATA_STORE_MODEL_HOLDER_KEYS: tuple[tuple[str, str], ...] = (
    _REWRITER_CONFIG_KEYS,
    _SUMMARIZATION_CONFIG_KEYS,
)

__all__ = [
    "AGENTS_DIRNAME",
    "FIELD_MODEL",
    "MODEL_SETTINGS_KEYS",
    "TOOLS_DIRNAME",
    "find_app_config",
    "find_resource_config",
    "get_field",
    "is_flat_config",
    "iter_data_store_model_holders",
    "iter_guardrail_configs",
    "iter_guardrail_model_holders",
    "iter_resource_configs",
]


def get_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    """Return the first present key's value from ``mapping``, or ``None``."""
    return next((mapping[key] for key in keys if key in mapping), None)


def is_flat_config(entry: Path) -> bool:
    """Return ``True`` when ``entry`` is a non-hidden flat config file."""
    return (
        not entry.name.startswith(".")
        and entry.is_file()
        and entry.suffix.lower() in CONFIG_EXTENSIONS
        and bool(entry.stem)
    )


def find_app_config(root: Path) -> Path | None:
    """Return ``root/app.{json,yaml,yml}`` in precedence order, or ``None``."""
    return next(
        (
            candidate
            for name in APP_CONFIG_FILENAMES
            if (candidate := root / name).is_file()
        ),
        None,
    )


def find_resource_config(res_dir: Path) -> Path | None:
    """Return ``<res_dir>/<res_dir.name>.{json,yaml,yml}`` (JSON first)."""
    return next(
        (
            candidate
            for suffix in CONFIG_EXTENSIONS
            if (candidate := res_dir / f"{res_dir.name}{suffix}").is_file()
        ),
        None,
    )


def iter_resource_configs(root: Path, subdir: str) -> Iterator[Path]:
    """Yield one config path per resource entry under ``root/subdir``."""
    base = root / subdir
    if not base.is_dir():
        return
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            cfg = find_resource_config(entry)
            if cfg is not None:
                yield cfg
        elif is_flat_config(entry):
            yield entry


def iter_guardrail_configs(root: Path) -> Iterator[Path]:
    """Yield guardrail config files under ``root/guardrails/``."""
    base = root / _GUARDRAILS_DIRNAME
    if not base.is_dir():
        return
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if is_flat_config(entry):
            yield entry
            continue
        if not entry.is_dir():
            continue
        preferred = find_resource_config(entry)
        if preferred is not None:
            yield preferred
            continue
        for path in sorted(entry.iterdir()):
            if is_flat_config(path):
                yield path


def iter_guardrail_model_holders(
    data: Mapping[str, Any],
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(slot_label, holder_dict)`` for LLM guardrail model slots."""
    llm_policy = get_field(data, _LLM_POLICY_KEYS)
    if isinstance(llm_policy, dict):
        yield "guardrail llmPolicy", llm_policy
    prompt_sec = get_field(data, _LLM_PROMPT_SECURITY_KEYS)
    custom_policy = (
        get_field(prompt_sec, _CUSTOM_POLICY_KEYS)
        if isinstance(prompt_sec, dict)
        else None
    )
    if isinstance(custom_policy, dict):
        yield "guardrail llmPromptSecurity.customPolicy", custom_policy


def iter_data_store_model_holders(
    data: Mapping[str, Any],
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(slot_label, holder_dict)`` for active data-store model slots.

    Skips rewriter and summarizer configs that declare ``disabled: true``.
    """
    tool = get_field(data, _DATA_STORE_TOOL_KEYS)
    modality_configs = (
        get_field(tool, _MODALITY_CONFIGS_KEYS)
        if isinstance(tool, dict)
        else None
    )
    if not isinstance(modality_configs, list):
        return
    for cfg in modality_configs:
        if not isinstance(cfg, dict):
            continue
        modality = get_field(cfg, _MODALITY_TYPE_KEYS) or "?"
        for holder_keys in _DATA_STORE_MODEL_HOLDER_KEYS:
            holder = get_field(cfg, holder_keys)
            if (
                isinstance(holder, dict)
                and holder.get(_DISABLED_KEY) is not True
            ):
                yield f"data store {modality} {holder_keys[0]}", holder
