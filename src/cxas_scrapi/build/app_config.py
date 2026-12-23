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


"""App config (``app.json`` / ``app.yaml``) layering, profile sections,
rootAgent validation and final cross-file checks."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.brand_variables import (
    check_cross_profile_identity_leaks,
    check_python_brand_var_refs,
    collect_declared_variable_names,
    merge_brand_variable_declarations,
)
from cxas_scrapi.build.config_io import read_config_data
from cxas_scrapi.build.manifests import (
    FIELD_ENV_APP,
    ProfileIdentity,
    validate_app_overlay_mapping,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.app_tree import (
    is_openapi_schema_document,
    iter_category_manifests,
)
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.context import ConfigMap, StagingContext

__all__ = [
    "KEY_ROOT_AGENT",
    "apply_default_model_settings",
    "finalize_app_config",
    "merge_app_config",
    "validate_final_app_configs",
]

KEY_ROOT_AGENT = "rootAgent"
_KEY_ROOT_AGENT_SNAKE = "root_agent"
_KEY_MODEL_SETTINGS = "modelSettings"
_KEY_MODEL_SETTINGS_SNAKE = "model_settings"
_LLM_POLICY_KEYS = ("llmPolicy", "llm_policy")
_DATA_STORE_TOOL_KEYS = ("dataStoreTool", "data_store_tool")
_MODALITY_CONFIGS_KEYS = ("modalityConfigs", "modality_configs")
_DATA_STORE_SUBCONFIG_KEYS = (
    ("rewriterConfig", "rewriter_config"),
    ("summarizationConfig", "summarization_config"),
)
_KEY_DISABLED = "disabled"
_KEY_AUDIO_PROCESSING_CONFIG = "audioProcessingConfig"
_KEY_SYNTHESIZE_SPEECH_CONFIGS = "synthesizeSpeechConfigs"
_KEY_LANGUAGE_SETTINGS = "languageSettings"
_AGENTS_DIRNAME = "agents"
_GUARDRAILS_DIRNAME = "guardrails"
_TOOLS_DIRNAME = "tools"
_AGENT_NAME_KEYS = ("displayName", "display_name", "name")


def _merge_into(
    target: ConfigMap, layer: Mapping[str, Any], *, delete_none: bool
) -> ConfigMap:
    for key, val in layer.items():
        if delete_none and val is None:
            target.pop(key, None)
            continue
        existing = target.get(key)
        should_recurse = isinstance(val, Mapping) and (
            delete_none or isinstance(existing, Mapping)
        )
        if not should_recurse:
            target[key] = copy.deepcopy(val)
            continue
        nested: ConfigMap = existing if isinstance(existing, dict) else {}
        target[key] = _merge_into(nested, val, delete_none=delete_none)
    return target


def merge_app_config(
    base: Mapping[str, Any],
    layer: Mapping[str, Any] | None,
    *,
    delete_none: bool = True,
) -> ConfigMap:
    """Deep-merge an ``app:`` overlay onto a deep copy of ``base``."""
    merged: ConfigMap = copy.deepcopy(dict(base))
    if layer is not None:
        _merge_into(merged, layer, delete_none=delete_none)
    return merged


def _ensure_dict_section(data: ConfigMap, key: str) -> ConfigMap:
    section = data.get(key)
    if section is None:
        section = {}
        data[key] = section
        return section
    if not isinstance(section, dict):
        raise BuildError(
            f"Expected '{key}' to be an object/mapping, got "
            f"{type(section).__name__}."
        )
    return section


def _reject_snake_root_agent(data: Mapping[str, Any], owner_label: str) -> None:
    if _KEY_ROOT_AGENT_SNAKE in data:
        raise BuildError(
            f"{owner_label}: unsupported snake_case key "
            f"'{_KEY_ROOT_AGENT_SNAKE}'; use camelCase '{KEY_ROOT_AGENT}'."
        )


def _validate_existing_root_agent(
    current_root: Any, owner_label: str, ctx: StagingContext
) -> None:
    if not isinstance(current_root, str) or not current_root.strip():
        raise BuildError(
            f"{owner_label}: rootAgent cannot be empty or null for channel "
            f"'{ctx.channel}' when no replacement entry_agent is configured."
        )


def _add_manifest_agent_names(
    manifest: Path, fallback_name: str, names: set[str]
) -> None:
    data = read_config_data(manifest)
    if not isinstance(data, Mapping) or is_openapi_schema_document(data):
        return
    names.add(fallback_name)
    for key in _AGENT_NAME_KEYS:
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            names.add(val)


def _collect_staged_agent_names(staging_dir: Path) -> set[str]:
    best_by_stem: dict[str, tuple[int, Path]] = {}
    for stem, manifest in iter_category_manifests(staging_dir, _AGENTS_DIRNAME):
        if stem.startswith("."):
            continue
        ext = manifest.suffix.lower()
        rank = (
            CONFIG_EXTENSIONS.index(ext)
            if ext in CONFIG_EXTENSIONS
            else len(CONFIG_EXTENSIONS)
        )
        prev = best_by_stem.get(stem)
        if prev is None or rank < prev[0]:
            best_by_stem[stem] = (rank, manifest)
    names: set[str] = set()
    for stem, (_, manifest) in best_by_stem.items():
        _add_manifest_agent_names(manifest, stem, names)
    return names


def _resolve_non_entry_root_owner(
    data: Mapping[str, Any],
    core_app_path: Path,
    ctx: StagingContext,
    root_agent_source: tuple[str, bool] | None,
    staged_agents: set[str],
) -> str:
    owner_label, was_nulled = (
        (
            f"{root_agent_source[0]} (merged into {core_app_path.name})",
            root_agent_source[1],
        )
        if root_agent_source is not None
        else (str(core_app_path), False)
    )
    if was_nulled:
        raise BuildError(
            f"{owner_label}: rootAgent cannot be null for channel "
            f"'{ctx.channel}' when no replacement entry_agent is "
            "configured."
        )
    if KEY_ROOT_AGENT in data:
        _validate_existing_root_agent(data[KEY_ROOT_AGENT], owner_label, ctx)
    elif staged_agents:
        raise BuildError(
            f"{owner_label}: App config is missing 'rootAgent' for "
            f"channel '{ctx.channel}'."
        )
    return owner_label


def _validate_final_root_agent(
    data: Mapping[str, Any],
    core_app_path: Path,
    ctx: StagingContext,
    root_agent_source: tuple[str, bool] | None,
) -> None:
    staged_agents = _collect_staged_agent_names(ctx.staging_dir)
    if ctx.channel_caps.entry_agent:
        policy_path = (
            ctx.manifests.root
            / "profiles"
            / ctx.profile.profile_id
            / "channel_policy.yaml"
        )
        owner_label = f"{policy_path} (channel '{ctx.channel}' entry_agent)"
        _validate_existing_root_agent(
            data.get(KEY_ROOT_AGENT), owner_label, ctx
        )
    else:
        owner_label = _resolve_non_entry_root_owner(
            data, core_app_path, ctx, root_agent_source, staged_agents
        )
    root_val = data.get(KEY_ROOT_AGENT)
    if isinstance(root_val, str) and root_val not in staged_agents:
        raise BuildError(
            f"{owner_label}: rootAgent '{root_val}' for channel "
            f"'{ctx.channel}' does not match any staged agent under "
            "'agents/'."
        )


def _apply_profile_sections(data: ConfigMap, profile: ProfileIdentity) -> bool:
    updated = False
    settings = profile.settings
    if settings.tts_voices:
        audio_cfg = _ensure_dict_section(data, _KEY_AUDIO_PROCESSING_CONFIG)
        audio_cfg[_KEY_SYNTHESIZE_SPEECH_CONFIGS] = {
            lang: {"voice": tts.voice, "speakingRate": tts.speaking_rate}
            for lang, tts in settings.tts_voices.items()
        }
        updated = True
    if settings.languages:
        lang_cfg = _ensure_dict_section(data, _KEY_LANGUAGE_SETTINGS)
        lang_cfg.update(
            {
                "defaultLanguageCode": settings.languages[0],
                "supportedLanguageCodes": settings.languages,
                "enableMultilingualSupport": len(settings.languages) > 1,
            }
        )
        updated = True
    return updated


def _apply_env_app_overlay(
    data: ConfigMap, layer: Mapping[str, Any], ctx: StagingContext
) -> tuple[ConfigMap, tuple[str, bool] | None]:
    source_label = ctx.env_source_label
    try:
        rendered_layer = ctx.render_data(layer)
    except BuildError as exc:
        raise BuildError(f"{source_label}: {exc}") from exc
    try:
        validate_app_overlay_mapping(rendered_layer)
    except ValueError as exc:
        raise BuildError(f"{source_label}: {exc}") from exc
    _reject_snake_root_agent(rendered_layer, source_label)
    root_agent_source = (
        (source_label, rendered_layer[KEY_ROOT_AGENT] is None)
        if KEY_ROOT_AGENT in rendered_layer
        else None
    )
    return merge_app_config(data, rendered_layer), root_agent_source


def _drop_null_tombstones(
    target: ConfigMap, overlay: Mapping[str, Any]
) -> None:
    for key, val in overlay.items():
        if val is None:
            target.pop(key, None)
        elif isinstance(val, Mapping) and isinstance(target.get(key), dict):
            _drop_null_tombstones(target[key], val)


def _apply_model_settings_default(
    container: ConfigMap, default_ms: Mapping[str, Any]
) -> bool:
    """Merge ``default_ms`` as defaults into ``container['modelSettings']``."""
    ms_key = (
        _KEY_MODEL_SETTINGS_SNAKE
        if _KEY_MODEL_SETTINGS_SNAKE in container
        and _KEY_MODEL_SETTINGS not in container
        else _KEY_MODEL_SETTINGS
    )
    existing = container.get(ms_key)
    if existing is not None and not isinstance(existing, Mapping):
        return False
    cleaned_defaults = merge_app_config({}, default_ms, delete_none=True)
    merged = merge_app_config(
        cleaned_defaults, existing or {}, delete_none=False
    )
    _drop_null_tombstones(merged, default_ms)
    if merged == existing:
        return False
    container[ms_key] = merged
    return True


def _is_category_manifest(rel_path: Path) -> bool:
    """Return True for ``<category>/<name>/<name>.<ext>`` manifests."""
    parts = rel_path.parts
    return len(parts) == 3 and rel_path.stem == parts[1]


def _get_mapping_field(data: ConfigMap, keys: tuple[str, ...]) -> Any:
    return next((data[key] for key in keys if key in data), None)


def _collect_data_store_model_containers(ds_tool: ConfigMap) -> list[ConfigMap]:
    """Return enabled rewriter/summarization dicts under ``modalityConfigs``."""
    mod_configs = _get_mapping_field(ds_tool, _MODALITY_CONFIGS_KEYS)
    if not isinstance(mod_configs, list):
        return []
    containers: list[ConfigMap] = []
    for mc in mod_configs:
        if not isinstance(mc, dict):
            continue
        for cfg_keys in _DATA_STORE_SUBCONFIG_KEYS:
            sub_cfg = _get_mapping_field(mc, cfg_keys)
            if (
                isinstance(sub_cfg, dict)
                and sub_cfg.get(_KEY_DISABLED) is not True
            ):
                containers.append(sub_cfg)
    return containers


def _model_defaults_targets(
    data: ConfigMap, top: str, defaults: Mapping[str, Any]
) -> tuple[list[ConfigMap], Mapping[str, Any]] | None:
    """Return ``(containers, default_ms)`` for an agent/guardrail/tool."""
    if top == _AGENTS_DIRNAME:
        default_ms = defaults.get("agent")
        return ([data], default_ms) if isinstance(default_ms, Mapping) else None
    if top == _GUARDRAILS_DIRNAME:
        default_ms = defaults.get("guardrail")
        llm_policy = _get_mapping_field(data, _LLM_POLICY_KEYS)
        if isinstance(llm_policy, dict) and isinstance(default_ms, Mapping):
            return [llm_policy], default_ms
        return None
    if top == _TOOLS_DIRNAME:
        default_ms = defaults.get("data_store")
        ds_tool = _get_mapping_field(data, _DATA_STORE_TOOL_KEYS)
        if isinstance(ds_tool, dict) and isinstance(default_ms, Mapping):
            return _collect_data_store_model_containers(ds_tool), default_ms
    return None


def apply_default_model_settings(
    data: ConfigMap, rel_path: Path, ctx: StagingContext
) -> bool:
    """Apply ``resolved_env.models['default']`` to agent/guardrail/dataStore.

    Only category manifests (``<category>/<name>/<name>.<ext>``) are
    touched. Guardrails require an ``llmPolicy`` mapping, and data store tools
    only update enabled ``rewriterConfig`` / ``summarizationConfig`` entries
    under ``dataStoreTool.modalityConfigs`` (never adding an invalid top-level
    ``dataStoreTool.modelSettings``). Defaults are token-rendered first.
    """
    defaults = ctx.resolved_env.models.get("default")
    if not isinstance(defaults, Mapping) or not defaults:
        return False
    if not _is_category_manifest(rel_path):
        return False
    target = _model_defaults_targets(data, rel_path.parts[0], defaults)
    if target is None:
        return False
    containers, default_ms = target
    try:
        rendered_ms = ctx.render_data(default_ms)
    except BuildError as exc:
        raise BuildError(
            f"{ctx.env_source_label}: models.default: {exc}"
        ) from exc
    changed = False
    for container in containers:
        if _apply_model_settings_default(container, rendered_ms):
            changed = True
    return changed


def _apply_deployment_model_settings(
    data: ConfigMap, ctx: StagingContext
) -> bool:
    """Apply ``deployment.model_settings`` override onto ``app`` config."""
    if ctx.deployment is None or not ctx.deployment.model_settings:
        return False
    try:
        dep_ms = ctx.render_data(ctx.deployment.model_settings)
    except BuildError as exc:
        raise BuildError(
            f"{ctx.env_source_label}: deployment model_settings: {exc}"
        ) from exc
    ms_key = (
        _KEY_MODEL_SETTINGS_SNAKE
        if _KEY_MODEL_SETTINGS_SNAKE in data and _KEY_MODEL_SETTINGS not in data
        else _KEY_MODEL_SETTINGS
    )
    existing = data.get(ms_key)
    base_ms = existing if isinstance(existing, Mapping) else {}
    merged = merge_app_config(base_ms, dep_ms)
    if merged == existing:
        return False
    data[ms_key] = merged
    return True


def finalize_app_config(
    data: ConfigMap, rel_name: str, ctx: StagingContext
) -> tuple[ConfigMap, bool]:
    env_app = ctx.resolved_env.app_overrides
    layered = bool(env_app)
    if layered:
        data, root_agent_source = _apply_env_app_overlay(data, env_app, ctx)
        if root_agent_source is not None:
            ctx.root_agent_sources[rel_name] = root_agent_source
    entry = ctx.channel_caps.entry_agent
    root_changed = bool(entry) and data.get(KEY_ROOT_AGENT) != entry
    if entry:
        data[KEY_ROOT_AGENT] = entry
    prof_changed = _apply_profile_sections(data, ctx.profile)
    brand_changed = merge_brand_variable_declarations(data, ctx.brand_variables)
    dep_ms_changed = _apply_deployment_model_settings(data, ctx)
    return (
        data,
        layered
        or prof_changed
        or root_changed
        or brand_changed
        or dep_ms_changed,
    )


def _validate_single_app_config(
    app_cfg_path: Path, ctx: StagingContext
) -> None:
    data = read_config_data(app_cfg_path)
    core_app = ctx.core_dir / app_cfg_path.name
    if not isinstance(data, Mapping):
        raise BuildError(
            f"{core_app}: invalid App config: expected a mapping, "
            f"got {type(data).__name__}"
        )
    _reject_snake_root_agent(data, str(core_app))
    _validate_final_root_agent(
        data, core_app, ctx, ctx.root_agent_sources.get(app_cfg_path.name)
    )


def validate_final_app_configs(
    ctx: StagingContext, *, extra_files: Iterable[Path] = ()
) -> None:
    paths = [
        c for f in APP_CONFIG_FILENAMES if (c := ctx.staging_dir / f).is_file()
    ]
    if not paths:
        names = ", ".join(APP_CONFIG_FILENAMES)
        if ctx.resolved_env.app_overrides:
            raise BuildError(
                f"{ctx.env_source_label}: '{FIELD_ENV_APP}:' overrides "
                f"configured, but no app config ({names}) found in core "
                "directory."
            )
        raise BuildError(
            f"No recognized app manifest ({names}) found in core directory "
            f"'{ctx.core_dir}'."
        )
    for p in paths:
        _validate_single_app_config(p, ctx)
    declared_vars = collect_declared_variable_names(paths)
    check_python_brand_var_refs(
        ctx.staging_dir, declared_vars, extra_files=extra_files
    )
    check_cross_profile_identity_leaks(
        ctx.staging_dir,
        ctx.profile,
        ctx.manifests.profiles,
        extra_files=extra_files,
    )
