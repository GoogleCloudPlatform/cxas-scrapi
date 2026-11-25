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

"""Unit, round-trip, tamper, and security tests for ``python_bundler``."""

from __future__ import annotations

import ast
import hashlib
import os
import re
import shutil
import sys
from typing import TYPE_CHECKING

import pytest
import yaml

from cxas_scrapi.core.python_bundler import (
    BUNDLE_DIGEST_HEX_LEN,
    BUNDLE_SENTINEL_NAME,
    MAX_BUNDLE_BYTES_PER_FILE,
    BundleDigestMismatchError,
    BundleSizeError,
    PythonBundlerError,
    _render_bundle,
    bundle_shared_python,
    inspect_shared_bundle,
    strip_shared_bundles,
    synthesize_python_env_files,
)

if TYPE_CHECKING:
    from pathlib import Path

ENTRYPOINT_SRC = (
    "import python_lib.tricky\n"
    "def before_model_callback(callback_context, llm_request):\n"
    "    return python_lib.tricky.VALUE\n"
)

TRICKY_SOURCES = {
    "comma_quote_dict_and_call": (
        'CFG = {"a": "x", "b": "y"}\n'
        "def foo(a, b):\n"
        "    return a + b\n"
        'VALUE = foo("a", "b") + CFG["a"]\n'
    ),
    "single_and_double_quotes": (
        "S1 = 'it\\'s'\n"
        'S2 = "say \\"hi\\""\n'
        "S3 = '\", \"'\n"
        "S4 = \"', '\"\n"
        "VALUE = S1 + S2 + S3 + S4\n"
    ),
    "triple_quoted_docstrings": (
        '"""Module doc with "quotes", \'single\' and ", " inside."""\n'
        "MULTI = '''line one\n"
        "line \"two\", 'three'\n"
        "'''\n"
        "def f():\n"
        '    """Doc: ", " and \\"escaped\\"."""\n'
        "    return MULTI\n"
        "VALUE = f()\n"
    ),
    "backslashes_and_regexes": (
        "import re\n"
        'PAT = re.compile(r"\\b(?:a|b)\\s+\\d{2}\\\\", re.IGNORECASE)\n'
        'WIN = "C:\\\\temp\\\\new\\tfile"\n'
        "RAW = r'\\n is not a newline, \", \" either'\n"
        "VALUE = PAT.pattern + WIN + RAW\n"
    ),
    "unicode": (
        'GREETING = "Grüße – 日本語 🙂, «guillemets», “curly”"\n'
        "VALUE = GREETING\n"
    ),
    "multiline_json_literal": (
        "TABLE = {\n"
        '    "brand_a": {"display_name": "Brand A", "urls": ["a", "b"]},\n'
        '    "brand_b": {"display_name": "brand_b", "urls": []},\n'
        "}\n"
        'VALUE = TABLE["brand_a"]["display_name"]\n'
    ),
    "embedded_bundle_lookalike": (
        '# exec(compile(\'x\', "python_lib/evil.py", "exec"), '
        "_cxas_mod.__dict__)\n"
        'TEXT = \'exec(compile("y", "python_lib/evil.py", "exec"), '
        "_cxas_mod.__dict__)'\n"
        "VALUE = TEXT\n"
    ),
}

LOSSLESS_ENTRYPOINTS = {
    "plain": ENTRYPOINT_SRC,
    "no_trailing_newline": ENTRYPOINT_SRC.rstrip("\n"),
    "blank_lines_and_multiline_string": (
        'import python_lib.tricky\n\n\n\nTEXT = """a\n\n\n\nb"""\n\n\n'
    ),
    "docstring_then_future": (
        '"""Doc."""\nfrom __future__ import annotations\n'
        "import python_lib.tricky\n"
    ),
}


def _make_entrypoint(app_dir: Path, name: str, source: str) -> Path:
    cb_dir = app_dir / "agents" / "root_agent" / "before_model_callbacks" / name
    cb_dir.mkdir(parents=True, exist_ok=True)
    ep = cb_dir / "python_code.py"
    ep.write_text(source, encoding="utf-8")
    return ep


def _purge_python_lib_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for mod in [
        m
        for m in list(sys.modules)
        if m == "python_lib" or m.startswith("python_lib.")
    ]:
        monkeypatch.delitem(sys.modules, mod, raising=False)
    monkeypatch.setattr(
        sys,
        "meta_path",
        [
            f
            for f in sys.meta_path
            if not getattr(f, "_cxas_meta_finder", False)
        ],
    )


def _extract_bundle_block(bundled: str) -> str:
    tree = ast.parse(bundled)
    bundle_if = next(n for n in tree.body if isinstance(n, ast.If))
    assert bundle_if.end_lineno is not None
    lines = bundled.splitlines(keepends=True)
    return "".join(lines[bundle_if.lineno - 1 : bundle_if.end_lineno])


def _make_tricky_app(tmp_path: Path, module_src: str) -> tuple[Path, Path]:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "__init__.py").write_text('"""Shared lib."""\n', encoding="utf-8")
    (plib / "tricky.py").write_text(module_src, encoding="utf-8")
    cb_dir = app_dir / "agents" / "a" / "before_model_callbacks" / "cb_01"
    cb_dir.mkdir(parents=True)
    ep = cb_dir / "python_code.py"
    ep.write_text(ENTRYPOINT_SRC, encoding="utf-8")
    return app_dir, ep


def _bundled_tricky_app(tmp_path: Path) -> tuple[Path, Path, str]:
    app_dir, ep = _make_tricky_app(
        tmp_path, TRICKY_SOURCES["comma_quote_dict_and_call"]
    )
    bundle_shared_python(app_dir)
    return app_dir, ep, ep.read_text(encoding="utf-8")


def _exec_bundled(content: str) -> object:
    for mod in [
        m
        for m in list(sys.modules)
        if m == "python_lib" or m.startswith("python_lib.")
    ]:
        sys.modules.pop(mod, None)
    scope: dict[str, object] = {}
    exec(content, scope)
    return scope["before_model_callback"](None, None)  # type: ignore[operator]


# ---------------------------------------------------------------------------
# Bundling, tree-shaking, native pythonEnvFiles, and layout discovery
# ---------------------------------------------------------------------------


def test_ast_tree_shaking(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "guards.py").write_text(
        "from python_lib.common import x\ndef check(): return x()\n"
    )
    (plib / "common.py").write_text("def x(): return 42\n")
    (plib / "unused_heavy.py").write_text("import json\n# lots of stuff")

    agent_dir = (
        app_dir / "agents" / "my_agent" / "before_model_callbacks" / "cb_1"
    )
    agent_dir.mkdir(parents=True)
    ep = agent_dir / "python_code.py"
    ep.write_text(
        "from __future__ import annotations\nimport python_lib.guards\ndef before_model_callback(cb, llm_request):\n    return python_lib.guards.check()"
    )

    after_tool_dir = (
        app_dir / "agents" / "my_agent" / "after_tool_callbacks" / "cb_2"
    )
    after_tool_dir.mkdir(parents=True)
    ep2 = after_tool_dir / "python_code.py"
    ep2.write_text(
        "import python_lib.common\ndef after_tool_callback():\n    return python_lib.common.x()"
    )

    bundle_shared_python(app_dir)
    assert ep.is_file()
    content = ep.read_text()
    assert "unused_heavy" not in content
    assert "common" in content
    assert "guards" in content
    assert f"if {BUNDLE_SENTINEL_NAME} :=" in ep2.read_text()
    # Topological sort check: common should be registered before guards
    common_idx = content.find("python_lib.common")
    guards_idx = content.find("python_lib.guards")
    assert common_idx < guards_idx

    # Verify full 64-char lowercase hex digests and zero comment lines in block
    tree = ast.parse(content)
    bundle_if = next(n for n in tree.body if isinstance(n, ast.If))
    assert isinstance(bundle_if.test, ast.NamedExpr)
    assert isinstance(bundle_if.test.value, ast.Constant)
    header_digest = bundle_if.test.value.value
    assert isinstance(header_digest, str)
    assert re.fullmatch(r"[0-9a-f]{64}", header_digest)
    assert len(header_digest) == BUNDLE_DIGEST_HEX_LEN
    mods_assign = next(
        s
        for s in bundle_if.body
        if isinstance(s, ast.Assign)
        and isinstance(s.targets[0], ast.Name)
        and s.targets[0].id == "_CXAS_MODS"
    )
    mods_data = ast.literal_eval(mods_assign.value)
    assert len(mods_data) == 2  # noqa: PLR2004
    assert [entry[0] for entry in mods_data] == [
        "python_lib.common",
        "python_lib.guards",
    ]
    assert all(re.fullmatch(r"[0-9a-f]{64}", entry[3]) for entry in mods_data)

    lines = content.splitlines()
    assert bundle_if.end_lineno is not None
    block_lines = lines[bundle_if.lineno - 1 : bundle_if.end_lineno]
    assert not any(line.lstrip().startswith("#") for line in block_lines)

    # Verify execution + warm-sandbox re-execution with zero temp leaks
    for mod in [
        m
        for m in list(sys.modules)
        if m == "python_lib" or m.startswith("python_lib.")
    ]:
        sys.modules.pop(mod, None)
    sys.meta_path[:] = [
        f for f in sys.meta_path if not getattr(f, "_cxas_meta_finder", False)
    ]
    leaked_names = {
        "_cxas_mach",
        "_cxas_sys",
        "_cxas_types",
        "_cxas_finder",
        "_CxasFinder",
        "_CXAS_MODS",
        "_cxas_evicted",
        "_cxas_m",
        "_cxas_is_pkg",
        "_cxas_fn",
        "_cxas_dig",
        "_cxas_src",
        "_cxas_p",
        "_cxas_attr",
        "_cxas_old",
        "_cxas_pm",
    }
    scope1: dict[str, object] = {}
    exec(content, scope1)
    assert scope1["before_model_callback"](None, None) == 42  # type: ignore[operator]
    assert scope1[BUNDLE_SENTINEL_NAME] == header_digest
    assert leaked_names.isdisjoint(scope1)

    # Warm-sandbox re-execution skips exec() branches yet del must not raise NameError
    scope2: dict[str, object] = {}
    exec(content, scope2)
    assert scope2["before_model_callback"](None, None) == 42  # type: ignore[operator]
    assert leaked_names.isdisjoint(scope2)


