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

"""Tests for interprocedural control-flow and dataflow lint rules
(C020, C021, V107, V108)."""

from __future__ import annotations

import json
import textwrap
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules.flow import (
    BeforeToolInvalidReturn,
    UncommittedStateBeforeTool,
)
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
    LintContext,
    LintReport,
    LintResult,
    Severity,
    build_context,
    build_registry,
    run_rules,
)

if TYPE_CHECKING:
    from pathlib import Path


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _write_py(path: Path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")


def _init_app(
    root: Path,
    root_agent: str = "root_agent",
    guardrails: list[str] | None = None,
    variable_declarations: list[dict[str, Any]] | None = None,
) -> None:
    cfg: dict[str, Any] = {
        "name": "test_app",
        "displayName": "test_app",
        "rootAgent": root_agent,
    }
    if guardrails:
        cfg["guardrails"] = guardrails
    if variable_declarations:
        cfg["variableDeclarations"] = variable_declarations
    _write_json(root / "app.json", cfg)


def _lint_flow_results(
    root: Path,
    rule_ids: set[str] | None = None,
    config: LintConfig | None = None,
    categories: list[str] | None = None,
) -> list[LintResult]:
    cfg = config or LintConfig()
    discovery = Discovery(root, root / "evals")
    context = build_context(root, cfg, discovery)
    registry = build_registry()
    report = LintReport()
    run_rules(
        registry,
        cfg,
        context,
        discovery,
        report,
        categories=categories,
        specific_rules=rule_ids or {"C020", "C021", "V107", "V108"},
    )
    return sorted(
        report.results,
        key=lambda r: (r.rule_id, r.file, r.line or 0, r.message),
    )


def _lint_flow(
    root: Path,
    rule_ids: set[str] | None = None,
    config: LintConfig | None = None,
    categories: list[str] | None = None,
) -> list[tuple[str, str, int | None, Severity]]:
    results = _lint_flow_results(root, rule_ids, config, categories)
    return [(r.rule_id, r.file, r.line, r.severity) for r in results]


# ── C020: before-tool-return-type ────────────────────────────────────────


def test_c020_flags_invalid_returns_across_helpers_and_closures(
    tmp_path: Path,
) -> None:
    _init_app(tmp_path)
    bad_helper = (
        "agents/root_agent/before_tool_callbacks/cb_bad_helper/python_code.py"
    )
    bad_closure = (
        "agents/root_agent/before_tool_callbacks/cb_bad_closure/python_code.py"
    )
    ok_narrow = (
        "agents/root_agent/before_tool_callbacks/cb_ok_narrow/python_code.py"
    )
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "beforeToolCallbacks": [
                {"pythonCode": bad_helper},
                {"pythonCode": bad_closure},
                {"pythonCode": ok_narrow},
            ],
        },
    )
    _write_py(
        tmp_path / bad_helper,
        """
        def _deny(name):
            return f"blocked:{name}"

        def before_tool_callback(tool, input, callback_context):
            if input.get("block"):
                return _deny(tool.name)
            return None
        """,
    )
    _write_py(
        tmp_path / bad_closure,
        """
        def before_tool_callback(tool, input, callback_context):
            def _make():
                return ["not", "a", "dict"]

            return _make()
        """,
    )
    _write_py(
        tmp_path / ok_narrow,
        """
        def before_tool_callback(tool, input, callback_context):
            payload = input.get("override")
            if isinstance(payload, dict):
                return payload
            return None
        """,
    )

    got = _lint_flow(tmp_path, rule_ids={"C020"})
    assert got == [
        ("C020", bad_closure, 5, Severity.ERROR),
        ("C020", bad_helper, 6, Severity.ERROR),
    ]


def test_c020_standalone_without_app_config(tmp_path: Path) -> None:
    cb = (
        tmp_path
        / "agents/root_agent/before_tool_callbacks/cb_01/python_code.py"
    )
    source = (
        "def before_tool_callback(tool, input, callback_context):\n"
        "    return 'denied'\n"
    )
    _write_py(cb, source)
    ctx = LintContext(
        project_root=tmp_path, app_dir=tmp_path, evals_dir=tmp_path / "evals"
    )
    results = BeforeToolInvalidReturn().check(cb, source, ctx)
    assert [(r.rule_id, r.line) for r in results] == [("C020", 2)]


# ── C021: uncommitted-state-before-tool ──────────────────────────────────


