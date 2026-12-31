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

"""Unit tests for deterministic runtime-trap lint rules (PR 3)."""

import json
import shutil
from pathlib import Path

from cxas_scrapi.core.python_bundler import (
    BUNDLE_END_MARKER,
    BUNDLE_START_MARKER,
    bundle_python_lib,
    inspect_shared_bundle_source,
)
from cxas_scrapi.utils.lint_rules.runtime_traps import (
    AfterModelUnreturnedResponse,
    AsyncToolMissingInactivityTimeout,
    CallbackLlmResponseTraps,
    CallbackSandboxTypingAndImports,
    CallbackStateNoneAssignment,
    CesJinjaSubsetSyntax,
    GuardrailRe2QuantifierSpacing,
    LlmPolicyGuardrailLimit,
    PythonLibSandboxTypingAndImports,
    ToolEntryMustBeFirstDef,
    ToolReturnDictAnnotation,
    ToolSandboxTypingAndImports,
    ToolStateNoneAssignment,
    VariableCountLimit,
)
from cxas_scrapi.utils.linter import (
    Discovery,
    LintConfig,
    LintContext,
    LintReport,
    Severity,
    build_context,
    build_registry,
    run_rules,
)


def _ctx(tmp_path: Path) -> LintContext:
    return LintContext(
        project_root=tmp_path,
        app_dir=tmp_path,
        evals_dir=tmp_path / "evals",
        app_root=tmp_path,
    )


def test_t015_flags_helper_defined_above_entry_tool_function(
    tmp_path: Path,
) -> None:
    tool_dir = tmp_path / "tools" / "lookup_order" / "python_function"
    tool_dir.mkdir(parents=True)
    py_file = tool_dir / "python_code.py"

    # Bad: helper above entry def
    py_file.write_text(
        "def _normalize(val: str) -> str:\n"
        "    return val.strip()\n\n"
        "def lookup_order(order_id: str = '') -> dict:\n"
        "    return {'id': _normalize(order_id)}\n"
    )
    res = ToolEntryMustBeFirstDef().check(
        py_file, py_file.read_text(), _ctx(tmp_path)
    )
    assert len(res) == 1
    assert res[0].rule_id == "T015"
    assert "_normalize" in res[0].message

    # Good: entry def first, helper below
    py_file.write_text(
        "def lookup_order(order_id: str = '') -> dict:\n"
        "    return {'id': _normalize(order_id)}\n\n"
        "def _normalize(val: str) -> str:\n"
        "    return val.strip()\n"
    )
    assert (
        ToolEntryMustBeFirstDef().check(
            py_file, py_file.read_text(), _ctx(tmp_path)
        )
        == []
    )


def test_t016_requires_dict_return_annotation_on_python_tool(
    tmp_path: Path,
) -> None:
    tool_dir = tmp_path / "tools" / "lookup_order" / "python_function"
    tool_dir.mkdir(parents=True)
    py_file = tool_dir / "python_code.py"

    py_file.write_text(
        "def lookup_order(order_id: str = ''):\n    return {'id': order_id}\n"
    )
    res = ToolReturnDictAnnotation().check(
        py_file, py_file.read_text(), _ctx(tmp_path)
    )
    assert len(res) == 1
    assert res[0].rule_id == "T016"

    for valid_ret in ("dict", "dict[str, str]", "Dict[str, Any]"):
        py_file.write_text(
            f"def lookup_order(order_id: str = '') -> {valid_ret}:\n"
            "    return {'id': order_id}\n"
        )
        assert (
            ToolReturnDictAnnotation().check(
                py_file, py_file.read_text(), _ctx(tmp_path)
            )
            == []
        )


