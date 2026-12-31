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

"""Profile pruning and agent-reachability lint rules (P004, P006)."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cxas_scrapi.build.resource_pruning import matched_disabled_entries
from cxas_scrapi.build.template_engine import matches_resource_ref
from cxas_scrapi.utils.lint_rules.profile_context import (
    FIELD_AGENTS,
    FIELD_TOOLS,
    INSTRUCTION_TEXT_SUFFIXES,
    find_app_config,
    find_resource_config,
    is_flat_config,
    iter_app_text_files,
    line_of,
    read_text_safe,
    rel_path,
    resolve_profile_context_checked,
)
from cxas_scrapi.utils.linter import (
    CES_PLATFORM_SYSTEM_TOOLS,
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
)
from cxas_scrapi.utils.yaml_utils import (
    CHILD_AGENT_LIST_KEYS,
    DISPLAY_NAME_KEYS,
    ROOT_AGENT_KEYS,
    TOOL_NAME_CONTAINERS,
    TRANSFER_RULE_KEYS,
    get_field,
    iter_category_manifests,
    load_config_dict,
)

if TYPE_CHECKING:
    from cxas_scrapi.build.manifests import ChannelCapabilities

_REF_IDENTITY_KEYS: tuple[str, ...] = (*DISPLAY_NAME_KEYS, "name")
_GLOBAL_INSTRUCTION_KEYS: tuple[str, str] = (
    "globalInstruction",
    "global_instruction",
)
_FIELD_INSTRUCTION = "instruction"
_FULL_RESOURCE_RE = re.compile(
    r"^projects/[^/]+/locations/[^/]+/apps/[^/]+/(agents|tools)/([^/]+)$"
)
_INSTRUCTION_REF_RE = re.compile(
    r"\{@(AGENT|TOOL)[:\s]+([^}]+?)\s*\}", re.IGNORECASE
)
_FlagFn = Callable[[Path, str, int | None], None]


def _extract_full_resource_id(value: str, collection: str) -> str | None:
    m = _FULL_RESOURCE_RE.match(value)
    if m and m.group(1) == collection:
        return m.group(2)
    return None


def _is_system_tool(entry: str, app_resource_name: str | None) -> bool:
    if matches_resource_ref(
        entry,
        CES_PLATFORM_SYSTEM_TOOLS,
        FIELD_TOOLS,
        app_resource_name=app_resource_name,
    ):
        return True
    if app_resource_name is None:
        return _extract_full_resource_id(entry, FIELD_TOOLS) in (
            CES_PLATFORM_SYSTEM_TOOLS
        )
    return False


def _strip_app_resource_prefix(
    value: str, collection: str, app_resource_name: str | None
) -> str | None:
    rel_prefix = f"{collection}/"
    if value.startswith(rel_prefix):
        return value.removeprefix(rel_prefix) or None
    if app_resource_name is not None:
        full_prefix = f"{app_resource_name.rstrip('/')}/{collection}/"
        if value.startswith(full_prefix):
            return value.removeprefix(full_prefix) or None
        return None
    return _extract_full_resource_id(value, collection)


def _expand_ref_forms(
    values: Iterable[str], collection: str, app_resource_name: str | None
) -> frozenset[str]:
    expanded = set(values)
    for val in values:
        short = _strip_app_resource_prefix(val, collection, app_resource_name)
        if short is not None:
            expanded.add(short)
    return frozenset(expanded)


def _match_ref_value(
    ref: Any,
    disabled_names: frozenset[str],
    collection: str,
    app_resource_name: str | None = None,
) -> str | None:
    if not isinstance(ref, str) or not disabled_names:
        return None
    ref_ids = _expand_ref_forms((ref,), collection, app_resource_name)
    disabled_ids = _expand_ref_forms(
        disabled_names, collection, app_resource_name
    )
    if matched_disabled_entries(
        ref_ids, disabled_ids, collection, app_resource_name
    ):
        return ref.rsplit("/", 1)[-1]
    return None


def _match_ref_item(
    ref: Any,
    disabled_names: frozenset[str],
    collection: str,
    app_resource_name: str | None = None,
) -> str | None:
    if not isinstance(ref, dict):
        return _match_ref_value(
            ref, disabled_names, collection, app_resource_name
        )
    for key in _REF_IDENTITY_KEYS:
        matched = _match_ref_value(
            ref.get(key), disabled_names, collection, app_resource_name
        )
        if matched is not None:
            return matched
    return None


def _resource_entry_candidates(
    entry_id: str, data: dict[str, Any], kind: str
) -> list[str]:
    candidates = [entry_id]
    for key in _REF_IDENTITY_KEYS:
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
    sub_dir: Path,
    kind: str,
    collection: str,
    profile_id: str,
    channel: str,
    disabled_names: frozenset[str],
    flag: _FlagFn,
    app_resource_name: str | None = None,
) -> None:
    for entry in sorted(sub_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            entry_id, cfg_path = entry.name, find_resource_config(entry)
        elif is_flat_config(entry):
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
                if (
                    hit := _match_ref_value(
                        cand, disabled_names, collection, app_resource_name
                    )
                )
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
    flag: _FlagFn,
    app_resource_name: str | None = None,
) -> None:
    for kind, sub in (("agent", FIELD_AGENTS), ("tool", FIELD_TOOLS)):
        sub_dir = app_root / sub
        if sub_dir.is_dir():
            _check_pruned_resource_dir(
                sub_dir,
                kind,
                sub,
                profile_id,
                channel,
                disabled[kind],
                flag,
                app_resource_name,
            )


def _check_pruned_ref_collection(
    cfg_path: Path,
    refs: Any,
    kind: str,
    collection: str,
    disabled_names: frozenset[str],
    flag: _FlagFn,
    app_resource_name: str | None = None,
    *,
    msg_prefix: str = "References",
) -> None:
    if isinstance(refs, list):
        items = refs
        matcher = _match_ref_item
    elif isinstance(refs, dict):
        items = sorted(k for k in refs if isinstance(k, str))
        matcher = _match_ref_value
    else:
        return
    for ref in items:
        matched = matcher(ref, disabled_names, collection, app_resource_name)
        if matched is not None:
            flag(cfg_path, f"{msg_prefix} disabled {kind} '{matched}'.", None)


def _check_pruned_env_json(
    app_root: Path,
    disabled: dict[str, frozenset[str]],
    flag: _FlagFn,
    app_resource_name: str | None = None,
) -> None:
    env_json = app_root / "environment.json"
    if not env_json.is_file():
        return
    env_data = load_config_dict(env_json) or {}
    for kind, section_key in (("agent", FIELD_AGENTS), ("tool", FIELD_TOOLS)):
        _check_pruned_ref_collection(
            env_json,
            env_data.get(section_key),
            kind,
            section_key,
            disabled[kind],
            flag,
            app_resource_name,
            msg_prefix="environment.json references",
        )


def _check_pruned_transfer_rules(
    agent_cfg: Path,
    data: dict[str, Any],
    disabled_agents: frozenset[str],
    flag: _FlagFn,
    app_resource_name: str | None = None,
) -> None:
    for rules_key, child_key in TRANSFER_RULE_KEYS:
        rules = data.get(rules_key)
        if not isinstance(rules, list):
            continue
        for item in rules:
            if not isinstance(item, dict):
                continue
            matched = _match_ref_value(
                item.get(child_key),
                disabled_agents,
                FIELD_AGENTS,
                app_resource_name,
            )
            if matched is not None:
                flag(
                    agent_cfg,
                    f"Transfer rule references disabled agent '{matched}'.",
                    None,
                )


def _flag_instruction_text_refs(
    path: Path,
    text: str,
    disabled: dict[str, frozenset[str]],
    flag: _FlagFn,
    app_resource_name: str | None = None,
    *,
    with_line: bool = True,
) -> None:
    for m in _INSTRUCTION_REF_RE.finditer(text):
        kind = m.group(1).lower()
        ref_name = m.group(2).strip()
        collection = FIELD_AGENTS if kind == "agent" else FIELD_TOOLS
        matched = _match_ref_value(
            ref_name, disabled[kind], collection, app_resource_name
        )
        if matched is not None:
            flag(
                path,
                f"Instruction references disabled {kind} '{matched}'.",
                line_of(text, m.start()) if with_line else None,
            )


def _check_pruned_config_refs(
    app_root: Path,
    disabled: dict[str, frozenset[str]],
    flag: _FlagFn,
    app_resource_name: str | None = None,
) -> None:
    app_cfg = find_app_config(app_root)
    if app_cfg is not None:
        app_data = load_config_dict(app_cfg) or {}
        root_agent = get_field(app_data, ROOT_AGENT_KEYS)
        matched_root = _match_ref_value(
            root_agent, disabled["agent"], FIELD_AGENTS, app_resource_name
        )
        if matched_root is not None:
            flag(
                app_cfg,
                f"rootAgent references disabled agent '{matched_root}'.",
                None,
            )
        global_instr = get_field(app_data, _GLOBAL_INSTRUCTION_KEYS)
        if isinstance(global_instr, str):
            _flag_instruction_text_refs(
                app_cfg,
                global_instr,
                disabled,
                flag,
                app_resource_name,
                with_line=False,
            )
    _check_pruned_env_json(app_root, disabled, flag, app_resource_name)
    for _, agent_cfg in iter_category_manifests(app_root, FIELD_AGENTS):
        data = load_config_dict(agent_cfg) or {}
        _check_pruned_ref_collection(
            agent_cfg,
            data.get(FIELD_TOOLS),
            "tool",
            FIELD_TOOLS,
            disabled["tool"],
            flag,
            app_resource_name,
        )
        _check_pruned_ref_collection(
            agent_cfg,
            get_field(data, CHILD_AGENT_LIST_KEYS),
            "agent",
            FIELD_AGENTS,
            disabled["agent"],
            flag,
            app_resource_name,
        )
        _check_pruned_transfer_rules(
            agent_cfg, data, disabled["agent"], flag, app_resource_name
        )
        inline_instr = data.get(_FIELD_INSTRUCTION)
        if isinstance(inline_instr, str):
            _flag_instruction_text_refs(
                agent_cfg,
                inline_instr,
                disabled,
                flag,
                app_resource_name,
                with_line=False,
            )


def _check_pruned_instruction_refs(
    app_root: Path,
    disabled: dict[str, frozenset[str]],
    flag: _FlagFn,
    app_resource_name: str | None = None,
) -> None:
    for path in iter_app_text_files(app_root, include_python=False):
        if path.suffix.lower() not in INSTRUCTION_TEXT_SUFFIXES:
            continue
        _flag_instruction_text_refs(
            path, read_text_safe(path), disabled, flag, app_resource_name
        )


@rule("structure")
class PrunedResourcesAbsent(Rule):
    """P004: channel-disabled agents/tools are fully absent."""

    id = "P004"
    target = "app_config"
    name = "pruned-resources-absent"
    description = (
        "Agents/tools disabled for the profile's channel (channel_policy.yaml) "
        "must not exist or be referenced in the built app."
    )
    default_severity = Severity.ERROR
    experimental = True

    def _resolve_channel_caps(
        self, file_path: Path, context: LintContext
    ) -> tuple[
        str | None, str | None, ChannelCapabilities | None, list[LintResult]
    ]:
        manifests, profile_id, channel, ctx_err = (
            resolve_profile_context_checked(context)
        )
        if ctx_err:
            return (
                None,
                None,
                None,
                [
                    self.make_result(
                        file=rel_path(file_path, context),
                        message=ctx_err,
                        fix=(
                            "Pass a valid --manifests-dir, --profile, and "
                            "--channel matching manifests/profiles/."
                        ),
                    )
                ],
            )
        if manifests is None or profile_id is None or channel is None:
            return None, None, None, []
        policy = manifests.policies.get(profile_id)
        caps = policy.channels.get(channel) if policy else None
        return profile_id, channel, caps, []

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        profile_id, channel, caps, setup_errors = self._resolve_channel_caps(
            file_path, context
        )
        if (
            setup_errors
            or caps is None
            or profile_id is None
            or channel is None
        ):
            return setup_errors

        app_root = context.app_root or file_path.parent
        app_data = load_config_dict(file_path, content) or {}
        raw_app_name = app_data.get("name")
        app_resource_name = (
            raw_app_name.strip().rstrip("/")
            if isinstance(raw_app_name, str) and raw_app_name.strip()
            else None
        )
        disabled: dict[str, frozenset[str]] = {
            "agent": frozenset(caps.disabled_agents),
            "tool": frozenset(
                t
                for t in caps.disabled_tools
                if not _is_system_tool(t, app_resource_name)
            ),
        }
        results: list[LintResult] = []

        def _flag(path: Path, msg: str, line: int | None = None) -> None:
            results.append(
                self.make_result(
                    file=rel_path(path, context),
                    line=line,
                    message=msg,
                    fix=(
                        "Rebuild with `cxas build`; remove the reference "
                        "from core/ or guard it with "
                        "{@startAgentEnabled_x}/{@startToolEnabled_x}."
                    ),
                )
            )

        _check_pruned_resource_entries(
            app_root, profile_id, channel, disabled, _flag, app_resource_name
        )
        _check_pruned_config_refs(app_root, disabled, _flag, app_resource_name)
        _check_pruned_instruction_refs(
            app_root, disabled, _flag, app_resource_name
        )
        return results


def _short_agent_id(ref: str) -> str:
    if "/agents/" in ref:
        return ref.rsplit("/agents/", 1)[-1]
    return ref.removeprefix("agents/")


def _resolve_agent_ref(ref: str, aliases: Mapping[str, str]) -> str | None:
    stripped = ref.strip()
    return aliases.get(stripped) or aliases.get(_short_agent_id(stripped))


def _register_agent_aliases(
    agent_key: str, cfg: Mapping[str, Any], aliases: dict[str, str]
) -> None:
    aliases[agent_key] = agent_key
    disp = get_field(cfg, DISPLAY_NAME_KEYS)
    if isinstance(disp, str) and disp.strip():
        aliases.setdefault(disp.strip(), agent_key)
    name = cfg.get("name")
    if not isinstance(name, str) or not name.strip():
        return
    clean_name = name.strip()
    aliases.setdefault(clean_name, agent_key)
    short = _short_agent_id(clean_name)
    if short:
        aliases.setdefault(short, agent_key)


def _collect_transfer_rule_refs(cfg: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    for rules_key, child_key in TRANSFER_RULE_KEYS:
        rules = cfg.get(rules_key)
        if not isinstance(rules, list):
            continue
        targets = (
            item.get(child_key) for item in rules if isinstance(item, dict)
        )
        refs.extend(
            t.strip() for t in targets if isinstance(t, str) and t.strip()
        )
    return refs


def _collect_agent_outgoing_refs(cfg: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    children = get_field(cfg, CHILD_AGENT_LIST_KEYS)
    if isinstance(children, list):
        refs.extend(
            item.strip()
            for item in children
            if isinstance(item, str) and item.strip()
        )
    refs.extend(_collect_transfer_rule_refs(cfg))
    return refs


def _build_agent_graph_index(
    manifests: list[tuple[str, Path]],
) -> tuple[dict[str, str], dict[str, list[str]]]:
    aliases: dict[str, str] = {}
    outgoing: dict[str, list[str]] = {}
    for agent_key, agent_cfg in manifests:
        cfg = load_config_dict(agent_cfg) or {}
        _register_agent_aliases(agent_key, cfg, aliases)
        outgoing[agent_key] = _collect_agent_outgoing_refs(cfg)
    return aliases, outgoing


def _reachable_agents(
    root_canonical: str,
    outgoing: Mapping[str, list[str]],
    aliases: Mapping[str, str],
) -> set[str]:
    reachable = {root_canonical}
    queue: deque[str] = deque([root_canonical])
    while queue:
        current = queue.popleft()
        for ref in outgoing.get(current, ()):
            target = _resolve_agent_ref(ref, aliases)
            if target is not None and target not in reachable:
                reachable.add(target)
                queue.append(target)
    return reachable


@rule("structure")
class UnreachableAgent(Rule):
    """P006: every agent under agents/ should be reachable from rootAgent."""

    id = "P006"
    target = "app_config"
    name = "unreachable-agent"
    description = (
        "Every agent under agents/ should be reachable from app.json "
        "rootAgent via childAgents or transferRules (catches agents orphaned "
        "after pruning)."
    )
    default_severity = Severity.WARNING
    experimental = True

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        app_data = load_config_dict(file_path, content) or {}
        root_ref = get_field(app_data, ROOT_AGENT_KEYS)
        if not isinstance(root_ref, str) or not root_ref.strip():
            return []
        app_root = context.app_root or file_path.parent
        manifests = list(iter_category_manifests(app_root, FIELD_AGENTS))
        if not manifests:
            return []

        aliases, outgoing = _build_agent_graph_index(manifests)
        root_canonical = _resolve_agent_ref(root_ref, aliases)
        if root_canonical is None:
            return []

        reachable = _reachable_agents(root_canonical, outgoing, aliases)
        return [
            self.make_result(
                file=rel_path(agent_cfg, context),
                message=(
                    f"Agent '{agent_key}' is not reachable from rootAgent "
                    f"'{root_ref}' (possibly orphaned after pruning)."
                ),
                fix=(
                    "Reference it from a reachable agent's "
                    "childAgents/transferRules, or add it to disabled_agents "
                    "in channel_policy.yaml."
                ),
            )
            for agent_key, agent_cfg in sorted(manifests, key=lambda m: m[0])
            if agent_key not in reachable
        ]
