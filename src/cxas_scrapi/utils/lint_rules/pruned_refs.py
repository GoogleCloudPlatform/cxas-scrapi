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

"""P004 pruned-resource reference traversal and app text helpers."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from cxas_scrapi.build.template_engine import matches_resource_ref
from cxas_scrapi.utils.app_layout import (
    AGENTS_DIRNAME,
    CHILD_AGENT_LIST_KEYS,
    ENV_JSON_FILENAME,
    RESOURCE_ID_KEYS,
    ROOT_AGENT_KEYS,
    TOOLS_DIRNAME,
    TRANSFER_RULE_KEYS,
    find_app_config,
    get_field,
)
from cxas_scrapi.utils.yaml_utils import (
    CONFIG_EXTENSIONS,
    TOOL_NAME_CONTAINERS,
    iter_category_manifests,
    load_config_dict,
)

_TEXT_SUFFIXES = (".txt", ".json", ".yaml", ".yml", ".py")
# Build metadata written by `cxas build`; never pushed (not an archive root).
_NON_APP_DIRS = frozenset({"deployments", "evals", "manifests"})
_INSTRUCTION_REF_RE = re.compile(
    r"\{@(AGENT|TOOL)[:\s]+([^}]+?)\s*\}", re.IGNORECASE
)

FlagFn = Callable[[Path, str, int | None], None]

__all__ = [
    "FlagFn",
    "check_pruned_resources",
    "iter_app_text_files",
    "line_of",
    "read_text_safe",
]


def iter_app_text_files(app_root: Path) -> Iterator[Path]:
    """Yield text/config/code files under ``app_root``, skipping build dirs."""
    for path in sorted(app_root.rglob("*")):
        if not path.is_file() or path.suffix not in _TEXT_SUFFIXES:
            continue
        rel_parts = path.relative_to(app_root).parts
        if rel_parts and rel_parts[0] in _NON_APP_DIRS:
            continue
        if any(
            part.startswith(".") or part == "__pycache__" for part in rel_parts
        ):
            continue
        yield path


def read_text_safe(path: Path) -> str:
    """Read UTF-8 text from ``path``, returning ``""`` on decode/I/O errors."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def line_of(text: str, index: int) -> int:
    """Return the 1-based line number of character offset ``index``."""
    return text.count("\n", 0, index) + 1


def _match_ref_value(
    ref: Any, disabled_names: frozenset[str], collection: str
) -> str | None:
    if isinstance(ref, str) and matches_resource_ref(
        ref, disabled_names, collection
    ):
        return ref.rsplit("/", 1)[-1]
    return None


def _match_ref_item(
    ref: Any, disabled_names: frozenset[str], collection: str
) -> str | None:
    if not isinstance(ref, dict):
        return _match_ref_value(ref, disabled_names, collection)
    for key in RESOURCE_ID_KEYS:
        matched = _match_ref_value(ref.get(key), disabled_names, collection)
        if matched is not None:
            return matched
    return None


def _resource_entry_candidates(
    entry_id: str, data: dict[str, Any], kind: str
) -> list[str]:
    candidates = [entry_id]
    for key in RESOURCE_ID_KEYS:
        val = data.get(key)
        if isinstance(val, str):
            candidates.append(val)
    if kind == "tool":
        for container_key in TOOL_NAME_CONTAINERS:
            sub = data.get(container_key)
            cname = sub.get("name") if isinstance(sub, dict) else None
            if isinstance(cname, str):
                candidates.append(cname)
    return candidates