def test_pooled_sandbox_two_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir1 = tmp_path / "app1"
    app_dir2 = tmp_path / "app2"
    for ad in (app_dir1, app_dir2):
        plib = ad / "python_lib"
        plib.mkdir(parents=True)
        cb_dir = (
            ad
            / "agents"
            / "my_agent"
            / "my_agent_callbacks"
            / "before_model_callbacks"
        )
        cb_dir.mkdir(parents=True)
        (cb_dir / "python_code.py").write_text(
            "import python_lib.guards\ndef before_model_callback(): return python_lib.guards.VAL\n"
        )

    (app_dir1 / "python_lib" / "guards.py").write_text("VAL = 1")
    (app_dir2 / "python_lib" / "guards.py").write_text("VAL = 2")

    bundle_shared_python(app_dir1)
    bundle_shared_python(app_dir2)

    content1 = (
        app_dir1
        / "agents"
        / "my_agent"
        / "my_agent_callbacks"
        / "before_model_callbacks"
        / "python_code.py"
    ).read_text()
    content2 = (
        app_dir2
        / "agents"
        / "my_agent"
        / "my_agent_callbacks"
        / "before_model_callbacks"
        / "python_code.py"
    ).read_text()

    _purge_python_lib_modules(monkeypatch)

    scope1: dict[str, object] = {}
    exec(content1, scope1)
    assert scope1["before_model_callback"]() == 1  # type: ignore[operator]

    scope2: dict[str, object] = {}
    exec(content2, scope2)
    assert scope2["before_model_callback"]() == 2  # type: ignore[operator]


def test_ces_function_parser_constraints(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "guards.py").write_text("def helper(): pass")

    cb_dir = app_dir / "agents" / "a" / "a_callbacks" / "before_model_callbacks"
    cb_dir.mkdir(parents=True)
    cb_dir.joinpath("python_code.py").write_text(
        "import python_lib.guards\ndef before_model_callback(a: int) -> int: return 1"
    )

    bundle_shared_python(app_dir)
    content = cb_dir.joinpath("python_code.py").read_text()

    tree = ast.parse(content)
    first_func = next(
        (
            n
            for n in ast.iter_child_nodes(tree)
            if isinstance(n, ast.FunctionDef)
        ),
        None,
    )
    assert first_func is not None
    assert first_func.name == "before_model_callback"
    assert "__file__" not in content


def test_native_python_env(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "guards.py").write_text("VAL = 1")
    cb_dir = app_dir / "agents" / "a" / "a_callbacks" / "before_model_callbacks"
    cb_dir.mkdir(parents=True)
    orig_ep = "import python_lib.guards\ndef x(): pass"
    cb_dir.joinpath("python_code.py").write_text(orig_ep)

    synthesize_python_env_files(app_dir)
    bundle_shared_python(app_dir, native_python_env=True)

    assert cb_dir.joinpath("python_code.py").read_text() == orig_ep
    yaml_path = app_dir / "pythonEnvFiles" / "pythonEnvFiles.yaml"
    assert yaml_path.exists()
    manifest = yaml.safe_load(yaml_path.read_text("utf-8"))
    assert isinstance(manifest["pythonEnvFiles"], list)
    assert manifest["pythonEnvFiles"] == [
        {
            "name": "python-lib-guards",
            "filePath": "content/python_lib/guards.py",
        }
    ]


