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

"""Control-flow and dataflow lint rules (C020, C021, V107, V108).

Rules:
- C020: ``before_tool_callback`` returns a non-dict, non-None value.
- C021: Callback invokes ``tools.*`` / ``async_tools.*`` after an uncommitted
        write to a session state key read by that tool.
- V107: Unguarded ``state["key"]`` subscript read with no guaranteed upstream
        writer across the agent transfer graph (callbacks and tools).
- V108: Masked or hashed session state key compared against a raw value
        (callbacks and tools).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cxas_scrapi.utils.lint_rules._flow.analyzer import analyze_python_source
from cxas_scrapi.utils.lint_rules._flow.graph import (
    AppFlowReport,
    analyze_app_flow,
    format_tool_hazard_message,
)
from cxas_scrapi.utils.lint_rules._flow.model import (
    CALLBACK_DIR_TO_FIELD,
    CALLBACK_ENTRY_NAMES,
    PLATFORM_TOOLS,
    logical_path,
)
from cxas_scrapi.utils.lint_rules._flow.types import INVALID_BEFORE_TOOL_KINDS
from cxas_scrapi.utils.lint_rules.callbacks import _resolve_cb_type
from cxas_scrapi.utils.lint_rules.variables import _resolve_app_root
from cxas_scrapi.utils.linter import (
    LintContext,
    LintResult,
    Rule,
    Severity,
    rule,
)

if TYPE_CHECKING:
    from pathlib import Path


def _get_flow_report(context: LintContext) -> AppFlowReport | None:
    app_root = _resolve_app_root(context)
    if app_root is None:
        return None
    cache_key = logical_path(app_root)
    cached = context.flow_cache.get(cache_key)
    if isinstance(cached, AppFlowReport):
        return cached
    report = analyze_app_flow(app_root)
    context.flow_cache[cache_key] = report
    return report


def _ignored_keys(context: LintContext, rule_id: str) -> set[str]:
    opts = context.options.get(rule_id)
    if isinstance(opts, dict):
        raw = opts.get("ignore")
        if isinstance(raw, list):
            return {str(item) for item in raw}
    return set()


# ── Rules ────────────────────────────────────────────────────────────────


@rule("callbacks")
class BeforeToolInvalidReturn(Rule):
    id = "C020"
    name = "before-tool-return-type"
    description = (
        "before_tool_callback must return a dict override or None "
        "(tracked across helpers and branches)"
    )
    default_severity = Severity.ERROR

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        if file_path.suffix != ".py":
            return []
        cb_type = _resolve_cb_type(file_path)
        if cb_type != "before_tool_callbacks":
            return []

        rel = str(file_path.relative_to(context.project_root))
        report = _get_flow_report(context)
        if report is not None:
            issues = report.by_rule_file.get(
                ("C020", logical_path(file_path)), []
            )
            return [
                self.make_result(
                    file=rel,
                    line=issue.line,
                    message=issue.message,
                    fix=issue.fix,
                )
                for issue in issues
            ]

        res = analyze_python_source(content, rel, entry="before_tool_callback")
        bad_line = next(
            (ln for ln, val in res.returns if val & INVALID_BEFORE_TOOL_KINDS),
            None,
        )
        if bad_line is None:
            return []
        return [
            self.make_result(
                file=rel,
                line=bad_line,
                message=(
                    "before_tool_callback may return a non-dict, non-None "
                    "value — CES expects a dict override or None"
                ),
                fix="Return a dict (e.g. {'error': '...'}) or None.",
            )
        ]


@rule("callbacks")
class UncommittedStateBeforeTool(Rule):
    id = "C021"
    name = "uncommitted-state-before-tool"
    description = (
        "Calling Python tools.* after mutating callback_context.state "
        "reads stale uncommitted state"
    )
    default_severity = Severity.ERROR

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        if file_path.suffix != ".py":
            return []
        rel = str(file_path.relative_to(context.project_root))
        report = _get_flow_report(context)
        if report is not None:
            issues = report.by_rule_file.get(
                ("C021", logical_path(file_path)), []
            )
            return [
                self.make_result(
                    file=rel,
                    line=issue.line,
                    message=issue.message,
                    fix=issue.fix,
                )
                for issue in issues
            ]

        cb_type = _resolve_cb_type(file_path)
        field_name = CALLBACK_DIR_TO_FIELD.get(cb_type, "")
        entry_name = CALLBACK_ENTRY_NAMES.get(field_name)
        res = analyze_python_source(
            content,
            rel,
            entry=entry_name,
            tool_reads=lambda name: (
                frozenset() if name in PLATFORM_TOOLS else None
            ),
        )
        results: list[LintResult] = []
        seen: set[tuple[int, str, str]] = set()
        for hazard in sorted(
            res.tool_hazards,
            key=lambda h: (h.line, h.receiver, h.tool_name),
        ):
            key = (hazard.line, hazard.receiver, hazard.tool_name)
            if key in seen:
                continue
            seen.add(key)
            results.append(
                self.make_result(
                    file=rel,
                    line=hazard.line,
                    message=format_tool_hazard_message(
                        hazard.receiver,
                        hazard.tool_name,
                        hazard.keys,
                        hazard.unknown_tool,
                    ),
                    fix=(
                        "Pass the updated value as an explicit tool argument, "
                        "or run the tool before mutating "
                        "callback_context.state."
                    ),
                )
            )
        return results


def _emit_flow_state_rule(
    rule_obj: Rule,
    rule_id: str,
    file_path: Path,
    context: LintContext,
) -> list[LintResult]:
    if file_path.suffix != ".py":
        return []
    report = _get_flow_report(context)
    if report is None:
        return []
    ignored = _ignored_keys(context, rule_id)
    rel = str(file_path.relative_to(context.project_root))
    issues = report.by_rule_file.get((rule_id, logical_path(file_path)), [])
    return [
        rule_obj.make_result(
            file=rel,
            line=issue.line,
            message=issue.message,
            fix=issue.fix,
        )
        for issue in issues
        if issue.state_key not in ignored
    ]


@rule("callbacks")
class CallbackUninitializedStateRead(Rule):
    id = "V107"
    name = "state-key-uninitialized-read"
    description = (
        "Unguarded state['key'] read has no guaranteed upstream writer "
        "across the agent transfer graph"
    )
    default_severity = Severity.WARNING

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        return _emit_flow_state_rule(self, "V107", file_path, context)


@rule("tools")
class ToolUninitializedStateRead(Rule):
    id = "V107"
    name = "state-key-uninitialized-read"
    description = (
        "Unguarded state['key'] read has no guaranteed upstream writer "
        "across the agent transfer graph"
    )
    default_severity = Severity.WARNING

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        return _emit_flow_state_rule(self, "V107", file_path, context)


@rule("callbacks")
class CallbackMaskedStateRawCompare(Rule):
    id = "V108"
    name = "state-masked-raw-compare"
    description = (
        "Masked or hashed session state key compared against a raw value"
    )
    default_severity = Severity.WARNING

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        return _emit_flow_state_rule(self, "V108", file_path, context)


@rule("tools")
class ToolMaskedStateRawCompare(Rule):
    id = "V108"
    name = "state-masked-raw-compare"
    description = (
        "Masked or hashed session state key compared against a raw value"
    )
    default_severity = Severity.WARNING

    def check(
        self, file_path: Path, content: str, context: LintContext
    ) -> list[LintResult]:
        return _emit_flow_state_rule(self, "V108", file_path, context)
