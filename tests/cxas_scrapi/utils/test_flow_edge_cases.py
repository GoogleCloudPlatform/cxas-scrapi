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

"""Edge-case and resilience tests for static control-flow and dataflow rules."""

from __future__ import annotations

import json
import os
import textwrap
from typing import TYPE_CHECKING, Any

from cxas_scrapi.utils.lint_rules._flow.graph import analyze_app_flow
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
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
) -> None:
    cfg: dict[str, Any] = {
        "name": "test_app",
        "displayName": "test_app",
        "rootAgent": root_agent,
    }
    if guardrails:
        cfg["guardrails"] = guardrails
    _write_json(root / "app.json", cfg)


def _lint_flow_results(
    root: Path,
    rule_ids: set[str] | None = None,
    config: LintConfig | None = None,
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
) -> list[tuple[str, str, int | None, Severity]]:
    return [
        (r.rule_id, r.file, r.line, r.severity)
        for r in _lint_flow_results(root, rule_ids, config)
    ]


def test_c020_llm_response_match_and_state_mutators(tmp_path: Path) -> None:
    _init_app(tmp_path)
    bt_llm = "agents/root_agent/before_tool_callbacks/cb_llm/python_code.py"
    bt_match = "agents/root_agent/before_tool_callbacks/cb_match/python_code.py"
    bm_ops = "agents/root_agent/before_model_callbacks/cb_ops/python_code.py"
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "beforeToolCallbacks": [
                {"pythonCode": bt_llm},
                {"pythonCode": bt_match},
            ],
            "beforeModelCallbacks": [{"pythonCode": bm_ops}],
        },
    )
    _write_py(
        tmp_path / bt_llm,
        """
        from google.adk.models import LlmResponse

        def before_tool_callback(tool, input, callback_context):
            return LlmResponse.from_parts(parts=[])
        """,
    )
    _write_py(
        tmp_path / bt_match,
        """
        def before_tool_callback(tool, input, callback_context):
            match input.get("action"):
                case "block":
                    return "denied"
                case _:
                    return None
        """,
    )
    _write_py(
        tmp_path / bm_ops,
        """
        def before_model_callback(callback_context, llm_request):
            st = callback_context.state
            try:
                _ = st["try_guarded"]
            except KeyError:
                pass
            st.update({"upd_k": 1})
            _ = st["upd_k"]
            st.setdefault("def_k", 1)
            _ = st["def_k"]
            match st.get("mode"):
                case x if "match_k" in st:
                    _ = st["match_k"]
                case _:
                    pass
            if "del_k" in st:
                del st["del_k"]
                _ = st["del_k"]
            if "pop_k" in st:
                st.pop("pop_k", None)
                _ = st["pop_k"]
            if "clr_k" in st:
                st.clear()
                _ = st["clr_k"]
            return None
        """,
    )

    got_c020 = _lint_flow(tmp_path, rule_ids={"C020"})
    assert got_c020 == [
        ("C020", bt_llm, 4, Severity.ERROR),
        ("C020", bt_match, 4, Severity.ERROR),
    ]
    got_v107 = _lint_flow(tmp_path, rule_ids={"V107"})
    assert got_v107 == [
        ("V107", bm_ops, 18, Severity.WARNING),
        ("V107", bm_ops, 21, Severity.WARNING),
        ("V107", bm_ops, 24, Severity.WARNING),
    ]