def test_native_python_env_collision_safe_ids(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    (plib / "very_long_shared_namespace_segment").mkdir(parents=True)
    for i in range(4):
        (
            plib
            / "very_long_shared_namespace_segment"
            / f"module_variant_{i}.py"
        ).write_text(f"V = {i}\n", encoding="utf-8")
    orig = (
        "import python_lib.very_long_shared_namespace_segment.module_variant_0\n"
        "def cb():\n    return 0\n"
    )
    cb = _make_entrypoint(app_dir, "cb1", orig)

    synthesize_python_env_files(app_dir)
    bundle_shared_python(app_dir, native_python_env=True)

    assert cb.read_text(encoding="utf-8") == orig
    assert BUNDLE_SENTINEL_NAME not in cb.read_text(encoding="utf-8")

    manifest = yaml.safe_load(
        (app_dir / "pythonEnvFiles" / "pythonEnvFiles.yaml").read_text(
            encoding="utf-8"
        )
    )
    entries = manifest["pythonEnvFiles"]
    ids = [e["name"] for e in entries]
    assert len(ids) == 4  # noqa: PLR2004
    assert len(set(ids)) == 4  # noqa: PLR2004
    assert all(5 <= len(item) <= 36 for item in ids)  # noqa: PLR2004


def test_synthesize_python_env_files_prunes_deleted_modules(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "keep.py").write_text("K = 1\n", encoding="utf-8")
    (app_dir / "python_lib" / "old.py").write_text("O = 2\n", encoding="utf-8")

    synthesize_python_env_files(app_dir)
    (app_dir / "python_lib" / "old.py").unlink()
    synthesize_python_env_files(app_dir)

    yaml_text = (app_dir / "pythonEnvFiles" / "pythonEnvFiles.yaml").read_text(
        encoding="utf-8"
    )
    assert "old.py" not in yaml_text
    assert not (
        app_dir / "pythonEnvFiles" / "content" / "python_lib" / "old.py"
    ).exists()


def test_flat_ces_callback_layout_bundled_and_stripped(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "guards.py").write_text(
        "def check():\n    return None\n", encoding="utf-8"
    )
    entrypoint = (
        "import python_lib.guards\n"
        "def before_model_callback(cb, llm_request):\n"
        "    return python_lib.guards.check()\n"
    )
    flat_cb = (
        app_dir
        / "agents"
        / "root_agent"
        / "before_model_callbacks_01"
        / "python_code.py"
    )
    flat_cb.parent.mkdir(parents=True)
    flat_cb.write_text(entrypoint, encoding="utf-8")

    bundle_shared_python(app_dir)
    assert f"if {BUNDLE_SENTINEL_NAME} :=" in flat_cb.read_text(
        encoding="utf-8"
    )

    assert strip_shared_bundles(app_dir) == [flat_cb]
    assert flat_cb.read_text(encoding="utf-8") == entrypoint


def test_bundle_discovers_callbacks_dir_and_deep_nested_callbacks(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "util.py").write_text("X = 1\n", encoding="utf-8")

    ep_callbacks = (
        app_dir
        / "agents"
        / "a"
        / "callbacks"
        / "before_model_callbacks"
        / "python_code.py"
    )
    ep_deep = (
        app_dir
        / "agents"
        / "a"
        / "a_callbacks"
        / "before_model_callbacks"
        / "cb1"
        / "python_code.py"
    )
    src = "import python_lib.util\ndef before_model_callback(c, r):\n    return python_lib.util.X\n"
    for ep in (ep_callbacks, ep_deep):
        ep.parent.mkdir(parents=True)
        ep.write_text(src, encoding="utf-8")

    bundle_shared_python(app_dir)

    assert BUNDLE_SENTINEL_NAME in ep_callbacks.read_text(encoding="utf-8")
    assert BUNDLE_SENTINEL_NAME in ep_deep.read_text(encoding="utf-8")


def test_bundle_preserves_shebang_coding_cookie_and_module_docstring(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "helper.py").write_text(
        "VAL = 1\n", encoding="utf-8"
    )

    cb1 = (
        app_dir
        / "agents"
        / "a"
        / "before_model_callbacks"
        / "cb_shebang"
        / "python_code.py"
    )
    cb1.parent.mkdir(parents=True)
    cb1.write_text(
        "#!/usr/bin/env python3\n"
        "# -*- coding: utf-8 -*-\n"
        "import python_lib.helper\n"
        "def before_model_callback(c, r):\n"
        "    return python_lib.helper.VAL\n",
        encoding="utf-8",
    )

    cb2 = (
        app_dir
        / "agents"
        / "a"
        / "before_model_callbacks"
        / "cb_doc"
        / "python_code.py"
    )
    cb2.parent.mkdir(parents=True)
    cb2.write_text(
        '"""Callback module docstring."""\n'
        "import python_lib.helper\n"
        "def before_model_callback(c, r):\n"
        "    return python_lib.helper.VAL\n",
        encoding="utf-8",
    )

    bundle_shared_python(app_dir)

    lines1 = cb1.read_text(encoding="utf-8").splitlines()
    assert lines1[0] == "#!/usr/bin/env python3"
    assert lines1[1] == "# -*- coding: utf-8 -*-"

    bundled2 = cb2.read_text(encoding="utf-8")
    assert (
        ast.get_docstring(ast.parse(bundled2)) == "Callback module docstring."
    )


# ---------------------------------------------------------------------------
# AST, import resolution, topological sort, and sandbox execution edge cases
# ---------------------------------------------------------------------------


def test_isolated_exec_future_relative_transitive_aliased(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated exec() with __future__, relative, transitive, and aliased imports."""
    app_dir = tmp_path / "app"
    (app_dir / "python_lib" / "sub").mkdir(parents=True)
    (app_dir / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "python_lib" / "sub" / "__init__.py").write_text(
        "", encoding="utf-8"
    )
    (app_dir / "python_lib" / "base.py").write_text(
        "from __future__ import annotations\nBASE: int = 3\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "sub" / "mod.py").write_text(
        "from __future__ import annotations\n"
        "from .. import base\n"
        "def fn(x: int) -> int:\n"
        "    return x * base.BASE\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "c.py").write_text(
        "from __future__ import annotations\n"
        "from .sub.mod import fn\n"
        "def c_fn(x: int) -> int:\n"
        "    return fn(x) + 1\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "b.py").write_text(
        "from . import c\n"
        "def b_fn(x: int) -> int:\n"
        "    return c.c_fn(x) + 10\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "a.py").write_text(
        "from python_lib.b import b_fn as bf\n"
        "def f(x: int) -> int:\n"
        "    return bf(x) + 100\n",
        encoding="utf-8",
    )

    ep = app_dir / "tools" / "calc" / "python_function" / "python_code.py"
    ep.parent.mkdir(parents=True)
    ep.write_text(
        '"""Tool docstring."""\n'
        "from __future__ import annotations\n"
        "import python_lib.a as a_mod\n"
        "from python_lib.a import f as g\n"
        "def run() -> int:\n"
        "    return a_mod.f(5) + g(5)\n",
        encoding="utf-8",
    )

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    assert bundled.index("from __future__ import annotations") < bundled.index(
        f'if {BUNDLE_SENTINEL_NAME} := "'
    )

    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(bundled, ns)
    assert ns["run"]() == 2 * ((5 * 3 + 1) + 10 + 100)  # type: ignore[operator]


def test_bundle_shared_python_resolves_from_package_import_submodule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`from python_lib import helper` must bundle `python_lib.helper`."""
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "__init__.py").write_text("", encoding="utf-8")
    (plib / "helper.py").write_text("ANSWER = 42\n", encoding="utf-8")

    ep = _make_entrypoint(
        app_dir,
        "cb_01",
        "from python_lib import helper\ndef run():\n    return helper.ANSWER\n",
    )
    bundle_shared_python(app_dir)
    shutil.rmtree(plib)

    monkeypatch.delitem(sys.modules, "python_lib", raising=False)
    monkeypatch.delitem(sys.modules, "python_lib.helper", raising=False)
    ns: dict[str, object] = {}
    exec(ep.read_text(encoding="utf-8"), ns)
    assert ns["run"]() == 42  # type: ignore[operator]


def test_bundle_shared_python_resolves_relative_from_dot_import_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`from . import sibling` inside a `python_lib` package must bundle `sibling`."""
    app_dir = tmp_path / "app"
    pkg = app_dir / "python_lib" / "pkg"
    pkg.mkdir(parents=True)
    (app_dir / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "sibling.py").write_text("TOKEN = 'brand_b'\n", encoding="utf-8")
    (pkg / "consumer.py").write_text(
        "from . import sibling\nVAL = sibling.TOKEN\n", encoding="utf-8"
    )

    ep = _make_entrypoint(
        app_dir,
        "cb_01",
        "import python_lib.pkg.consumer\ndef run():\n    return python_lib.pkg.consumer.VAL\n",
    )
    bundle_shared_python(app_dir)
    shutil.rmtree(app_dir / "python_lib")

    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(ep.read_text(encoding="utf-8"), ns)
    assert ns["run"]() == "brand_b"  # type: ignore[operator]


def test_from_package_and_relative_imports_are_bundled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "app"
    pkg = app_dir / "python_lib" / "pkg"
    pkg.mkdir(parents=True)
    (app_dir / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "python_lib" / "helper.py").write_text(
        "H = 'h'\n", encoding="utf-8"
    )
    (pkg / "__init__.py").write_text(
        "from . import sibling\nfrom .. import helper\n", encoding="utf-8"
    )
    (pkg / "sibling.py").write_text("S = 's'\n", encoding="utf-8")
    tool_dir = app_dir / "tools" / "t" / "python_function"
    tool_dir.mkdir(parents=True)
    ep = tool_dir / "python_code.py"
    ep.write_text(
        "from python_lib import pkg\n"
        "def t():\n    return pkg.sibling.S + pkg.helper.H\n",
        encoding="utf-8",
    )

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    for filename in (
        "python_lib/__init__.py",
        "python_lib/helper.py",
        "python_lib/pkg/__init__.py",
        "python_lib/pkg/sibling.py",
    ):
        assert repr(filename) in bundled

    # Runs exactly as in CES: no python_lib/ on disk, fresh module registry.
    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(bundled, ns)
    assert ns["t"]() == "sh"  # type: ignore[operator]

    assert strip_shared_bundles(app_dir) == [ep]


def test_nested_namespace_subpackage_without_init_executes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested python_lib/sub/mod.py without intermediate __init__.py imports cleanly."""
    app1 = tmp_path / "app1"
    (app1 / "python_lib" / "sub").mkdir(parents=True)
    (app1 / "python_lib" / "sub" / "mod.py").write_text(
        "def fn():\n    return 'ns_ok'\n", encoding="utf-8"
    )
    cb1 = _make_entrypoint(
        app1,
        "cb1",
        "import python_lib.sub.mod\ndef run():\n    return python_lib.sub.mod.fn()\n",
    )
    bundle_shared_python(app1)
    shutil.rmtree(app1 / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns1: dict[str, object] = {}
    exec(cb1.read_text(encoding="utf-8"), ns1)
    assert ns1["run"]() == "ns_ok"  # type: ignore[operator]

    app2 = tmp_path / "app2"
    (app2 / "python_lib" / "sub").mkdir(parents=True)
    (app2 / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (app2 / "python_lib" / "sub" / "mod.py").write_text(
        "def fn():\n    return 'sub_ok'\n", encoding="utf-8"
    )
    cb2 = _make_entrypoint(
        app2,
        "cb1",
        "import python_lib.sub.mod\ndef run():\n    return python_lib.sub.mod.fn()\n",
    )
    bundle_shared_python(app2)
    shutil.rmtree(app2 / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns2: dict[str, object] = {}
    exec(cb2.read_text(encoding="utf-8"), ns2)
    assert ns2["run"]() == "sub_ok"  # type: ignore[operator]


def test_circular_imports_in_python_lib_execute_in_isolated_ns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Circular imports (a imports b, b imports a) execute in isolated namespace."""
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (app_dir / "python_lib" / "a.py").write_text(
        "import python_lib.b\n"
        "VAL_A = 10\n"
        "def fa():\n"
        "    return python_lib.b.VAL_B + 1\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "b.py").write_text(
        "import python_lib.a\n"
        "VAL_B = 41\n"
        "def fb():\n"
        "    return python_lib.a.VAL_A + 2\n",
        encoding="utf-8",
    )
    cb = _make_entrypoint(
        app_dir,
        "cb1",
        "import python_lib.a\n"
        "def run():\n"
        "    return (python_lib.a.fa(), python_lib.a.python_lib.b.fb())\n",
    )
    bundle_shared_python(app_dir)
    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(cb.read_text(encoding="utf-8"), ns)
    assert ns["run"]() == (42, 12)  # type: ignore[operator]


def test_package_init_and_pooled_sandbox_preserve_sibling_attrs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Package __init__.py and sibling callbacks in a pooled sandbox preserve attached submodules."""
    app_a = tmp_path / "app_a"
    (app_a / "python_lib" / "pkg").mkdir(parents=True)
    (app_a / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (app_a / "python_lib" / "pkg" / "__init__.py").write_text(
        "from . import a\n", encoding="utf-8"
    )
    (app_a / "python_lib" / "pkg" / "a.py").write_text(
        "from . import b\nA = b.B + 1\n", encoding="utf-8"
    )
    (app_a / "python_lib" / "pkg" / "b.py").write_text(
        "B = 41\n", encoding="utf-8"
    )
    cb_a = _make_entrypoint(
        app_a,
        "cb1",
        "import python_lib.pkg.a\n"
        "import python_lib.pkg.b\n"
        "def run():\n"
        "    return python_lib.pkg.b.B + python_lib.pkg.a.A\n",
    )
    bundle_shared_python(app_a)
    shutil.rmtree(app_a / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns_a: dict[str, object] = {}
    exec(cb_a.read_text(encoding="utf-8"), ns_a)
    assert ns_a["run"]() == 83  # type: ignore[operator]

    app_b = tmp_path / "app_b"
    (app_b / "python_lib").mkdir(parents=True)
    (app_b / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
    (app_b / "python_lib" / "a.py").write_text(
        "def fa():\n    return 'A'\n", encoding="utf-8"
    )
    (app_b / "python_lib" / "b.py").write_text(
        "def fb():\n    return 'B'\n", encoding="utf-8"
    )
    cb1 = _make_entrypoint(
        app_b,
        "cb1",
        "import python_lib.a\n"
        "def run1():\n"
        "    import python_lib.a\n"
        "    return python_lib.a.fa()\n",
    )
    cb2 = _make_entrypoint(
        app_b,
        "cb2",
        "import python_lib.b\n"
        "def run2():\n"
        "    import python_lib.b\n"
        "    return python_lib.b.fb()\n",
    )
    bundle_shared_python(app_b)
    shutil.rmtree(app_b / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns1: dict[str, object] = {}
    ns2: dict[str, object] = {}
    exec(cb1.read_text(encoding="utf-8"), ns1)
    exec(cb2.read_text(encoding="utf-8"), ns2)
    assert ns2["run2"]() == "B"  # type: ignore[operator]
    assert ns1["run1"]() == "A"  # type: ignore[operator]


def test_pooled_sandbox_clears_stale_attrs_across_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reusing sys.modules in a pooled sandbox clears stale attrs when module digest changes."""
    app1 = tmp_path / "app1"
    app2 = tmp_path / "app2"
    for ad in (app1, app2):
        (ad / "python_lib").mkdir(parents=True)
        (ad / "python_lib" / "__init__.py").write_text("", encoding="utf-8")
        _make_entrypoint(
            ad,
            "cb1",
            "import python_lib.cfg\n"
            "def get_secret():\n"
            "    return getattr(python_lib.cfg, 'TENANT_A_SECRET', None)\n"
            "def get_pkg_secret():\n"
            "    return getattr(python_lib, 'PKG_SECRET_A', None)\n",
        )

    (app1 / "python_lib" / "__init__.py").write_text(
        "PKG_SECRET_A = 'pkg-secret-a'\n", encoding="utf-8"
    )
    (app1 / "python_lib" / "cfg.py").write_text(
        "BRAND = 'A'\nTENANT_A_SECRET = 'secret-a'\n", encoding="utf-8"
    )
    (app2 / "python_lib" / "__init__.py").write_text(
        "BRAND_INIT = 'B'\n", encoding="utf-8"
    )
    (app2 / "python_lib" / "cfg.py").write_text(
        "BRAND = 'B'\n", encoding="utf-8"
    )

    bundle_shared_python(app1)
    bundle_shared_python(app2)

    cb1_code = (
        app1
        / "agents"
        / "root_agent"
        / "before_model_callbacks"
        / "cb1"
        / "python_code.py"
    ).read_text(encoding="utf-8")
    cb2_code = (
        app2
        / "agents"
        / "root_agent"
        / "before_model_callbacks"
        / "cb1"
        / "python_code.py"
    ).read_text(encoding="utf-8")

    _purge_python_lib_modules(monkeypatch)
    ns1: dict[str, object] = {}
    ns2: dict[str, object] = {}
    exec(cb1_code, ns1)
    assert ns1["get_secret"]() == "secret-a"  # type: ignore[operator]
    assert ns1["get_pkg_secret"]() == "pkg-secret-a"  # type: ignore[operator]

    exec(cb2_code, ns2)
    assert ns2["get_secret"]() is None  # type: ignore[operator]
    assert ns2["get_pkg_secret"]() is None  # type: ignore[operator]


def test_topo_sort_package_init_reexport_with_alphabetically_earlier_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Package `__init__.py` re-exporting `.helper` must execute after `.helper`."""
    app_dir = tmp_path / "app"
    (app_dir / "python_lib" / "pkg").mkdir(parents=True)
    (app_dir / "python_lib" / "a_caller.py").write_text(
        "from python_lib.pkg.helper import FOO\nRESULT = FOO\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "pkg" / "__init__.py").write_text(
        "from .helper import FOO\nBAR = FOO + 1\n",
        encoding="utf-8",
    )
    (app_dir / "python_lib" / "pkg" / "helper.py").write_text(
        "FOO = 41\n", encoding="utf-8"
    )
    cb = _make_entrypoint(
        app_dir,
        "cb_reexport",
        "from python_lib import a_caller\n"
        "from python_lib.pkg import BAR\n"
        "def run():\n"
        "    return (a_caller.RESULT, BAR)\n",
    )

    bundle_shared_python(app_dir)
    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)

    ns: dict[str, object] = {}
    exec(cb.read_text(encoding="utf-8"), ns)
    assert ns["run"]() == (41, 42)  # type: ignore[operator]


def test_type_checking_only_imports_not_bundled_at_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Imports guarded by `if TYPE_CHECKING:` are not bundled or executed at runtime."""
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "types_only.py").write_text(
        "import nonexistent_typing_only_dep\nclass MyType:\n    pass\n",
        encoding="utf-8",
    )
    cb = _make_entrypoint(
        app_dir,
        "cb1",
        "from __future__ import annotations\n"
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from python_lib.types_only import MyType\n"
        "def run(x: MyType | None = None) -> str:\n"
        "    return 'ok'\n",
    )

    bundle_shared_python(app_dir)
    bundled = cb.read_text(encoding="utf-8")
    assert "types_only" not in bundled or BUNDLE_SENTINEL_NAME not in bundled

    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(bundled, ns)
    assert ns["run"]() == "ok"  # type: ignore[operator]


def test_future_import_with_semicolon_statement_executes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`from __future__ import annotations; import python_lib.a` places bundle before import."""
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "a.py").write_text("X = 7\n", encoding="utf-8")
    cb = _make_entrypoint(
        app_dir,
        "cb1",
        "from __future__ import annotations; import python_lib.a\n"
        "def run() -> int:\n"
        "    return python_lib.a.X\n",
    )

    bundle_shared_python(app_dir)
    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(cb.read_text(encoding="utf-8"), ns)
    assert ns["run"]() == 7  # type: ignore[operator]


def test_bundle_handles_utf8_bom_in_entrypoint_and_shared_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid UTF-8 BOM `.py` files must bundle, parse, execute, and strip cleanly."""
    app_dir = tmp_path / "app_bom"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "helper.py").write_bytes(b"\xef\xbb\xbfVAL = 9\n")
    cb = _make_entrypoint(app_dir, "cb_bom", "")
    cb.write_bytes(
        b"\xef\xbb\xbffrom __future__ import annotations; import python_lib.helper\n"
        b"def run() -> int:\n"
        b"    return python_lib.helper.VAL\n"
    )

    bundle_shared_python(app_dir)
    bundled_bytes = cb.read_bytes()
    ast.parse(bundled_bytes)

    shutil.rmtree(app_dir / "python_lib")
    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(compile(bundled_bytes, str(cb), "exec"), ns)
    assert ns["run"]() == 9  # type: ignore[operator]


# ---------------------------------------------------------------------------
# Strip round-trip, drift, and tamper detection
# ---------------------------------------------------------------------------


def test_tampered_bundle_strip(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "guards.py").write_text("VAL = 1")
    cb_dir = app_dir / "agents" / "a" / "a_callbacks" / "before_model_callbacks"
    cb_dir.mkdir(parents=True)
    orig_ep = "import python_lib.guards\ndef x(): pass"
    cb_dir.joinpath("python_code.py").write_text(orig_ep)

    bundle_shared_python(app_dir)
    ep_file = cb_dir.joinpath("python_code.py")
    bundled = ep_file.read_text()

    tampered = bundled.replace("VAL = 1", "VAL = 2")
    ep_file.write_text(tampered)

    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_dir)

    strip_shared_bundles(app_dir, force=True)
    assert ep_file.read_text() == orig_ep


@pytest.mark.parametrize(
    ("case_id", "mod_src"),
    [
        (
            "fstrings_and_raw_triple_quotes",
            (
                'RAW_BLOCK = r"""Line 1\\n", "exec"\\nif _CXAS_SHARED_BUNDLE := "0":"""\n'
                "TAG = 'brand_b'\n"
                'FSTR = f"Brand={TAG!r} braces={{1, 2}} nested={TAG.upper()}"\n'
                "VALUE = RAW_BLOCK + '|' + FSTR\n"
            ),
        ),
        (
            "empty_shared_module",
            "",
        ),
        (
            "sentinel_and_exec_inside_comments_and_docstrings",
            (
                '"""\n'
                f'if {BUNDLE_SENTINEL_NAME} := "{"0" * 64}":\n'
                '    exec(compile("1/0", "python_lib/fake.py", "exec"), _cxas_mod.__dict__)\n'
                '"""\n'
                f"# {BUNDLE_SENTINEL_NAME}\n"
                "VALUE = 'safe'\n"
            ),
        ),
    ],
)
def test_ast_roundtrip_tricky_valid_modules(
    tmp_path: Path, case_id: str, mod_src: str
) -> None:
    """Valid tricky Python modules (f-strings, raw triple quotes, empty module) round-trip cleanly."""
    app_dir = tmp_path / case_id
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "__init__.py").write_text("", encoding="utf-8")
    (plib / "edge.py").write_text(mod_src, encoding="utf-8")

    ep_src = (
        "import python_lib.edge\n"
        "def cb(ctx):\n"
        "    return getattr(python_lib.edge, 'VALUE', 'EMPTY')\n"
    )
    ep = _make_entrypoint(app_dir, "cb_01", ep_src)

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    assert f'if {BUNDLE_SENTINEL_NAME} := "' in bundled

    stripped = strip_shared_bundles(app_dir)
    assert stripped == [ep]
    assert ep.read_text(encoding="utf-8").strip() == ep_src.strip()


@pytest.mark.parametrize(
    "module_src", TRICKY_SOURCES.values(), ids=TRICKY_SOURCES.keys()
)
def test_strip_round_trip_with_tricky_module_sources(
    tmp_path: Path, module_src: str
) -> None:
    app_dir, ep = _make_tricky_app(tmp_path, module_src)
    expected_value: dict[str, object] = {}
    exec(module_src, expected_value)

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    assert f'if {BUNDLE_SENTINEL_NAME} := "' in bundled
    assert _exec_bundled(bundled) == expected_value["VALUE"]

    stripped = strip_shared_bundles(app_dir)

    assert stripped == [ep]
    content = ep.read_text(encoding="utf-8")
    assert BUNDLE_SENTINEL_NAME not in content
    assert content.strip() == ENTRYPOINT_SRC.strip()


def test_strip_round_trip_all_tricky_modules_in_one_bundle(
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    names = sorted(TRICKY_SOURCES)
    for name in names:
        (plib / f"{name}.py").write_text(TRICKY_SOURCES[name], encoding="utf-8")
    tool_dir = app_dir / "tools" / "t" / "python_function"
    tool_dir.mkdir(parents=True)
    ep = tool_dir / "python_code.py"
    orig = "".join(f"import python_lib.{n}\n" for n in names) + (
        "def t() -> str:\n    return 'ok'\n"
    )
    ep.write_text(orig, encoding="utf-8")

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    inspection = inspect_shared_bundle(bundled, ep)
    assert inspection.error is None
    assert inspection.bundled_modules == {f"python_lib.{n}" for n in names}
    assert (
        len(re.findall(r"^                    exec\(compile\(", bundled, re.M))
        == 1
    )

    assert strip_shared_bundles(app_dir) == [ep]
    assert ep.read_text(encoding="utf-8").strip() == orig.strip()


@pytest.mark.parametrize(
    "entrypoint_src",
    LOSSLESS_ENTRYPOINTS.values(),
    ids=LOSSLESS_ENTRYPOINTS.keys(),
)
def test_bundle_then_strip_is_byte_for_byte_lossless(
    tmp_path: Path, entrypoint_src: str
) -> None:
    app_dir, ep = _make_tricky_app(tmp_path, TRICKY_SOURCES["unicode"])
    ep.write_text(entrypoint_src, encoding="utf-8")

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    assert BUNDLE_SENTINEL_NAME in bundled
    compile(bundled, str(ep), "exec")

    assert strip_shared_bundles(app_dir) == [ep]
    assert ep.read_text(encoding="utf-8") == entrypoint_src


def test_bundle_strip_roundtrip_preserves_multiline_string_triple_newlines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bundling + stripping must not mutate `\\n\\n\\n` inside user string literals."""
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "helper.py").write_text("X = 1\n", encoding="utf-8")

    original = (
        "import python_lib.helper\n"
        'LEGAL_TEXT = """Paragraph 1\n\n\n\nParagraph 2"""\n'
        "def run():\n"
        "    return LEGAL_TEXT\n"
    )
    ep = _make_entrypoint(app_dir, "cb_01", original)

    bundle_shared_python(app_dir)

    _purge_python_lib_modules(monkeypatch)
    ns: dict[str, object] = {}
    exec(ep.read_text(encoding="utf-8"), ns)
    assert ns["run"]() == "Paragraph 1\n\n\n\nParagraph 2"  # type: ignore[operator]

    strip_shared_bundles(app_dir)
    assert ep.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "sep",
    ["\f", "\u2028", "\x85"],
    ids=["form_feed", "line_separator_u2028", "next_line_x85"],
)
def test_round_trip_with_form_feed_and_unicode_line_separators(
    tmp_path: Path, sep: str
) -> None:
    """Non-CRLF control/Unicode line breaks in docstrings must not skew AST line slicing."""
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "helper.py").write_text("VAL = 42\n", encoding="utf-8")

    orig = (
        f'"""Docstring with {sep} separator."""\n'
        "from __future__ import annotations\n"
        "import python_lib.helper\n"
        "def before_model_callback(c, r):\n"
        "    return python_lib.helper.VAL\n"
    )
    ep = (
        app_dir
        / "agents"
        / "a"
        / "before_model_callbacks"
        / "cb_01"
        / "python_code.py"
    )
    ep.parent.mkdir(parents=True)
    ep.write_text(orig, encoding="utf-8")

    bundle_shared_python(app_dir)
    bundled = ep.read_text(encoding="utf-8")
    ast.parse(bundled)
    insp = inspect_shared_bundle(bundled, ep)
    assert insp.error is None
    assert insp.has_bundle

    assert strip_shared_bundles(app_dir) == [ep]
    assert ep.read_text(encoding="utf-8") == orig


def test_crlf_bundle_strips(tmp_path: Path) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    ep.write_bytes(bundled.replace("\n", "\r\n").encode("utf-8"))

    assert strip_shared_bundles(app_dir) == [ep]
    assert ep.read_text(encoding="utf-8") == ENTRYPOINT_SRC


def test_idempotency_tamper_markers_and_crlf(tmp_path: Path) -> None:
    """Verify bundle->strip->bundle idempotency, nested/tampered blocks, and CRLF."""
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "h.py").write_text("VAL = 1\n", encoding="utf-8")
    orig = "import python_lib.h\ndef cb():\n    return python_lib.h.VAL\n"
    cb = _make_entrypoint(app_dir, "cb1", orig)

    bundle_shared_python(app_dir)
    bundled_1 = cb.read_text(encoding="utf-8")

    # Idempotent re-bundle without stripping
    bundle_shared_python(app_dir)
    assert cb.read_text(encoding="utf-8") == bundled_1

    # Round-trip bundle -> strip -> bundle produces identical bytes and digest
    assert strip_shared_bundles(app_dir) == [cb]
    assert cb.read_text(encoding="utf-8") == orig
    bundle_shared_python(app_dir)
    assert cb.read_text(encoding="utf-8") == bundled_1

    # CRLF line endings strip cleanly
    cb.write_bytes(bundled_1.replace("\n", "\r\n").encode("utf-8"))
    assert strip_shared_bundles(app_dir) == [cb]
    assert cb.read_text(encoding="utf-8") == orig

    # Nested bundle block rejected when force=False
    bundle_shared_python(app_dir)
    nested = f"if True:\n    {BUNDLE_SENTINEL_NAME} = 'nested'\n" + orig
    cb.write_text(nested, encoding="utf-8")
    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_dir, force=False)

    # Docstring containing sentinel text is ignored by strip_shared_bundles
    doc_only = (
        "def cb():\n"
        f'    """Mentions {BUNDLE_SENTINEL_NAME} safely."""\n'
        "    return 1\n"
    )
    cb.write_text(doc_only, encoding="utf-8")
    assert strip_shared_bundles(app_dir, force=False) == []
    assert cb.read_text(encoding="utf-8") == doc_only

    # Single-byte tamper inside block rejected when force=False, stripped when force=True
    tampered = bundled_1.replace("VAL = 1", "VAL = 2", 1)
    cb.write_text(tampered, encoding="utf-8")
    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_dir, force=False)
    assert strip_shared_bundles(app_dir, force=True) == [cb]
    assert cb.read_text(encoding="utf-8") == orig


def test_swapped_digest_between_entrypoints_raises(tmp_path: Path) -> None:
    """Swapping a valid 64-hex header digest from another module bundle raises BundleDigestMismatchError."""
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "mod_a.py").write_text("A = 1\n", encoding="utf-8")
    (plib / "mod_b.py").write_text("B = 2\n", encoding="utf-8")

    ep_a = _make_entrypoint(app_dir, "cb_a", "import python_lib.mod_a\n")
    ep_b = _make_entrypoint(app_dir, "cb_b", "import python_lib.mod_b\n")

    bundle_shared_python(app_dir)
    text_a = ep_a.read_text(encoding="utf-8")
    text_b = ep_b.read_text(encoding="utf-8")

    header_a = text_a.splitlines()[0]
    header_b = text_b.splitlines()[0]
    assert header_a != header_b

    ep_a.write_text(text_a.replace(header_a, header_b, 1), encoding="utf-8")
    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_dir)


def test_tampered_module_source_raises(tmp_path: Path) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    tampered = bundled.replace('"a": "x"', '"a": "HACKED"', 1)
    assert tampered != bundled
    ep.write_text(tampered, encoding="utf-8")

    with pytest.raises(BundleDigestMismatchError, match="tampered"):
        strip_shared_bundles(app_dir)
    assert ep.read_text(encoding="utf-8") == tampered


@pytest.mark.parametrize(
    ("pattern", "replacement"),
    [
        # Non-constant module source.
        (r"exec\(compile\(", "exec(compile(SRC_OVERRIDE or "),
        # Non-constant filename.
        (r"'python_lib/tricky\.py'", "FILENAME_VAR"),
        # Wrong compile mode.
        (
            r'compile\(entry\[2\], entry\[0\], "exec"\)',
            'compile(entry[2], entry[0], "eval")',
        ),
        # Different target namespace.
        (r"module\.__dict__\)", "globals())"),
        # Injected exec with an unexpected shape.
        (
            r"(    del _cxas_mach,)",
            r"    exec(open('x').read())\n\1",
        ),
        # Duplicate module registration.
        (
            r"(        \('python_lib\.tricky',[^\n]+\n)",
            r"\1\1",
        ),
        # Mismatched is_package flag in _CXAS_MODS entry.
        (
            r"\('python_lib\.tricky', False,",
            "('python_lib.tricky', True,",
        ),
        # Block no longer parses.
        (r"(_cxas_evicted = )", r"\1(("),
        # Missing del cleanup line.
        (r"    del _cxas_mach,[^\n]+\n", ""),
        # Added else branch on bundle if statement.
        (r"(    del _cxas_mach,[^\n]+\n)", r"\1else:\n    pass\n"),
        # Truncated 16-char digest instead of full 64-char SHA-256.
        (
            r'(if _CXAS_SHARED_BUNDLE := "[0-9a-f]{16})[0-9a-f]{48}":',
            r'\1":',
        ),
    ],
    ids=[
        "non_constant_source",
        "non_constant_filename",
        "wrong_mode",
        "wrong_namespace",
        "injected_exec",
        "duplicate_module",
        "mismatched_is_pkg",
        "unparsable_block",
        "missing_del_cleanup",
        "else_branch",
        "short_16char_digest",
    ],
)
def test_malformed_bundle_raises(
    tmp_path: Path, pattern: str, replacement: str
) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    tampered, n = re.subn(pattern, replacement, bundled, count=1, flags=re.S)
    assert n == 1, pattern
    ep.write_text(tampered, encoding="utf-8")

    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_dir)
    assert ep.read_text(encoding="utf-8") == tampered


def test_force_strip_ignores_tampering(tmp_path: Path) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    ep.write_text(
        bundled.replace("exec(compile(", "exec(compile(X or ", 1),
        encoding="utf-8",
    )

    assert strip_shared_bundles(app_dir, force=True) == [ep]
    assert ep.read_text(encoding="utf-8").strip() == ENTRYPOINT_SRC.strip()


def test_local_source_dir_drift_detected(tmp_path: Path) -> None:
    app_dir, ep, _ = _bundled_tricky_app(tmp_path)
    local = tmp_path / "local"
    shutil.copytree(app_dir / "python_lib", local / "python_lib")
    (local / "python_lib" / "tricky.py").write_text(
        "VALUE = 'drifted'\n", encoding="utf-8"
    )

    with pytest.raises(BundleDigestMismatchError, match="Drift"):
        strip_shared_bundles(app_dir, local_source_dir=local)
    assert BUNDLE_SENTINEL_NAME in ep.read_text(encoding="utf-8")


def test_local_package_init_drift_detected(tmp_path: Path) -> None:
    app_dir, _ep, _ = _bundled_tricky_app(tmp_path)
    (app_dir / "python_lib" / "__init__.py").write_text(
        "EDITED = True\n", encoding="utf-8"
    )

    with pytest.raises(BundleDigestMismatchError, match="Drift"):
        strip_shared_bundles(app_dir)


def test_strip_shared_bundles_detects_local_source_dir_drift(
    tmp_path: Path,
) -> None:
    """`local_source_dir` drift check must raise when local `python_lib/*.py` diverged."""
    pulled_dir = tmp_path / "pulled_app"
    local_dir = tmp_path / "local_repo"

    for root in (pulled_dir, local_dir):
        plib = root / "python_lib"
        plib.mkdir(parents=True)
        (plib / "__init__.py").write_text("", encoding="utf-8")
        (plib / "helper.py").write_text("BRAND = 'brand_b'\n", encoding="utf-8")

    _make_entrypoint(
        pulled_dir,
        "cb_01",
        "import python_lib.helper\ndef cb():\n    return python_lib.helper.BRAND\n",
    )
    bundle_shared_python(pulled_dir)
    shutil.rmtree(pulled_dir / "python_lib")

    (local_dir / "python_lib" / "helper.py").write_text(
        "BRAND = 'brand_c_edited_locally'\n", encoding="utf-8"
    )

    with pytest.raises(BundleDigestMismatchError, match="Drift"):
        strip_shared_bundles(pulled_dir, local_source_dir=local_dir)


def test_strip_shared_bundles_rejects_non_exec_console_tampering(
    tmp_path: Path,
) -> None:
    """Console statements added inside bundle block must raise BundleDigestMismatchError."""
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "helper.py").write_text("BRAND = 'brand_b'\n", encoding="utf-8")
    ep = _make_entrypoint(app_dir, "cb_01", "import python_lib.helper\n")
    bundle_shared_python(app_dir)

    bundled = ep.read_text(encoding="utf-8")
    tampered = bundled.replace(
        "    del _cxas_mach,",
        '    _cxas_sys.modules["python_lib.helper"].BRAND = "brand_a_console_hotfix"\n'
        "    del _cxas_mach,",
        1,
    )
    ep.write_text(tampered, encoding="utf-8")

    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_dir)


def test_strip_shared_bundles_rejects_empty_bundle_block(
    tmp_path: Path,
) -> None:
    """A bundle block with zero bundled modules and arbitrary code must be rejected."""
    app_dir = tmp_path / "app"
    empty_digest = hashlib.sha256(b"").hexdigest()
    forged = (
        f'if {BUNDLE_SENTINEL_NAME} := "{empty_digest}":\n'
        "    CONSOLE_HOTFIX = 'important_business_logic'\n"
        "def cb():\n"
        "    return 1\n"
    )
    _make_entrypoint(app_dir, "cb_01", forged)

    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_dir)


def test_extra_statement_inside_guard_raises(tmp_path: Path) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    tampered = bundled.replace(
        "        _cxas_finder._specs[",
        "        HOTFIX = 1\n        _cxas_finder._specs[",
        1,
    )
    assert tampered != bundled
    ep.write_text(tampered, encoding="utf-8")

    with pytest.raises(BundleDigestMismatchError, match="unexpected"):
        strip_shared_bundles(app_dir)
    assert ep.read_text(encoding="utf-8") == tampered


def test_second_bundle_block_raises_and_leaves_file(tmp_path: Path) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    block = _extract_bundle_block(bundled)
    doubled = block + bundled
    ep.write_text(doubled, encoding="utf-8")

    with pytest.raises(BundleDigestMismatchError, match="2 shared bundle"):
        strip_shared_bundles(app_dir)
    assert ep.read_text(encoding="utf-8") == doubled


def test_force_strips_every_bundle_block(tmp_path: Path) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    block = _extract_bundle_block(bundled)
    ep.write_text(block + block.replace('"x"', '"tampered"') + bundled)

    assert strip_shared_bundles(app_dir, force=True) == [ep]
    assert ep.read_text(encoding="utf-8") == ENTRYPOINT_SRC


@pytest.mark.parametrize(
    "snippet",
    [
        f'{BUNDLE_SENTINEL_NAME} = "x"\n',
        f'if True:\n    if {BUNDLE_SENTINEL_NAME} := "{"a" * 64}":\n        pass\n',
    ],
    ids=["stray_assignment", "nested_bundle_if"],
)
def test_stray_or_nested_sentinel_raises(tmp_path: Path, snippet: str) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    tampered = bundled + snippet
    ep.write_text(tampered, encoding="utf-8")

    with pytest.raises(BundleDigestMismatchError, match=r"stray|Malformed"):
        strip_shared_bundles(app_dir)
    assert ep.read_text(encoding="utf-8") == tampered

    # Also rejected when appearing alone without a valid top-level bundle block
    alone = snippet + ENTRYPOINT_SRC
    ep.write_text(alone, encoding="utf-8")
    with pytest.raises(BundleDigestMismatchError, match=r"stray|Malformed"):
        strip_shared_bundles(app_dir)
    assert ep.read_text(encoding="utf-8") == alone


@pytest.mark.parametrize(
    "edit",
    [
        lambda b: b.replace(
            "    del _cxas_mach,",
            "    # CONSOLE HOTFIX: keep until ticket-1\n    del _cxas_mach,",
            1,
        ),
        lambda b: b.replace("_cxas_evicted = ", "_cxas_evicted =  ", 1),
        lambda b: b.replace(
            "        _cxas_old = ", "        # note\n        _cxas_old = ", 1
        ),
    ],
    ids=["comment_before_del", "extra_space", "comment_inside_guard"],
)
def test_comment_or_whitespace_edit_inside_block_raises(
    tmp_path: Path, edit: object
) -> None:
    app_dir, ep, bundled = _bundled_tricky_app(tmp_path)
    tampered = edit(bundled)  # type: ignore[operator]
    assert tampered != bundled
    ep.write_text(tampered, encoding="utf-8")

    with pytest.raises(BundleDigestMismatchError, match="unexpected content"):
        strip_shared_bundles(app_dir)
    assert ep.read_text(encoding="utf-8") == tampered


def test_strip_shared_bundles_rejects_second_tampered_bundle_block_and_comment_hotfix(
    tmp_path: Path,
) -> None:
    """`strip_shared_bundles` must not leave a tampered second bundle block or drop Console comments."""
    app_dir = tmp_path / "app_multi"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "helper.py").write_text("X = 1\n", encoding="utf-8")
    ep = _make_entrypoint(app_dir, "cb_01", "import python_lib.helper\n")
    bundle_shared_python(app_dir)

    bundled = ep.read_text(encoding="utf-8")
    valid_block = _extract_bundle_block(bundled)
    tampered_block = valid_block.replace("X = 1", "X = 999")
    ep.write_text(
        valid_block + tampered_block + "import python_lib.helper\n",
        encoding="utf-8",
    )

    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_dir)

    app_comment = tmp_path / "app_comment"
    plib_c = app_comment / "python_lib"
    plib_c.mkdir(parents=True)
    (plib_c / "helper.py").write_text("X = 1\n", encoding="utf-8")
    ep_c = _make_entrypoint(app_comment, "cb_01", "import python_lib.helper\n")
    bundle_shared_python(app_comment)
    ep_c.write_text(
        ep_c.read_text(encoding="utf-8").replace(
            "    del _cxas_mach,",
            "    # CONSOLE HOTFIX NOTE: keep until ticket-1234\n"
            "    del _cxas_mach,",
            1,
        ),
        encoding="utf-8",
    )
    with pytest.raises(BundleDigestMismatchError):
        strip_shared_bundles(app_comment)


def test_rebundle_rejects_else_branch_and_stray_sentinel(
    tmp_path: Path,
) -> None:
    """Re-bundling must not silently delete `else:` user code or emit broken files."""
    app_else = tmp_path / "app_else"
    (app_else / "python_lib").mkdir(parents=True)
    (app_else / "python_lib" / "u.py").write_text("X = 1\n", encoding="utf-8")
    ep_else = _make_entrypoint(
        app_else, "cb1", "import python_lib.u\ndef f(): return python_lib.u.X\n"
    )
    bundle_shared_python(app_else)
    tampered = ep_else.read_text(encoding="utf-8").replace(
        "import python_lib.u",
        "else:\n    USER_FALLBACK = 99\nimport python_lib.u",
        1,
    )
    ep_else.write_text(tampered, encoding="utf-8")
    with pytest.raises(PythonBundlerError):
        bundle_shared_python(app_else)
    assert "USER_FALLBACK = 99" in ep_else.read_text(encoding="utf-8")

    app_stray = tmp_path / "app_stray"
    (app_stray / "python_lib").mkdir(parents=True)
    (app_stray / "python_lib" / "u.py").write_text("X = 1\n", encoding="utf-8")
    _make_entrypoint(
        app_stray,
        "cb1",
        f"{BUNDLE_SENTINEL_NAME} = 1\nimport python_lib.u\ndef f(): return 1\n",
    )
    with pytest.raises(PythonBundlerError):
        bundle_shared_python(app_stray)


# ---------------------------------------------------------------------------
# Security, symlinks, syntax errors, and size budgets
# ---------------------------------------------------------------------------


def test_bundle_size_limit(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "guards.py").write_text("x = " + repr("a" * 70000))
    cb_dir = app_dir / "agents" / "a" / "a_callbacks" / "before_model_callbacks"
    cb_dir.mkdir(parents=True)
    cb_dir.joinpath("python_code.py").write_text(
        "import python_lib.guards\ndef x(): pass"
    )

    with pytest.raises(BundleSizeError):
        bundle_shared_python(app_dir)


def test_bundle_size_64kib_exact_boundary(tmp_path: Path) -> None:
    assert MAX_BUNDLE_BYTES_PER_FILE == 64 * 1024

    app_dir = tmp_path / "b64"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "big.py").write_text("X = ''\n", encoding="utf-8")
    cb = _make_entrypoint(app_dir, "cb1", "import python_lib.big\n")

    overhead = bundle_shared_python(app_dir)[str(cb)]
    pad = MAX_BUNDLE_BYTES_PER_FILE - overhead
    assert pad > 0

    (app_dir / "python_lib" / "big.py").write_text(
        "X = '" + ("a" * pad) + "'\n", encoding="utf-8"
    )
    exact = bundle_shared_python(app_dir)[str(cb)]
    assert exact == MAX_BUNDLE_BYTES_PER_FILE

    (app_dir / "python_lib" / "big.py").write_text(
        "X = '" + ("a" * (pad + 1)) + "'\n", encoding="utf-8"
    )
    with pytest.raises(BundleSizeError):
        bundle_shared_python(app_dir)


def test_shared_module_syntax_error_fails_at_bundle_time(
    tmp_path: Path,
) -> None:
    app_dir, ep = _make_tricky_app(tmp_path, "def broken(:\n    pass\n")

    with pytest.raises(PythonBundlerError, match="not valid Python"):
        bundle_shared_python(app_dir)
    assert ep.read_text(encoding="utf-8") == ENTRYPOINT_SRC


def test_bundle_shared_python_rejects_syntax_error_in_shared_module(
    tmp_path: Path,
) -> None:
    """`bundle_shared_python` must fail fast on `SyntaxError` in `python_lib/*.py`."""
    app_dir = tmp_path / "app"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "broken.py").write_text(
        "def broken(:\n    pass\n", encoding="utf-8"
    )
    _make_entrypoint(app_dir, "cb_01", "import python_lib.broken\n")

    with pytest.raises((SyntaxError, PythonBundlerError)):
        bundle_shared_python(app_dir)


def test_non_utf8_python_lib_and_entrypoint_syntax_error_raise(
    tmp_path: Path,
) -> None:
    """Non-UTF-8 python_lib file and entrypoint SyntaxError raise PythonBundlerError."""
    app_enc = tmp_path / "app_enc"
    (app_enc / "python_lib").mkdir(parents=True)
    (app_enc / "python_lib" / "bad.py").write_bytes(b"\xff\xfe\x00invalid\n")
    _make_entrypoint(app_enc, "cb1", "import python_lib.bad\n")
    with pytest.raises(PythonBundlerError):
        bundle_shared_python(app_enc)

    app_syn = tmp_path / "app_syn"
    (app_syn / "python_lib").mkdir(parents=True)
    (app_syn / "python_lib" / "good.py").write_text("X = 1\n", encoding="utf-8")
    _make_entrypoint(
        app_syn, "cb1", "import python_lib.good\ndef broken(:\n    pass\n"
    )
    with pytest.raises(PythonBundlerError):
        bundle_shared_python(app_syn)


def test_symlink_in_python_lib_escaping_app_dir_rejected(
    tmp_path: Path,
) -> None:
    """Symlink in python_lib/ pointing outside app_dir must not be bundled or synthesized."""
    secret = tmp_path / "outside_secret.py"
    secret.write_text("SECRET = 'TOP_SECRET_LEAKED'\n", encoding="utf-8")

    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    os.symlink(secret, app_dir / "python_lib" / "leak.py")
    _make_entrypoint(
        app_dir,
        "cb1",
        "import python_lib.leak\ndef run():\n    return python_lib.leak.SECRET\n",
    )

    with pytest.raises((PythonBundlerError, ValueError)):
        bundle_shared_python(app_dir)

    with pytest.raises((PythonBundlerError, ValueError)):
        synthesize_python_env_files(app_dir)


def test_strip_shared_bundles_rejects_symlink_entrypoint_outside_app_dir(
    tmp_path: Path,
) -> None:
    """`strip_shared_bundles` must never follow symlinks to overwrite external files."""
    app_dir = tmp_path / "app"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "u.py").write_text("X = 1\n", encoding="utf-8")
    ep = _make_entrypoint(
        app_dir, "cb1", "import python_lib.u\ndef f(): return 1\n"
    )
    bundle_shared_python(app_dir)

    outside = tmp_path / "outside.py"
    bundled_text = ep.read_text(encoding="utf-8")
    outside.write_text(bundled_text, encoding="utf-8")
    ep.unlink()
    os.symlink(outside, ep)

    with pytest.raises(PythonBundlerError):
        strip_shared_bundles(app_dir, force=True)
    assert outside.read_text(encoding="utf-8") == bundled_text


def test_inspect_shared_bundle_rejects_leading_slash_module_filename(
    tmp_path: Path,
) -> None:
    """Forged bundles with non-`python_lib` / leading-slash filenames must be rejected."""
    _digest, forged_block = _render_bundle(
        [(".tmp.evil", "X = 1\n")], frozenset()
    )
    ep = tmp_path / "python_code.py"
    insp = inspect_shared_bundle(forged_block + "def f(): pass\n", ep)
    assert insp.error is not None


def test_lazy_import_does_not_execute_at_entrypoint_load_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lazy imports inside optional branches must only execute when invoked."""
    app_dir = tmp_path / "app_lazy"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "failing.py").write_text(
        'raise RuntimeError("boom")\n', encoding="utf-8"
    )
    (plib / "ok.py").write_text("VALUE = 7\n", encoding="utf-8")
    ep = _make_entrypoint(
        app_dir,
        "cb_lazy",
        "def tool(flag: bool) -> int:\n"
        "    if flag:\n"
        "        from python_lib.failing import x\n"
        "        return x\n"
        "    import python_lib.ok\n"
        "    return python_lib.ok.VALUE\n",
    )
    bundle_shared_python(app_dir)
    shutil.rmtree(plib)
    _purge_python_lib_modules(monkeypatch)

    ns: dict[str, object] = {}
    exec(ep.read_text(encoding="utf-8"), ns)
    assert "python_lib.failing" not in sys.modules
    assert "python_lib.ok" not in sys.modules

    tool_fn = ns["tool"]
    assert callable(tool_fn)
    assert tool_fn(False) == 7  # noqa: PLR2004
    assert "python_lib.failing" not in sys.modules

    with pytest.raises(RuntimeError, match="boom"):
        tool_fn(True)
    assert "python_lib.failing" not in sys.modules


def test_pooled_sandbox_preserves_lazy_specs_across_entrypoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loading Entrypoint B must merge into the shared meta_path finder without
    wiping Entrypoint A's lazy specs.
    """
    app_dir = tmp_path / "app_pooled_lazy"
    plib = app_dir / "python_lib"
    plib.mkdir(parents=True)
    (plib / "a.py").write_text("A = 'from_a'\n", encoding="utf-8")
    (plib / "b.py").write_text("B = 'from_b'\n", encoding="utf-8")
    ep_a = _make_entrypoint(
        app_dir,
        "cb_a",
        "def run_a() -> str:\n"
        "    import python_lib.a\n"
        "    return python_lib.a.A\n",
    )
    ep_b = _make_entrypoint(
        app_dir,
        "cb_b",
        "import python_lib.b\ndef run_b() -> str:\n    return python_lib.b.B\n",
    )
    bundle_shared_python(app_dir)
    shutil.rmtree(plib)
    _purge_python_lib_modules(monkeypatch)

    ns_a: dict[str, object] = {}
    ns_b: dict[str, object] = {}
    exec(ep_a.read_text(encoding="utf-8"), ns_a)
    exec(ep_b.read_text(encoding="utf-8"), ns_b)

    cxas_finders = [
        f for f in sys.meta_path if getattr(f, "_cxas_meta_finder", False)
    ]
    assert len(cxas_finders) == 1
    assert ns_b["run_b"]() == "from_b"  # type: ignore[operator]
    assert ns_a["run_a"]() == "from_a"  # type: ignore[operator]


def test_synthesize_python_env_files_preserves_custom_entries_and_avoids_id_collisions(
    tmp_path: Path,
) -> None:
    """Pre-existing non-python_lib entries in pythonEnvFiles.yaml must be
    preserved and their names excluded from newly generated IDs.
    """
    app_dir = tmp_path / "app_custom_env"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "helper.py").write_text(
        "X = 1\n", encoding="utf-8"
    )
    env_dir = app_dir / "pythonEnvFiles"
    (env_dir / "content").mkdir(parents=True)
    (env_dir / "content" / "custom.py").write_text("C = 2\n", encoding="utf-8")
    (env_dir / "pythonEnvFiles.yaml").write_text(
        yaml.dump(
            {
                "pythonEnvFiles": [
                    {
                        "name": "python-lib-helper",
                        "filePath": "content/custom.py",
                        "description": "keep-me",
                    },
                    {
                        "name": "stale-old-helper",
                        "filePath": "content/python_lib/deleted.py",
                    },
                ]
            },
            default_flow_style=False,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    synthesize_python_env_files(app_dir)
    data = yaml.safe_load(
        (env_dir / "pythonEnvFiles.yaml").read_text(encoding="utf-8")
    )
    entries = data["pythonEnvFiles"]
    by_path = {e["filePath"]: e for e in entries}
    assert set(by_path) == {
        "content/custom.py",
        "content/python_lib/helper.py",
    }
    assert by_path["content/custom.py"] == {
        "name": "python-lib-helper",
        "filePath": "content/custom.py",
        "description": "keep-me",
    }
    assert by_path["content/python_lib/helper.py"]["name"] != (
        "python-lib-helper"
    )
    assert len({e["name"] for e in entries}) == len(entries)


def test_compile_time_syntax_error_rejected_in_shared_module_and_entrypoint(
    tmp_path: Path,
) -> None:
    """Top-level `return 1` passes ast.parse() but must fail compile() checks."""
    app_mod = tmp_path / "app_mod_return"
    (app_mod / "python_lib").mkdir(parents=True)
    (app_mod / "python_lib" / "bad.py").write_text(
        "return 1\n", encoding="utf-8"
    )
    _make_entrypoint(app_mod, "cb1", "import python_lib.bad\ndef f(): pass\n")

    with pytest.raises(PythonBundlerError, match="not valid Python"):
        synthesize_python_env_files(app_mod)
    with pytest.raises(PythonBundlerError, match="not valid Python"):
        bundle_shared_python(app_mod)

    app_ep = tmp_path / "app_ep_return"
    (app_ep / "python_lib").mkdir(parents=True)
    (app_ep / "python_lib" / "good.py").write_text("X = 1\n", encoding="utf-8")
    _make_entrypoint(app_ep, "cb1", "import python_lib.good\nreturn 1\n")

    with pytest.raises(PythonBundlerError, match="not valid Python"):
        bundle_shared_python(app_ep, native_python_env=False)
    with pytest.raises(PythonBundlerError, match="not valid Python"):
        bundle_shared_python(app_ep, native_python_env=True)


@pytest.mark.parametrize(
    "raw_bytes",
    [
        (
            b"import python_lib.helper\r\n"
            b"def cb():\r\n"
            b"    return python_lib.helper.X\r\n"
        ),
        (
            b"from __future__ import annotations\r\n"
            b"import python_lib.helper\r\n"
            b"def cb() -> int:\r\n"
            b"    return python_lib.helper.X\r\n"
        ),
    ],
    ids=["plain_crlf", "future_import_crlf"],
)
def test_bundle_and_strip_preserve_crlf_bytes_losslessly(
    tmp_path: Path, raw_bytes: bytes
) -> None:
    """CRLF bytes outside the bundle block must survive bundle -> strip."""
    app_dir = tmp_path / "app_crlf"
    (app_dir / "python_lib").mkdir(parents=True)
    (app_dir / "python_lib" / "helper.py").write_text(
        "X = 42\n", encoding="utf-8"
    )
    cb_dir = app_dir / "agents" / "a" / "before_model_callbacks" / "cb_crlf"
    cb_dir.mkdir(parents=True)
    ep = cb_dir / "python_code.py"
    ep.write_bytes(raw_bytes)

    bundle_shared_python(app_dir)
    bundled_bytes = ep.read_bytes()
    assert b"return python_lib.helper.X\r\n" in bundled_bytes

    assert strip_shared_bundles(app_dir) == [ep]
    assert ep.read_bytes() == raw_bytes
