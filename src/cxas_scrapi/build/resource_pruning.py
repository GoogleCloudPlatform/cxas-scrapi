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

from cxas_scrapi.build.resource_identity import (
    DISPLAY_NAME_KEYS,
    ResourceIdentity,
    collect_raw_identity_ids,
    read_config_data,
    read_entry_identities,
    render_string_for_path,
    resolve_identity_key,
)
from cxas_scrapi.build.template_engine import (
    BuildRenderer,
    matches_resource_ref,
)
from cxas_scrapi.build.tokens import BuildError
from cxas_scrapi.core.app_tree import is_openapi_schema_file
from cxas_scrapi.utils.yaml_utils import CONFIG_EXTENSIONS

if TYPE_CHECKING:
    from pathlib import Path

    from cxas_scrapi.build.context import ConfigMap

__all__ = [
    "AGENT_PRUNE_MARKERS",
    "PruneResult",
    "prune_agent_config_refs",
    "prune_env_section",
    "prune_resource_dir",
    "validate_entry_agent",
]

_CHILD_AGENT_LIST_KEYS = ("childAgents", "child_agents")
_TRANSFER_RULE_KEYS = (
    ("transferRules", "childAgent"),
    ("transfer_rules", "child_agent"),
)
_TOOLSET_LIST_KEY = "toolsets"
_TOOLSET_TOOL_ID_KEYS = ("toolIds", "tool_ids")
_TOOLSETS_DIRNAME = "toolsets"
AGENT_PRUNE_MARKERS = (
    "tools",
    _TOOLSET_LIST_KEY,
    *_CHILD_AGENT_LIST_KEYS,
    *(k for k, _ in _TRANSFER_RULE_KEYS),
)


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
    cfg_path: Path | None
    matched_disabled: frozenset[str]
    all_ids: set[str]
    surviving_ids: set[str]
    expected_identity: ResourceIdentity | None


def _entry_id_and_config(entry: Path) -> tuple[str, Path | None]:
    if entry.is_file():
        return entry.stem, entry
    cfg = next(
        (
            c
            for s in CONFIG_EXTENSIONS
            if (c := entry / f"{entry.name}{s}").is_file()
        ),
        None,
    )
    return entry.name, cfg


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
    entry: Path,
    disabled_set: frozenset[str],
    col: str,
    renderer: BuildRenderer,
) -> _InspectedResource:
    entry_id, cfg = _entry_id_and_config(entry)
    app_name = renderer.app_resource_name
    raw_ids: set[str] = {entry_id}
    if cfg is None:
        matched = _matched_disabled_entries(
            frozenset(raw_ids), disabled_set, col, app_name
        )
        return _InspectedResource(
            entry, entry_id, None, matched, raw_ids, set(), None
        )
    raw_ids.update(_read_raw_identity_ids(cfg, col))
    raw_matched = _matched_disabled_entries(
        frozenset(raw_ids), disabled_set, col, app_name
    )
    r_ids, ident = read_entry_identities(
        cfg, renderer, col, allow_token_error=bool(raw_matched)
    )
    all_ids = raw_ids | r_ids
    matched = raw_matched | _matched_disabled_entries(
        frozenset(all_ids), disabled_set, col, app_name
    )
    return _InspectedResource(
        entry, entry_id, cfg, matched, all_ids, {entry_id} | r_ids, ident
    )


def _apply_resource_outcome(
    info: _InspectedResource,
    staging_dir: Path,
    disabled_ids: set[str],
    removed_ids: set[str],
    surviving: set[str],
    expected_ids: dict[Path, ResourceIdentity],
) -> None:
    if info.matched_disabled:
        disabled_ids.update(info.all_ids)
        removed_ids.add(info.entry_id)
        if info.entry.is_dir():
            shutil.rmtree(info.entry)
        else:
            info.entry.unlink()
        return
    if info.cfg_path is None:
        return
    surviving.update(info.surviving_ids)
    if info.expected_identity is not None:
        rel = info.cfg_path.relative_to(staging_dir)
        expected_ids[rel] = info.expected_identity


def _is_resource_candidate(entry: Path) -> bool:
    if entry.name.startswith("."):
        return False
    return entry.is_dir() or (
        entry.is_file()
        and entry.suffix in CONFIG_EXTENSIONS
        and bool(entry.stem)
        # Flat OpenAPI schemas are referenced files, not resources.
        and not is_openapi_schema_file(entry, yaml12=True)
    )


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
    for entry in sorted(toolsets_dir.iterdir()):
        if not _is_resource_candidate(entry):
            continue
        entry_id, cfg = _entry_id_and_config(entry)
        ids.add(entry_id)
        if cfg is not None:
            ids.update(_read_raw_identity_ids(cfg, _TOOLSETS_DIRNAME))
    return frozenset(ids)