def test_v107_transfer_rules_guardrails_tool_reads_and_root_isolation(
    tmp_path: Path,
) -> None:
    _init_app(tmp_path, guardrails=["safety_guard"])
    root_cb = "agents/root_agent/before_model_callbacks/cb_01/python_code.py"
    writer_cb = (
        "agents/writer_child/before_model_callbacks/cb_01/python_code.py"
    )
    sibling_cb = (
        "agents/sibling_reader/before_model_callbacks/cb_01/python_code.py"
    )
    guarded_cb = (
        "agents/guarded_target/before_model_callbacks/cb_01/python_code.py"
    )
    sibling_tool = "tools/read_secret/python_function/python_code.py"

    _write_json(
        tmp_path / "guardrails/safety_guard/safety_guard.json",
        {
            "name": "safety_guard",
            "enabled": True,
            "action": {"transferAgent": {"agent": "guarded_target"}},
        },
    )
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "childAgents": ["writer_child", "sibling_reader"],
            "transferRules": [
                {
                    "childAgent": "writer_child",
                    "direction": "BIDIRECTIONAL",
                },
                {
                    "childAgent": "sibling_reader",
                    "direction": "BIDIRECTIONAL",
                },
            ],
            "beforeModelCallbacks": [{"pythonCode": root_cb}],
        },
    )
    _write_json(
        tmp_path / "agents/writer_child/writer_child.json",
        {
            "name": "writer_child",
            "beforeModelCallbacks": [{"pythonCode": writer_cb}],
        },
    )
    _write_json(
        tmp_path / "agents/sibling_reader/sibling_reader.json",
        {
            "name": "sibling_reader",
            "tools": ["read_secret"],
            "beforeModelCallbacks": [{"pythonCode": sibling_cb}],
        },
    )
    _write_json(
        tmp_path / "agents/guarded_target/guarded_target.json",
        {
            "name": "guarded_target",
            "beforeModelCallbacks": [{"pythonCode": guarded_cb}],
        },
    )
    _write_py(
        tmp_path / root_cb,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["from_root"] = "yes"
            _ = callback_context.state["child_only"]
            return None
        """,
    )
    _write_py(
        tmp_path / writer_cb,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["child_only"] = "set_later"
            return None
        """,
    )
    _write_py(
        tmp_path / sibling_cb,
        """
        def before_model_callback(callback_context, llm_request):
            _ = callback_context.state["from_root"]
            _ = callback_context.state["child_only"]
            return None
        """,
    )
    _write_py(
        tmp_path / guarded_cb,
        """
        def before_model_callback(callback_context, llm_request):
            _ = callback_context.state["from_root"]
            return None
        """,
    )
    _write_py(
        tmp_path / sibling_tool,
        """
        def read_secret(context):
            return {"v": context.state["tool_missing_key"]}
        """,
    )

    got = _lint_flow(tmp_path, rule_ids={"V107"})
    assert got == [
        ("V107", root_cb, 3, Severity.WARNING),
        ("V107", sibling_cb, 3, Severity.WARNING),
        ("V107", sibling_tool, 2, Severity.WARNING),
    ]