def test_c011_flags_state_none_assignments_in_callbacks_and_tools(
    tmp_path: Path,
) -> None:
    cb_file = (
        tmp_path
        / "agents"
        / "root"
        / "before_model_callbacks_01"
        / "python_code.py"
    )
    cb_file.parent.mkdir(parents=True)
    cb_file.write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        "    s = callback_context.state\n"
        "    s['account_id'] = None\n"
        "    callback_context.state.update({'user_role': None})\n"
        "    local_cache = {}\n"
        "    local_cache['temp'] = None\n"
        "    return None\n"
    )
    cb_res = CallbackStateNoneAssignment().check(
        cb_file, cb_file.read_text(), _ctx(tmp_path)
    )
    assert len(cb_res) == 2  # noqa: PLR2004
    assert all(r.rule_id == "C011" for r in cb_res)

    tool_file = tmp_path / "tools" / "clear_slot" / "python_function.py"
    tool_file.parent.mkdir(parents=True)
    tool_file.write_text(
        "def clear_slot() -> dict:\n"
        "    context.state['slot'] = ''\n"
        "    return {'ok': True}\n"
    )
    assert (
        ToolStateNoneAssignment().check(
            tool_file, tool_file.read_text(), _ctx(tmp_path)
        )
        == []
    )


def test_c012_flags_unreturned_mutations_in_after_model_callback(
    tmp_path: Path,
) -> None:
    cb_file = (
        tmp_path
        / "agents"
        / "root"
        / "after_model_callbacks"
        / "cb_01"
        / "python_code.py"
    )
    cb_file.parent.mkdir(parents=True)

    # Bad 1: Mutates llm_response.content.parts without returning llm_response
    cb_file.write_text(
        "def after_model_callback(callback_context, llm_response):\n"
        "    llm_response.content.parts.append(Part.from_text(text='bye'))\n"
        "    return None\n"
    )
    res1 = AfterModelUnreturnedResponse().check(
        cb_file, cb_file.read_text(), _ctx(tmp_path)
    )
    assert len(res1) == 1
    assert res1[0].rule_id == "C012"

    # Bad 2: Standalone LlmResponse.from_parts(...) expression without return
    cb_file.write_text(
        "def after_model_callback(callback_context, llm_response):\n"
        "    LlmResponse.from_parts(parts=[Part.from_text(text='fixed')])\n"
    )
    res2 = AfterModelUnreturnedResponse().check(
        cb_file, cb_file.read_text(), _ctx(tmp_path)
    )
    assert len(res2) == 1

    # Good: Explicitly returns mutated llm_response
    cb_file.write_text(
        "def after_model_callback(callback_context, llm_response):\n"
        "    llm_response.content.parts.append(Part.from_text(text='bye'))\n"
        "    return llm_response\n"
    )
    assert (
        AfterModelUnreturnedResponse().check(
            cb_file, cb_file.read_text(), _ctx(tmp_path)
        )
        == []
    )


def test_c018_catches_part_and_llm_response_traps(tmp_path: Path) -> None:
    cb_file = (
        tmp_path
        / "agents"
        / "root"
        / "before_model_callbacks_01"
        / "python_code.py"
    )
    cb_file.parent.mkdir(parents=True)
    cb_file.write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        "    p1 = Part.from_text(text='Hold on', partial=True)\n"
        "    p2 = Part.from_end_session(session_escalated=True)\n"
        "    r1 = LlmResponse.from_parts(\n"
        "        parts=[Part.from_function_call(name='lookup', args={})]\n"
        "    )\n"
        "    r1.partial = True\n"
        "    r2 = LlmResponse.from_parts(\n"
        "        parts=[Part.from_text(text='<warm> One moment please.')]\n"
        "    )\n"
        "    r2.partial = True\n"
        "    return LlmResponse.from_parts(parts=[])\n"
    )
    res = CallbackLlmResponseTraps().check(
        cb_file, cb_file.read_text(), _ctx(tmp_path)
    )
    assert len(res) == 5  # noqa: PLR2004
    assert all(r.rule_id == "C018" for r in res)

    # Valid inactivity silence handler + plain-text partial response
    cb_file.write_text(
        "def before_model_callback(callback_context, llm_request):\n"
        "    if llm_request.last_user_content == '<no user activity>':\n"
        "        return LlmResponse.from_parts(parts=[])\n"
        "    bridge = LlmResponse.from_parts(\n"
        "        parts=[Part.from_text(text='Let me check that now.')]\n"
        "    )\n"
        "    bridge.partial = True\n"
        "    return bridge\n"
    )
    assert (
        CallbackLlmResponseTraps().check(
            cb_file, cb_file.read_text(), _ctx(tmp_path)
        )
        == []
    )


