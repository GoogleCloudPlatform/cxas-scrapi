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
    KEY_VAR_DECLS_CAMEL,
    check_cross_profile_identity_leaks,
    check_python_brand_var_refs,
    collect_declared_variable_names,
    merge_brand_variable_declarations,
)
from cxas_scrapi.build.config_io import read_config_data
from cxas_scrapi.build.context import (
    ConfigMap,
    StagingContext,
    record_provenance,
)
from cxas_scrapi.build.manifests import (
    FIELD_ENV_APP,
    ProfileIdentity,
    validate_app_overlay_mapping,
)
from cxas_scrapi.build.template_engine import matches_resource_ref
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.app_tree import (
    is_openapi_schema_document,
    iter_category_manifests,
)
from cxas_scrapi.core.contracts import ProvenanceKind
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
)

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "KEY_ROOT_AGENT",
    "finalize_app_config",
    "merge_app_config",
    "validate_final_app_configs",
]

KEY_ROOT_AGENT = "rootAgent"
_KEY_ROOT_AGENT_SNAKE = "root_agent"
_KEY_AUDIO_PROCESSING_CONFIG = "audioProcessingConfig"
_KEY_SYNTHESIZE_SPEECH_CONFIGS = "synthesizeSpeechConfigs"
_KEY_LANGUAGE_SETTINGS = "languageSettings"
_AGENTS_DIRNAME = "agents"
_AGENT_NAME_KEYS = ("displayName", "display_name", "name")


_ConfigMapping = Mapping[str, Any]


def _merge_value(existing: Any, val: Any, *, delete_none: bool) -> Any:
    if isinstance(val, Mapping) and (
        delete_none or isinstance(existing, Mapping)
    ):
        nested: ConfigMap = existing if isinstance(existing, dict) else {}
        return _merge_into(nested, val, delete_none=delete_none)
    return copy.deepcopy(val)


def _merge_into(
    target: ConfigMap, layer: _ConfigMapping, *, delete_none: bool
) -> ConfigMap:
    for key, val in layer.items():
        if delete_none and val is None:
            target.pop(key, None)
        else:
            target[key] = _merge_value(
                target.get(key), val, delete_none=delete_none
            )
    return target


def merge_app_config(
    base: _ConfigMapping,
    *layers: _ConfigMapping | None,
    delete_none: bool = True,
) -> ConfigMap:
    """Deep-merge ordered ``app:`` overlays onto a deep copy of ``base``."""
    merged: ConfigMap = copy.deepcopy(dict(base))
    for layer in layers:
        if layer is not None:
            _merge_into(merged, layer, delete_none=delete_none)
    return merged


def _ensure_dict_section(data: ConfigMap, key: str) -> ConfigMap:
    if key not in data or data[key] is None:
        section: ConfigMap = {}
        data[key] = section
        return section
    section = data[key]
    if not isinstance(section, dict):
        raise BuildError(
            f"Expected '{key}' to be an object/mapping, got "
            f"{type(section).__name__}."
        )
    return section


