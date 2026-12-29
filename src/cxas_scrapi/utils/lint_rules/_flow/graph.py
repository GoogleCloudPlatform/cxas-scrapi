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

"""Whole-app transfer graph construction and flow finding aggregation."""

from __future__ import annotations

import collections
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cxas_scrapi.utils.lint_rules._flow.analyzer import analyze_python_file
from cxas_scrapi.utils.lint_rules._flow.model import (
    CALLBACK_ENTRY_NAMES,
    STATE_BUILTINS,
    AgentFlowInfo,
    AppFlowModel,
    CallbackRef,
    is_stateless_tool,
    load_app_flow_model,
    logical_path,
    resolve_agent,
    resolve_python_tool,
)
from cxas_scrapi.utils.lint_rules._flow.types import (
    EMPTY_VALUE,
    INVALID_BEFORE_TOOL_KINDS,
    FileFlowResult,
)

if TYPE_CHECKING:
    from pathlib import Path


def format_tool_hazard_message(
    receiver: str,
    tool_name: str,
    keys: frozenset[str],
    unknown: bool,
) -> str:
    """Format a C021 diagnostic naming receiver and overlapping state keys."""
    if keys:
        sorted_keys = sorted(keys)
        shown = ", ".join(f"'{k}'" for k in sorted_keys[:3])
        if len(sorted_keys) > 3:
            shown += f" (+{len(sorted_keys) - 3} more)"
        detail = f"after uncommitted write to {shown}"
    elif unknown:
        detail = (
            "after an uncommitted session state write (tool source unavailable)"
        )
    else:
        detail = "after an uncommitted session state write"
    return (
        f"Calling '{receiver}.{tool_name}' {detail} — mutations "
        "in a callback are not committed before in-callback tool "
        "calls execute"
    )


@dataclass(frozen=True)
class FlowIssue:
    """Internal finding keyed to a normalized logical Python file path."""

    line: int
    message: str
    fix: str
    state_key: str = ""


@dataclass
class AppFlowReport:
    """Per-app static flow findings indexed by rule ID and logical path."""

    by_rule_file: dict[tuple[str, str], list[FlowIssue]] = field(
        default_factory=lambda: collections.defaultdict(list)
    )


def _reachable(
    adj: dict[str, set[str]],
    start: str,
    blocked: set[str] | None = None,
) -> set[str]:
    """Return nodes reachable from ``start`` without passing ``blocked``.

    Nodes in ``blocked`` are still recorded in the result when reached, but
    their outgoing edges are not expanded, allowing dominator-style checks for
    paths that bypass every writer of a state key.
    """
    seen = {start}
    queue = collections.deque([start])
    stop = blocked or set()
    while queue:
        for nxt in adj.get(queue.popleft(), ()):
            if nxt not in seen:
                seen.add(nxt)
                if nxt not in stop:
                    queue.append(nxt)
    return seen