def test_isinstance_narrowing_preserves_state_and_guard_tags(
    tmp_path: Path,
) -> None:
    _init_app(tmp_path)
    ba_cb = "agents/root_agent/before_agent_callbacks/cb_01/python_code.py"
    bm_cb = "agents/root_agent/before_model_callbacks/cb_01/python_code.py"
    bt_multi = "agents/root_agent/before_tool_callbacks/cb_multi/python_code.py"
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "beforeAgentCallbacks": [{"pythonCode": ba_cb}],
            "beforeModelCallbacks": [{"pythonCode": bm_cb}],
            "beforeToolCallbacks": [{"pythonCode": bt_multi}],
        },
    )
    _write_py(
        tmp_path / "tools/read_nested/python_function/python_code.py",
        """
        def read_nested(context):
            return {"v": context.state.get("nested")}
        """,
    )
    _write_py(
        tmp_path / ba_cb,
        """
        import hashlib

        def before_agent_callback(callback_context):
            raw = str(callback_context.state.get("raw", ""))
            callback_context.state["pin_hash"] = hashlib.sha256(
                raw.encode()
            ).hexdigest()
            callback_context.state["nested"] = {}
            return None
        """,
    )
    _write_py(
        tmp_path / bm_cb,
        """
        def before_model_callback(callback_context, llm_request):
            st = callback_context.state
            val = st.get("maybe_str")
            if isinstance(val, str) and val:
                _ = st["maybe_str"]
            pin = st.get("pin_hash")
            if isinstance(pin, str) and pin == "1234":
                pass
            nested = st["nested"]
            if isinstance(nested, dict):
                nested["flag"] = True
                tools.read_nested()
            empty_def = st.get("empty_default_k", "")
            if empty_def is not None:
                _ = st["empty_default_k"]
            if st.get("inline_empty_k", "") is not None:
                _ = st["inline_empty_k"]
            none_def = st.get("none_default_k", None)
            if none_def is not None:
                _ = st["none_default_k"]
            if st.get("inline_none_k") is not None:
                _ = st["inline_none_k"]
            or_empty = st.get("or_empty_k") or ""
            if or_empty is not None:
                _ = st["or_empty_k"]
            return None
        """,
    )
    _write_py(
        tmp_path / bt_multi,
        """
        def _wrap(v):
            if isinstance(v, (dict, list)):
                return v
            return {"v": v}

        def before_tool_callback(tool, input, callback_context):
            return _wrap({"status": "ok"})
        """,
    )

    got = _lint_flow(tmp_path, rule_ids={"C020", "C021", "V107", "V108"})
    assert got == [
        ("C021", bm_cb, 12, Severity.ERROR),
        ("V107", bm_cb, 15, Severity.WARNING),
        ("V107", bm_cb, 17, Severity.WARNING),
        ("V107", bm_cb, 25, Severity.WARNING),
        ("V108", bm_cb, 7, Severity.WARNING),
    ]