def _reject_snake_root_agent(data: _ConfigMapping, owner_label: str) -> None:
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
    if not ctx.renderer.disabled_agents:
        return
    if matches_resource_ref(
        current_root,
        ctx.renderer.disabled_agents,
        "agents",
        app_resource_name=ctx.app_resource_name,
    ):
        raise BuildError(
            f"{owner_label}: rootAgent '{current_root}' is disabled for "
            f"channel '{ctx.channel}' and no replacement entry_agent is "
            "configured."
        )
    if not matches_resource_ref(
        current_root,
        ctx.surviving_agents,
        "agents",
        app_resource_name=ctx.app_resource_name,
    ):
        raise BuildError(
            f"{owner_label}: rootAgent '{current_root}' does not match any "
            f"surviving agent for channel '{ctx.channel}'."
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


def _validate_final_root_agent(
    data: _ConfigMapping,
    core_app_path: Path,
    ctx: StagingContext,
    root_agent_source: tuple[str, bool] | None,
) -> None:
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
        if root_agent_source is not None:
            layer_source, was_nulled = root_agent_source
            owner_label = f"{layer_source} (merged into {core_app_path.name})"
        else:
            owner_label, was_nulled = str(core_app_path), False
        if was_nulled:
            raise BuildError(
                f"{owner_label}: rootAgent cannot be null for channel "
                f"'{ctx.channel}' when no replacement entry_agent is "
                "configured."
            )
        if KEY_ROOT_AGENT in data:
            _validate_existing_root_agent(
                data[KEY_ROOT_AGENT], owner_label, ctx
            )
        elif ctx.has_agents:
            raise BuildError(
                f"{owner_label}: App config is missing 'rootAgent' for "
                f"channel '{ctx.channel}'."
            )
    if isinstance(root_val := data.get(KEY_ROOT_AGENT), str):
        staged_agents = _collect_staged_agent_names(ctx.staging_dir)
        if root_val not in staged_agents:
            raise BuildError(
                f"{owner_label}: rootAgent '{root_val}' for channel "
                f"'{ctx.channel}' does not match any staged agent under "
                "'agents/'."
            )


def _apply_profile_sections(data: ConfigMap, profile: ProfileIdentity) -> bool:
    updated = False
    if profile.tts_voices:
        audio_cfg = _ensure_dict_section(data, _KEY_AUDIO_PROCESSING_CONFIG)
        audio_cfg[_KEY_SYNTHESIZE_SPEECH_CONFIGS] = {
            lang: {"voice": tts.voice, "speakingRate": tts.speaking_rate}
            for lang, tts in profile.tts_voices.items()
        }
        updated = True
    if profile.languages:
        lang_cfg = _ensure_dict_section(data, _KEY_LANGUAGE_SETTINGS)
        lang_cfg.update(
            {
                "defaultLanguageCode": profile.languages[0],
                "supportedLanguageCodes": profile.languages,
                "enableMultilingualSupport": len(profile.languages) > 1,
            }
        )
        updated = True
    return updated


def _apply_app_layers(
    data: ConfigMap, ctx: StagingContext
) -> tuple[ConfigMap, tuple[str, bool] | None]:
    merged, root_agent_source = data, None
    for source_label, layer in ctx.app_layers:
        try:
            rendered_layer = ctx.renderer.render_data(layer)
        except BuildError as exc:
            raise BuildError(f"{source_label}: {exc}") from exc
        try:
            validate_app_overlay_mapping(rendered_layer)
        except ValueError as exc:
            raise BuildError(f"{source_label}: {exc}") from exc
        _reject_snake_root_agent(rendered_layer, source_label)
        if KEY_ROOT_AGENT in rendered_layer:
            root_agent_source = (
                source_label,
                rendered_layer[KEY_ROOT_AGENT] is None,
            )
        merged = merge_app_config(merged, rendered_layer)
    return merged, root_agent_source


def _record_app_provenance(
    ctx: StagingContext,
    rel_name: str,
    *,
    prof_changed: bool,
    root_changed: bool,
    brand_changed: bool,
) -> None:
    prof_prefix = f"manifests/profiles/{ctx.profile.profile_id}"
    id_src = f"{prof_prefix}/identity.yaml"
    if prof_changed:
        record_provenance(ctx, rel_name, id_src, ProvenanceKind.MERGED)
    if root_changed:
        record_provenance(
            ctx,
            rel_name,
            f"{prof_prefix}/channel_policy.yaml",
            ProvenanceKind.MERGED,
        )
    if brand_changed:
        record_provenance(
            ctx,
            rel_name,
            id_src,
            ProvenanceKind.GENERATED,
            locator=KEY_VAR_DECLS_CAMEL,
        )


def finalize_app_config(
    data: ConfigMap, rel_name: str, ctx: StagingContext
) -> tuple[ConfigMap, bool]:
    layered = bool(ctx.app_layers)
    if ctx.app_layers:
        data, root_agent_source = _apply_app_layers(data, ctx)
        if rel_name:
            record_provenance(
                ctx,
                rel_name,
                f"manifests/envs/{ctx.environment}.yaml",
                ProvenanceKind.OVERLAY,
            )
            if root_agent_source is not None:
                ctx.root_agent_sources[rel_name] = root_agent_source
    entry = ctx.channel_caps.entry_agent
    root_changed = bool(entry) and data.get(KEY_ROOT_AGENT) != entry
    if entry:
        data[KEY_ROOT_AGENT] = entry
    prof_changed = _apply_profile_sections(data, ctx.profile)
    brand_changed = merge_brand_variable_declarations(data, ctx.brand_variables)
    if rel_name:
        _record_app_provenance(
            ctx,
            rel_name,
            prof_changed=prof_changed,
            root_changed=root_changed,
            brand_changed=brand_changed,
        )
    return data, any((layered, prof_changed, root_changed, brand_changed))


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
        if ctx.app_layers:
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