class _AppFlowCollector:
    """Runs whole-app flow collection, transfer-graph assembly, and checks."""

    def __init__(self, app: AppFlowModel) -> None:
        self._app = app
        self._root_agent = resolve_agent(app, app.root_agent)
        self._report = AppFlowReport()

        self._tool_results: dict[str, FileFlowResult] = {}
        self._tool_paths: dict[str, str] = {}
        self._tool_rels: dict[str, str] = {}
        self._cb_source_cache: dict[tuple[str, str], FileFlowResult] = {}

        self._writes: dict[str, set[str]] = collections.defaultdict(set)
        self._masked: dict[str, set[str]] = collections.defaultdict(set)
        self._masked_sources: dict[str, dict[str, tuple[str, int]]] = (
            collections.defaultdict(dict)
        )
        self._adj: dict[str, set[str]] = collections.defaultdict(set)
        self._reads: dict[str, list[tuple[str, str, int]]] = (
            collections.defaultdict(list)
        )
        self._comparisons: dict[
            str, list[tuple[str, frozenset[str], str, int]]
        ] = collections.defaultdict(list)

    def run(self) -> AppFlowReport:
        """Execute all analysis stages and return the deduplicated report."""
        for agent in self._app.agents.values():
            self._collect_agent(agent)
        self._add_guardrail_edges()
        if self._reads or self._comparisons:
            self._check_state_rules()
        self._dedupe_report()
        return self._report

    def _get_tool(self, tool_name: str) -> FileFlowResult | None:
        if tool_name not in self._tool_results:
            tool_path = resolve_python_tool(self._app, tool_name)
            if tool_path is not None:
                rel = tool_path.relative_to(self._app.root_dir).as_posix()
                self._tool_paths[tool_name] = logical_path(tool_path)
                self._tool_rels[tool_name] = rel
                self._tool_results[tool_name] = analyze_python_file(
                    self._app, tool_path, rel
                )
        return self._tool_results.get(tool_name)

    def _get_tool_reads(
        self, tool_name: str
    ) -> set[str] | frozenset[str] | None:
        result = self._get_tool(tool_name)
        if result is not None:
            return result.all_reads
        if is_stateless_tool(self._app, tool_name):
            return EMPTY_VALUE
        return None

    def _accumulate(
        self,
        agent_name: str,
        file_key: str,
        rel_path: str,
        res: FileFlowResult,
    ) -> None:
        self._writes[agent_name].update(res.state_writes)
        self._masked[agent_name].update(res.masked_keys)
        for m_key, m_line in res.masked_lines.items():
            self._masked_sources[agent_name].setdefault(
                m_key, (rel_path, m_line)
            )
        for read in res.state_reads:
            self._reads[agent_name].append((read.key, file_key, read.line))
        for cmp in res.state_comparisons:
            self._comparisons[agent_name].append(
                (cmp.key, cmp.other_keys, file_key, cmp.line)
            )

    def _record(
        self,
        rule_id: str,
        file_key: str,
        line: int,
        message: str,
        fix: str,
        state_key: str = "",
    ) -> None:
        self._report.by_rule_file[(rule_id, file_key)].append(
            FlowIssue(line=line, message=message, fix=fix, state_key=state_key)
        )

    def _collect_agent(self, agent: AgentFlowInfo) -> None:
        for raw_child in agent.child_agents:
            child = resolve_agent(self._app, raw_child)
            if child in self._app.agents:
                self._adj[agent.name].add(child)

        self._collect_transfer_rules(agent)

        for cb_field, cb_refs in agent.callbacks.items():
            for cb in cb_refs:
                self._collect_callback(agent.name, cb_field, cb)

        for tool_name in agent.tools:
            tool_res = self._get_tool(tool_name)
            if tool_res is not None:
                self._accumulate(
                    agent.name,
                    self._tool_paths[tool_name],
                    self._tool_rels[tool_name],
                    tool_res,
                )

    def _collect_transfer_rules(self, agent: AgentFlowInfo) -> None:
        for rule_cfg in agent.transfer_rules:
            target = resolve_agent(
                self._app,
                rule_cfg.get("childAgent")
                or rule_cfg.get("child_agent")
                or rule_cfg.get("targetAgent")
                or rule_cfg.get("target_agent")
                or rule_cfg.get("agent")
                or "",
            )
            if rule_cfg.get("disabled") or target not in self._app.agents:
                continue
            direction = str(rule_cfg.get("direction") or "").upper()
            if direction in {"CHILD_TO_PARENT", "BIDIRECTIONAL", "BOTH"}:
                self._adj[target].add(agent.name)
            if direction != "CHILD_TO_PARENT":
                self._adj[agent.name].add(target)

    def _collect_callback(
        self, agent_name: str, cb_field: str, cb: CallbackRef
    ) -> None:
        entry_name = CALLBACK_ENTRY_NAMES[cb_field]
        # Reuse analysis across identical callback files copied between agents;
        # file-specific rel_path is re-attached in _accumulate.
        cache_key = (self._app.read_text(cb.path), entry_name)
        res = self._cb_source_cache.get(cache_key)
        if res is None:
            res = analyze_python_file(
                self._app,
                cb.path,
                cb.rel_path,
                entry_name,
                self._get_tool_reads,
            )
            self._cb_source_cache[cache_key] = res

        cb_key = logical_path(cb.path)
        self._accumulate(agent_name, cb_key, cb.rel_path, res)
        for raw_target in res.agent_transfers:
            resolved_target = resolve_agent(self._app, raw_target)
            if (
                resolved_target in self._app.agents
                and resolved_target != agent_name
            ):
                self._adj[agent_name].add(resolved_target)

        if cb_field == "beforeToolCallbacks":
            self._record_c020(cb_key, res)
        if res.tool_hazards:
            self._record_c021(cb_key, res)

    def _record_c020(self, cb_key: str, res: FileFlowResult) -> None:
        bad_line = next(
            (ln for ln, val in res.returns if val & INVALID_BEFORE_TOOL_KINDS),
            None,
        )
        if bad_line is None:
            return
        self._record(
            "C020",
            cb_key,
            bad_line,
            (
                "before_tool_callback may return a non-dict, non-None "
                "value — CES expects a dict override or None"
            ),
            "Return a dict (e.g. {'error': '...'}) or None.",
        )

    def _record_c021(self, cb_key: str, res: FileFlowResult) -> None:
        grouped: dict[tuple[int, str, str], tuple[set[str], bool]] = {}
        for hazard in res.tool_hazards:
            slot_key = (hazard.line, hazard.receiver, hazard.tool_name)
            keys_set, is_unk = grouped.setdefault(slot_key, (set(), False))
            keys_set.update(hazard.keys)
            if hazard.unknown_tool and not is_unk:
                grouped[slot_key] = (keys_set, True)

        for (line, receiver, tool_name), (keys_set, unknown) in sorted(
            grouped.items()
        ):
            self._record(
                "C021",
                cb_key,
                line,
                format_tool_hazard_message(
                    receiver, tool_name, frozenset(keys_set), unknown
                ),
                (
                    "Pass the updated value as an explicit tool argument, "
                    "or run the tool before mutating callback_context.state."
                ),
            )

    def _add_guardrail_edges(self) -> None:
        guardrail_pairs = [
            (self._root_agent, g) for g in self._app.app_guardrails
        ]
        for agent in self._app.agents.values():
            guardrail_pairs.extend((agent.name, g) for g in agent.guardrails)
        for src, gr_name in guardrail_pairs:
            gr = self._app.guardrails.get(gr_name) or self._app.guardrails.get(
                gr_name.split("/")[-1]
            )
            if gr and gr.enabled and gr.transfer_agent:
                target = resolve_agent(self._app, gr.transfer_agent)
                if target in self._app.agents:
                    self._adj[src].add(target)

    def _check_state_rules(self) -> None:
        ancestors: dict[str, set[str]] = collections.defaultdict(set)
        for src in self._app.agents:
            for dst in _reachable(self._adj, src) - {src}:
                ancestors[dst].add(src)

        builtin_vars = STATE_BUILTINS | self._app.default_vars
        for agent_name in sorted(self._app.agents):
            upstream = ancestors[agent_name] | {agent_name}
            available = builtin_vars.union(*(self._writes[u] for u in upstream))
            self._check_uninitialized_reads(
                agent_name, ancestors[agent_name], available, builtin_vars
            )
            self._check_masked_comparisons(
                agent_name, ancestors[agent_name], upstream
            )

    def _check_uninitialized_reads(
        self,
        agent_name: str,
        agent_ancestors: set[str],
        available: set[str],
        builtin_vars: frozenset[str],
    ) -> None:
        for key, file_key, line in self._reads[agent_name]:
            if key in builtin_vars or key in self._writes[agent_name]:
                continue
            blockers = {
                other
                for other in self._app.agents
                if other != agent_name and key in self._writes[other]
            }
            missing_on_path = (
                agent_name == self._root_agent
                or key not in available
                or (
                    self._root_agent in self._app.agents
                    and self._root_agent in agent_ancestors
                    and key not in self._writes[self._root_agent]
                    and agent_name
                    in _reachable(self._adj, self._root_agent, blockers)
                )
            )
            if missing_on_path:
                self._record(
                    "V107",
                    file_key,
                    line,
                    (
                        f"Unguarded state['{key}'] read has no guaranteed "
                        "upstream writer or variableDeclarations default"
                    ),
                    (
                        f"Use state.get('{key}') with a fallback, guard "
                        f"with \"if '{key}' in state:\", or declare a "
                        "default value in variableDeclarations."
                    ),
                    state_key=key,
                )

    def _check_masked_comparisons(
        self,
        agent_name: str,
        agent_ancestors: set[str],
        upstream: set[str],
    ) -> None:
        upstream_masked = set().union(*(self._masked[u] for u in upstream))
        masked_src: dict[str, tuple[str, int]] = dict(
            self._masked_sources[agent_name]
        )
        for up in sorted(agent_ancestors):
            for m_key, src_loc in self._masked_sources[up].items():
                masked_src.setdefault(m_key, src_loc)

        for key, other_keys, file_key, line in self._comparisons[agent_name]:
            if key not in upstream_masked:
                continue
            if other_keys and other_keys <= upstream_masked:
                continue
            src_loc = masked_src.get(key)
            loc_suffix = (
                f" (masked at {src_loc[0]}:{src_loc[1]})"
                if src_loc and src_loc[1] > 0
                else ""
            )
            self._record(
                "V108",
                file_key,
                line,
                (
                    f"Masked or hashed state key '{key}' is compared "
                    f"against a raw value{loc_suffix}"
                ),
                (
                    "Apply the same masking or hashing helper to both "
                    "sides before comparing."
                ),
                state_key=key,
            )

    def _dedupe_report(self) -> None:
        for key_rf, issues in list(self._report.by_rule_file.items()):
            dedup: dict[tuple[int, str], FlowIssue] = {}
            for issue in issues:
                dedup.setdefault((issue.line, issue.message), issue)
            self._report.by_rule_file[key_rf] = sorted(
                dedup.values(), key=lambda item: (item.line, item.message)
            )


def analyze_app_flow(app_root: Path) -> AppFlowReport:
    """Run whole-app static control-flow and dataflow analysis."""
    return _AppFlowCollector(load_app_flow_model(app_root)).run()