def test_v108_callback_side_and_non_masking_exclusions(tmp_path: Path) -> None:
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
        import re

        def sanitize_input(s: str) -> str:
            return s.strip()

        def scrub_whitespace(s: str) -> str:
            return re.sub(r"\\s+", " ", s)

        def scrub_pii(s: str) -> str:
            return "***" + s[-4:]

        def before_agent_callback(callback_context, repl_val: str):
            raw = str(callback_context.state.get("raw", ""))
            st = callback_context.state
            st["md_bold"] = "**Status:** OK"
            st["md_head"] = "### Summary"
            st["http_code"] = "2xx"
            st["word_xx"] = "boxx_item"
            st["fmt_phone"] = re.sub(r"(\\d{3})(\\d{4})", r"\\1-\\2", raw)
            st["intl_phone"] = re.sub(r"^0", "+49", raw)
            st["md_bullet"] = re.sub(r"^- ", "* ", raw)
            st["hash_prefix"] = re.sub(r"^", "#", raw)
            st["dyn_sub"] = re.sub(r"\\s+", repl_val, raw)
            st["clean_text"] = sanitize_input(raw)
            st["clean_ws"] = scrub_whitespace(raw)
            st["backref_mask"] = re.sub(r".*(\\d{4})$", r"****\\1", raw)
            st["redacted_tok"] = re.sub(r"\\d+", "[REDACTED]", raw)
            st["lam_masked"] = re.sub(
                r"\\d+", lambda m: "*" * len(m.group(0)), raw
            )
            st["pii_scrubbed"] = scrub_pii(raw)
            return None
        """,
    )
    _write_py(
        tmp_path / bm_cb,
        """
        def before_model_callback(callback_context, llm_request):
            st = callback_context.state
            raw = "probe"
            _ = st.get("md_bold") == raw
            _ = st.get("md_head") == raw
            _ = st.get("http_code") == raw
            _ = st.get("word_xx") == raw
            _ = st.get("fmt_phone") == raw
            _ = st.get("intl_phone") == raw
            _ = st.get("md_bullet") == raw
            _ = st.get("hash_prefix") == raw
            _ = st.get("dyn_sub") == raw
            _ = st.get("clean_text") == raw
            _ = st.get("clean_ws") == raw
            _ = st.get("redacted_tok") == "[REDACTED]"
            _ = st.get("backref_mask") == raw
            _ = st.get("lam_masked") == raw
            _ = st.get("pii_scrubbed") == raw
            return None
        """,
    )

    got = _lint_flow_results(tmp_path, rule_ids={"V108"})
    assert [(r.file, r.line, r.severity) for r in got] == [
        (bm_cb, 16, Severity.WARNING),
        (bm_cb, 17, Severity.WARNING),
        (bm_cb, 18, Severity.WARNING),
    ]
    assert f"(masked at {ba_cb}:26)" in got[0].message
    assert f"(masked at {ba_cb}:28)" in got[1].message
    assert f"(masked at {ba_cb}:31)" in got[2].message


def test_symlink_farm_identical_blobs_isolated(tmp_path: Path) -> None:
    blobs_dir = tmp_path / "shared_blobs"
    app_dir = tmp_path / "app"
    _init_app(app_dir)

    shared_blob = blobs_dir / "shared_read.py"
    _write_py(
        shared_blob,
        """
        def before_model_callback(callback_context, llm_request):
            _ = callback_context.state["tok"]
            return None
        """,
    )
    writer_cb = "agents/root_agent/before_model_callbacks/cb_01/python_code.py"
    clean_cb = "agents/clean_agent/before_model_callbacks/cb_01/python_code.py"
    uninit_cb = (
        "agents/uninit_agent/before_model_callbacks/cb_01/python_code.py"
    )
    disabled_cb = (
        "agents/uninit_agent/before_model_callbacks/cb_00/python_code.py"
    )

    _write_json(
        app_dir / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "childAgents": ["clean_agent"],
            "beforeModelCallbacks": [{"pythonCode": writer_cb}],
        },
    )
    _write_json(
        app_dir / "agents/clean_agent/clean_agent.json",
        {
            "name": "clean_agent",
            "beforeModelCallbacks": [{"pythonCode": clean_cb}],
        },
    )
    _write_json(
        app_dir / "agents/uninit_agent/uninit_agent.json",
        {
            "name": "uninit_agent",
            "beforeModelCallbacks": [
                {"pythonCode": disabled_cb, "disabled": True},
                {"pythonCode": uninit_cb},
            ],
        },
    )
    _write_py(
        app_dir / writer_cb,
        """
        def before_model_callback(callback_context, llm_request):
            callback_context.state["tok"] = "ok"
            return None
        """,
    )
    for rel_link in (clean_cb, uninit_cb, disabled_cb):
        dst = app_dir / rel_link
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(shared_blob, dst)

    got = _lint_flow(app_dir, rule_ids={"V107"})
    assert got == [("V107", uninit_cb, 2, Severity.WARNING)]


def test_malformed_json_shapes_and_non_utf8_files_do_not_crash(
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "app.json",
        {
            "name": "broken_app",
            "rootAgent": "root_agent",
            "guardrails": {"not": "a list"},
            "variableDeclarations": "not-a-list",
        },
    )
    bad_utf8 = "agents/root_agent/before_model_callbacks/cb_bin/python_code.py"
    _write_json(
        tmp_path / "agents/root_agent/root_agent.json",
        {
            "name": "root_agent",
            "childAgents": "not-a-list",
            "transferRules": 42,
            "tools": {"bad": True},
            "guardrails": 99,
            "beforeModelCallbacks": [
                {"pythonCode": "def f():\n    return \x00"},
                {"pythonCode": bad_utf8},
            ],
        },
    )
    bad_path = tmp_path / bad_utf8
    _write_py(
        bad_path,
        """
        def before_model_callback(callback_context, llm_request):
            return None
        """,
    )
    assert _lint_flow(tmp_path) == []

    bad_path.write_bytes(b"\xff\xfe\x00def broken(): pass\n")
    assert dict(analyze_app_flow(tmp_path).by_rule_file) == {}
