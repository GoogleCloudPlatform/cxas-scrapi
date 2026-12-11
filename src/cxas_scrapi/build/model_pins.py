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

* ``agent`` -> ``app.{json,yaml,yml}`` and every ``agents/*`` config
  ``modelSettings.model``;
* ``guardrail`` -> ``llmPolicy`` and ``llmPromptSecurity.customPolicy``
  guardrail ``modelSettings.model``;
* ``data_store`` -> active data-store tool ``rewriterConfig`` and
  ``summarizationConfig`` models under every ``modalityConfigs`` entry
  (skipping configs with ``disabled: true``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.config_io import read_config_data, write_config_data
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.utils.app_layout import (
    AGENTS_DIRNAME,
    FIELD_MODEL,
    TOOLS_DIRNAME,
    find_app_config,
    iter_data_store_model_holders,
    iter_guardrail_configs,
    iter_guardrail_model_holders,
)
from cxas_scrapi.utils.yaml_utils import (
    MODEL_SETTINGS_KEYS,
    iter_category_manifests,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from pathlib import Path

    from cxas_scrapi.build.manifests import ModelPins

__all__ = ["apply_model_pins"]


def _set_model(holder: dict[str, Any], model: str) -> None:
    present_keys = [k for k in MODEL_SETTINGS_KEYS if k in holder]
    target_keys = present_keys or [MODEL_SETTINGS_KEYS[0]]
    for ms_key in target_keys:
        raw_settings = holder.get(ms_key)
        settings = raw_settings if raw_settings is not None else {}
        if not isinstance(settings, dict):
            raise BuildError(
                f"Expected '{ms_key}' to be an object/mapping, got "
                f"{type(settings).__name__}."
            )
        settings[FIELD_MODEL] = model
        holder[ms_key] = settings


def _pin_files(
    paths: Iterable[Path],
    model: str,
    holders_of: Callable[
        [Mapping[str, Any]], Iterator[tuple[str, dict[str, Any]]]
    ]
    | None = None,
) -> None:
    for path in paths:
        data = read_config_data(path)
        if not isinstance(data, dict):
            continue
        holders = (
            [data]
            if holders_of is None
            else [holder for _, holder in holders_of(data)]
        )
        if not holders:
            continue
        try:
            for holder in holders:
                _set_model(holder, model)
        except BuildError as exc:
            raise BuildError(f"{path}: {exc}") from exc
        write_config_data(path, data)


def apply_model_pins(out_dir: Path, pins: ModelPins | None) -> None:
    """Pin the 3 model slots CES applies (agent, guardrail, data_store)."""
    if pins is None:
        return
    if pins.agent:
        app_cfg = find_app_config(out_dir)
        agent_paths = [
            *([app_cfg] if app_cfg is not None else []),
            *(p for _, p in iter_category_manifests(out_dir, AGENTS_DIRNAME)),
        ]
        _pin_files(agent_paths, pins.agent)
    if pins.guardrail:
        _pin_files(
            iter_guardrail_configs(out_dir),
            pins.guardrail,
            iter_guardrail_model_holders,
        )
    if pins.data_store:
        _pin_files(
            (p for _, p in iter_category_manifests(out_dir, TOOLS_DIRNAME)),
            pins.data_store,
            iter_data_store_model_holders,
        )