def _check_pruned_resource_dir(
    app_root: Path,
    sub_dir: Path,
    kind: str,
    collection: str,
    profile_id: str,
    channel: str,
    disabled_names: frozenset[str],
    flag: FlagFn,
) -> None:
    manifests = dict(iter_category_manifests(app_root, collection))
    for entry in sorted(sub_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            entry_id, cfg_path = entry.name, manifests.get(entry.name)
        elif (
            entry.is_file()
            and entry.suffix.lower() in CONFIG_EXTENSIONS
            and entry.stem
        ):
            entry_id, cfg_path = entry.stem, entry
        else:
            continue
        cfg_data = (
            load_config_dict(cfg_path) or {} if cfg_path is not None else {}
        )
        matched = next(
            (
                hit
                for cand in _resource_entry_candidates(entry_id, cfg_data, kind)
                if (hit := _match_ref_value(cand, disabled_names, collection))
                is not None
            ),
            None,
        )
        if matched is not None:
            flag(
                entry,
                f"{kind.title()} '{matched}' is disabled for "
                f"{profile_id}/{channel} but present.",
                None,
            )


def _check_pruned_resource_entries(
    app_root: Path,
    profile_id: str,
    channel: str,
    disabled: dict[str, frozenset[str]],
    flag: FlagFn,
) -> None:
    for kind, sub in (("agent", AGENTS_DIRNAME), ("tool", TOOLS_DIRNAME)):
        sub_dir = app_root / sub
        if sub_dir.is_dir():
            _check_pruned_resource_dir(
                app_root,
                sub_dir,
                kind,
                sub,
                profile_id,
                channel,
                disabled[kind],
                flag,
            )


def _check_pruned_env_section(
    env_json: Path,
    section: Any,
    kind: str,
    collection: str,
    disabled_names: frozenset[str],
    flag: FlagFn,
) -> None:
    if isinstance(section, dict):
        for res_name in sorted(section):
            matched = _match_ref_value(res_name, disabled_names, collection)
            if matched is not None:
                flag(
                    env_json,
                    f"{ENV_JSON_FILENAME} references disabled "
                    f"{kind} '{matched}'.",
                    None,
                )
    elif isinstance(section, list):
        for item in section:
            matched = _match_ref_item(item, disabled_names, collection)
            if matched is not None:
                flag(
                    env_json,
                    f"{ENV_JSON_FILENAME} references disabled "
                    f"{kind} '{matched}'.",
                    None,
                )


def _check_pruned_env_json(
    app_root: Path, disabled: dict[str, frozenset[str]], flag: FlagFn
) -> None:
    env_json = app_root / ENV_JSON_FILENAME
    if not env_json.is_file():
        return
    env_data = load_config_dict(env_json) or {}
    for kind, section_key in (
        ("agent", AGENTS_DIRNAME),
        ("tool", TOOLS_DIRNAME),
    ):
        _check_pruned_env_section(
            env_json,
            env_data.get(section_key),
            kind,
            section_key,
            disabled[kind],
            flag,
        )


def _check_pruned_ref_collection(
    agent_cfg: Path,
    refs: Any,
    kind: str,
    collection: str,
    disabled_names: frozenset[str],
    flag: FlagFn,
) -> None:
    if isinstance(refs, list):
        for ref in refs:
            matched = _match_ref_item(ref, disabled_names, collection)
            if matched is not None:
                flag(
                    agent_cfg, f"References disabled {kind} '{matched}'.", None
                )
    elif isinstance(refs, dict):
        for key in sorted(refs):
            matched = _match_ref_value(key, disabled_names, collection)
            if matched is not None:
                flag(
                    agent_cfg, f"References disabled {kind} '{matched}'.", None
                )


def _check_pruned_transfer_rules(
    agent_cfg: Path,
    data: dict[str, Any],
    disabled_agents: frozenset[str],
    flag: FlagFn,
) -> None:
    for rules_key, child_key in TRANSFER_RULE_KEYS:
        rules = data.get(rules_key)
        if not isinstance(rules, list):
            continue
        for item in rules:
            if not isinstance(item, dict):
                continue
            matched = _match_ref_value(
                item.get(child_key), disabled_agents, AGENTS_DIRNAME
            )
            if matched is not None:
                flag(
                    agent_cfg,
                    f"Transfer rule references disabled agent '{matched}'.",
                    None,
                )


def _check_pruned_config_refs(
    app_root: Path, disabled: dict[str, frozenset[str]], flag: FlagFn
) -> None:
    app_cfg = find_app_config(app_root)
    if app_cfg is not None:
        root_agent = get_field(load_config_dict(app_cfg) or {}, ROOT_AGENT_KEYS)
        matched_root = _match_ref_value(
            root_agent, disabled["agent"], AGENTS_DIRNAME
        )
        if matched_root is not None:
            flag(
                app_cfg,
                f"rootAgent references disabled agent '{matched_root}'.",
                None,
            )
    _check_pruned_env_json(app_root, disabled, flag)
    for _, agent_cfg in iter_category_manifests(app_root, AGENTS_DIRNAME):
        data = load_config_dict(agent_cfg) or {}
        _check_pruned_ref_collection(
            agent_cfg,
            data.get(TOOLS_DIRNAME),
            "tool",
            TOOLS_DIRNAME,
            disabled["tool"],
            flag,
        )
        _check_pruned_ref_collection(
            agent_cfg,
            get_field(data, CHILD_AGENT_LIST_KEYS),
            "agent",
            AGENTS_DIRNAME,
            disabled["agent"],
            flag,
        )
        _check_pruned_transfer_rules(agent_cfg, data, disabled["agent"], flag)


def _check_pruned_instruction_refs(
    app_root: Path, disabled: dict[str, frozenset[str]], flag: FlagFn
) -> None:
    for path in iter_app_text_files(app_root):
        if path.suffix != ".txt":
            continue
        text = read_text_safe(path)
        for m in _INSTRUCTION_REF_RE.finditer(text):
            kind = m.group(1).lower()
            ref_name = m.group(2).strip()
            collection = AGENTS_DIRNAME if kind == "agent" else TOOLS_DIRNAME
            matched = _match_ref_value(ref_name, disabled[kind], collection)
            if matched is not None:
                flag(
                    path,
                    f"Instruction references disabled {kind} '{matched}'.",
                    line_of(text, m.start()),
                )


def check_pruned_resources(
    app_root: Path,
    profile_id: str,
    channel: str,
    disabled: dict[str, frozenset[str]],
    flag: FlagFn,
) -> None:
    """Flag remaining files, config refs, or instructions for pruned items."""
    _check_pruned_resource_entries(
        app_root, profile_id, channel, disabled, flag
    )
    _check_pruned_config_refs(app_root, disabled, flag)
    _check_pruned_instruction_refs(app_root, disabled, flag)
