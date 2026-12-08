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

"""Dependency graph analyzer and pre-flight HTML preview for Amazon Lex."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import (
        LexBotIR,
        LexConditionalBranch,
        LexDialogAction,
        LexIntent,
        LexLocaleIR,
    )


def _esc(val: object) -> str:
    """HTML-escapes a value with quote escaping for safe template injection."""
    return html.escape(str(val), quote=True)


@dataclass
class IntentEdge:
    """Directed edge between two Lex intents."""

    source_intent: str
    target_intent: str
    edge_type: str
    detail: str = ""


@dataclass
class LexDependencyReport:
    """Summary of dependencies, edges, and slot reuse across a Lex bot."""

    bot_name: str
    locale_id: str
    total_intents: int
    total_slots: int
    total_slot_types: int
    edges: list[IntentEdge] = field(default_factory=list)
    shared_slots: dict[str, list[str]] = field(default_factory=dict)
    context_producers: dict[str, list[str]] = field(default_factory=dict)
    context_consumers: dict[str, list[str]] = field(default_factory=dict)
    pii_slots: list[tuple[str, str]] = field(default_factory=list)
    code_hook_intents: list[str] = field(default_factory=list)


class LexDependencyAnalyzer:
    """Extracts intent handoffs, context chains, shared slots, and previews."""

    def __init__(self, bot_ir: LexBotIR):
        self.bot_ir = bot_ir

    def analyze(self, locale_id: str | None = None) -> LexDependencyReport:
        """Analyzes intent transitions, contexts, shared slots, and PII."""
        loc: LexLocaleIR = self.bot_ir.primary_locale(locale_id or "en-US")
        edges: list[IntentEdge] = []
        slot_to_intents: dict[str, list[str]] = {}
        context_producers: dict[str, list[str]] = {}
        context_consumers: dict[str, list[str]] = {}
        pii_slots: list[tuple[str, str]] = []
        code_hook_intents: list[str] = []

        total_slots = 0
        for intent_name, intent in sorted(loc.intents.items()):
            total_slots += len(intent.slots)
            if (
                intent.dialog_code_hook_enabled
                or intent.fulfillment_code_hook_enabled
            ):
                code_hook_intents.append(intent_name)

            for action, src_label in self._collect_dialog_actions(intent):
                if action.action_type == "StartIntent" and action.target_intent:
                    edges.append(
                        IntentEdge(
                            source_intent=intent_name,
                            target_intent=action.target_intent,
                            edge_type="StartIntent",
                            detail=src_label,
                        )
                    )

            for out_ctx in intent.output_contexts:
                context_producers.setdefault(out_ctx.name, []).append(
                    intent_name
                )
            for in_ctx in intent.input_contexts:
                context_consumers.setdefault(in_ctx.name, []).append(
                    intent_name
                )

            for slot_name, slot in intent.slots.items():
                norm_key = self._normalize_snake(slot_name)
                slot_to_intents.setdefault(norm_key, []).append(intent_name)
                if slot.obfuscated:
                    pii_slots.append((intent_name, slot_name))

        for ctx_name, producers in context_producers.items():
            consumers = context_consumers.get(ctx_name, [])
            for prod in producers:
                for cons in consumers:
                    if prod != cons:
                        edges.append(
                            IntentEdge(
                                source_intent=prod,
                                target_intent=cons,
                                edge_type="ContextChain",
                                detail=f"context:{ctx_name}",
                            )
                        )

        shared_slots = {
            key: sorted(set(val))
            for key, val in slot_to_intents.items()
            if len(set(val)) > 1
        }

        return LexDependencyReport(
            bot_name=self.bot_ir.name,
            locale_id=loc.locale_id,
            total_intents=len(loc.intents),
            total_slots=total_slots,
            total_slot_types=len(loc.slot_types),
            edges=edges,
            shared_slots=shared_slots,
            context_producers=context_producers,
            context_consumers=context_consumers,
            pii_slots=pii_slots,
            code_hook_intents=sorted(code_hook_intents),
        )

    def _collect_dialog_actions(
        self, intent: LexIntent
    ) -> list[tuple[LexDialogAction, str]]:
        results: list[tuple[LexDialogAction, str]] = []

        def _add_action(act: LexDialogAction | None, label: str) -> None:
            if act:
                results.append((act, label))

        def _add_branches(
            branches: list[LexConditionalBranch], prefix: str
        ) -> None:
            for branch in branches:
                _add_action(branch.next_step, f"{prefix} [{branch.expression}]")

        _add_action(
            intent.initial_response_next_step, "initialResponse.nextStep"
        )
        _add_branches(
            intent.initial_response_conditional, "initialResponse.conditional"
        )
        _add_action(intent.confirmation_next_step, "confirmation.nextStep")
        _add_branches(
            intent.confirmation_conditional, "confirmation.conditional"
        )
        _add_action(intent.declination_next_step, "declination.nextStep")
        _add_branches(intent.declination_conditional, "declination.conditional")
        _add_action(intent.fulfillment_next_step, "fulfillment.nextStep")
        _add_action(intent.closing_next_step, "closing.nextStep")

        for s_name, slot in intent.slots.items():
            _add_action(
                slot.capture_next_step, f"slot:{s_name}.captureNextStep"
            )
            _add_branches(
                slot.capture_conditional, f"slot:{s_name}.captureConditional"
            )
            _add_action(
                slot.failure_next_step, f"slot:{s_name}.failureNextStep"
            )

        return results

    @staticmethod
    def _normalize_snake(name: str) -> str:
        s1 = html.unescape(name).strip()
        s2 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1)
        return re.sub(r"[^a-zA-Z0-9]+", "_", s2).strip("_").lower()

    def render_ascii_tree(
        self, grouping: dict[str, list[str]] | None = None
    ) -> str:
        """Renders an ASCII tree of the Lex bot and proposed CXAS grouping."""
        loc = self.bot_ir.primary_locale()
        report = self.analyze(loc.locale_id)
        lines: list[str] = [
            f"Amazon Lex Bot: {self.bot_ir.name} "
            f"(Schema v{self.bot_ir.schema_version}, Locale: {loc.locale_id})",
            f"├── Intents: {report.total_intents} | "
            f"Slots: {report.total_slots} | "
            f"SlotTypes: {report.total_slot_types}",
            f"├── Transition Edges: {len(report.edges)} | "
            f"Shared Slots: {len(report.shared_slots)}",
        ]
        if grouping:
            lines.append("└── Target CXAS Hub-and-Spoke Topology (root_agent):")
            group_names = sorted(grouping.keys())
            for g_idx, g_name in enumerate(group_names):
                is_last_group = g_idx == len(group_names) - 1
                g_prefix = "    └──" if is_last_group else "    ├──"
                child_pipe = "       " if is_last_group else "    │  "
                intents_in_group = grouping[g_name]
                lines.append(
                    f"{g_prefix} [Sub-Agent] {g_name} "
                    f"({len(intents_in_group)} Lex intents)"
                )
                for i_idx, i_name in enumerate(intents_in_group):
                    i_prefix = (
                        "└──" if i_idx == len(intents_in_group) - 1 else "├──"
                    )
                    intent_obj = loc.intents.get(i_name)
                    slot_list = (
                        ", ".join(intent_obj.slot_priorities)
                        if intent_obj and intent_obj.slot_priorities
                        else "no slots"
                    )
                    hook_badge = (
                        " [CodeHook]"
                        if intent_obj
                        and (
                            intent_obj.dialog_code_hook_enabled
                            or intent_obj.fulfillment_code_hook_enabled
                        )
                        else ""
                    )
                    lines.append(
                        f"{child_pipe} {i_prefix} {i_name} "
                        f"({slot_list}){hook_badge}"
                    )
        return "\n".join(lines)

    def render_mermaid(
        self, grouping: dict[str, list[str]] | None = None
    ) -> str:
        """Renders a Mermaid flowchart of Lex transitions and CXAS grouping."""
        report = self.analyze()
        lines = ["flowchart LR", '    Root["root_agent (Dispatcher)"]']
        if grouping:
            for g_name, i_names in sorted(grouping.items()):
                safe_g = self._normalize_snake(g_name)
                lines.append(f'    Root --> {safe_g}["{g_name}"]')
                lines.append(f'    subgraph {safe_g}_group["{g_name}"]')
                for i_name in i_names:
                    safe_i = self._normalize_snake(i_name)
                    lines.append(f'        {safe_i}["{i_name}"]')
                lines.append("    end")
        for edge in report.edges:
            src_id = self._normalize_snake(edge.source_intent)
            tgt_id = self._normalize_snake(edge.target_intent)
            lines.append(f'    {src_id} -->|"{edge.edge_type}"| {tgt_id}')
        return "\n".join(lines)

    def render_html_preview(
        self,
        grouping: dict[str, list[str]],
        variable_mapping: dict[str, str],
    ) -> str:
        """Generates a standalone HTML pre-flight tree preview."""
        loc = self.bot_ir.primary_locale()
        report = self.analyze(loc.locale_id)

        group_cards_html: list[str] = []
        for g_name, intent_names in sorted(grouping.items()):
            intent_rows: list[str] = []
            for i_name in intent_names:
                intent = loc.intents.get(i_name)
                if not intent:
                    continue
                slots_badges = (
                    ", ".join(
                        f"<code>{_esc(s)}</code>"
                        + (
                            " <span class='badge pii'>PII</span>"
                            if intent.slots[s].obfuscated
                            else ""
                        )
                        for s in intent.slot_priorities
                        if s in intent.slots
                    )
                    or "<em>None</em>"
                )
                sample_preview = (
                    _esc(intent.sample_utterances[0])
                    if intent.sample_utterances
                    else "—"
                )
                hooks: list[str] = []
                if intent.dialog_code_hook_enabled:
                    hooks.append("DialogHook")
                if intent.fulfillment_code_hook_enabled:
                    hooks.append("FulfillmentHook")
                if intent.confirmation_prompt:
                    hooks.append("Confirmation")
                hook_str = ", ".join(hooks) or "Declarative"
                intent_rows.append(
                    f"<tr>"
                    f"<td><strong>{_esc(i_name)}</strong></td>"
                    f"<td>{slots_badges}</td>"
                    f"<td>{_esc(hook_str)}</td>"
                    f'<td>"{sample_preview}" ({len(intent.sample_utterances)} utterances)</td>'
                    f"</tr>"
                )
            group_cards_html.append(
                f"<section class='card'>"
                f"<h3>Specialist Agent: <code>{_esc(g_name)}</code> ({len(intent_names)} Lex Intents)</h3>"
                f"<table><thead><tr><th>Lex Intent</th><th>Slots (Priority Order)</th><th>Hooks &amp; Guards</th><th>Sample Utterance</th></tr></thead>"
                f"<tbody>{''.join(intent_rows)}</tbody></table>"
                f"</section>"
            )

        edge_rows = [
            f"<tr><td><code>{_esc(e.source_intent)}</code></td><td><code>{_esc(e.target_intent)}</code></td>"
            f"<td>{_esc(e.edge_type)}</td><td>{_esc(e.detail)}</td></tr>"
            for e in report.edges
        ] or [
            "<tr><td colspan='4'>No cross-intent transitions detected.</td></tr>"
        ]

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self';">
  <title>CXAS Lex Migration Pre-Flight Preview: {_esc(self.bot_ir.name)}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 2rem; background: #0f172a; color: #e2e8f0; }}
    h1, h2, h3 {{ color: #38bdf8; }}
    .summary {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 1rem; margin-bottom: 2rem; }}
    .stat {{ background: #1e293b; padding: 1rem; border-radius: 8px; border: 1px solid #334155; }}
    .stat .val {{ font-size: 1.6rem; font-weight: 700; color: #f8fafc; }}
    .card {{ background: #1e293b; padding: 1.25rem; border-radius: 8px; border: 1px solid #334155; margin-bottom: 1.25rem; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 0.5rem; font-size: 0.9rem; }}
    th, td {{ text-align: left; padding: 0.5rem 0.75rem; border-bottom: 1px solid #334155; }}
    th {{ color: #94a3b8; font-weight: 600; }}
    code {{ background: #0f172a; padding: 0.15rem 0.35rem; border-radius: 4px; color: #7dd3fc; }}
    .badge.pii {{ background: #ef4444; color: #fff; padding: 0.1rem 0.35rem; border-radius: 4px; font-size: 0.75rem; }}
  </style>
</head>
<body>
  <h1>Amazon Lex to CXAS Pre-Flight Preview: {_esc(self.bot_ir.name)}</h1>
  <div class="summary">
    <div class="stat"><div>Lex Schema</div><div class="val">v{_esc(self.bot_ir.schema_version)} ({_esc(loc.locale_id)})</div></div>
    <div class="stat"><div>Source Intents</div><div class="val">{report.total_intents}</div></div>
    <div class="stat"><div>CXAS Sub-Agents</div><div class="val">{len(grouping)}</div></div>
    <div class="stat"><div>Deduplicated Variables</div><div class="val">{len(set(variable_mapping.values()))} / 95</div></div>
    <div class="stat"><div>Intent Handoff Edges</div><div class="val">{len(report.edges)}</div></div>
  </div>
  <h2>Consolidated Multi-Agent Topology (Hub-and-Spoke)</h2>
  {"".join(group_cards_html)}
  <h2>Detected Lex Intent Transitions &amp; Context Chains</h2>
  <section class="card">
    <table>
      <thead><tr><th>Source Intent</th><th>Target Intent</th><th>Transition Type</th><th>Condition / Context</th></tr></thead>
      <tbody>{"".join(edge_rows)}</tbody>
    </table>
  </section>
</body>
</html>
"""