def test_c019_catches_unimported_typing_blocked_imports_and_threadpool(
    tmp_path: Path,
) -> None:
    py_file = tmp_path / "tools" / "fetch_profile" / "python_code.py"
    py_file.parent.mkdir(parents=True)
    py_file.write_text(
        "import requests\n"
        "from concurrent.futures import ThreadPoolExecutor\n\n"
        "def fetch_profile(user_id: Optional[str] = '') -> Dict[str, Any]:\n"
        "    with ThreadPoolExecutor() as pool:\n"
        "        pool.submit(tools.lookup_account, {'id': user_id})\n"
        "    return {}\n"
    )
    res = ToolSandboxTypingAndImports().check(
        py_file, py_file.read_text(), _ctx(tmp_path)
    )
    messages = "\n".join(r.message for r in res)
    assert "requests" in messages
    assert "Optional" in messages
    assert "Dict" in messages
    assert "Any" in messages
    assert "ThreadPoolExecutor" in messages

    # Clean version with ces_requests, explicit typing imports, and async_tools
    py_file.write_text(
        "import asyncio\n"
        "from typing import Any\n"
        "from ces_requests import ces_requests\n\n"
        "async def fetch_profile(user_id: str = '') -> dict[str, Any]:\n"
        "    await asyncio.gather(async_tools.lookup_account({'id': user_id}))\n"
        "    return {}\n"
    )
    assert (
        ToolSandboxTypingAndImports().check(
            py_file, py_file.read_text(), _ctx(tmp_path)
        )
        == []
    )
    assert (
        CallbackSandboxTypingAndImports().check(
            py_file, py_file.read_text(), _ctx(tmp_path)
        )
        == []
    )


def test_i020_catches_unsupported_ces_jinja_syntax(tmp_path: Path) -> None:
    inst = tmp_path / "agents" / "root_agent" / "instruction.txt"
    inst.parent.mkdir(parents=True)
    inst.write_text(
        "{# Internal author note #}\n"
        "{% if 'admin' not in roles %}\n"
        "Hello {{ customer['first_name'] }}!\n"
        "{% endif %}\n"
        "<inline_example>\n"
        "{{ ignored_in_example['x'] }}\n"
        "</inline_example>\n"
    )
    res = CesJinjaSubsetSyntax().check(inst, inst.read_text(), _ctx(tmp_path))
    assert len(res) == 3  # noqa: PLR2004
    assert all(r.rule_id == "I020" for r in res)

    inst.write_text(
        "{% if not ('admin' in roles) %}\n"
        "Hello {{ customer.first_name }}!\n"
        "{% endif %}\n"
    )
    assert (
        CesJinjaSubsetSyntax().check(inst, inst.read_text(), _ctx(tmp_path))
        == []
    )