def _unmatched_disabled_error(
    staging_dir: Path,
    col: str,
    unmatched: list[str],
    app_resource_name: str | None,
) -> BuildError:
    hint = ""
    if col == "tools":
        ts_ids = _collect_toolset_ids(staging_dir)
        if ts_ids and any(
            matches_resource_ref(
                entry, ts_ids, c, app_resource_name=app_resource_name
            )
            for entry in unmatched
            for c in (_TOOLSETS_DIRNAME, "tools")
        ):
            hint = (
                " Note: 'disabled_tools' only matches entries under "
                "'tools/' (not 'toolsets/')."
            )
    noun = "entry" if len(unmatched) == 1 else "entries"
    return BuildError(
        f"disabled_{col} contains unmatched {noun} not found under "
        f"'{col}/': {unmatched}.{hint}"
    )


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
    res_dir = staging_dir / col
    if not res_dir.exists():
        raise _unmatched_disabled_error(
            staging_dir, col, sorted(disabled), renderer.app_resource_name
        )
    dis_set = frozenset(disabled)
    owners: dict[str, str] = {}
    candidates = sorted(
        p for p in res_dir.iterdir() if _is_resource_candidate(p)
    )
    inspected = [
        _inspect_resource_entry(entry, dis_set, col, renderer)
        for entry in candidates
    ]
    for info in inspected:
        _record_owner_ids(info.entry.name, info.all_ids, owners, col)
    matched_disabled = {
        entry for info in inspected for entry in info.matched_disabled
    }
    if unmatched := sorted(disabled - matched_disabled):
        raise _unmatched_disabled_error(
            staging_dir, col, unmatched, renderer.app_resource_name
        )
    disabled_ids: set[str] = set()
    removed_ids: set[str] = set()
    surviving: set[str] = set()
    for info in inspected:
        _apply_resource_outcome(
            info,
            staging_dir,
            disabled_ids,
            removed_ids,
            surviving,
            expected_ids,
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
) -> None:
    """Ensure channel ``entry_agent`` is enabled and exists among survivors."""
    if not entry:
        return
    if matches_resource_ref(
        entry, dis, "agents", app_resource_name=app_resource_name
    ):
        reason = "cannot also be in disabled_agents."
    elif not matches_resource_ref(
        entry, surv, "agents", app_resource_name=app_resource_name
    ):
        reason = "does not match any surviving agent under 'agents/'."
    else:
        return
    raise BuildError(f"Channel '{ch}' entry_agent '{entry}' {reason}")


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
            for key in (*DISPLAY_NAME_KEYS, "name")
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
                    "agents",
                    app_resource_name=app_resource_name,
                )
            )
        ]
        if len(kept) != len(rules):
            data[key] = kept
            return True
    return False


def _prune_toolset_entry(
    entry: ConfigMap,
    disabled_tools: frozenset[str],
    app_resource_name: str | None,
) -> tuple[bool, bool]:
    changed = False
    for key in _TOOLSET_TOOL_ID_KEYS:
        raw_ids = entry.get(key)
        if not isinstance(raw_ids, list) or not raw_ids:
            continue
        filtered = [
            item
            for item in raw_ids
            if not _ref_is_disabled(
                item, disabled_tools, "tools", app_resource_name
            )
        ]
        if len(filtered) == len(raw_ids):
            continue
        # Empty repeated tool_ids in proto3 is indistinguishable from unset
        # (exposing every tool in the toolset), so drop the entry instead.
        if not filtered:
            return True, True
        entry[key] = filtered
        changed = True
    return changed, False


def _prune_agent_toolsets(
    data: ConfigMap,
    disabled_tools: frozenset[str],
    app_resource_name: str | None,
) -> bool:
    toolsets = data.get(_TOOLSET_LIST_KEY)
    if not disabled_tools or not isinstance(toolsets, list):
        return False
    kept = []
    changed = False
    for entry in toolsets:
        entry_changed, drop_entry = (
            _prune_toolset_entry(entry, disabled_tools, app_resource_name)
            if isinstance(entry, dict)
            else (False, False)
        )
        changed |= entry_changed
        if not drop_entry:
            kept.append(entry)
    if changed:
        data[_TOOLSET_LIST_KEY] = kept
    return changed


def prune_agent_config_refs(data: Any, renderer: BuildRenderer) -> bool:
    """Remove disabled child-agent, transfer-rule, tool, and toolset refs."""
    if isinstance(data, dict):
        dis_a = renderer.disabled_agents
        app_name = renderer.app_resource_name
        changed = [
            *(
                _prune_mapping_key(data, k, dis_a, "agents", app_name)
                for k in _CHILD_AGENT_LIST_KEYS
            ),
            *(
                _prune_transfer_rules(data, k, child_k, dis_a, app_name)
                for k, child_k in _TRANSFER_RULE_KEYS
            ),
            _prune_mapping_key(
                data,
                "tools",
                renderer.disabled_tools,
                "tools",
                app_name,
                allow_dict=True,
            ),
            _prune_agent_toolsets(data, renderer.disabled_tools, app_name),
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


def _any_rendered_id_disabled(
    id_vals: list[Any],
    disabled: frozenset[str],
    col: str,
    path: Path,
    renderer: BuildRenderer,
) -> bool:
    first_err: BuildError | None = None
    for val in id_vals:
        try:
            if _env_key_disabled(val, disabled, col, path, renderer):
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
        app_name = renderer.app_resource_name
        id_vals = [
            val
            for k, val in item.items()
            if resolve_identity_key(k, path, renderer) is not None
        ]
        raw_match = any(
            matches_resource_ref(v, disabled, col, app_resource_name=app_name)
            for v in id_vals
        )
        return raw_match or _any_rendered_id_disabled(
            id_vals, disabled, col, path, renderer
        )
    return _env_key_disabled(item, disabled, col, path, renderer)


def prune_env_section(
    raw_v: Any, col: str, path: Path, renderer: BuildRenderer
) -> Any:
    """Prune disabled resource entries from an ``environment.json`` section."""
    disabled = (
        renderer.disabled_agents if col == "agents" else renderer.disabled_tools
    )
    match raw_v:
        case dict():
            return {
                k: v
                for k, v in raw_v.items()
                if not _env_key_disabled(k, disabled, col, path, renderer)
            }
        case list():
            return [
                item
                for item in raw_v
                if not _env_item_disabled(item, disabled, col, path, renderer)
            ]
        case _:
            return raw_v
