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

"""Disabled-resource directory and reference pruning for ``cxas build``."""

from __future__ import annotations

import contextlib
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import yaml

from cxas_scrapi.build.config_io import read_config_data
from cxas_scrapi.build.resource_identity import (
    RESOURCE_ID_KEYS,
    ResourceIdentity,
    collect_raw_identity_ids,
    read_entry_identities,
    render_string_for_path,
    resolve_identity_key,
)
from cxas_scrapi.build.template_engine import (
    AGENTS_DIR,
    TOOLS_DIR,
    BuildRenderer,
    matches_resource_ref,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.app_tree import is_openapi_schema_file
from cxas_scrapi.utils.yaml_utils import CONFIG_EXTENSIONS

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cxas_scrapi.build.context import ConfigMap

__all__ = [
    "CHILD_AGENT_KEYS",
    "CHILD_AGENT_LIST_KEYS",
    "PruneResult",
    "iter_resource_entries",
    "prune_agent_config_refs",
    "prune_env_section",
    "prune_resource_dir",
    "validate_entry_agent",
]

CHILD_AGENT_KEYS = ("childAgent", "child_agent")
CHILD_AGENT_LIST_KEYS = ("childAgents", "child_agents")
_TRANSFER_RULE_KEYS = tuple(
    zip(("transferRules", "transfer_rules"), CHILD_AGENT_KEYS, strict=True)
)
_TOOLSETS_DIRNAME = "toolsets"


@dataclass(frozen=True)
class PruneResult:
    """Outcome of pruning one resource collection directory."""

    disabled_ids: frozenset[str] = frozenset()
    removed_ids: frozenset[str] = frozenset()
    surviving_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _InspectedResource:
    entry: Path
    entry_id: str
    cfg_path: Path
    matched_disabled: frozenset[str]
    all_ids: set[str]
    surviving_ids: set[str]
    expected_identity: ResourceIdentity | None


def _manifest_rank(cfg: Path, col_dir: Path) -> tuple[int, bool, bool, str]:
    ext = cfg.suffix.lower()
    return (
        CONFIG_EXTENSIONS.index(ext),
        cfg.suffix != ext,
        cfg.parent == col_dir,
        cfg.name,
    )


def _find_entry_config(entry: Path) -> Path | None:
    """Return the manifest inside resource directory ``entry``, if any."""
    candidates = [
        c
        for c in entry.iterdir()
        if c.stem == entry.name
        and c.suffix.lower() in CONFIG_EXTENSIONS
        and c.is_file()
    ]
    return (
        min(candidates, key=lambda c: _manifest_rank(c, entry.parent))
        if candidates
        else None
    )


def _entry_id_and_config(entry: Path) -> tuple[str, Path | None]:
    if entry.is_file():
        return entry.stem, entry
    return entry.name, _find_entry_config(entry)


def _read_raw_identity_ids(cfg: Path, col: str) -> set[str]:
    with contextlib.suppress(BuildError, yaml.YAMLError):
        raw_data = read_config_data(cfg)
        if isinstance(raw_data, dict):
            return collect_raw_identity_ids(raw_data, col)
    return set()


def _matched_disabled_entries(
    entry_ids: frozenset[str],
    disabled_set: frozenset[str],
    col: str,
    app_resource_name: str | None,
) -> frozenset[str]:
    matched: set[str] = set()
    for disabled_entry in disabled_set:
        direct = matches_resource_ref(
            disabled_entry,
            entry_ids,
            col,
            app_resource_name=app_resource_name,
        )
        reverse = any(
            matches_resource_ref(
                ident,
                frozenset({disabled_entry}),
                col,
                app_resource_name=app_resource_name,
            )
            for ident in entry_ids
        )
        if direct or reverse:
            matched.add(disabled_entry)
    return frozenset(matched)


def _inspect_resource_entry(
    res_dir: Path,
    entry_id: str,
    cfg: Path,
    disabled_set: frozenset[str],
    col: str,
    renderer: BuildRenderer,
) -> _InspectedResource | None:
    app_name = renderer.app_resource_name
    raw_ids: set[str] = {entry_id}
    is_flat = cfg.parent == res_dir
    entry = cfg if is_flat else res_dir / entry_id
    raw_ids.update(_read_raw_identity_ids(cfg, col))
    raw_matched = _matched_disabled_entries(
        frozenset(raw_ids), disabled_set, col, app_name
    )
    entry_ident = read_entry_identities(
        cfg, renderer, col, allow_token_error=bool(raw_matched)
    )
    if entry_ident is None:
        return None
    r_ids, ident = entry_ident
    if ident is None:
        all_ids, matched, surviving = raw_ids, raw_matched, set()
    else:
        all_ids = {entry_id} | r_ids
        matched = _matched_disabled_entries(
            frozenset(all_ids), disabled_set, col, app_name
        )
        surviving = all_ids
    return _InspectedResource(
        entry, entry_id, cfg, matched, all_ids, surviving, ident
    )


def _is_resource_candidate(entry: Path) -> bool:
    if entry.name.startswith("."):
        return False
    return entry.is_dir() or (
        entry.is_file()
        and entry.suffix.lower() in CONFIG_EXTENSIONS
        and bool(entry.stem)
        # Flat OpenAPI schemas are referenced files, not resources.
        and not is_openapi_schema_file(entry, yaml12=True)
    )


def _raw_resource_entries(col_dir: Path) -> Iterator[tuple[str, Path]]:
    for entry in sorted(col_dir.iterdir()):
        if _is_resource_candidate(entry):
            entry_id, cfg = _entry_id_and_config(entry)
            if cfg is not None:
                yield entry_id, cfg


def iter_resource_entries(
    col_dir: Path, *, unique_stems: bool = False
) -> Iterator[tuple[str, Path]]:
    """Yield ``(entry_id, config_path)`` for each manifest in ``col_dir``.

    Matches config extensions case-insensitively (unlike
    ``core.app_tree.iter_category_manifests``) and filters dotfiles,
    manifestless subdirectories, and flat OpenAPI schemas.

    When ``unique_stems=False`` (default, used by pruning), yields every
    matching manifest so duplicate flat stems (for example ``bar.json`` and
    ``bar.yaml``) fail closed with an ambiguity error instead of silently
    leaving shadowed files orphaned on disk. When ``unique_stems=True``,
    yields only the highest-precedence manifest per stem via
    ``_manifest_rank``.
    """
    entries = _raw_resource_entries(col_dir)
    if not unique_stems:
        return entries
    best: dict[str, tuple[tuple[int, bool, bool, str], Path]] = {}
    for entry_id, cfg in entries:
        rank = _manifest_rank(cfg, col_dir)
        prev = best.get(entry_id)
        if prev is None or rank < prev[0]:
            best[entry_id] = (rank, cfg)
    return ((entry_id, cfg) for entry_id, (_, cfg) in best.items())


def _record_owner_ids(
    entry_name: str, ids: set[str], owners: dict[str, str], col: str
) -> None:
    for ident in sorted(ids):
        if "@@" in ident or "{@" in ident:
            continue
        prev = owners.get(ident)
        if prev is not None and prev != entry_name:
            raise BuildError(
                f"Ambiguous {col} identifier '{ident}' is shared by "
                f"'{prev}' and '{entry_name}'; resource folder names, "
                f"names, and displayNames must be unique within '{col}/'."
            )
        owners[ident] = entry_name


def _collect_toolset_ids(staging_dir: Path) -> frozenset[str]:
    toolsets_dir = staging_dir / _TOOLSETS_DIRNAME
    if not toolsets_dir.is_dir():
        return frozenset()
    ids: set[str] = set()
    for entry_id, cfg in iter_resource_entries(toolsets_dir):
        ids.add(entry_id)
        ids.update(_read_raw_identity_ids(cfg, _TOOLSETS_DIRNAME))
    return frozenset(ids)


def _unmatched_disabled_error(
    staging_dir: Path,
    col: str,
    unmatched: list[str],
    app_resource_name: str | None,
) -> BuildError:
    hint = ""
    if col == TOOLS_DIR:
        ts_ids = _collect_toolset_ids(staging_dir)
        if ts_ids and any(
            matches_resource_ref(
                entry, ts_ids, c, app_resource_name=app_resource_name
            )
            for entry in unmatched
            for c in (_TOOLSETS_DIRNAME, TOOLS_DIR)
        ):
            hint = (
                f" Note: 'disabled_{TOOLS_DIR}' only matches entries under "
                f"'{TOOLS_DIR}/' (not '{_TOOLSETS_DIRNAME}/')."
            )
    noun = "entry" if len(unmatched) == 1 else "entries"
    return BuildError(
        f"disabled_{col} contains unmatched {noun} not found under "
        f"'{col}/': {unmatched}.{hint}"
    )


def _inspect_collection(
    staging_dir: Path,
    disabled: set[str],
    col: str,
    renderer: BuildRenderer,
) -> tuple[list[_InspectedResource], list[tuple[Path, _InspectedResource]]]:
    res_dir = staging_dir / col
    if not res_dir.is_dir():
        raise _unmatched_disabled_error(
            staging_dir, col, sorted(disabled), renderer.app_resource_name
        )
    dis_set = frozenset(disabled)
    owners: dict[str, str] = {}
    removed: list[_InspectedResource] = []
    kept: list[tuple[Path, _InspectedResource]] = []
    matched: set[str] = set()
    entries = [
        info
        for entry_id, cfg in iter_resource_entries(res_dir)
        if (
            info := _inspect_resource_entry(
                res_dir, entry_id, cfg, dis_set, col, renderer
            )
        )
        is not None
    ]
    for info in entries:
        _record_owner_ids(info.entry.name, info.all_ids, owners, col)
        matched.update(info.matched_disabled)
        if info.matched_disabled:
            removed.append(info)
        else:
            kept.append((info.cfg_path, info))
    if unmatched := sorted(disabled - matched):
        raise _unmatched_disabled_error(
            staging_dir, col, unmatched, renderer.app_resource_name
        )
    return removed, kept


def prune_resource_dir(
    staging_dir: Path,
    disabled: set[str],
    col: str,
    renderer: BuildRenderer,
    expected_ids: dict[Path, ResourceIdentity],
) -> PruneResult:
    """Prune disabled resource entries under ``staging_dir / col``."""
    if not disabled:
        return PruneResult()
    removed, kept = _inspect_collection(staging_dir, disabled, col, renderer)
    disabled_ids: set[str] = set()
    removed_ids: set[str] = set()
    surviving: set[str] = set()
    for info in removed:
        disabled_ids.update(info.all_ids)
        removed_ids.add(info.entry_id)
        if info.entry.is_dir():
            shutil.rmtree(info.entry)
        else:
            info.entry.unlink()
    for cfg_path, info in kept:
        surviving.update(info.surviving_ids)
        if info.expected_identity is not None:
            expected_ids[cfg_path.relative_to(staging_dir)] = (
                info.expected_identity
            )
    return PruneResult(
        disabled_ids=frozenset(disabled_ids),
        removed_ids=frozenset(removed_ids),
        surviving_ids=frozenset(surviving),
    )


def validate_entry_agent(
    entry: str | None,
    ch: str,
    dis: frozenset[str],
    surv: frozenset[str],
    *,
    app_resource_name: str | None = None,
    subject: str | None = None,
) -> None:
    """Ensure ``entry`` is enabled and exists among surviving agents."""
    if not entry:
        return
    if matches_resource_ref(
        entry, dis, AGENTS_DIR, app_resource_name=app_resource_name
    ):
        reason = "is disabled (cannot also be in disabled_agents)"
    elif not matches_resource_ref(
        entry, surv, AGENTS_DIR, app_resource_name=app_resource_name
    ):
        reason = f"does not match any surviving agent under '{AGENTS_DIR}/'"
    else:
        return
    if subject is not None:
        raise BuildError(f"{subject} '{entry}' {reason} for channel '{ch}'.")
    raise BuildError(f"Channel '{ch}' entry_agent '{entry}' {reason}.")


def _ref_is_disabled(
    item: Any,
    disabled: frozenset[str],
    collection: str,
    app_resource_name: str | None,
) -> bool:
    if isinstance(item, dict):
        return any(
            matches_resource_ref(
                item.get(key),
                disabled,
                collection,
                app_resource_name=app_resource_name,
            )
            for key in RESOURCE_ID_KEYS
        )
    return matches_resource_ref(
        item, disabled, collection, app_resource_name=app_resource_name
    )


def _prune_mapping_key(
    data: ConfigMap,
    key: str,
    disabled: frozenset[str],
    collection: str,
    app_resource_name: str | None,
    *,
    allow_dict: bool = False,
) -> bool:
    value = data.get(key)
    if isinstance(value, list):
        filtered: Any = [
            item
            for item in value
            if not _ref_is_disabled(
                item, disabled, collection, app_resource_name
            )
        ]
    elif allow_dict and isinstance(value, dict):
        filtered = {
            k: v
            for k, v in value.items()
            if not matches_resource_ref(
                k, disabled, collection, app_resource_name=app_resource_name
            )
        }
    else:
        return False
    if len(filtered) == len(value):
        return False
    data[key] = filtered
    return True


def _prune_transfer_rules(
    data: ConfigMap,
    key: str,
    child_key: str,
    disabled: frozenset[str],
    app_resource_name: str | None,
) -> bool:
    rules = data.get(key)
    if isinstance(rules, list):
        kept = [
            r
            for r in rules
            if not (
                isinstance(r, dict)
                and matches_resource_ref(
                    r.get(child_key),
                    disabled,
                    AGENTS_DIR,
                    app_resource_name=app_resource_name,
                )
            )
        ]
        if len(kept) != len(rules):
            data[key] = kept
            return True
    return False


def prune_agent_config_refs(data: Any, renderer: BuildRenderer) -> bool:
    """Remove disabled child-agent, transfer-rule, and tool refs."""
    if isinstance(data, dict):
        dis_a = renderer.disabled_agents
        app_name = renderer.app_resource_name
        changed = [
            *(
                _prune_mapping_key(data, k, dis_a, AGENTS_DIR, app_name)
                for k in CHILD_AGENT_LIST_KEYS
            ),
            *(
                _prune_transfer_rules(data, k, child_k, dis_a, app_name)
                for k, child_k in _TRANSFER_RULE_KEYS
            ),
            _prune_mapping_key(
                data,
                TOOLS_DIR,
                renderer.disabled_tools,
                TOOLS_DIR,
                app_name,
                allow_dict=True,
            ),
        ]
        return any(changed)
    return False


def _env_key_disabled(
    key: Any,
    disabled: frozenset[str],
    col: str,
    path: Path,
    renderer: BuildRenderer,
) -> bool:
    app_name = renderer.app_resource_name
    matched = matches_resource_ref(
        key, disabled, col, app_resource_name=app_name
    )
    if not matched and isinstance(key, str):
        rendered = render_string_for_path(renderer, key, path)
        matched = matches_resource_ref(
            rendered, disabled, col, app_resource_name=app_name
        )
    return matched


def _env_dict_disabled(
    item: dict[Any, Any],
    disabled: frozenset[str],
    col: str,
    path: Path,
    renderer: BuildRenderer,
) -> bool:
    first_err: BuildError | None = None
    for k, val in sorted(
        item.items(), key=lambda kv: kv[0] not in RESOURCE_ID_KEYS
    ):
        try:
            if (
                k in RESOURCE_ID_KEYS
                or resolve_identity_key(k, path, renderer) is not None
            ) and _env_key_disabled(val, disabled, col, path, renderer):
                return True
        except BuildError as exc:
            first_err = first_err or exc
    if first_err is not None:
        raise first_err
    return False


def _env_item_disabled(
    item: Any,
    disabled: frozenset[str],
    col: str,
    path: Path,
    renderer: BuildRenderer,
) -> bool:
    if isinstance(item, dict):
        return _env_dict_disabled(item, disabled, col, path, renderer)
    return _env_key_disabled(item, disabled, col, path, renderer)


def prune_env_section(
    raw_v: Any, col: str, path: Path, renderer: BuildRenderer
) -> Any:
    """Prune disabled resource entries from an ``environment.json`` section."""
    disabled = (
        renderer.disabled_agents
        if col == AGENTS_DIR
        else renderer.disabled_tools
    )
    if isinstance(raw_v, dict):
        return {
            k: v
            for k, v in raw_v.items()
            if not _env_key_disabled(k, disabled, col, path, renderer)
        }
    if isinstance(raw_v, list):
        return [
            item
            for item in raw_v
            if not _env_item_disabled(item, disabled, col, path, renderer)
        ]
    return raw_v