def test_a014_a015_a016_and_s009_config_and_guardrail_rules(
    tmp_path: Path,
) -> None:
    # Async tool without inactivityTimeout
    tdir = tmp_path / "tools" / "slow_job"
    tdir.mkdir(parents=True)
    (tdir / "slow_job.json").write_text(
        json.dumps({"displayName": "slow_job", "executionType": "ASYNCHRONOUS"})
    )

    # 11 enabled llmPolicy guardrails + 1 contentFilter with spaced RE2 {10, 15}
    for i in range(11):
        gdir = tmp_path / "guardrails" / f"policy_{i:02d}"
        gdir.mkdir(parents=True)
        (gdir / f"policy_{i:02d}.json").write_text(
            json.dumps(
                {
                    "displayName": f"policy_{i:02d}",
                    "enabled": True,
                    "llmPolicy": {"prompt": "Check {{guardrail_instruction}}"},
                }
            )
        )

    bad_cf_dir = tmp_path / "guardrails" / "pii_filter"
    bad_cf_dir.mkdir(parents=True)
    (bad_cf_dir / "pii_filter.json").write_text(
        json.dumps(
            {
                "displayName": "pii_filter",
                "contentFilter": {"matchContentsRegexp": [r"\b\d{10, 15}\b"]},
            }
        )
    )

    app_file = tmp_path / "app.json"
    decls = [
        {"name": f"var_{i}", "schema": {"type": "STRING"}} for i in range(96)
    ]
    app_data = {
        "name": "demo",
        "displayName": "Demo",
        "variableDeclarations": decls,
    }
    app_file.write_text(json.dumps(app_data))

    ctx = _ctx(tmp_path)
    assert (
        len(
            AsyncToolMissingInactivityTimeout().check(
                app_file, app_file.read_text(), ctx
            )
        )
        == 1
    )
    assert (
        len(VariableCountLimit().check(app_file, app_file.read_text(), ctx))
        == 1
    )
    assert (
        len(
            LlmPolicyGuardrailLimit().check(app_file, app_file.read_text(), ctx)
        )
        == 1
    )
    s009_res = GuardrailRe2QuantifierSpacing().check(bad_cf_dir, "", ctx)
    assert len(s009_res) == 1
    assert s009_res[0].rule_id == "S009"
    assert "{10,15}" in s009_res[0].fix_suggestion

    # Fix inactivityTimeout and RE2 quantifier
    app_data["audioProcessingConfig"] = {"inactivityTimeout": "20s"}
    app_data["variableDeclarations"] = decls[:10]
    app_file.write_text(json.dumps(app_data))
    (bad_cf_dir / "pii_filter.json").write_text(
        json.dumps(
            {
                "displayName": "pii_filter",
                "contentFilter": {"matchContentsRegexp": [r"\b\d{10,15}\b"]},
            }
        )
    )
    assert (
        AsyncToolMissingInactivityTimeout().check(
            app_file, app_file.read_text(), ctx
        )
        == []
    )
    assert VariableCountLimit().check(app_file, app_file.read_text(), ctx) == []
    assert GuardrailRe2QuantifierSpacing().check(bad_cf_dir, "", ctx) == []


def test_a016_matches_attached_guardrails_by_snake_case_display_name(
    tmp_path: Path,
) -> None:
    # YAML guardrails keyed by ``display_name`` (dir names differ) must still
    # count as attached when ``app.yaml`` references the display name.
    display_names = [f"Policy {i:02d}" for i in range(11)]
    for i, disp in enumerate(display_names):
        gdir = tmp_path / "guardrails" / f"g{i:02d}"
        gdir.mkdir(parents=True)
        (gdir / f"g{i:02d}.yaml").write_text(
            f"display_name: {disp}\nenabled: true\n"
            "llm_policy:\n  prompt: Check it\n"
        )
    app_file = tmp_path / "app.yaml"
    app_file.write_text(
        "name: demo\nguardrails:\n"
        + "".join(f"  - {disp}\n" for disp in display_names)
    )
    ctx = _ctx(tmp_path)
    results = LlmPolicyGuardrailLimit().check(
        app_file, app_file.read_text(), ctx
    )
    assert [r.rule_id for r in results] == ["A016"]


def test_sample_support_agent_passes_all_runtime_trap_rules() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    template_root = (
        repo_root
        / ".agents"
        / "skills"
        / "cxas-agent-foundry"
        / "assets"
        / "project-template"
    )
    cfg = LintConfig.load(template_root)
    app_dir = template_root / cfg.app_dir
    discovery = Discovery(app_dir, template_root / cfg.evals_dir)
    ctx = build_context(template_root, cfg, discovery)
    reg = build_registry()
    report = LintReport()
    pr3_rules = {
        "T015",
        "T016",
        "C011",
        "C012",
        "C018",
        "C019",
        "I020",
        "A014",
        "A015",
        "A016",
        "S009",
    }
    run_rules(reg, cfg, ctx, discovery, report, specific_rules=pr3_rules)
    assert report.results == [], [str(r) for r in report.results]


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _pylib_app(root: Path, files: dict[str, str | dict[str, object]]) -> Path:
    base: dict[str, str | dict[str, object]] = {
        "app.json": {"displayName": "Demo", "rootAgent": "root_agent"},
        "agents/root_agent/root_agent.json": '{"displayName":"root_agent","tools":["end_session"]}',
        "agents/root_agent/instruction.txt": "<role>Assistant</role>\n",
        **files,
    }
    for rel, body in base.items():
        _write(root / rel, json.dumps(body) if isinstance(body, dict) else body)
    return root


def _run_c019(root: Path, app_dir: Path | None = None) -> LintReport:
    cfg = LintConfig.load(root)
    disc = Discovery(app_dir or root, root / "evals")
    ctx, rep = build_context(root, cfg, disc), LintReport()
    run_rules(build_registry(), cfg, ctx, disc, rep, specific_rules={"C019"})
    return rep