def test_c021_python_tool_hazard_vs_stateless_toolsets_and_subkeys(
    tmp_path: Path,
) -> None:
    _init_app(tmp_path)
    cb_ts = "agents/root_agent/before_model_callbacks/cb_ts/python_code.py"
    cb_disjoint = (
        "agents/root_agent/before_model_callbacks/cb_disjoint/python_code.py"
    )
    cb_overlap = (
        "agents/root_agent/before_model_callbacks/cb_overlap/python_code.py"
    )
    cb_unmodeled = (
        "agents/root_agent/before_model_callbacks/cb_unmodeled/python_code.py"
    )
    cb_after = (
        "agents/root_agent/before_model_callbacks/cb_after/python_code.py"
    )
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "beforeModelCallbacks": [
                {"pythonCode": cb_ts},
                {"pythonCode": cb_disjoint},
                {"pythonCode": cb_overlap},
                {"pythonCode": cb_unmodeled},
                {"pythonCode": cb_after},
            ],
        },
    )
    _write_json(
        tmp_path / "toolsets/billing_api/billing_api.json",
        {"name": "billing_api", "openApiToolset": {}},
    )
    _write_json(
        tmp_path / "tools/faq_kb/faq_kb.json",
        {"name": "faq_kb", "dataStoreTool": {}},
    )
    _write_py(
        tmp_path / "tools/check_slot/python_function/python_code.py",
        """
        def check_slot(context):
            blob = context.state.get("slot_a")
            if isinstance(blob, dict):
                for item in blob:
                    if "k" in item:
                        return {"ok": True}
            return {"ok": False}
        """,
    )
    _write_py(
        tmp_path / cb_ts,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["flag"] = True
            tools.billing_api_getInvoice()
            tools.faq_kb()
            return None
        """,
    )
    _write_py(
        tmp_path / cb_disjoint,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["slot_b"] = 1
            tools.check_slot()
            return None
        """,
    )
    _write_py(
        tmp_path / cb_overlap,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["slot_a"] = {"x": 1}
            tools.check_slot()
            return None
        """,
    )
    _write_py(
        tmp_path / cb_unmodeled,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["slot_b"] = 2
            tools.unknown_helper_tool()
            return None
        """,
    )
    _write_py(
        tmp_path / cb_after,
        """
        def before_model_callback(callback_context, llm_request):
            res = tools.check_slot()
            callback_context.state["slot_a"] = res
            return None
        """,
    )

    got = _lint_flow(tmp_path, rule_ids={"C021"})
    assert got == [
        ("C021", cb_overlap, 3, Severity.ERROR),
        ("C021", cb_unmodeled, 3, Severity.ERROR),
    ]


