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

"""Deterministic Profile-Based Build engine for CXAS."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import shutil
import tempfile
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeAlias

import yaml
from pydantic import BaseModel, Field

from cxas_scrapi.build.bundle_io import BuildGateError
from cxas_scrapi.build.drift import (
    compute_bundle_sha256,
    extract_normalized_resources,
    write_lockfile,
)
from cxas_scrapi.build.manifests import (
    CHANNEL_PROFILE_TYPES,
    FIELD_ENV_APP,
    FIELD_MODEL,
    MODEL_SETTINGS_KEYS,
    ChannelCapabilities,
    ChannelPolicy,
    EnvManifest,
    Manifests,
    ModelPins,
    ProfileIdentity,
    load_manifests,
    validate_app_overlay_mapping,
)
from cxas_scrapi.build.python_renderer import (
    _render_python_source,
    _render_string_token,
)
from cxas_scrapi.build.resource_pruning import (
    _AGENT_PRUNE_MARKERS,
    _assert_rendered_resource_not_disabled,
    _is_resource_config_file,
    _prune_agent_config_refs,
    _prune_env_section,
    _prune_resource_dir,
    _read_config_data,
    _read_json_strict,
    _ResourceIdentity,
    _validate_entry_agent,
)
from cxas_scrapi.build.template_engine import (
    BuildError,
    _build_identity_block,
    _BuildRenderer,
    _collect_pruned_mentions,
    _matches_resource_ref,
    _render_env_template,
    validate_modalities,
)
from cxas_scrapi.core.packaging import package_app_archive
from cxas_scrapi.core.python_bundler import (
    PythonBundlerError,
    prepare_shared_python,
)
from cxas_scrapi.utils.lint_rules.schema import validate_app_config_data
from cxas_scrapi.utils.yaml_utils import (
    APP_CONFIG_FILENAMES,
    CONFIG_EXTENSIONS,
    YAML_EXTENSIONS,
    UniqueKeyYaml12SafeLoader,
)

ConfigMap: TypeAlias = dict[str, Any]
AppLayer: TypeAlias = tuple[str, Mapping[str, Any]]

__all__ = [
    "BuildError",
    "BuildReport",
    "_build_identity_block",
    "_reject_symlinks",
    "_render_env_template",
    "_render_python_source",
    "_render_string_token",
    "_swap_staging_dir",
    "build_all",
    "build_app",
    "is_build_output",
    "merge_app_config",
]

_KEY_ROOT_AGENT = "rootAgent"
_KEY_AUDIO_PROCESSING_CONFIG = "audioProcessingConfig"
_KEY_SYNTHESIZE_SPEECH_CONFIGS = "synthesizeSpeechConfigs"
_KEY_LANGUAGE_SETTINGS = "languageSettings"

_STAGE_IGNORE_PATTERNS = ("__pycache__", "*.pyc", ".DS_Store")
_CORE_MANIFESTS_DIRNAME = "manifests"
_BUILD_MARKER_FILE = ".cxas-build-output"
_GLOBAL_INSTRUCTION_FILE = Path("global_instruction.txt")
_IDENTITY_BLOCK_TOKEN = "@@profile.identity_block@@"


def is_build_output(app_dir: Path) -> bool:
    """Return True if ``app_dir`` holds the ``cxas build`` ownership marker.

    The marker must be a regular file, not a symlink; its contents are not
    read.
    """
    marker = Path(app_dir) / _BUILD_MARKER_FILE
    return marker.is_file() and not marker.is_symlink()


class BuildReport(BaseModel):
    """Summary of one built profile/channel CES app."""

    profile_id: str
    channel: str
    environment: str
    out_dir: Path
    zip_path: Path | None = None
    lockfile_path: Path | None = None
    bundle_sha256: str = ""
    warnings: list[str] = Field(default_factory=list)


@dataclass
class _StagingContext:
    """Shared state threaded across staging, rendering, and validation."""

    core_dir: Path
    staging_dir: Path
    manifests: Manifests
    renderer: _BuildRenderer
    profile: ProfileIdentity
    policy: ChannelPolicy
    env_manifest: EnvManifest
    channel: str
    environment: str
    channel_caps: ChannelCapabilities
    env_source_label: str
    app_layers: tuple[AppLayer, ...]
    expected_resource_ids: dict[Path, _ResourceIdentity]
    surviving_agents: frozenset[str]
    core_app_snapshots: dict[str, ConfigMap] = field(default_factory=dict)
    root_agent_sources: dict[str, tuple[str, bool]] = field(
        default_factory=dict
    )


def _merge_into(
    target: ConfigMap, layer: Mapping[str, Any], *, delete_none: bool
) -> ConfigMap:
    for key, val in layer.items():
        if delete_none and val is None:
            target.pop(key, None)
            continue
        existing = target.get(key)
        if isinstance(val, Mapping) and (
            delete_none or isinstance(existing, Mapping)
        ):
            nested: ConfigMap = existing if isinstance(existing, dict) else {}
            target[key] = _merge_into(nested, val, delete_none=delete_none)
        else:
            target[key] = copy.deepcopy(val)
    return target


def merge_app_config(
    base: Mapping[str, Any],
    *layers: Mapping[str, Any] | None,
    delete_none: bool = True,
) -> ConfigMap:
    """Deep-merge ordered ``app:`` overlays onto a deep copy of ``base``."""
    merged: ConfigMap = copy.deepcopy(dict(base))
    for layer in layers:
        if layer is not None:
            _merge_into(merged, layer, delete_none=delete_none)
    return merged


def _reject_symlinks(root: Path, label: str) -> None:
    if root.is_symlink():
        raise BuildError(f"Symlinks are not permitted in {label}: {root}")
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in (*sorted(dirnames), *sorted(filenames)):
            entry = base / name
            if entry.is_symlink():
                raise BuildError(
                    f"Symlinks are not permitted in {label}: {entry}"
                )


def _validate_output_target(
    raw_out: Path, label: str, *, require_marker: bool = False
) -> Path:
    if raw_out.is_symlink():
        raise BuildError(f"Symlinks are not permitted for {label}: {raw_out}")
    res = raw_out.resolve()
    if res.exists() and not res.is_dir():
        raise BuildError(
            f"Output {label} '{res}' already exists and is not a directory."
        )
    missing_marker = not is_build_output(res)
    if (
        require_marker
        and res.exists()
        and any(res.iterdir())
        and missing_marker
    ):
        raise BuildError(
            f"Output directory '{res}' is non-empty and was not created "
            f"by 'cxas build' (missing '{_BUILD_MARKER_FILE}'). "
            "Refusing to overwrite unrelated files."
        )
    return res


def _resolve_input_dirs(
    core_dir: str | Path, manifests_dir: str | Path
) -> tuple[Path, Path]:
    raw_core, raw_manifests = Path(core_dir), Path(manifests_dir)
    _reject_symlinks(raw_core, "core directory")
    _reject_symlinks(raw_manifests, "manifests directory")
    core, manifests = raw_core.resolve(), raw_manifests.resolve()
    if not core.is_dir():
        raise BuildError(
            f"Core directory '{core}' does not exist or is not a directory."
        )
    return core, manifests


def _validate_build_paths(
    core_dir: Path, manifests_path: Path, out_dir: Path
) -> None:
    for label, src in (("core", core_dir), ("manifests", manifests_path)):
        if out_dir == src or out_dir in src.parents or src in out_dir.parents:
            raise BuildError(
                f"Output directory '{out_dir}' must not overlap with {label} "
                f"directory '{src}'."
            )
    _validate_output_target(out_dir, "directory", require_marker=True)


def _swap_staging_dir(staging_dir: Path, out_dir: Path) -> Path | None:
    backup_dir: Path | None = None
    if out_dir.exists():
        backup_dir = Path(
            tempfile.mkdtemp(prefix=f".{out_dir.name}.bak-", dir=out_dir.parent)
        )
        backup_dir.rmdir()
        out_dir.rename(backup_dir)
    try:
        staging_dir.rename(out_dir)
    except BaseException:
        if backup_dir and backup_dir.exists() and not out_dir.exists():
            backup_dir.rename(out_dir)
        raise
    return backup_dir


def _rollback_swapped_targets(
    swapped: list[tuple[Path, Path | None]],
) -> None:
    for out_dir, backup_dir in reversed(swapped):
        if out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists():
            with contextlib.suppress(OSError):
                backup_dir.rename(out_dir)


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


def _validate_existing_root_agent(
    current_root: Any, owner_label: str, ctx: _StagingContext
) -> None:
    if not isinstance(current_root, str) or not current_root.strip():
        raise BuildError(
            f"{owner_label}: rootAgent cannot be empty or null for channel "
            f"'{ctx.channel}' when no replacement entry_agent is configured."
        )
    if _matches_resource_ref(
        current_root, ctx.renderer.disabled_agents, "agents"
    ):
        raise BuildError(
            f"{owner_label}: rootAgent '{current_root}' is disabled for "
            f"channel '{ctx.channel}' and no replacement entry_agent is "
            "configured."
        )
    if not _matches_resource_ref(current_root, ctx.surviving_agents, "agents"):
        raise BuildError(
            f"{owner_label}: rootAgent '{current_root}' does not match any "
            f"surviving agent for channel '{ctx.channel}'."
        )


def _validate_final_root_agent(
    data: Mapping[str, Any],
    core_app_path: Path,
    ctx: _StagingContext,
    root_agent_source: tuple[str, bool] | None,
) -> None:
    if ctx.channel_caps.entry_agent:
        return
    if root_agent_source is not None:
        layer_source, was_nulled = root_agent_source
        owner_label = f"{layer_source} (merged into {core_app_path.name})"
    else:
        owner_label, was_nulled = str(core_app_path), False
    if was_nulled:
        raise BuildError(
            f"{owner_label}: rootAgent cannot be null for channel "
            f"'{ctx.channel}' when no replacement entry_agent is configured."
        )
    if _KEY_ROOT_AGENT in data:
        _validate_existing_root_agent(data[_KEY_ROOT_AGENT], owner_label, ctx)
    elif ctx.surviving_agents:
        raise BuildError(
            f"{owner_label}: App config is missing 'rootAgent' for "
            f"channel '{ctx.channel}'."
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
    data: ConfigMap, ctx: _StagingContext
) -> tuple[ConfigMap, tuple[str, bool] | None]:
    merged, root_agent_source = data, None
    has_agent_pin = bool(
        ctx.env_manifest.models and ctx.env_manifest.models.agent
    )
    for source_label, layer in ctx.app_layers:
        try:
            rendered_layer = ctx.renderer.render_data(
                layer, evaluate_conditionals=True
            )
        except BuildError as exc:
            raise BuildError(f"{source_label}: {exc}") from exc
        try:
            validate_app_overlay_mapping(
                rendered_layer, forbid_agent_model=has_agent_pin
            )
        except ValueError as exc:
            raise BuildError(f"{source_label}: {exc}") from exc
        if _KEY_ROOT_AGENT in rendered_layer:
            root_agent_source = (
                source_label,
                rendered_layer[_KEY_ROOT_AGENT] is None,
            )
        merged = merge_app_config(merged, rendered_layer)
    return merged, root_agent_source


def _finalize_app_config(
    data: ConfigMap, rel_name: str, ctx: _StagingContext
) -> tuple[ConfigMap, bool]:
    if rel_name:
        ctx.core_app_snapshots[rel_name] = copy.deepcopy(data)
    layered = bool(ctx.app_layers)
    if ctx.app_layers:
        data, root_agent_source = _apply_app_layers(data, ctx)
        if rel_name and root_agent_source is not None:
            ctx.root_agent_sources[rel_name] = root_agent_source
    entry = ctx.channel_caps.entry_agent
    root_changed = bool(entry) and data.get(_KEY_ROOT_AGENT) != entry
    if entry:
        data[_KEY_ROOT_AGENT] = entry
    prof_changed = _apply_profile_sections(data, ctx.profile)
    return data, layered or prof_changed or root_changed


def _prepare_env_json(data: Any, path: Path, ctx: _StagingContext) -> Any:
    if not isinstance(data, dict):
        raise BuildError(
            f"{path}: expected a JSON object at the top level, "
            f"got {type(data).__name__}."
        )
    prepared = (
        merge_app_config(data, ctx.env_manifest.overrides, delete_none=False)
        if ctx.env_manifest.overrides
        else data
    )
    active = {
        c
        for c, d in (
            ("agents", ctx.renderer.disabled_agents),
            ("tools", ctx.renderer.disabled_tools),
        )
        if d
    }
    for raw_k, raw_v in list(prepared.items()):
        try:
            rk = (
                ctx.renderer.render_string(raw_k)
                if isinstance(raw_k, str)
                else raw_k
            )
        except BuildError as exc:
            raise BuildError(f"{path}: {exc}") from exc
        if isinstance(rk, str) and rk in active:
            prepared[raw_k] = _prune_env_section(raw_v, rk, path, ctx.renderer)
    return prepared


def _render_json_file(path: Path, ctx: _StagingContext) -> None:
    rel_path = path.relative_to(ctx.staging_dir)
    is_env = rel_path == Path("environment.json")
    data = _read_json_strict(path)
    if is_env:
        data = _prepare_env_json(data, path, ctx)
    try:
        rendered = ctx.renderer.render_data(data)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    if not is_env and _is_resource_config_file(rel_path, "agents"):
        _prune_agent_config_refs(rendered, ctx.renderer)
    _assert_rendered_resource_not_disabled(
        rendered,
        rel_path,
        ctx.renderer,
        ctx.expected_resource_ids,
        ctx.channel,
    )
    if rel_path == Path("app.json") and isinstance(rendered, dict):
        rendered, _ = _finalize_app_config(rendered, rel_path.name, ctx)
    try:
        payload = json.dumps(rendered, indent=2, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise BuildError(f"{rel_path}: cannot serialize JSON: {exc}") from exc
    path.write_text(payload + "\n", "utf-8")


def _read_utf8_text(path: Path) -> str:
    try:
        return path.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: cannot read UTF-8 text: {exc}") from exc


def _render_text_file(path: Path, ctx: _StagingContext) -> list[str]:
    rel_path = path.relative_to(ctx.staging_dir)
    text = _read_utf8_text(path)
    try:
        text = ctx.renderer.process_conditional_blocks(text)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    is_global = rel_path == _GLOBAL_INSTRUCTION_FILE
    # Split around the identity placeholder so the verbatim identity block
    # is inserted after rendering and never parsed as template syntax.
    segments = text.split(_IDENTITY_BLOCK_TOKEN) if is_global else [text]
    try:
        parts = [ctx.renderer.substitute_tokens(part) for part in segments]
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    template = _IDENTITY_BLOCK_TOKEN.join(parts)
    warnings = _collect_pruned_mentions(template, rel_path, ctx.renderer)
    validate_modalities(template, rel_path)
    if is_global:
        id_block = _build_identity_block(ctx.manifests, ctx.renderer.profile_id)
        template = (
            id_block.join(parts)
            if len(parts) > 1
            else f"{id_block}\n\n{template}"
        )
    path.write_text(template, "utf-8")
    return warnings


def _render_yaml_file(path: Path, ctx: _StagingContext) -> None:
    try:
        text = path.read_text("utf-8")
    except UnicodeDecodeError as exc:
        raise BuildError(f"{path}: file is not valid UTF-8: {exc}") from exc
    rel = path.relative_to(ctx.staging_dir)
    has_tokens = "@@" in text or "{@start" in text or "{@end" in text
    is_app = rel in (Path("app.yaml"), Path("app.yml"))
    is_agent_cfg = _is_resource_config_file(rel, "agents")
    needs_prune = (
        is_agent_cfg
        and bool(ctx.renderer.disabled_agents or ctx.renderer.disabled_tools)
        and any(k in text for k in _AGENT_PRUNE_MARKERS)
    )
    if not (has_tokens or is_app or needs_prune):
        return
    data = _read_config_data(path, ctx.renderer)
    if has_tokens:
        try:
            data = ctx.renderer.render_data(data, evaluate_conditionals=False)
        except BuildError as exc:
            raise BuildError(f"{path}: {exc}") from exc
    _assert_rendered_resource_not_disabled(
        data, rel, ctx.renderer, ctx.expected_resource_ids, ctx.channel
    )
    modified = is_agent_cfg and _prune_agent_config_refs(data, ctx.renderer)
    if is_app and data is None:
        data = {}
    if is_app and isinstance(data, dict):
        data, app_updated = _finalize_app_config(data, rel.name, ctx)
        modified = modified or app_updated
    if has_tokens or modified:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True), "utf-8"
        )


def _render_single_file(path: Path, ctx: _StagingContext) -> list[str]:
    suffix = path.suffix
    if suffix == ".json":
        _render_json_file(path, ctx)
    elif suffix == ".txt":
        return _render_text_file(path, ctx)
    elif suffix in YAML_EXTENSIONS:
        _render_yaml_file(path, ctx)
    elif suffix == ".py":
        text = _read_utf8_text(path)
        if "@@" in text or "{@start" in text or "{@end" in text:
            try:
                rendered = _render_python_source(text, path, ctx.renderer)
            except BuildError as exc:
                raise BuildError(f"{path}: {exc}") from exc
            path.write_text(rendered, "utf-8")
    return []


def _format_app_validation_error(
    errs: list[str], core_app: Path, src_lbl: str, base_errs: set[str] | None
) -> str:
    if base_errs is None:
        return f"{core_app}: invalid App config: {'; '.join(errs)}"
    core_errs = [e for e in errs if e in base_errs]
    overlay_errs = [e for e in errs if e not in base_errs]
    parts: list[str] = []
    if core_errs:
        parts.append(f"{core_app}: invalid App config: {'; '.join(core_errs)}")
    if overlay_errs:
        parts.append(
            f"{src_lbl} (merged into {core_app.name}): invalid "
            f"App config: {'; '.join(overlay_errs)}"
        )
    return "; ".join(parts)


def _validate_single_app_config(
    app_cfg_path: Path, ctx: _StagingContext
) -> None:
    data = _read_config_data(app_cfg_path)
    errors = (
        validate_app_config_data(data, ctx.staging_dir)
        if isinstance(data, Mapping)
        else [f"expected a mapping, got {type(data).__name__}"]
    )
    core_app = ctx.core_dir / app_cfg_path.name
    if errors:
        snap = ctx.core_app_snapshots.get(app_cfg_path.name)
        base: set[str] | None = None
        if ctx.app_layers and snap is not None:
            base_data = copy.deepcopy(snap)
            if ctx.channel_caps.entry_agent:
                base_data[_KEY_ROOT_AGENT] = ctx.channel_caps.entry_agent
            with contextlib.suppress(BuildError):
                _apply_profile_sections(base_data, ctx.profile)
            base = set(validate_app_config_data(base_data, ctx.staging_dir))
        raise BuildError(
            _format_app_validation_error(
                errors, core_app, ctx.env_source_label, base
            )
        )
    if isinstance(data, Mapping):
        _validate_final_root_agent(
            data, core_app, ctx, ctx.root_agent_sources.get(app_cfg_path.name)
        )


def _validate_final_app_configs(ctx: _StagingContext) -> None:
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


def _write_deployment_manifest(ctx: _StagingContext) -> str:
    dep_dir = ctx.staging_dir / "deployments"
    dep_dir.mkdir(exist_ok=True)
    slug = ctx.channel.lower().replace("_", "-")
    dep_data: ConfigMap = {
        "displayName": f"{ctx.profile.display_name} {ctx.channel}",
        "profileId": ctx.profile.profile_id,
        "channel": ctx.channel,
        "environment": ctx.environment,
        "channelProfile": {"channelType": CHANNEL_PROFILE_TYPES[ctx.channel]},
        "supportedCountries": ctx.policy.supported_countries,
        "supportedLanguages": ctx.profile.languages,
        "supportedModalities": ctx.channel_caps.supported_modalities,
        "deeplinkWidgets": ctx.channel_caps.deeplink_widgets,
    }
    if ctx.channel_caps.entry_agent:
        dep_data["entryAgent"] = ctx.channel_caps.entry_agent
    with open(dep_dir / f"{slug}.yaml", "w", encoding="utf-8") as fh:
        yaml.safe_dump(dep_data, fh, sort_keys=False, allow_unicode=True)
    return slug


def _stage_ignore(
    core_dir: Path, manifests_root: Path
) -> Callable[[str, list[str]], set[str]]:
    """Skip build junk everywhere, but only the manifests dir itself
    (``<core>/manifests`` or the configured manifests root), never nested
    ``tools/manifests/``-style resource folders."""
    base = shutil.ignore_patterns(*_STAGE_IGNORE_PATTERNS)
    core_res, manifests_res = core_dir.resolve(), manifests_root.resolve()

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored = set(base(directory, names))
        cur = Path(directory).resolve()
        for name in names:
            if (
                cur == core_res and name == _CORE_MANIFESTS_DIRNAME
            ) or cur / name == manifests_res:
                ignored.add(name)
        return ignored

    return _ignore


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
_REWRITER_CONFIG_KEYS: tuple[str, str] = ("rewriterConfig", "rewriter_config")
_SUMMARIZATION_CONFIG_KEYS: tuple[str, str] = (
    "summarizationConfig",
    "summarization_config",
)
_FIELD_DISABLED: str = "disabled"
_FIELD_LOCKED: str = "locked"


def _get_field(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _read_config_strict(path: Path) -> Any:
    try:
        text = path.read_text("utf-8")
        if path.suffix.lower() in YAML_EXTENSIONS:
            return yaml.load(text, Loader=UniqueKeyYaml12SafeLoader)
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


def _find_dir_resource_config(res_dir: Path) -> Path | None:
    for suffix in CONFIG_EXTENSIONS:
        candidate = res_dir / f"{res_dir.name}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _iter_resource_configs(out_dir: Path, subdir: str) -> list[Path]:
    base = out_dir / subdir
    if not base.is_dir():
        return []
    found: list[Path] = []
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            cfg = _find_dir_resource_config(entry)
            if cfg is not None:
                found.append(cfg)
        elif (
            entry.is_file()
            and entry.suffix.lower() in CONFIG_EXTENSIONS
            and entry.stem
        ):
            found.append(entry)
    return found


def _iter_guardrail_configs(out_dir: Path) -> list[Path]:
    base = out_dir / "guardrails"
    if not base.is_dir():
        return []
    found: list[Path] = []
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            found.extend(
                p
                for p in sorted(entry.iterdir())
                if not p.name.startswith(".")
                and p.is_file()
                and p.suffix.lower() in CONFIG_EXTENSIONS
            )
        elif (
            entry.is_file()
            and entry.suffix.lower() in CONFIG_EXTENSIONS
            and entry.stem
        ):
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
    data = _read_config_strict(path)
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


def _pin_agent_models(out_dir: Path, model: str) -> None:
    app_cfg = _find_app_config(out_dir)
    if app_cfg is not None:
        _rewrite_config(app_cfg, lambda d: _pin_agent_doc(d, model))
    for agent_cfg in _iter_resource_configs(out_dir, "agents"):
        _rewrite_config(agent_cfg, lambda d: _pin_agent_doc(d, model))


def _pin_guardrail_doc(data: dict[str, Any], model: str) -> bool:
    changed = False
    llm_policy = _get_field(data, _LLM_POLICY_KEYS)
    if isinstance(llm_policy, dict):
        _set_model(llm_policy, model)
        changed = True
    sec = _get_field(data, _LLM_PROMPT_SECURITY_KEYS)
    custom = (
        _get_field(sec, _CUSTOM_POLICY_KEYS) if isinstance(sec, dict) else None
    )
    if isinstance(custom, dict):
        _set_model(custom, model)
        changed = True
    return changed


def _pin_guardrail_models(out_dir: Path, model: str) -> None:
    for path in _iter_guardrail_configs(out_dir):
        _rewrite_config(path, lambda d: _pin_guardrail_doc(d, model))


def _pin_modality_config(cfg: Any, model: str) -> bool:
    if not isinstance(cfg, dict):
        return False
    changed = False
    for key_pair in (_REWRITER_CONFIG_KEYS, _SUMMARIZATION_CONFIG_KEYS):
        sub = _get_field(cfg, key_pair)
        if isinstance(sub, dict) and sub.get(_FIELD_DISABLED) is not True:
            _set_model(sub, model)
            changed = True
    return changed


def _pin_data_store_doc(data: dict[str, Any], model: str) -> bool:
    ds = _get_field(data, _DATA_STORE_TOOL_KEYS)
    if not isinstance(ds, dict):
        return False
    modality_configs = _get_field(ds, _MODALITY_CONFIGS_KEYS)
    if not isinstance(modality_configs, list):
        return False
    changed = False
    for cfg in modality_configs:
        if _pin_modality_config(cfg, model):
            changed = True
    return changed


def _pin_data_store_models(out_dir: Path, model: str) -> None:
    for tool_cfg in _iter_resource_configs(out_dir, "tools"):
        _rewrite_config(tool_cfg, lambda d: _pin_data_store_doc(d, model))


def _apply_model_pins(out_dir: Path, pins: ModelPins | None) -> None:
    """Pins the 3 model slots CES applies (agent, guardrail, data_store)."""
    if pins is None:
        return
    if pins.agent:
        _pin_agent_models(out_dir, pins.agent)
    if pins.guardrail:
        _pin_guardrail_models(out_dir, pins.guardrail)
    if pins.data_store:
        _pin_data_store_models(out_dir, pins.data_store)


def _apply_lock_policy(out_dir: Path, locked: bool | None) -> None:
    """Declares the governed lock in app config (applied by ``cxas push``)."""
    app_cfg = _find_app_config(out_dir)
    if locked is None or app_cfg is None:
        return
    data = _read_config_strict(app_cfg)
    if not isinstance(data, dict):
        raise BuildError(f"{app_cfg}: expected mapping at top level")
    data[_FIELD_LOCKED] = bool(locked)
    _write_config(app_cfg, data)


def _prepare_staging_context(
    core_dir: Path,
    staging_dir: Path,
    manifests: Manifests,
    target: tuple[str, str, str],
) -> _StagingContext:
    pid, ch, env = target
    p, pol, env_m = (
        manifests.profile(pid),
        manifests.policy(pid),
        manifests.env(env),
    )
    try:
        caps = pol.channels[ch]
    except KeyError as exc:
        raise BuildError(
            f"Channel {ch} not permitted for profile {pid}."
        ) from exc
    shutil.copytree(
        core_dir,
        staging_dir,
        dirs_exist_ok=True,
        ignore=_stage_ignore(core_dir, manifests.root),
    )
    if env_m.overrides and not (staging_dir / "environment.json").exists():
        (staging_dir / "environment.json").write_text("{}\n", "utf-8")
    prelim = _BuildRenderer.from_context(
        p, pol, env_m, ch, env, allow_resource_conditionals=False
    )
    exp: dict[Path, _ResourceIdentity] = {}
    dis_t, _ = _prune_resource_dir(
        staging_dir, set(caps.disabled_tools), "tools", prelim, exp
    )
    dis_a, surv = _prune_resource_dir(
        staging_dir, set(caps.disabled_agents), "agents", prelim, exp
    )
    renderer = prelim.with_predicates(
        lambda a: not _matches_resource_ref(a, dis_a, "agents"),
        lambda a: not _matches_resource_ref(a, dis_t, "tools"),
        disabled_agents=dis_a,
        disabled_tools=dis_t,
    )
    _validate_entry_agent(caps.entry_agent, ch, dis_a, surv)
    env_lbl = str(manifests.root / "envs" / f"{env}.yaml")
    layers = ((env_lbl, env_m.app),) if env_m.app is not None else ()
    return _StagingContext(
        core_dir,
        staging_dir,
        manifests,
        renderer,
        p,
        pol,
        env_m,
        ch,
        env,
        caps,
        env_lbl,
        layers,
        exp,
        surv,
    )


MAX_TOTAL_ARCHIVE_BYTES = 32 * 1024 * 1024


def _check_zip_archive_size(zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        total_bytes = sum(info.file_size for info in zf.infolist())
    if total_bytes > MAX_TOTAL_ARCHIVE_BYTES:
        raise BuildError(
            f"Archive {zip_path.name} exceeds total archive budget: "
            f"{total_bytes} bytes > {MAX_TOTAL_ARCHIVE_BYTES} bytes."
        )


def _bundle_staging_python(
    staging_dir: Path, *, native_python_env: bool
) -> None:
    try:
        prepare_shared_python(staging_dir, native_python_env=native_python_env)
    except PythonBundlerError as exc:
        raise BuildError(f"Failed to bundle shared Python: {exc}") from exc


def _run_staging_build(
    ctx: _StagingContext, *, package_zip: bool, native_python_env: bool = False
) -> tuple[list[str], str]:
    warnings: list[str] = []
    for root, dirs, files in os.walk(ctx.staging_dir):
        dirs.sort()
        root_path = Path(root)
        for fname in sorted(files):
            warnings.extend(_render_single_file(root_path / fname, ctx))
    _apply_model_pins(ctx.staging_dir, ctx.env_manifest.models)
    _apply_lock_policy(ctx.staging_dir, ctx.env_manifest.locked)
    _validate_final_app_configs(ctx)
    slug = _write_deployment_manifest(ctx)
    _bundle_staging_python(ctx.staging_dir, native_python_env=native_python_env)
    (ctx.staging_dir / _BUILD_MARKER_FILE).write_text("cxas-build\n", "utf-8")
    if package_zip:
        staged_zip = ctx.staging_dir / f"{ctx.profile.profile_id}_{slug}.zip"
        try:
            package_app_archive(
                ctx.staging_dir, staged_zip, wrapper_dir="agent"
            )
        except (OSError, ValueError) as exc:
            raise BuildError(
                f"Failed to package {staged_zip.name}: {exc}"
            ) from exc
        _check_zip_archive_size(staged_zip)
    return warnings, slug


def _mkdirs_tracked(path: Path, created: list[Path]) -> None:
    """``mkdir -p`` that records each newly created dir (outermost first)."""
    missing = [d for d in (path, *path.parents) if not d.exists()]
    for d in reversed(missing):
        d.mkdir()
        created.append(d)


def _remove_empty_dirs(created: list[Path]) -> None:
    """Remove build-created dirs (innermost first), skipping non-empty ones."""
    for d in reversed(created):
        with contextlib.suppress(OSError):
            d.rmdir()


def _stage_target(
    core_dir: Path,
    manifests: Manifests,
    target: tuple[str, str, str],
    out_dir: Path,
    staging: Path,
    *,
    package_zip: bool,
    native_python_env: bool = False,
) -> tuple[Path, BuildReport]:
    pid, ch, env = target
    try:
        ctx = _prepare_staging_context(core_dir, staging, manifests, target)
        warnings, slug = _run_staging_build(
            ctx, package_zip=package_zip, native_python_env=native_python_env
        )
    except BuildError as exc:
        # Report source paths, never the temporary staging dir.
        raise BuildError(str(exc).replace(str(staging), str(core_dir))) from exc
    report = BuildReport(
        profile_id=pid,
        channel=ch,
        environment=env,
        out_dir=out_dir,
        zip_path=out_dir / f"{pid}_{slug}.zip" if package_zip else None,
        warnings=warnings,
    )
    return staging, report


def _prevalidate_lockfile_targets(
    targets: list[tuple[tuple[str, str, str], Path]],
) -> None:
    """Reject symlinked or directory sibling lockfile targets before swap."""
    for _target, out_dir in targets:
        lock_path = out_dir.parent / f"{out_dir.name}.lock.json"
        if lock_path.is_symlink():
            raise BuildGateError(
                f"Symlinks are not permitted as lockfile path: {lock_path}"
            )
        if lock_path.is_dir():
            raise BuildGateError(
                f"Lockfile path is a directory, expected a file path: "
                f"{lock_path}"
            )


def _rollback_written_lockfiles(
    lock_backups: list[tuple[Path, bytes | None]],
) -> None:
    for lock_path, prior_bytes in reversed(lock_backups):
        with contextlib.suppress(OSError):
            if prior_bytes is None:
                if lock_path.is_file() and not lock_path.is_symlink():
                    lock_path.unlink()
            elif not lock_path.is_symlink():
                lock_path.write_bytes(prior_bytes)


def _finalize_swapped_reports(
    staged: list[tuple[Path, BuildReport]],
    *,
    write_lock: bool,
    lock_backups: list[tuple[Path, bytes | None]],
) -> list[BuildReport]:
    """Compute per-member ``bundle_sha256`` and optionally emit lockfiles."""
    reports: list[BuildReport] = []
    for out_path, report in staged:
        resources = extract_normalized_resources(out_path)
        bundle_sha = compute_bundle_sha256(
            {res_id: res.sha256 for res_id, res in resources.items()}
        )
        updates: dict[str, Any] = {"bundle_sha256": bundle_sha}
        if write_lock:
            lock_target = out_path.parent / f"{out_path.name}.lock.json"
            prior_bytes = (
                lock_target.read_bytes()
                if lock_target.is_file() and not lock_target.is_symlink()
                else None
            )
            updates["lockfile_path"] = write_lockfile(out_path)
            lock_backups.append((lock_target, prior_bytes))
        reports.append(report.model_copy(update=updates))
    return reports


def _cleanup_failed_build(
    swapped: list[tuple[Path, Path | None]],
    staging_dirs: list[Path],
    created: list[Path],
    lock_backups: list[tuple[Path, bytes | None]],
) -> None:
    _rollback_written_lockfiles(lock_backups)
    _rollback_swapped_targets(swapped)
    for staging_dir in staging_dirs:
        shutil.rmtree(staging_dir, ignore_errors=True)
    _remove_empty_dirs(created)


def _cleanup_swap_backups(swapped: list[tuple[Path, Path | None]]) -> None:
    for _out_dir, backup in swapped:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def _build_targets(
    core_dir: Path,
    manifests: Manifests,
    targets: list[tuple[tuple[str, str, str], Path]],
    *,
    package_zip: bool = False,
    native_python_env: bool = False,
    write_lock: bool = False,
) -> list[BuildReport]:
    """Validate and stage every target, then swap all into place.

    No output directory is touched unless every target staged successfully.
    """
    for (pid, ch, env), out_dir in targets:
        manifests.profile(pid)
        manifests.env(env)
        if ch not in manifests.policy(pid).channels:
            raise BuildError(f"Channel {ch} not permitted for profile {pid}.")
        _validate_build_paths(core_dir, manifests.root, out_dir)
    if not targets:
        return []
    if write_lock:
        _prevalidate_lockfile_targets(targets)
    created: list[Path] = []
    staging_dirs: list[Path] = []
    staged: list[tuple[Path, BuildReport]] = []
    swapped: list[tuple[Path, Path | None]] = []
    lock_backups: list[tuple[Path, bytes | None]] = []
    try:
        for target, out_dir in targets:
            # Stage as a sibling of out_dir so the final swap is a
            # same-directory (same-filesystem) rename.
            _mkdirs_tracked(out_dir.parent, created)
            staging_dir = Path(
                tempfile.mkdtemp(
                    prefix=f".{out_dir.name}.tmp-", dir=out_dir.parent
                )
            )
            staging_dirs.append(staging_dir)
            staged.append(
                _stage_target(
                    core_dir,
                    manifests,
                    target,
                    out_dir,
                    staging_dir,
                    package_zip=package_zip,
                    native_python_env=native_python_env,
                )
            )
        for idx, (staging, report) in enumerate(staged):
            backup = _swap_staging_dir(staging, report.out_dir)
            swapped.append((report.out_dir, backup))
            staged[idx] = (report.out_dir, report)
        finalized = _finalize_swapped_reports(
            staged, write_lock=write_lock, lock_backups=lock_backups
        )
    except BaseException:
        _cleanup_failed_build(swapped, staging_dirs, created, lock_backups)
        raise
    _cleanup_swap_backups(swapped)
    return finalized


def build_app(
    core_dir: str | Path,
    manifests_dir: str | Path,
    profile_id: str,
    channel: str,
    environment: str,
    out_dir: str | Path,
    *,
    package_zip: bool = False,
    native_python_env: bool = False,
    write_lock: bool = False,
) -> BuildReport:
    """Build one CES app for ``(profile_id, channel, environment)``."""
    core, mpath = _resolve_input_dirs(core_dir, manifests_dir)
    out = _validate_output_target(Path(out_dir), "output directory")
    _validate_build_paths(core, mpath, out)
    tgt = (profile_id, channel, environment)
    return _build_targets(
        core,
        load_manifests(mpath),
        [(tgt, out)],
        package_zip=package_zip,
        native_python_env=native_python_env,
        write_lock=write_lock,
    )[0]


def build_all(
    core_dir: str | Path,
    manifests_dir: str | Path,
    out_root: str | Path,
    environment: str,
    *,
    package_zip: bool = False,
    native_python_env: bool = False,
    write_locks: bool = False,
) -> list[BuildReport]:
    """Build every ``(profile_id, channel)`` pair declared in manifests."""
    core, mpath = _resolve_input_dirs(core_dir, manifests_dir)
    out_root_path = _validate_output_target(Path(out_root), "output root")
    manifests = load_manifests(mpath)
    manifests.env(environment)
    targets: list[tuple[tuple[str, str, str], Path]] = []
    for pid, pol in sorted(manifests.policies.items()):
        p_out = _validate_output_target(
            out_root_path / pid, "profile output directory"
        )
        for ch in sorted(pol.channels):
            c_out = _validate_output_target(
                p_out / ch.lower(), "output directory", require_marker=True
            )
            targets.append(((pid, ch, environment), c_out))
    return _build_targets(
        core,
        manifests,
        targets,
        package_zip=package_zip,
        native_python_env=native_python_env,
        write_lock=write_locks,
    )