def _bsrc(
    mods: dict[str, tuple[str, bool]], tail: str = "", pre: str = ""
) -> str:
    return f"{pre}{BUNDLE_START_MARKER}\ndef _cxas_install_bundle():\n    _modules = {mods!r}\n{BUNDLE_END_MARKER}\n{tail}"


_BAD_HTTP = "import requests\ndef fetch(ids: List[str]) -> Optional[str]:\n    return None\n"
_BAD_POOL = "import subprocess\nfrom concurrent.futures import ThreadPoolExecutor\ndef run_all() -> dict:\n    with ThreadPoolExecutor() as pool:\n        pool.submit(tools.lookup, {})\n    return {}\n"
_CLEAN_PY = "from __future__ import annotations\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import requests\n    from typing import List, Optional\ndef normalize(items: List[str]) -> Optional[str]:\n    return items[0] if items else None\n"
_CONS_PY = "from . import requests\nfrom ces_requests import ces_requests\ndef call() -> dict[str, bool]:\n    return {'ok': requests.ok()}\n"
_RUN_PY = "from concurrent.futures import ThreadPoolExecutor\ndef go() -> dict:\n    with ThreadPoolExecutor() as pool:\n        pool.submit(tools.fetch_order, {})\n    return {}\n"


def test_c019_lints_raw_and_clean_core_python_lib_modules(
    tmp_path: Path,
) -> None:
    bad_core, clean_core = tmp_path / "bad_core", tmp_path / "clean_core"
    _pylib_app(
        bad_core,
        {
            "python_lib/http_client.py": _BAD_HTTP,
            "python_lib/subpkg/__init__.py": "",
            "python_lib/subpkg/helper.py": _BAD_POOL,
        },
    )
    by_file: dict[str, list[str]] = {}
    for res in _run_c019(tmp_path, bad_core).results:
        assert (res.rule_id, res.severity) == ("C019", Severity.ERROR)
        by_file.setdefault(res.file, []).append(res.message)
    http_m = "\n".join(by_file["bad_core/python_lib/http_client.py"])
    help_m = "\n".join(by_file["bad_core/python_lib/subpkg/helper.py"])
    assert all(t in http_m for t in ("requests", "List", "Optional"))
    assert all(t in help_m for t in ("subprocess", "ThreadPoolExecutor"))

    _pylib_app(
        clean_core,
        {
            "python_lib/clean.py": _CLEAN_PY,
            "python_lib/subpkg/__init__.py": "",
            "python_lib/subpkg/requests.py": "def ok() -> bool: return True\n",
            "python_lib/subpkg/consumer.py": _CONS_PY,
        },
    )
    assert _run_c019(tmp_path, clean_core).results == []


def test_c019_catches_violations_inside_bundled_callback_and_tool(
    tmp_path: Path,
) -> None:
    cb_rel = "agents/root_agent/before_model_callbacks/cb_1/python_code.py"
    tool_rel = "tools/lookup/python_function/python_code.py"
    files: dict[str, str | dict[str, object]] = {
        "python_lib/shared_bad.py": _BAD_HTTP,
        "python_lib/subpkg/__init__.py": "",
        "python_lib/subpkg/runner.py": _RUN_PY,
        cb_rel: "from python_lib.shared_bad import fetch\ndef before_model_callback(c, r):\n    return fetch([])\n",
        tool_rel: "from python_lib.subpkg.runner import go\ndef lookup() -> dict:\n    return go()\n",
    }
    _pylib_app(tmp_path, files)
    bundle_python_lib(tmp_path)
    shutil.rmtree(tmp_path / "python_lib")

    res = _run_c019(tmp_path).results
    cb_f = [r for r in res if r.file == cb_rel]
    tl_f = [r for r in res if r.file == tool_rel]
    assert (bool(cb_f), all(r.line is None for r in cb_f)) == (True, True)
    cb_txt = "\n".join(r.message for r in cb_f)
    exp = (
        "[bundled module 'python_lib.shared_bad' line 1]",
        "requests",
        "[bundled module 'python_lib.shared_bad' line 2]",
        "List",
        "Optional",
    )
    assert all(tok in cb_txt for tok in exp)
    assert (len(tl_f), tl_f[0].line) == (1, None)
    assert (
        "[bundled module 'python_lib.subpkg.runner' line 4]" in tl_f[0].message
    )
    assert "ThreadPoolExecutor" in tl_f[0].message


