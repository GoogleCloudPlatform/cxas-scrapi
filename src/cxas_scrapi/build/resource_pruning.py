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
    assert_rendered_resource_not_disabled,
    collect_raw_identity_ids,
    is_resource_config_file,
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
    "ResourceIdentity",
    "assert_rendered_resource_not_disabled",
    "is_resource_config_file",
    "prune_agent_config_refs",
    "prune_env_section",
    "prune_resource_dir",
    "read_config_data",
    "validate_entry_agent",
]

_CHILD_AGENT_LIST_KEYS = ("childAgents", "child_agents")
_TRANSFER_RULE_KEYS = (
    ("transferRules", "childAgent"),
    ("transfer_rules", "child_agent"),
)
AGENT_PRUNE_MARKERS = (
    "tools",
    *_CHILD_AGENT_LIST_KEYS,
    *(k for k, _ in _TRANSFER_RULE_KEYS),
)


@dataclass(frozen=True)
class _InspectedResource:
    entry: Path
    cfg_path: Path | None
    matched: bool
    all_ids: set[str]
    surviving_ids: set[str]
    expected_identity: ResourceIdentity | None


def _any_disabled_match(
    entry_ids: frozenset[str], disabled_set: frozenset[str], col: str
) -> bool:
    matched_entry = any(
        matches_resource_ref(i, disabled_set, col) for i in entry_ids
    )
    return matched_entry or any(
        matches_resource_ref(r, entry_ids, col) for r in disabled_set
    )


def _inspect_resource_entry(
    entry: Path,
    disabled_set: frozenset[str],
    col: str,
    renderer: BuildRenderer,
) -> _InspectedResource:
    if entry.is_file():
        entry_id, cfg = entry.stem, entry
    else:
        entry_id = entry.name
        cfg = next(
            (
                c
                for s in CONFIG_EXTENSIONS
                if (c := entry / f"{entry.name}{s}").is_file()
            ),
            None,
        )
    raw_ids: set[str] = {entry_id}
    if cfg is None:
        m = _any_disabled_match(frozenset(raw_ids), disabled_set, col)
        return _InspectedResource(entry, None, m, raw_ids, set(), None)
    with contextlib.suppress(BuildError, yaml.YAMLError):
        raw_data = read_config_data(cfg)
        if isinstance(raw_data, dict):
            raw_ids.update(collect_raw_identity_ids(raw_data, col))
    m_raw = _any_disabled_match(frozenset(raw_ids), disabled_set, col)
    r_ids, ident = read_entry_identities(
        cfg, renderer, col, allow_token_error=m_raw
    )
    all_ids = raw_ids | r_ids
    m = m_raw or _any_disabled_match(frozenset(all_ids), disabled_set, col)
    return _InspectedResource(entry, cfg, m, all_ids, {entry_id} | r_ids, ident)


def _apply_resource_outcome(
    info: _InspectedResource,
    staging_dir: Path,
    pruned: set[str],
    surviving: set[str],
    expected_ids: dict[Path, ResourceIdentity],
) -> None:
    if info.matched:
        pruned.update(info.all_ids)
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


def prune_resource_dir(
    staging_dir: Path,
    disabled: set[str],
    col: str,
    renderer: BuildRenderer,
    expected_ids: dict[Path, ResourceIdentity],
) -> tuple[frozenset[str], frozenset[str]]:
    """Prune disabled resource entries under ``staging_dir / col``."""
    res_dir = staging_dir / col
    pruned, surviving = set(disabled), set()
    if not res_dir.exists():
        return frozenset(pruned), frozenset(surviving)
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
    for info in inspected:
        _apply_resource_outcome(
            info, staging_dir, pruned, surviving, expected_ids
        )
    return frozenset(pruned), frozenset(surviving)


def validate_entry_agent(
    entry: str | None, ch: str, dis: frozenset[str], surv: frozenset[str]
) -> None:
    """Ensure channel ``entry_agent`` is enabled and exists among survivors."""
    if not entry:
        return
    if matches_resource_ref(entry, dis, "agents"):
        reason = "cannot also be in disabled_agents."
    elif not matches_resource_ref(entry, surv, "agents"):
        reason = "does not match any surviving agent under 'agents/'."
    else:
        return
    raise BuildError(f"Channel '{ch}' entry_agent '{entry}' {reason}")


def _ref_is_disabled(
    item: Any, disabled: frozenset[str], collection: str
) -> bool:
    if isinstance(item, dict):
        return any(
            matches_resource_ref(item.get(key), disabled, collection)
            for key in (*DISPLAY_NAME_KEYS, "name")
        )
    return matches_resource_ref(item, disabled, collection)


def _prune_mapping_key(
    data: ConfigMap,
    key: str,
    disabled: frozenset[str],
    collection: str,
    *,
    allow_dict: bool = False,
) -> bool:
    value = data.get(key)
    if isinstance(value, list):
        filtered: Any = [
            item
            for item in value
            if not _ref_is_disabled(item, disabled, collection)
        ]
    elif allow_dict and isinstance(value, dict):
        filtered = {
            k: v
            for k, v in value.items()
            if not matches_resource_ref(k, disabled, collection)
        }
    else:
        return False
    if len(filtered) == len(value):
        return False
    data[key] = filtered
    return True


def _prune_transfer_rules(
    data: ConfigMap, key: str, child_key: str, disabled: frozenset[str]
) -> bool:
    rules = data.get(key)
    if isinstance(rules, list):
        kept = [
            r
            for r in rules
            if not (
                isinstance(r, dict)
                and matches_resource_ref(r.get(child_key), disabled, "agents")
            )
        ]
        if len(kept) != len(rules):
            data[key] = kept
            return True
    return False


def prune_agent_config_refs(data: Any, renderer: BuildRenderer) -> bool:
    """Remove disabled child-agent, transfer-rule, and tool refs in place."""
    if isinstance(data, dict):
        dis_a = renderer.disabled_agents
        changed = [
            _prune_mapping_key(data, k, dis_a, "agents")
            for k in _CHILD_AGENT_LIST_KEYS
        ]
        changed.extend(
            _prune_transfer_rules(data, k, child_k, dis_a)
            for k, child_k in _TRANSFER_RULE_KEYS
        )
        changed.append(
            _prune_mapping_key(
                data, "tools", renderer.disabled_tools, "tools", allow_dict=True
            )
        )
        return any(changed)
    return False


def _env_key_disabled(
    key: Any,
    disabled: frozenset[str],
    col: str,
    path: Path,
    renderer: BuildRenderer,
) -> bool:
    matched = matches_resource_ref(key, disabled, col)
    if not matched and isinstance(key, str):
        rendered = render_string_for_path(renderer, key, path)
        matched = matches_resource_ref(rendered, disabled, col)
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
        id_vals = [
            val
            for k, val in item.items()
            if resolve_identity_key(k, path, renderer) is not None
        ]
        raw_match = any(matches_resource_ref(v, disabled, col) for v in id_vals)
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
