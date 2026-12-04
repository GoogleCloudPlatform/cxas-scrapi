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

"""Per-file config and text rendering pipeline for ``cxas build``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.build.app_config import finalize_app_config, merge_app_config
from cxas_scrapi.build.config_io import read_json_strict, read_yaml_text
from cxas_scrapi.build.context import (
    ENV_JSON_FILENAME,
    StagingContext,
    record_provenance,
)
from cxas_scrapi.build.dangling_refs import check_dangling_pruned_refs
from cxas_scrapi.build.resource_identity import (
    NAME_KEYS,
    assert_rendered_resource_not_disabled,
    is_resource_config_file,
    read_config_with_conditionals,
    read_yaml_with_conditionals,
    record_expected_identity_if_dynamic,
    render_string_for_path,
    resolve_identity_key,
)
from cxas_scrapi.build.resource_pruning import (
    prune_agent_config_refs,
    prune_env_section,
)
from cxas_scrapi.build.template_engine import (
    AGENTS_DIR,
    TOOLS_DIR,
    BuildRenderer,
    ConditionalSyntaxError,
    RenderResult,
    collect_pruned_mentions,
    find_unrendered_conditionals,
    has_conditional_markers,
)
from cxas_scrapi.build.tokens import (
    MODALITY_KIND,
    BuildError,
    build_identity_block,
    find_dangling_tokens,
    validate_modalities,
)
from cxas_scrapi.core.app_tree import is_openapi_schema_document
from cxas_scrapi.core.contracts import ProvenanceKind
from cxas_scrapi.utils.yaml_utils import APP_CONFIG_FILENAMES, YAML_EXTENSIONS

if TYPE_CHECKING:
    from cxas_scrapi.build.context import ConfigMap

__all__ = ["extract_app_resource_name", "render_single_file"]

_GLOBAL_INSTRUCTION_FILE = Path("global_instruction.txt")
_IDENTITY_BLOCK_TOKEN = "@@profile.identity_block@@"
_TEXT_EXTENSIONS = frozenset({".txt", ".md"})


def _extract_app_name_from_mapping(
    data: Mapping[Any, Any], app_path: Path, renderer: BuildRenderer
) -> str | None:
    app_name = ""
    for raw_k, raw_v in data.items():
        val_str = raw_v if isinstance(raw_v, str) else ""
        try:
            if (
                resolve_identity_key(
                    raw_k, app_path, renderer, target_keys=NAME_KEYS
                )
                is not None
            ):
                app_name = render_string_for_path(renderer, val_str, app_path)
        except ConditionalSyntaxError:
            raise
        except BuildError:
            # Defer token/parse errors until the full app config is rendered.
            pass
    return app_name.strip().rstrip("/") or None


def _read_app_name(app_path: Path, renderer: BuildRenderer) -> str | None:
    try:
        data = read_config_with_conditionals(app_path, renderer, name_only=True)
    except ConditionalSyntaxError:
        raise
    except (BuildError, yaml.YAMLError):
        return None
    if not isinstance(data, Mapping):
        return None
    return _extract_app_name_from_mapping(data, app_path, renderer)


def extract_app_resource_name(
    staging_dir: Path, renderer: BuildRenderer
) -> str | None:
    """Return the rendered ``app.{json,yaml,yml}`` ``name``, if present."""
    names = {
        f: n
        for f in APP_CONFIG_FILENAMES
        if (p := staging_dir / f).is_file()
        and (n := _read_app_name(p, renderer))
    }
    if len(set(names.values())) > 1:
        raise BuildError(
            f"App configs declare conflicting 'name' values: {names}"
        )
    return next(iter(names.values()), None)


def _assert_app_name_invariant(
    data: Any, rel_path: Path, ctx: StagingContext
) -> None:
    raw = data.get("name") if isinstance(data, dict) else None
    rendered_name = (
        raw.strip().rstrip("/") or None if isinstance(raw, str) else None
    )
    if rendered_name == ctx.renderer.app_resource_name:
        return
    if rendered_name is None and any(
        f != rel_path.name and (ctx.staging_dir / f).is_file()
        for f in APP_CONFIG_FILENAMES
    ):
        return
    raise BuildError(
        f"{rel_path}: rendered app name {rendered_name!r} differs from "
        f"pre-pruning app name {ctx.renderer.app_resource_name!r}."
    )


def _prune_env_sections(
    prepared: ConfigMap, path: Path, renderer: BuildRenderer
) -> None:
    disabled_sections = {
        col
        for col, disabled in (
            (AGENTS_DIR, renderer.disabled_agents),
            (TOOLS_DIR, renderer.disabled_tools),
        )
        if disabled
    }
    if not disabled_sections:
        return
    for raw_k, raw_v in list(prepared.items()):
        rendered_k = (
            render_string_for_path(renderer, raw_k, path)
            if isinstance(raw_k, str)
            else raw_k
        )
        if isinstance(rendered_k, str) and rendered_k in disabled_sections:
            prepared[raw_k] = prune_env_section(
                raw_v, rendered_k, path, renderer
            )


def _prepare_env_json(
    data: Any, path: Path, rel_posix: str, ctx: StagingContext
) -> tuple[ConfigMap, bool]:
    if not isinstance(data, dict):
        raise BuildError(
            f"{path}: expected a JSON object at the top level, "
            f"got {type(data).__name__}."
        )
    prepared: ConfigMap = (
        merge_app_config(data, ctx.env_manifest.overrides, delete_none=False)
        if ctx.env_manifest.overrides
        else dict(data)
    )
    _prune_env_sections(prepared, path, ctx.renderer)
    env_changed = bool(ctx.env_manifest.overrides) or prepared != data
    if env_changed:
        record_provenance(
            ctx,
            rel_posix,
            f"manifests/envs/{ctx.environment}.yaml",
            ProvenanceKind.ENV,
        )
    return prepared, env_changed


def _record_config_provenance(
    ctx: StagingContext,
    rel_posix: str,
    *,
    has_tokens: bool,
    cond_kept: bool,
) -> None:
    src_path = f"core/{rel_posix}"
    if has_tokens:
        record_provenance(ctx, rel_posix, src_path, ProvenanceKind.TOKEN)
    if cond_kept:
        record_provenance(
            ctx, rel_posix, src_path, ProvenanceKind.CONDITIONAL_KEPT
        )


def _render_config_data_with_status(
    path: Path, data: Any, ctx: StagingContext
) -> RenderResult:
    try:
        return ctx.renderer.render_data_with_status(data)
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc


def _finish_resource_config(
    data: Any, rel_path: Path, ctx: StagingContext
) -> bool:
    assert_rendered_resource_not_disabled(
        data, rel_path, ctx.renderer, ctx.expected_resource_ids, ctx.channel
    )
    return is_resource_config_file(
        rel_path, AGENTS_DIR
    ) and prune_agent_config_refs(data, ctx.renderer)


def _read_utf8_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildError(f"{path}: cannot read UTF-8 text: {exc}") from exc


def _validate_data_modalities(node: Any, rel_path: Path) -> None:
    match node:
        case str():
            validate_modalities(node, rel_path)
        case Mapping():
            for val in node.values():
                _validate_data_modalities(val, rel_path)
        case list():
            for item in node:
                _validate_data_modalities(item, rel_path)


def _finalize_json_payload(
    rendered: Any,
    rel_path: Path,
    ctx: StagingContext,
    *,
    is_env: bool,
    has_tokens: bool,
    cond_kept: bool,
) -> tuple[Any, list[str], bool]:
    rel_posix = rel_path.as_posix()
    _record_config_provenance(
        ctx, rel_posix, has_tokens=has_tokens, cond_kept=cond_kept
    )
    refs_pruned = False
    app_modified = False
    if not is_env:
        refs_pruned = _finish_resource_config(rendered, rel_path, ctx)
        if rel_posix in APP_CONFIG_FILENAMES and isinstance(rendered, dict):
            _assert_app_name_invariant(rendered, rel_path, ctx)
            rendered, app_modified = finalize_app_config(
                rendered, rel_path.name, ctx
            )
    _validate_data_modalities(rendered, rel_path)
    check_dangling_pruned_refs(rendered, rel_path, ctx.renderer)
    warnings = (
        []
        if not is_env and is_openapi_schema_document(rendered)
        else collect_pruned_mentions(rendered, rel_path, ctx.renderer)
    )
    return rendered, warnings, refs_pruned or app_modified


def _render_json_file(path: Path, ctx: StagingContext) -> list[str]:
    rel_path = path.relative_to(ctx.staging_dir)
    rel_posix = rel_path.as_posix()
    is_env = rel_posix == ENV_JSON_FILENAME
    raw_data = read_json_strict(path)
    if is_env:
        prepared, env_changed = _prepare_env_json(
            raw_data, path, rel_posix, ctx
        )
    else:
        prepared, env_changed = raw_data, False
        record_expected_identity_if_dynamic(
            path,
            rel_path,
            _read_utf8_text(path),
            ctx.renderer,
            ctx.expected_resource_ids,
        )
    res = _render_config_data_with_status(path, prepared, ctx)
    rendered, warnings, post_modified = _finalize_json_payload(
        res.value,
        rel_path,
        ctx,
        is_env=is_env,
        has_tokens=res.tokens_substituted,
        cond_kept=res.cond_kept,
    )
    if not any(
        (env_changed, post_modified, res.value != prepared, res.cond_kept)
    ):
        return warnings
    try:
        payload = json.dumps(
            rendered, indent=2, allow_nan=False, ensure_ascii=False
        )
    except (TypeError, ValueError) as exc:
        raise BuildError(f"{rel_path}: cannot serialize JSON: {exc}") from exc
    path.write_text(payload + "\n", "utf-8")
    return warnings


def _render_text_file(path: Path, ctx: StagingContext) -> list[str]:
    rel_path = path.relative_to(ctx.staging_dir)
    rel_posix = rel_path.as_posix()
    raw_text = _read_utf8_text(path)
    is_global = rel_path == _GLOBAL_INSTRUCTION_FILE
    # Split around the identity placeholder so the verbatim identity block
    # is inserted after rendering and never parsed as template syntax.
    try:
        prepared, cond_kept = ctx.renderer.eval_conditional_blocks(raw_text)
        segments = (
            prepared.split(_IDENTITY_BLOCK_TOKEN) if is_global else [prepared]
        )
        parts = [ctx.renderer.substitute_tokens(part) for part in segments]
    except BuildError as exc:
        raise BuildError(f"{path}: {exc}") from exc
    has_tokens = len(parts) > 1 or parts != segments
    _record_config_provenance(
        ctx, rel_posix, has_tokens=has_tokens, cond_kept=cond_kept
    )
    template = _IDENTITY_BLOCK_TOKEN.join(parts)
    warnings = collect_pruned_mentions(template, rel_path, ctx.renderer)
    validate_modalities(template, rel_path)
    if is_global:
        id_block = build_identity_block(ctx.manifests, ctx.renderer.profile_id)
        template = (
            id_block.join(parts)
            if len(parts) > 1
            else f"{id_block}\n\n{template}"
        )
        record_provenance(
            ctx,
            rel_posix,
            f"manifests/profiles/{ctx.profile.profile_id}/identity.yaml",
            ProvenanceKind.MERGED,
        )
    elif template == raw_text:
        return warnings
    path.write_bytes(template.encode("utf-8"))
    return warnings


def _transform_yaml_data(
    path: Path,
    rel: Path,
    data: Any,
    ctx: StagingContext,
    *,
    needs_render: bool,
    cond_changed: bool,
    yaml_cond_kept: bool,
    is_app: bool,
) -> tuple[Any, bool]:
    rel_posix = rel.as_posix()
    data_changed = False
    tokens_substituted = False
    data_cond_kept = False
    if needs_render:
        res = _render_config_data_with_status(path, data, ctx)
        data_changed = res.value != data
        tokens_substituted = res.tokens_substituted
        data_cond_kept = res.cond_kept
        data = res.value
    _record_config_provenance(
        ctx,
        rel_posix,
        has_tokens=tokens_substituted,
        cond_kept=yaml_cond_kept or data_cond_kept,
    )
    modified = _finish_resource_config(data, rel, ctx)
    app_updated = False
    if is_app and isinstance(data, (dict, type(None))):
        _assert_app_name_invariant(data, rel, ctx)
        data, app_updated = finalize_app_config(
            data if data is not None else {}, rel.name, ctx
        )
    return data, any((cond_changed, data_changed, modified, app_updated))


def _render_yaml_file(path: Path, ctx: StagingContext) -> list[str]:
    text = _read_utf8_text(path)
    rel = path.relative_to(ctx.staging_dir)
    is_app = rel.as_posix() in APP_CONFIG_FILENAMES
    has_pruning = bool(
        ctx.renderer.disabled_agents or ctx.renderer.disabled_tools
    )
    # Double-quoted YAML scalars can spell template markers using escapes.
    needs_render = has_conditional_markers(text) or "@@" in text or "\\" in text
    if not any((needs_render, is_app, has_pruning)):
        parsed = read_yaml_text(path, text)
        if MODALITY_KIND in text:
            _validate_data_modalities(parsed, rel)
        return []
    record_expected_identity_if_dynamic(
        path, rel, text, ctx.renderer, ctx.expected_resource_ids
    )
    data, cond_changed, yaml_cond_kept = read_yaml_with_conditionals(
        path, text, ctx.renderer
    )
    data, changed = _transform_yaml_data(
        path,
        rel,
        data,
        ctx,
        needs_render=needs_render,
        cond_changed=cond_changed,
        yaml_cond_kept=yaml_cond_kept,
        is_app=is_app,
    )
    _validate_data_modalities(data, rel)
    check_dangling_pruned_refs(data, rel, ctx.renderer)
    warnings = (
        []
        if is_openapi_schema_document(data)
        else collect_pruned_mentions(data, rel, ctx.renderer)
    )
    if changed:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True), "utf-8"
        )
    return warnings


def _render_extensionless_openapi(path: Path, ctx: StagingContext) -> bool:
    try:
        text = path.read_text("utf-8")
        stripped = text.lstrip()
        is_json = stripped.startswith("{") and not stripped.startswith("{@")
        data = (
            json.loads(text)
            if is_json
            else read_yaml_with_conditionals(path, text, ctx.renderer)[0]
        )
    except ConditionalSyntaxError:
        raise
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
        return False
    if not is_openapi_schema_document(data):
        return False
    (_render_json_file if is_json else _render_yaml_file)(path, ctx)
    return True


def _check_unrendered_tokens(path: Path) -> None:
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeDecodeError):
        return
    hint = (
        " (if this is an extensionless OpenAPI schema, verify YAML/JSON "
        "syntax and quote @@...@@ scalars)"
        if not path.suffix
        else ""
    )
    for label, found in (
        ("Unresolved token(s)", find_dangling_tokens(text)),
        ("Unrendered conditional tag(s)", find_unrendered_conditionals(text)),
    ):
        if found:
            raise BuildError(
                f"{path}: {label} in unrendered file: "
                + ", ".join(sorted(set(found)))
                + hint
            )


def render_single_file(path: Path, ctx: StagingContext) -> list[str]:
    """Render one staged file in place and return any mention warnings."""
    match path.suffix.lower():
        case ".json":
            return _render_json_file(path, ctx)
        case s if s in _TEXT_EXTENSIONS:
            return _render_text_file(path, ctx)
        case s if s in YAML_EXTENSIONS:
            return _render_yaml_file(path, ctx)
        case ".py":
            return []
        case "" if _render_extensionless_openapi(path, ctx):
            return []
        case _:
            _check_unrendered_tokens(path)
    return []