def test_c019_direct_bundled_source_and_clean_bundle(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    cb_m = {
        "python_lib": ("", True),
        "python_lib.bad": ("import httpx\n", False),
    }
    bad = _bsrc(cb_m, "def before_model_callback(c, r):\n    return None\n")
    cb = _write(
        tmp_path / "agents/root/before_model_callbacks/cb_1/python_code.py", bad
    )
    res = CallbackSandboxTypingAndImports().check(cb, bad, ctx)
    assert (len(res), res[0].line) == (1, None)
    assert "[bundled module 'python_lib.bad' line 1]" in res[0].message
    assert "httpx" in res[0].message

    ok_m = {
        "python_lib": ("", True),
        "python_lib.ok": ("def ping() -> dict: return {}\n", False),
    }
    clean = _bsrc(ok_m, "def ok() -> dict:\n    return {}\n")
    tf = _write(tmp_path / "tools/ok/python_function/python_code.py", clean)
    assert ToolSandboxTypingAndImports().check(tf, clean, ctx) == []


def test_c019_handles_malformed_bundles_and_null_bytes_gracefully(
    tmp_path: Path,
) -> None:
    ctx = _ctx(tmp_path)
    rules = (
        CallbackSandboxTypingAndImports(),
        ToolSandboxTypingAndImports(),
        PythonLibSandboxTypingAndImports(),
    )
    bads = (
        f"{BUNDLE_START_MARKER}\n_modules = {{1: (\n{BUNDLE_END_MARKER}\n",
        f"{BUNDLE_START_MARKER}\n_modules = [1, 2]\n{BUNDLE_END_MARKER}\n",
        f"{BUNDLE_START_MARKER}\ndef ok(): return 1\n",
        f"{BUNDLE_START_MARKER}\n_modules = {{'a': ('x\\x00y', False)}}\n{BUNDLE_END_MARKER}\n",
        "def broken():\n    x = '\x00'\n",
    )
    for src in bads:
        py = _write(tmp_path / "python_lib/edge.py", src)
        for rule in rules:
            assert rule.check(py, src, ctx) == []


def test_inspect_shared_bundle_source_handles_bom_and_malformed() -> None:
    mods = {"python_lib": ("", True), "python_lib.mod": ("X = 1\n", False)}
    r = inspect_shared_bundle_source(
        _bsrc(mods, "X = 2\n", "\ufeff"), path=Path("ep.py")
    )
    assert (r.has_bundle, r.error, r.bundled_modules) == (True, None, mods)

    p = inspect_shared_bundle_source("X = 1\n")
    assert (p.has_bundle, p.bundled_modules, p.error) == (False, {}, None)

    for raw in (
        f"{BUNDLE_START_MARKER}\n_modules = {{1: (\n{BUNDLE_END_MARKER}\n",
        f"{BUNDLE_START_MARKER}\n\x00\n{BUNDLE_END_MARKER}\n",
    ):
        b = inspect_shared_bundle_source(raw)
        assert (b.has_bundle, b.bundled_modules, b.error is not None) == (
            True,
            {},
            True,
        )


def test_c019_catches_blocked_imports_in_functions_except_and_match(
    tmp_path: Path,
) -> None:
    _pylib_app(
        tmp_path,
        {
            "python_lib/lazy_http.py": "def fetch() -> dict:\n    import requests\n    return {}\n",
            "python_lib/except_http.py": "try:\n    from ces_requests import ces_requests\nexcept ImportError:\n    import requests\n",
            "python_lib/match_http.py": "def pick(mode: str) -> None:\n    match mode:\n        case 'a':\n            import httpx\n",
        },
    )
    by_file = {r.file: r.message for r in _run_c019(tmp_path).results}
    assert "requests" in by_file.get("python_lib/lazy_http.py", "")
    assert "requests" in by_file.get("python_lib/except_http.py", "")
    assert "httpx" in by_file.get("python_lib/match_http.py", "")
