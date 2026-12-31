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

"""Per-environment CES model pins (app default, guardrail, data_store)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cxas_scrapi.build.config_io import read_config_data, write_config_data
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.utils import app_layout as layout
from cxas_scrapi.utils.env_distributions import ALLOWED_MODEL_TARGET_KEYS
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    MODEL_SETTINGS_KEYS,
    iter_category_manifests,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from pathlib import Path
    from typing import Any, TypeAlias

    from cxas_scrapi.build.context import ConfigMap
    from cxas_scrapi.utils.envs import ResolvedEnv

    _ConfigMapping: TypeAlias = Mapping[str, Any]
    _HoldersFn: TypeAlias = Callable[
        [ConfigMap], Iterator[tuple[str, ConfigMap]]
    ]

__all__ = [
    "ModelPins",
    "apply_model_pins",
    "extract_model_pins",
    "validate_app_model_pin_conflict",
]


@dataclass(frozen=True)
class ModelPins:
    """Per-environment CES model pins (app default, guardrail, data store)."""

    agent: str | None = None
    guardrail: str | None = None
    data_store: str | None = None

    def to_dict(self) -> dict[str, str]:
        """Return configured (non-None) model pins as a plain dict."""
        return {
            s: v
            for s in sorted(ALLOWED_MODEL_TARGET_KEYS)
            if (v := getattr(self, s)) is not None
        }


def extract_model_pins(
    resolved_env: ResolvedEnv,
    *,
    render_text: Callable[[str], str] | None = None,
) -> ModelPins | None:
    """Extract configured ``models.{agent,guardrail,data_store}`` pins."""
    raw = resolved_env.models
    if not raw or not isinstance(raw, Mapping):
        return None
    extracted: dict[str, str | None] = {
        slot: (
            None
            if slot not in raw or raw[slot] is None
            else _render_pin_value(
                raw[slot], slot, resolved_env.source_path, render_text
            )
        )
        for slot in sorted(ALLOWED_MODEL_TARGET_KEYS)
    }
    return ModelPins(**extracted) if any(extracted.values()) else None


def _render_pin_value(
    raw: Any, slot: str, src: Path, render_text: Callable[[str], str] | None
) -> str:
    if not isinstance(raw, str):
        raise BuildError(
            f"{src}: 'models.{slot}' must be a non-empty string, "
            f"got {type(raw).__name__}."
        )
    text = raw
    if render_text is not None:
        try:
            text = render_text(text)
        except BuildError as exc:
            raise type(exc)(f"{src}: models.{slot}: {exc}") from exc
    if not (stripped := text.strip()):
        raise BuildError(f"{src}: 'models.{slot}' must not be blank.")
    return stripped


def validate_app_model_pin_conflict(
    mapping: _ConfigMapping, *, prefix: str = "overrides.app"
) -> None:
    """Reject ``modelSettings.model`` or ``modelSettings: null`` when pinned."""
    hint = "when 'models.agent' is set; configure via 'models.agent'."
    for ms_key in MODEL_SETTINGS_KEYS:
        if ms_key not in mapping:
            continue
        match mapping[ms_key]:
            case None:
                raise ValueError(
                    f"Conflicting key '{prefix}.{ms_key}: null' {hint}"
                )
            case Mapping() as ms_val:
                if layout.FIELD_MODEL in ms_val:
                    raise ValueError(
                        f"Conflicting key '{prefix}.{ms_key}."
                        f"{layout.FIELD_MODEL}' {hint}"
                    )
            case bad_val:
                raise ValueError(
                    f"Expected '{prefix}.{ms_key}' to be a mapping, got "
                    f"{type(bad_val).__name__}."
                )


def _set_model(holder: ConfigMap, model: str) -> None:
    present = [k for k in MODEL_SETTINGS_KEYS if k in holder]
    for ms_key in present or [MODEL_SETTINGS_KEYS[0]]:
        match holder.get(ms_key):
            case None:
                settings: ConfigMap = {}
            case dict() as existing:
                settings = existing
            case bad:
                raise BuildError(
                    f"Expected '{ms_key}' to be an object/mapping, got "
                    f"{type(bad).__name__}."
                )
        settings[layout.FIELD_MODEL] = model
        holder[ms_key] = settings


def _pin_single_file(
    path: Path, model: str, holders_of: _HoldersFn | None = None
) -> None:
    data = read_config_data(path)
    if not isinstance(data, dict):
        return
    holders = [h for _, h in holders_of(data)] if holders_of else [data]
    if not holders:
        return
    try:
        for holder in holders:
            _set_model(holder, model)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    write_config_data(path, data)


def _pin_files(
    paths: Iterable[Path],
    model: str | None,
    holders: _HoldersFn | None = None,
) -> None:
    if not model:
        return
    for path in paths:
        _pin_single_file(path, model, holders)


def apply_model_pins(
    out_dir: Path, pins: ModelPins | None, *, pin_app: bool = True
) -> None:
    """Pin CES model slots (app default, guardrail, data_store) in dir."""
    if pins is None:
        return
    if pin_app:
        _pin_files(
            (p for n in APP_CONFIG_FILENAMES if (p := out_dir / n).is_file()),
            pins.agent,
        )
    _pin_files(
        layout.iter_guardrail_configs(out_dir),
        pins.guardrail,
        layout.iter_guardrail_model_holders,
    )
    _pin_files(
        (p for _, p in iter_category_manifests(out_dir, layout.TOOLS_DIRNAME)),
        pins.data_store,
        layout.iter_data_store_model_holders,
    )