def test_c021_nested_helpers_and_recursion_memoization(tmp_path: Path) -> None:
    _init_app(tmp_path)
    cb = "agents/root_agent/before_model_callbacks/cb_01/python_code.py"
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {"name": "root_agent", "beforeModelCallbacks": [{"pythonCode": cb}]},
    )
    _write_py(
        tmp_path / "tools/nested_tool/python_function/python_code.py",
        """
        def nested_tool(context):
            def _rec(n):
                if n <= 0:
                    return 0
                return _rec(n - 1) + _rec(n - 2)

            def _leaf(x):
                return _rec(x) + (1 if context.state.get("target_k") else 0)

            def _mid(x):
                return _leaf(x) + _leaf(x) + _leaf(x)

            def _top(x):
                return _mid(x) + _mid(x) + _mid(x)

            try:
                return {"v": _top(1) + _top(2) + _top(3)}
            except Exception:
                return {"v": 0}
        """,
    )
    _write_py(
        tmp_path / cb,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["target_k"] = "v"
            tools.nested_tool()
            return None
        """,
    )
    got = _lint_flow(tmp_path, rule_ids={"C021"})
    assert got == [("C021", cb, 3, Severity.ERROR)]


def test_c021_standalone_without_app_config(tmp_path: Path) -> None:
    cb = (
        tmp_path
        / "agents/root_agent/before_model_callbacks/cb_01/python_code.py"
    )
    source = (
        "def before_model_callback(callback_context, llm_request):\n"
        "    callback_context.state['tier'] = 'gold'\n"
        "    tools.lookup_tier()\n"
        "    return None\n"
    )
    _write_py(cb, source)
    ctx = LintContext(
        project_root=tmp_path, app_dir=tmp_path, evals_dir=tmp_path / "evals"
    )
    results = UncommittedStateBeforeTool().check(cb, source, ctx)
    assert [(r.rule_id, r.line) for r in results] == [("C021", 3)]


# ── V107 & V108: cross-agent state dataflow & masked comparisons ─────────


def test_v107_cross_agent_graph_uuid_aliases_and_python_transfers(
    tmp_path: Path,
) -> None:
    _init_app(
        tmp_path,
        variable_declarations=[
            {"name": "has_default", "schema": {"type": "STRING", "default": ""}}
        ],
    )
    wa_cb = "agents/worker_a/before_model_callbacks/cb_01/python_code.py"
    wb_cb = "agents/worker_b/before_model_callbacks/cb_01/python_code.py"
    wc_cb = "agents/worker_c/before_model_callbacks/cb_01/python_code.py"
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "11111111-1111-1111-1111-111111111111",
            "displayName": "root_agent",
            "childAgents": ["worker_a", "worker_b"],
        },
    )
    _write_json(
        tmp_path / "agents/worker_a/worker_a.json",
        {
            "name": "22222222-2222-2222-2222-222222222222",
            "displayName": "worker_a",
            "beforeModelCallbacks": [{"pythonCode": wa_cb}],
        },
    )
    _write_json(
        tmp_path / "agents/worker_b/worker_b.json",
        {
            "name": "33333333-3333-3333-3333-333333333333",
            "displayName": "worker_b",
            "beforeModelCallbacks": [{"pythonCode": wb_cb}],
        },
    )
    _write_json(
        tmp_path / "agents/worker_c/worker_c.json",
        {
            "name": "44444444-4444-4444-4444-444444444444",
            "displayName": "worker_c",
            "beforeModelCallbacks": [{"pythonCode": wc_cb}],
        },
    )
    _write_py(
        tmp_path / wa_cb,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["session_tok"] = "tok"
            return LlmResponse.from_parts(
                parts=[Part.from_agent_transfer(agent="worker_c")]
            )
        """,
    )
    _write_py(
        tmp_path / wb_cb,
        """
        def before_model_callback(callback_context, llm_request):
            _ = callback_context.state["has_default"]
            _ = callback_context.state["session_tok"]
            return None
        """,
    )
    _write_py(
        tmp_path / wc_cb,
        """
        def before_model_callback(callback_context, llm_request):
            _ = callback_context.state["session_tok"]
            return None
        """,
    )

    got = _lint_flow(tmp_path, rule_ids={"V107"})
    assert got == [("V107", wb_cb, 3, Severity.WARNING)]


def test_v107_guards_dict_items_init_and_ignore_option(tmp_path: Path) -> None:
    _init_app(tmp_path)
    ba_cb = "agents/root_agent/before_agent_callbacks/cb_01/python_code.py"
    bm_cb = "agents/root_agent/before_model_callbacks/cb_01/python_code.py"
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "beforeAgentCallbacks": [{"pythonCode": ba_cb}],
            "beforeModelCallbacks": [{"pythonCode": bm_cb}],
        },
    )
    _write_py(
        tmp_path / ba_cb,
        """
        def before_agent_callback(callback_context):
            defaults = {"started_at": "2026-01-01", "lang": "en"}
            for k, v in defaults.items():
                if k not in callback_context.state:
                    callback_context.state[k] = v
            return None
        """,
    )
    _write_py(
        tmp_path / bm_cb,
        """
        def before_model_callback(callback_context, llm_request):
            st = callback_context.state
            _ = st["started_at"]
            cond = st.get("mode") == "handover"
            ready = cond and bool(st.get("extra_blob"))
            if ready:
                st["extra_blob"]["done"] = True
            maybe = cond or bool(st.get("missing_or"))
            if maybe:
                _ = st["missing_or"]
            _ = st["external_ivr_id"]
            return None
        """,
    )

    got = _lint_flow(tmp_path, rule_ids={"V107"})
    assert got == [
        ("V107", bm_cb, 10, Severity.WARNING),
        ("V107", bm_cb, 11, Severity.WARNING),
    ]

    cfg = LintConfig(options={"V107": {"ignore": ["external_ivr_id"]}})
    got_ignored = _lint_flow(tmp_path, rule_ids={"V107"}, config=cfg)
    assert got_ignored == [("V107", bm_cb, 10, Severity.WARNING)]


