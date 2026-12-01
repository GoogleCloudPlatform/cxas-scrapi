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

"""Per-environment model pins applied to a staged ``cxas build`` output.

CES applies three distinct model slots; ``EnvManifest.models`` pins each
one and :func:`apply_model_pins` rewrites the staged configs accordingly:

* ``agent`` -> ``app.{json,yaml}`` and every ``agents/*`` config
  ``modelSettings.model``;
* ``guardrail`` -> ``llmPolicy`` / ``llmPromptSecurity`` /
  ``customPolicy`` guardrail ``modelSettings.model``;
* ``data_store`` -> data-store tool ``rewriterConfig`` and
  ``summarizationConfig`` models under every ``modalityConfigs`` entry.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.build.manifests import (
    FIELD_MODEL,
    MODEL_SETTINGS_KEYS,
    ModelPins,
)
from cxas_scrapi.build.template_engine import BuildError
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    YAML_EXTENSIONS,
    load_yaml_12,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

_AGENTS_DIRNAME = "agents"
_TOOLS_DIRNAME = "tools"
_GUARDRAILS_DIRNAME = "guardrails"
_LLM_POLICY_KEYS: tuple[str, str] = ("llmPolicy", "llm_policy")
_LLM_PROMPT_SECURITY_KEYS: tuple[str, str] = (
    "llmPromptSecurity",
    "llm_prompt_security",
)
_CUSTOM_POLICY_KEYS: tuple[str, str] = ("customPolicy", "custom_policy")
_GUARDRAIL_HOLDER_KEYS: tuple[tuple[str, str], ...] = (
    _LLM_POLICY_KEYS,
    _LLM_PROMPT_SECURITY_KEYS,
    _CUSTOM_POLICY_KEYS,
)
_DATA_STORE_TOOL_KEYS: tuple[str, str] = ("dataStoreTool", "data_store_tool")
_MODALITY_CONFIGS_KEYS: tuple[str, str] = (
    "modalityConfigs",
    "modality_configs",
)
_REWRITER_CONFIG_KEYS: tuple[str, str] = ("rewriterConfig", "rewriter_config")
_SUMMARIZATION_CONFIG_KEYS: tuple[str, str] = (
    "summarizationConfig",
    "summarization_config",
)
_DATA_STORE_MODEL_HOLDER_KEYS: tuple[tuple[str, str], ...] = (
    _REWRITER_CONFIG_KEYS,
    _SUMMARIZATION_CONFIG_KEYS,
)

__all__ = ["apply_model_pins"]


def _get_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _read_config(path: Path) -> Any:
    try:
        text = path.read_text("utf-8")
        if path.suffix.lower() in YAML_EXTENSIONS:
            return load_yaml_12(text, unique_keys=True)
        return json.loads(text)
    except (json.JSONDecodeError, yaml.YAMLError, OSError) as exc:
        raise BuildError(f"{path}: invalid config: {exc}") from exc


def _write_config(path: Path, data: dict[str, Any]) -> None:
    if path.suffix.lower() in YAML_EXTENSIONS:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    else:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _find_app_config(out_dir: Path) -> Path | None:
    for name in APP_CONFIG_FILENAMES:
        candidate = out_dir / name
        if candidate.is_file():
            return candidate
    return None


def _is_config_file(path: Path) -> bool:
    return (
        not path.name.startswith(".")
        and path.is_file()
        and path.suffix.lower() in CONFIG_EXTENSIONS
        and bool(path.stem)
    )


def _iter_resource_configs(out_dir: Path, subdir: str) -> list[Path]:
    """Return ``<subdir>/<name>.<ext>`` and ``<subdir>/<name>/<name>.<ext>``."""
    base = out_dir / subdir
    if not base.is_dir():
        return []
    found: list[Path] = []
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            found.extend(
                entry / f"{entry.name}{suffix}"
                for suffix in CONFIG_EXTENSIONS
                if (entry / f"{entry.name}{suffix}").is_file()
            )
        elif _is_config_file(entry):
            found.append(entry)
    return found


def _iter_guardrail_configs(out_dir: Path) -> list[Path]:
    """Guardrail configs may live flat or as any config inside a subdir."""
    base = out_dir / _GUARDRAILS_DIRNAME
    if not base.is_dir():
        return []
    found: list[Path] = []
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            found.extend(
                p for p in sorted(entry.iterdir()) if _is_config_file(p)
            )
        elif _is_config_file(entry):
            found.append(entry)
    return found


def _set_model(holder: dict[str, Any], model: str) -> None:
    ms_key = next(
        (k for k in MODEL_SETTINGS_KEYS if k in holder),
        MODEL_SETTINGS_KEYS[0],
    )
    settings = holder.get(ms_key)
    if settings is None:
        settings = {}
    elif not isinstance(settings, dict):
        raise BuildError(
            f"Expected '{ms_key}' to be an object/mapping, got "
            f"{type(settings).__name__}."
        )
    settings[FIELD_MODEL] = model
    holder[ms_key] = settings


def _rewrite_config(
    path: Path, mutator: Callable[[dict[str, Any]], bool]
) -> None:
    data = _read_config(path)
    if not isinstance(data, dict):
        return
    try:
        changed = mutator(data)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    if changed:
        _write_config(path, data)


def _pin_agent_doc(data: dict[str, Any], model: str) -> bool:
    _set_model(data, model)
    return True


def _pin_guardrail_doc(data: dict[str, Any], model: str) -> bool:
    changed = False
    for holder_keys in _GUARDRAIL_HOLDER_KEYS:
        holder = _get_field(data, holder_keys)
        if isinstance(holder, dict):
            _set_model(holder, model)
            changed = True
    return changed


def _pin_data_store_doc(data: dict[str, Any], model: str) -> bool:
    tool = _get_field(data, _DATA_STORE_TOOL_KEYS)
    if not isinstance(tool, dict):
        return False
    modality_configs = _get_field(tool, _MODALITY_CONFIGS_KEYS)
    if not isinstance(modality_configs, list):
        return False
    changed = False
    for cfg in modality_configs:
        if not isinstance(cfg, dict):
            continue
        for holder_keys in _DATA_STORE_MODEL_HOLDER_KEYS:
            holder = _get_field(cfg, holder_keys)
            if isinstance(holder, dict):
                _set_model(holder, model)
                changed = True
    return changed


def apply_model_pins(out_dir: Path, pins: ModelPins | None) -> None:
    """Pin the 3 model slots CES applies (agent, guardrail, data_store)."""
    if pins is None:
        return
    if pins.agent:
        app_cfg = _find_app_config(out_dir)
        if app_cfg is not None:
            _rewrite_config(app_cfg, lambda d: _pin_agent_doc(d, pins.agent))
        for agent_cfg in _iter_resource_configs(out_dir, _AGENTS_DIRNAME):
            _rewrite_config(agent_cfg, lambda d: _pin_agent_doc(d, pins.agent))
    if pins.guardrail:
        for path in _iter_guardrail_configs(out_dir):
            _rewrite_config(
                path, lambda d: _pin_guardrail_doc(d, pins.guardrail)
            )
    if pins.data_store:
        for tool_cfg in _iter_resource_configs(out_dir, _TOOLS_DIRNAME):
            _rewrite_config(
                tool_cfg, lambda d: _pin_data_store_doc(d, pins.data_store)
            )