def test_v108_masked_compare_and_re_sub_normalization(tmp_path: Path) -> None:
    _init_app(tmp_path)
    ba_cb = "agents/root_agent/before_agent_callbacks/cb_01/python_code.py"
    tool_py = "tools/verify_user/python_function/python_code.py"
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "tools": ["verify_user"],
            "beforeAgentCallbacks": [{"pythonCode": ba_cb}],
        },
    )
    _write_py(
        tmp_path / ba_cb,
        """
        import hashlib
        import re

        def before_agent_callback(callback_context):
            raw = str(callback_context.state.get("raw_input", ""))
            callback_context.state["phone"] = re.sub(r"\\D", "", raw)
            callback_context.state["ssn_mask"] = re.sub(r"\\d(?=\\d{4})", "*", raw)
            callback_context.state["pin_hash"] = hashlib.sha256(
                raw.encode()
            ).hexdigest()
            return None
        """,
    )
    _write_py(
        tmp_path / tool_py,
        """
        import hashlib

        def verify_user(context, phone_in: str, ssn_in: str, pin_in: str) -> dict:
            ok_phone = context.state.get("phone") == phone_in
            bad_ssn = context.state.get("ssn_mask") == ssn_in
            ok_pin = (
                context.state.get("pin_hash")
                == hashlib.sha256(pin_in.encode()).hexdigest()
            )
            bad_pin = context.state.get("pin_hash") == pin_in
            return {"ok": ok_phone and ok_pin and not bad_ssn and not bad_pin}
        """,
    )

    got = _lint_flow_results(tmp_path, rule_ids={"V108"})
    assert [(r.rule_id, r.file, r.line, r.severity) for r in got] == [
        ("V108", tool_py, 5, Severity.WARNING),
        ("V108", tool_py, 10, Severity.WARNING),
    ]
    assert f"(masked at {ba_cb}:7)" in got[0].message
    assert f"(masked at {ba_cb}:8)" in got[1].message

    cfg = LintConfig(options={"V108": {"ignore": ["ssn_mask"]}})
    got_ignored = _lint_flow(tmp_path, rule_ids={"V108"}, config=cfg)
    assert got_ignored == [("V108", tool_py, 10, Severity.WARNING)]


def test_c021_async_tools_platform_and_extended_stateless_tools(
    tmp_path: Path,
) -> None:
    _init_app(tmp_path)
    cb_safe = "agents/root_agent/before_model_callbacks/cb_safe/python_code.py"
    cb_async = (
        "agents/root_agent/before_model_callbacks/cb_async/python_code.py"
    )
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "beforeModelCallbacks": [
                {"pythonCode": cb_safe},
                {"pythonCode": cb_async},
            ],
        },
    )
    _write_json(
        tmp_path / "tools/web_lookup/web_lookup.json",
        {"name": "web_lookup", "googleSearchTool": {}},
    )
    _write_json(
        tmp_path / "tools/doc_search/doc_search.json",
        {"name": "doc_search", "fileSearchTool": {}},
    )
    _write_json(
        tmp_path / "tools/card_ui/card_ui.json",
        {"name": "card_ui", "widgetTool": {}},
    )
    _write_py(
        tmp_path / "tools/check_slot/python_function/python_code.py",
        """
        def check_slot(context):
            return {"v": context.state.get("slot_a")}
        """,
    )
    _write_py(
        tmp_path / cb_safe,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["slot_a"] = "pending"
            tools.web_lookup()
            tools.doc_search()
            tools.card_ui()
            tools.end_session()
            tools.customize_response()
            return None
        """,
    )
    _write_py(
        tmp_path / cb_async,
        """
        async def before_model_callback(callback_context, llm_request):
            callback_context.state["slot_a"] = "pending"
            await async_tools.check_slot()
            await async_tools.missing_tool()
            return None
        """,
    )

    got = _lint_flow_results(tmp_path, rule_ids={"C021"})
    assert [(r.file, r.line) for r in got] == [
        (cb_async, 3),
        (cb_async, 4),
    ]
    assert "'async_tools.check_slot'" in got[0].message
    assert "'slot_a'" in got[0].message
    assert "'async_tools.missing_tool'" in got[1].message
    assert "(tool source unavailable)" in got[1].message

    standalone_root = tmp_path / "standalone_only"
    standalone_cb = (
        standalone_root
        / "agents/root_agent/before_model_callbacks/cb_alone/python_code.py"
    )
    standalone_src = (
        "async def before_model_callback(callback_context, llm_request):\n"
        "    callback_context.state['k'] = 1\n"
        "    tools.end_session()\n"
        "    await async_tools.customize_response()\n"
        "    await async_tools.lookup_tier()\n"
        "    return None\n"
    )
    _write_py(standalone_cb, standalone_src)
    ctx = LintContext(
        project_root=standalone_root,
        app_dir=standalone_root,
        evals_dir=standalone_root / "evals",
    )
    standalone_res = UncommittedStateBeforeTool().check(
        standalone_cb, standalone_src, ctx
    )
    assert [(r.rule_id, r.line) for r in standalone_res] == [("C021", 5)]
    assert "'async_tools.lookup_tier'" in standalone_res[0].message
